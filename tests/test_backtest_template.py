"""Strategies in an Excel / CSV template (backend/backtest/template.py).

What must hold:

* each value reads as written: amounts (30 PERCENT, 20 POINTS, NONE), strikes
  (OTM / ITM by the option's side, ATM %, premium, straddle rules), Wait &
  Trade with or without a direction, actions, hedges, days and times
  (the broker template's 09_16_00 and 00_00_00 too);
* a journey in the journey PDF's format becomes the legs' next legs, as deep as
  written, and is written back the same way;
* every example strategy survives export -> import unchanged;
* the broker template's columns (OptionChain + StrikeDepth, numeric Wait with
  WaitBeforeTrade_IN(%), Carry_Forward_Days, HedgeDepth) are read, and what the
  backtest cannot replay is said, not silently dropped;
* a CSV works as well as an .xlsx; a row that cannot be used says why.
"""

from __future__ import annotations

import csv
import io

import pytest

from backend.backtest import template
from backend.backtest.template import TemplateError


def test_values():
    assert template.amount("30 PERCENT", "x") == (30, "pct") and template.amount("20 points", "x") == (20, "points")
    assert template.amount("NONE", "x") is None and template.amount("0", "x") is None and template.amount("15%", "x") == (15, "pct")
    assert template.amount("5000", "x", "points") == (5000, "points")
    call, put = (lambda rule: template.strike(rule, "CE", "x")), (lambda rule: template.strike(rule, "PE", "x"))
    assert [call(r)["offset"] for r in ("ATM", "OTM 2", "ITM 1", "ATM+3")] == [0, 2, -1, 3]
    assert [put(r)["offset"] for r in ("OTM 2", "ITM 1")] == [-2, 1]           # a put's OTM is below the index
    assert call("ATM +1%") == {"strike_mode": "atm_pct", "offset": 0, "strike_value": 1, "strike_match": "near"}
    assert call("PREMIUM >=100")["strike_match"] == "gte" and call("PREMIUM ~5")["strike_value"] == 5
    assert call("STRADDLE WIDTH 0.5")["strike_mode"] == "straddle_width"
    assert call("STRADDLE PREMIUM <=50%")["strike_match"] == "lte"
    with pytest.raises(TemplateError, match="write ATM, OTM 2"):
        call("FAR AWAY")
    assert template.wait("10 PERCENT", "SELL", "x")["wait_dir"] == "down"     # no direction: down for a sell
    assert template.wait("5 POINTS UP", "SELL", "x") == {"wait": 5, "wait_kind": "points", "wait_dir": "up"}
    assert template.action("1 RE_ENTRY", "x") == {"action": "re_entry", "count": 1}
    assert template.action("re-execute 3", "x") == {"action": "re_execute", "count": 3}
    assert template.action("JOURNEY", "x") == "journey" and template.action("NONE", "x") == {"action": "stop"}
    assert template.hedge("-2.5 PERCENT", "PE", 1, "x")["strike_value"] == -2.5
    assert template.hedge("PREMIUM ~5 LOTS 2 SELL", "CE", 1, "x")["lots"] == 2
    assert template.days("DTE 0 1", "x")["dte"] == [0, 1] and template.days("MON FRI", "x")["weekdays"] == [0, 4]
    assert [template.clock(t, "x") for t in ("09:20", "9:20", "09_16_00", "0.3888888", "00_00_00", "0")] == [
        "09:20", "09:20", "09:16", "09:20", None, None]


PDF_EXAMPLE = ("M.SL: SELL| PE |ATM|0.5 PERCENT|0.5 PERCENT|0 PERCENT,\nM.TGT: SELL| PE |ITM 1|0.5 PERCENT|0.5 PERCENT|0 PERCENT,\n"
               "M.SL.SL: SELL| CE |ATM|0.5 PERCENT|0.5 PERCENT| NONE ,\nM.SL.TGT: SELL| CE |ITM 1|0.5 PERCENT|0.5 PERCENT |NONE,\n"
               "M.TGT.SL: SELL| PE |ATM|0.5 PERCENT|0.5 PERCENT|NONE,\nM.TGT.TGT: SELL| PE |ITM 1|0.5 PERCENT|0.5 PERCENT|NONE,")


