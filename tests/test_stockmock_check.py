"""run.py --stockmock-check: a StockMock export replayed against the stored minutes.

What must hold: the export's legs, rules and spots are read from its Excel
file (no Excel library), and each reading of the rules is counted as
agreeing with StockMock only where it gives StockMock's strike, stop-loss
minute and Wait & Trade minute.
"""

from __future__ import annotations

import zipfile
from datetime import date, datetime, time
from xml.sax.saxutils import escape

from backend.backtest.stockmock_check import Export, Leg, check, parse_export
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_option_day, spot_path
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures

DAY = date(2025, 9, 15)


def column(i: int) -> str:
    name = ""
    i += 1
    while i:
        i, rest = divmod(i - 1, 26)
        name = chr(65 + rest) + name
    return name


def make_xlsx(path, sheets: dict[str, list[list[str]]]) -> None:
    """A minimal .xlsx: inline-string cells only."""
    def sheet_xml(rows):
        body = "".join(
            f'<row r="{r + 1}">' + "".join(
                f'<c r="{column(c)}{r + 1}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
                for c, value in enumerate(row) if value != "") + "</row>"
            for r, row in enumerate(rows))
        return ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{body}</sheetData></worksheet>")

    names = list(sheets)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml",
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names))
                   + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i + 1}" Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(names)))
                   + "</Relationships>")
        for i, n in enumerate(names):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", sheet_xml(sheets[n]))


def test_the_export_is_read(tmp_path):
    head = [""] * 26 + ["(1) N Sell 1 lot ATM CE"] + [""] * 8 + ["(2) N Sell 1 lot ATM PE"]
    columns = ["Date", "Day"] + [""] * 17 + ["Entry Spot"]
    day_row = ["2025-09-15", "Mon"] + [""] * 17 + ["25018.5"] + [""] * 6 \
        + ["-500", "2025-09-15", "09:25", "100", "130.65", "30.65", "25000CE", "09:40", ""] \
        + ["0", "", "", "0", "0", "0", "25000PE", "", ""]
    path = tmp_path / "sm.xlsx"
    make_xlsx(path, {
        "Basket Strategies": [["Run", "#", "Name"], ["True", "#S-1", "x", "", "", "1", "0.5%", "4 DTE"]],
        "# S-1 - Strategy": [
            ["Include", "Name", "Total Lot", "Action Type", "Strike", "Option Type", "Wait & Trade", "Target Profit",
             "Stop Loss", "Trail Stop Loss", "Re-entry", "Index", "Expiry"],
            ["True", "L1", "1 Lot", "SELL", "ATM", "CALL", "W&T % - : 10", "", "SL % : 30", "", "", "NIFTY", "WEEKLY"],
            ["", "", "Entry Time : ", "09:20", "", "", "", "Exit Time : ", "15:25"]],
        "# S-1 - Result (By Date)": [head, columns, day_row],
    })
    export = parse_export(path)
    assert (export.underlying, export.flag, export.sl_pct, export.wait_pct, export.slippage_pct) == ("NIFTY", "WEEK", 30.0, -10.0, 0.5)
    assert (export.entry_time, export.exit_time, export.spots) == (time(9, 20), time(15, 25), {DAY: 25018.5})
    ce, pe = export.legs
    assert (ce.kind, ce.strike, ce.entry_time, ce.entry, ce.exit_time) == ("CE", 25000.0, time(9, 25), 100.0, time(9, 40))
    assert (pe.kind, pe.entry_time, pe.entry) == ("PE", None, None)


def sample_export(path) -> None:
    head = [""] * 26 + ["(1) N Sell 1 lot ATM CE"]
    columns = ["Date", "Day"] + [""] * 17 + ["Entry Spot"]
    day_row = ["2025-09-15", "Mon"] + [""] * 17 + ["25020"] + [""] * 6 \
        + ["-500", "2025-09-15", "09:20", "100", "130.65", "30.65", "25000CE", "09:25", ""]
    make_xlsx(path, {
        "Basket Strategies": [["Run", "#", "Name"], ["True", "#S-1", "x", "", "", "1", "0.5%", "4 DTE"]],
        "# S-1 - Strategy": [
            ["True", "L1", "1 Lot", "SELL", "ATM", "CALL", "", "", "SL % : 30", "", "", "NIFTY", "WEEKLY"],
            ["", "", "Entry Time : ", "09:20", "", "", "", "Exit Time : ", "09:44"]],
        "# S-1 - Result (By Date)": [head, columns, day_row],
    })


