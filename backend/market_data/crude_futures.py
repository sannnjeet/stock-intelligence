"""MCX crude oil futures' 1-minute candles, as far back as Dhan gives them.

Dhan's daily history takes an expiry code for derivatives (0 = the near
contract), but its 1-minute history does not document one, and contracts
that have expired are not in its instrument list - so whether Dhan can give
crude minutes from 2022 is not knowable from its documentation. Hence:

* :func:`probe` asks Dhan for a few weeks of early 2022 in each way that could
  give the near-month series (by the crude underlying's id, with and without
  an expiry code, and by today's near contract) and reports what came back;
* :func:`download` then fetches from 2022 to today, in 85-day pieces (resumable,
  like the rest of the history), with the first way that returned minutes.

Stored as candles of ``MCX:CRUDEOIL`` (1m, and 1d when the daily way works) in
``market_history.db``, apart from the options' own data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_history import INTRADAY_STEP_DAYS, _beyond_range, windows
from backend.market_data.history_store import HistoryStore, ist_day

KEY = "MCX:CRUDEOIL"
#: CRUDEOIL's underlying id in Dhan's instrument list.
UNDERLYING_ID = 294
SINCE = date(2022, 1, 1)
PROBE_WINDOW = (date(2022, 1, 3), date(2022, 2, 1))


def _minutes(security_id: int, expiry_code: int | None) -> Callable[[date, date], tuple[str, dict[str, Any]]]:
    def body(start: date, end: date) -> tuple[str, dict[str, Any]]:
        request = {"securityId": str(security_id), "exchangeSegment": "MCX_COMM", "instrument": "FUTCOM",
                   "interval": "1", "oi": False,
                   "fromDate": f"{start.isoformat()} 00:00:00", "toDate": f"{end.isoformat()} 00:00:00"}
        if expiry_code is not None:
            request["expiryCode"] = expiry_code
        return "/charts/intraday", request
    return body


def _daily(security_id: int) -> Callable[[date, date], tuple[str, dict[str, Any]]]:
    def body(start: date, end: date) -> tuple[str, dict[str, Any]]:
        return "/charts/historical", {"securityId": str(security_id), "exchangeSegment": "MCX_COMM",
                                      "instrument": "FUTCOM", "expiryCode": 0, "oi": False,
                                      "fromDate": start.isoformat(), "toDate": end.isoformat()}
    return body


def ways(near_contract_id: int | None) -> list[tuple[str, str, Callable[[date, date], tuple[str, dict[str, Any]]]]]:
    """(name, interval, request maker) - each way Dhan might give crude's history."""
    found = [
        ("1-minute by the crude underlying id", "1m", _minutes(UNDERLYING_ID, None)),
        ("1-minute by the crude underlying id, near expiry code", "1m", _minutes(UNDERLYING_ID, 0)),
    ]
    if near_contract_id:
        found.append(("1-minute by today's near contract", "1m", _minutes(near_contract_id, None)))
    found.append(("daily by the crude underlying id, near expiry code", "1d", _daily(UNDERLYING_ID)))
    return found


@dataclass(slots=True)
class Answer:
    way: str
    interval: str
    rows: int = 0
    first: str | None = None
    last: str | None = None
    #: The first close returned - a sanity check that it is crude's price (rupees a barrel).
    close: float | None = None
    said: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"way": self.way, "interval": self.interval, "rows": self.rows, "first": self.first,
                "last": self.last, "first_close": self.close, "dhan_said": self.said}


def _span(data: Any) -> tuple[int, str | None, str | None, float | None]:
    stamps = [ts for ts in ((data or {}).get("timestamp") or []) if ts is not None]
    if not stamps:
        return 0, None, None, None
    closes = (data or {}).get("close") or [None]
    return len(stamps), ist_day(min(stamps)), ist_day(max(stamps)), closes[0]


async def probe(dhan: DhanClient, near_contract_id: int | None) -> list[Answer]:
    """Ask Dhan for early 2022 in each way; token problems stop it."""
    answers = []
    for name, interval, make in ways(near_contract_id):
        answer = Answer(way=name, interval=interval)
        path, body = make(*PROBE_WINDOW)
        try:
            answer.rows, answer.first, answer.last, answer.close = _span(await dhan.post(path, body))
            if not answer.rows:
                answer.said = "no candles for early 2022"
        except DhanError as exc:
            if exc.token_problem or exc.code == "DH-902":
                raise
            answer.said = str(exc)
        answers.append(answer)
    return answers


@dataclass(slots=True)
class Downloaded:
    interval: str
    pieces: int = 0
    rows: int = 0
    older_than_dhan_keeps: str | None = None
    errors: list[str] = field(default_factory=list)


async def download(store: HistoryStore, dhan: DhanClient, way: tuple[str, str, Callable], *, since: date = SINCE,
                   today: date | None = None, report: Callable[[str], None] | None = None) -> Downloaded:
    """Fetch ``since``..today with one way; pieces already done are skipped."""
    today = today or date.today()
    name, interval, make = way
    step = INTRADAY_STEP_DAYS if interval == "1m" else 365
    out = Downloaded(interval=interval)
    for chunk_from, chunk_to in windows(since, today, step):
        task = f"mcxfut|{interval}|{chunk_from}"
        partial = chunk_to > today
        if not partial and store.task_done(task):
            continue
        path, body = make(chunk_from, chunk_to)
        try:
            data = await dhan.post(path, body)
        except DhanError as exc:
            if exc.token_problem or exc.code == "DH-902":
                raise
            if _beyond_range(exc) and out.pieces:
                store.mark_task(task, "unavailable", error=str(exc))
                out.older_than_dhan_keeps = chunk_from.isoformat()
                break
            store.mark_task(task, "failed", error=str(exc))
            out.errors.append(f"{chunk_from}: {exc}")
            if len(out.errors) >= 5:
                break
            continue
        rows = store.put_candles(KEY, interval, data or {})
        store.mark_task(task, "partial" if partial else ("done" if rows else "empty"), rows=rows)
        out.pieces += 1
        out.rows += rows
        if report and out.pieces % 5 == 0:
            report(f"  {interval}: back to {chunk_from}, {out.rows:,} candles so far")
    return out


def remember(store: HistoryStore, way_name: str) -> None:
    """Note the way that gave minutes, so the daily job keeps fetching with it."""
    store.mark_task(f"mcxfut|way|{way_name}", "done")


def remembered_way(store: HistoryStore, near_contract_id: int | None):
    """The way noted by :func:`remember`, if any."""
    rows = store.query("SELECT task FROM fetch_log WHERE task LIKE 'mcxfut|way|%' AND status = 'done'")
    names = {row["task"].split("|", 2)[2] for row in rows}
    return next((way for way in ways(near_contract_id) if way[0] in names and way[1] == "1m"), None)


def near_contract(contracts: list[dict[str, Any]], today: date) -> int | None:
    """Today's near-month crude futures contract id, from Dhan's instrument list."""
    live = [c for c in contracts if c.get("expiry", "") >= today.isoformat()]
    return int(live[0]["id"]) if live else None


__all__ = ["Answer", "Downloaded", "KEY", "SINCE", "download", "near_contract", "probe", "remember",
           "remembered_way", "ways"]