def test_the_journey_pdfs_example():
    rules = template.journey(PDF_EXAMPLE, 1, "L1")
    assert sorted(rules) == ["M.SL", "M.SL.SL", "M.SL.TGT", "M.TGT", "M.TGT.SL", "M.TGT.TGT"]
    leg = {"side": "SELL", "option_type": "CE", "lots": 1}
    template.attach(leg, rules)
    after_sl = leg["on_sl"]["leg"]
    assert (after_sl["option_type"], after_sl["sl"], after_sl["sl_kind"], after_sl["target"]) == ("PE", 0.5, "pct", 0.5)
    assert after_sl["on_tp"]["leg"]["option_type"] == "CE" and after_sl["on_tp"]["leg"]["offset"] == -1   # CE ITM 1
    assert leg["on_tp"]["leg"]["offset"] == 1                                                            # PE ITM 1
    again = template.journey(template.journey_text(leg), 1, "L1")
    assert {p: (r["option_type"], r["offset"], r["sl"]) for p, r in again.items()} == {
        p: (r["option_type"], r["offset"], r["sl"]) for p, r in rules.items()}
    with pytest.raises(TemplateError, match="must start with M"):
        template.journey("SL: SELL|PE|ATM|NONE|NONE|NONE", 1, "L1")
    with pytest.raises(TemplateError, match="which is not given"):
        template.journey("M.SL.SL: SELL|PE|ATM|NONE|NONE|NONE", 1, "L1")
    with pytest.raises(TemplateError, match="needs 6 parts"):
        template.journey("M.SL: SELL|PE|ATM", 1, "L1")


KEYS = ("name", "underlying", "series", "entry", "exit", "trade_type", "exit_dte", "hold", "day_mode", "weekdays", "dte",
        "overall_sl", "overall_sl_kind", "overall_target", "overall_target_kind", "breakout", "hedge", "multiplier",
        "move_sl_to_cost", "protect")
LEG_KEYS = ("side", "option_type", "lots", "strike_mode", "offset", "strike_value", "strike_match", "sl", "sl_kind", "target",
            "target_kind", "wait", "wait_kind", "wait_dir", "on", "trail")


def test_trailing_stop_loss_values():
    assert template.trail("EVERY 10 PERCENT MOVE 5 PERCENT", "x") == (
        {"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"}, None)
    assert template.trail("every 20 points move 10 pts", "x")[0]["x_kind"] == "points"
    assert template.trail("ON CLOSE", "x") == ({"kind": "close"}, None)
    assert template.trail("0", "x") == (None, None) and template.trail("NONE", "x") == (None, None)
    # The broker template: TrailSL is Y, IndividualLegTrailStep X, Symbol_Trail_IN(%) the unit - said in a note.
    fields, note = template.trail("5", "L1 TrailSL", step="10", in_pct="1")
    assert fields == {"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"} and "check it" in note
    for t in ({"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"}, {"kind": "close"}):
        assert template.trail(template.trail_text(t), "x")[0] == t


def shape(strategy):
    def leg(l, futures):
        out = {k: l.get(k) for k in LEG_KEYS if not (futures and k in ("option_type", "strike_mode", "offset", "strike_value", "strike_match"))}
        out["hedge"] = l.get("hedge") and {k: l["hedge"].get(k) for k in ("side", "lots", "strike_mode", "offset", "strike_value", "strike_match")}
        for key in ("on_sl", "on_tp"):
            rule = l.get(key) or {"action": "stop"}
            out[key] = ({"action": "next_leg", "leg": leg(rule["leg"], futures)} if rule.get("action") == "next_leg"
                        else {k: rule.get(k) for k in ("action", "count") if rule.get(k) is not None})
        return out
    futures = strategy["series"] == "FUT"
    return {**{k: strategy.get(k) for k in KEYS}, "legs": [leg(l, futures) for l in strategy["legs"]]}


@pytest.mark.parametrize("kind", ["options", "crude"])
def test_every_example_survives_export_and_import(kind):
    examples = template.examples(kind)
    data = template.template_workbook(examples, kind)
    back = template.import_strategies(data, kind)
    assert all("error" not in r for r in back["report"]), back["report"]
    assert [shape(s) for s in back["strategies"]] == [shape(s) for s in examples]