def test_uploading_an_export_in_the_dashboard(tmp_path, make_client, monkeypatch):  # noqa: F811
    import time as clock

    from backend.api.routes import backtest as route

    store = HistoryStore(tmp_path / "h.db")
    add_option_day(store, "NIFTY", DAY, date(2025, 9, 16), spot_path(25000, 25000, minutes=30, wiggle=0))
    monkeypatch.setattr(route, "history_store", lambda: store)
    route.JOBS.clear()
    person = make_client()
    assert _signup(person, "ravi1").status_code == 303
    path = tmp_path / "sm.xlsx"
    sample_export(path)
    started = person.post("/api/backtest/stockmock-check", content=path.read_bytes(),
                          headers={"Content-Type": "application/octet-stream"})
    assert started.status_code == 200, started.text
    for _ in range(200):
        job = person.get(f"/api/backtest/job/{started.json()['job']}").json()
        if job["status"] != "running":
            break
        clock.sleep(0.05)
    assert job["status"] == "done", job["error"]
    result = job["result"]
    assert result["kind"] == "stockmock-check" and result["summary"]["legs"] == 1 and result["summary"]["sl_pct"] == 30.0
    assert set(result["stop_loss"]) == {"from the entry after one slippage (ours)", "from the entry StockMock shows",
                                        "from the entry shown, over one slippage"}
    # Not an export, another strategy, nothing at all: said plainly.
    assert "not an Excel file" in person.post("/api/backtest/stockmock-check", content=b"hello").json()["detail"]
    assert "it has #S-1" in person.post("/api/backtest/stockmock-check?strategy=2", content=path.read_bytes()).json()["detail"]
    assert person.post("/api/backtest/stockmock-check", content=b"").status_code == 400


def test_each_reading_is_counted_where_it_agrees(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    add_option_day(store, "NIFTY", DAY, date(2025, 9, 16), spot_path(25000, 25000, minutes=30, wiggle=0))
    # The index: 25020 at the close of 09:19 (ATM 25000, StockMock's), 25030 at 09:20's open (ATM 25050).
    start = int(datetime.combine(DAY, time(9, 19), tzinfo=IST).timestamp())
    store.put_candles("NIFTY", "1m", {"timestamp": [start, start + 60], "open": [25010, 25030], "high": [25025, 25045],
                                      "low": [25005, 25025], "close": [25020, 25040], "volume": [0, 0]})
    # The ATM call reaches 130.30 at 09:25: above 100 x 1.3 (the stop-loss from the entry shown), below
    # 100 / 0.995 x 1.3 = 130.65 (from the entry after one slippage).
    stored = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=DAY.isoformat())
    series = stored[(0, "CE")]
    series["high"] = list(series["close"])
    series["high"][10] = 130.30
    store.put_option_series(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=0, option_type="CE",
                            interval="1m", series=series)
    leg = Leg(day=DAY, side="SELL", kind="CE", strike=25000.0, entry_time=time(9, 20), entry=100.0, exit=131.0,
              exit_time=time(9, 25))
    export = Export(legs=[leg], spots={DAY: 25020.0}, entry_time=time(9, 20), exit_time=time(9, 44), sl_pct=30.0,
                    wait_pct=None, slippage_pct=0.5, underlying="NIFTY", flag="WEEK")
    found = check(store, export)
    assert found["atm"]["minute before close"]["same_strike"] == 1
    assert found["atm"]["entry minute open"]["same_strike"] == 0
    assert found["atm"]["minute before close"]["median_diff_from_stockmocks_spot"] == 0.0
    assert found["stop_loss"]["from the entry StockMock shows"] == {"agree": 1}
    assert found["stop_loss"]["from the entry after one slippage (ours)"] == {"StockMock's stop-loss, not here": 1}