def test_the_broker_templates_columns():
    header = ["Portfolio (Strategy Name)", "Spot", "L_1_Index", "L_1_OptionType", "L_1_OptionChain", "L_1_StrikeDepth", "L_1_Expiry",
              "L_1_Side", "L_1_Lot", "L_1_WaitBeforeTrade", "L_1_StopLoss", "L_1_TrailSL", "L_1_Target", "WaitBeforeTrade_IN(%)",
              "EntryTime", "Range_End_time (RBO)", "ExitTime", "Carry_Forward_Days (STBT/BTST)", "MTM_Target", "MTM_StopLoss",
              "Hedge_Legs_Enabled", "HedgeDepth_Value_Type", "L_1_HedgeDepth", "L_1_ActionOnSlHit", "L_1_ActionOnTargetHit", "L_1_Journey"]
    row = ["EXAMPLE", "1", "NIFTY", "PE", "OTM", "2", "NEXT", "SELL", "2", "10", "150 PERCENT", "5", "NONE", "1",
           "09_16_00", "10_04_00", "15_19_00", "1", "NONE", "80 PERCENT", "1", "PERCENT", "-2", "JOURNEY", "NONE",
           "M.SL: SELL|CE|ATM|NONE|56 PERCENT|NONE"]
    buffer = io.StringIO()
    csv.writer(buffer).writerows([header, row])
    found = template.import_strategies(buffer.getvalue().encode("utf-8"), "options")
    (strategy,) = found["strategies"]
    leg = strategy["legs"][0]
    assert (strategy["entry"], strategy["exit"], strategy["trade_type"]) == ("09:16", "15:19", "overnight")
    assert strategy["breakout"] == {"start": "09:16", "end": "10:04", "on": "premium"}
    assert (strategy["overall_sl"], strategy["overall_sl_kind"]) == (80, "pct")
    assert (leg["offset"], leg["lots"], leg["sl"], leg["wait"], leg["wait_kind"], leg["wait_dir"]) == (-2, 2, 150, 10, "pct", "down")
    assert leg["hedge"]["strike_mode"] == "atm_pct" and leg["hedge"]["strike_value"] == -2
    assert leg["on_sl"]["action"] == "next_leg" and leg["on_sl"]["leg"]["option_type"] == "CE"
    notes = found["report"][0]["notes"]
    assert any("expiry NEXT" in n for n in notes) and any("TrailSL 5 alone" in n for n in notes)


def test_rows_that_cannot_be_used_say_why():
    buffer = io.StringIO()
    csv.writer(buffer).writerows([["Strategy Name", "Index", "L_1_Side", "L_1_OptionType", "L_1_Strike"],
                                  ["Good", "NIFTY", "SELL", "CE", "ATM"],
                                  ["Crude here", "CRUDEOIL", "SELL", "CE", "ATM"],
                                  ["No legs", "NIFTY", "", "", ""],
                                  ["Bad strike", "NIFTY", "SELL", "CE", "SOMEWHERE"]])
    found = template.import_strategies(buffer.getvalue().encode("utf-8"), "options")
    assert [s["name"] for s in found["strategies"]] == ["Good"]
    errors = {r["name"]: r.get("error", "") for r in found["report"]}
    assert "Crude tab" in errors["Crude here"] and "no legs" in errors["No legs"] and "write ATM" in errors["Bad strike"]
    with pytest.raises(TemplateError, match="column names"):
        template.import_strategies(b"just,some,text\n1,2,3\n", "options")


def test_the_download_bundles_the_guide_and_imports_as_the_template():
    import zipfile

    xlsx = template.template_workbook(template.examples("options"), "options")
    packed = template.bundle(xlsx, "options")
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        guide = archive.read("BACKTEST_TEMPLATE.md").decode("utf-8")
    assert guide.startswith("# Backtest strategy template") and "## 12. Journeys" in guide
    assert template.read_rows(packed) == template.read_rows(xlsx)
    # A .zip that is not the template's is refused, saying why.
    for names in ([], ["a.xlsx", "b.xlsx"]):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("notes.txt", "x")
            for name in names:
                archive.writestr(name, xlsx)
        with pytest.raises(TemplateError, match="one strategies .xlsx"):
            template.read_rows(out.getvalue())
