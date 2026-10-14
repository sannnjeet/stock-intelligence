"""Strategies in an Excel / CSV template: import many at once, export a basket.

One row is one strategy (Options: NIFTY / SENSEX; Crude: CRUDEOIL options or
futures). The columns follow the owner's broker template (``L_1_Side``,
``L_1_StopLoss`` = ``150 PERCENT``, ...) and add what the Backtest can do
besides: every strike rule, Wait & Trade's direction, range breakouts, the
trade type, the days, hedges, re-entries and journeys.

Values (case does not matter, spaces are free):

* amounts - ``30 PERCENT``, ``20 POINTS``, ``NONE`` (``30%``, ``20 PTS`` too);
  the MTM ones: ``80 PERCENT`` (of the legs' entry premiums x the lot) or
  ``5000 POINTS`` (rupees);
* a strike - ``ATM``, ``OTM 2``, ``ITM 1`` (by the option's side of the money),
  ``ATM +1%`` (of the index), ``PREMIUM ~100`` / ``PREMIUM >=100`` /
  ``PREMIUM <=100``, ``STRADDLE WIDTH 0.5``, ``STRADDLE PREMIUM ~50%``;
* Wait & Trade - ``10 PERCENT DOWN``, ``5 POINTS UP``, ``NONE`` (no direction:
  down for a sell, up for a buy);
* a hedge - the strike rules above, ``2.5 PERCENT`` meaning of the leg's own
  strike (+ above it, - below), and optionally ``LOTS 2`` and ``SELL``;
* after a stop-loss / target - ``NONE``, ``1 RE_ENTRY``, ``2 RE_COST``,
  ``1 RE_EXECUTE`` or ``JOURNEY``;
* a journey (the journey PDF's format) - ``PATH: SIDE|TYPE|STRIKE|TARGET|STOP_LOSS|WAIT``
  rules separated by commas, the path ``M`` (the leg) then ``.SL`` / ``.TGT``
  steps: ``M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE, M.SL.TGT: ...``; an optional
  7th part is the journey leg's hedge, an 8th its lots;
* times ``09:20`` (``09_20_00`` too), days ``MON TUE WED`` or ``DTE 0 1 2``;
* Protect The Profits (rupees) - ``LOCK 1000 AT 0``, ``TRAIL 1000 BY 500``, both
  (``LOCK 1000 AT 0 TRAIL 1000 BY 500``) or ``NONE``.

The owner's broker template is read too: ``Portfolio (Strategy Name)``,
``L_1_OptionChain`` + ``L_1_StrikeDepth``, ``EntryTime`` ``09_16_00``,
``Carry_Forward_Days (STBT/BTST)``, ``Range_End_time (RBO)``,
``Hedge_Legs_Enabled`` + ``HedgeDepth_Value_Type`` + ``L_1_HedgeDepth``,
numeric ``L_1_WaitBeforeTrade`` with ``WaitBeforeTrade_IN(%)``. What the
Backtest cannot replay (the NEXT or a fixed expiry) is said per strategy.

The full guide to every column is ``docs/BACKTEST_TEMPLATE.md``; the Template
button downloads it with the .xlsx, one .zip (:func:`bundle`).
"""

from __future__ import annotations

import csv
import io
import re
import secrets
import zipfile
from typing import Any

from backend.backtest.engine import Protect, SpecError
from backend.backtest.stockmock_check import read_xlsx
from backend.config import paths
from backend.backtest.xlsx import Cell, Sheet, workbook

#: The full guide to the template, shipped with its download.
GUIDE_FILE = paths.PROJECT_ROOT / "docs" / "BACKTEST_TEMPLATE.md"
GUIDE_NAME = "BACKTEST_TEMPLATE.md"
MAX_LEGS = 6
TEMPLATE_LEGS = 4
WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI")
STRATEGY_COLUMNS = ("Strategy Name", "Index", "Instrument", "Expiry", "EntryTime", "ExitTime", "TradeType", "ExitDTE",
                    "HoldDays", "Days", "RBO_Start", "RBO_End", "RBO_On", "MTM_StopLoss", "MTM_Target", "Multiplier",
                    "Slippage_%", "Hedge_Legs_Enabled", "MoveSLToCost", "ProtectProfits")
LEG_FIELDS = ("Side", "OptionType", "Lot", "Strike", "StopLoss", "Target", "TrailSL", "WaitBeforeTrade", "BreakoutOn",
              "Hedge", "ActionOnSlHit", "ActionOnTargetHit", "Journey")
#: What each column means and takes, for the template's "How to fill" sheet.
HELP = (
    ("Strategy Name", "Its name in the basket", "any text", "Short straddle 09:20"),
    ("Index", "What it trades", "NIFTY, SENSEX (Options tab); CRUDEOIL (Crude tab)", "NIFTY"),
    ("Instrument", "Crude only: options or the futures' own price", "OPTIONS, FUTURES", "OPTIONS"),
    ("Expiry", "Which expiry", "WEEKLY, MONTHLY (crude: MONTHLY)", "WEEKLY"),
    ("EntryTime", "Entry time (its first second)", "09:20 (09_20_00 too)", "09:20"),
    ("ExitTime", "Exit time - on the next trading day for STBT", "15:15", "15:15"),
    ("TradeType", "How long it is held", "INTRADAY, STBT (= BTST: out at the exit time next day), POSITIONAL", "INTRADAY"),
    ("ExitDTE", "POSITIONAL options: out this many trading days before expiry (0 = the expiry day)", "0-10", "1"),
    ("HoldDays", "POSITIONAL futures: trading days held", "1-60", "2"),
    ("Days", "Which days it enters", "MON TUE WED THU FRI, or DTE 0 1 2 3 4; blank = every weekday", "MON TUE WED THU FRI"),
    ("RBO_Start / RBO_End", "Range breakout: the range's start and end (blank = no breakout)", "09:15 / 09:30", "09:15"),
    ("RBO_On", "Range of each leg's premium, or of the index (crude futures: the price)", "PREMIUM, INDEX", "PREMIUM"),
    ("MTM_StopLoss / MTM_Target", "Overall stop-loss / target: rupees, or a % of the legs' entry premiums x the lot "
     "(CE 200 + PE 200 at 2% with lot 65 = Rs 520)", "NONE, 5000 POINTS, 80 PERCENT", "2 PERCENT"),
    ("Multiplier", "Every leg's lots x this", "1-50", "1"),
    ("Slippage_%", "Blank = the Settings' inbuilt slippage", "0-5", ""),
    ("Hedge_Legs_Enabled", "Use the legs' hedges (L_n_Hedge)", "YES, NO (1, 0)", "YES"),
    ("MoveSLToCost", "Move SL to cost (trail to cost): when any leg's stop-loss is hit, the other open legs' stop-loss "
     "moves to their entry price", "YES, NO (1, 0)", "YES"),
    ("ProtectProfits", "Protect The Profits (StockMock's), on the whole strategy's P&L in rupees: LOCK X AT Y - once "
     "the profit reaches X, everything exits if it falls back to Y; TRAIL X BY Y - for every X of profit, the profit "
     "kept rises by Y; or both, the trail after the lock", "NONE, LOCK 1000 AT 0, TRAIL 1000 BY 500, "
     "LOCK 1000 AT 0 TRAIL 1000 BY 500", "LOCK 1000 AT 0 TRAIL 1000 BY 500"),
    ("L_n_Side", "Leg n (1-6) - a leg is used when its side is filled", "BUY, SELL", "SELL"),
    ("L_n_OptionType", "Call or put (futures: leave blank)", "CE, PE", "CE"),
    ("L_n_Lot", "Lots of this leg", "1-100", "1"),
    ("L_n_Strike", "The strike rule", "ATM, OTM 2, ITM 1, ATM +1%, PREMIUM ~100, PREMIUM >=100, PREMIUM <=100, "
     "STRADDLE WIDTH 0.5, STRADDLE PREMIUM ~50%", "ATM"),
    ("L_n_StopLoss / L_n_Target", "From the leg's entry", "NONE, 30 PERCENT, 20 POINTS", "30 PERCENT"),
    ("L_n_TrailSL", "Trailing stop-loss (needs L_n_StopLoss): every X the price moves in profit, move the SL Y the same "
     "way (% of the entry, or points); or ON CLOSE - each better minute close resets the SL at its % from that close. "
     "Crude futures: PEAK X - X below the best price since the entry (no stop-loss needed), AFTER Y to start once Y in profit",
     "NONE, EVERY 10 PERCENT MOVE 5 PERCENT, EVERY 20 POINTS MOVE 10 POINTS, ON CLOSE, PEAK 1 PERCENT AFTER 2 PERCENT",
     "EVERY 10 PERCENT MOVE 5 PERCENT"),
    ("L_n_WaitBeforeTrade", "Wait & Trade from the price at the entry time (no direction: down for a sell, up for a buy)",
     "NONE, 10 PERCENT DOWN, 5 POINTS UP", "10 PERCENT DOWN"),
    ("L_n_BreakoutOn", "With a range breakout: enter when the range's high or low breaks", "HIGH, LOW", "LOW"),
    ("L_n_Hedge", "The leg's associated hedge (Hedge_Legs_Enabled = YES): a strike rule; a % is of the leg's own "
     "strike; optional LOTS n and SELL", "NONE, PREMIUM ~5, 2.5 PERCENT, -2.5 PERCENT, OTM 6", "2.5 PERCENT"),
    ("L_n_ActionOnSlHit / L_n_ActionOnTargetHit", "What follows the leg's stop-loss / target",
     "NONE, 1 RE_ENTRY, 2 RE_COST, 1 RE_EXECUTE, JOURNEY", "JOURNEY"),
    ("L_n_Journey", "The journey (see the Journey sheet) - used with JOURNEY above",
     "M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE, M.SL.TGT: ...", "M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE"),
)
JOURNEY_HELP = (
    "PATH : SIDE | OPTION_TYPE | STRIKE | TARGET | STOP_LOSS | WAIT_BEFORE_TRADE  [ | HEDGE | LOTS ]",
    "Comma (,) separates the rules; colon (:) the path from the trade; pipe (|) the trade's parts.",
    "The path starts with M - the leg itself - then .SL (its stop-loss hit) or .TGT (its target hit), as deep as 5:",
    "  M.SL - after the leg's stop-loss;  M.TGT - after its target;  M.SL.TGT - after the M.SL trade's target.",
    "SIDE: BUY, SELL.  OPTION_TYPE: CE, PE (FUT for crude futures).  STRIKE: ATM, ITM 1, OTM 2, PREMIUM ~100 ...",
    "TARGET, STOP_LOSS: 0.5 PERCENT, 20 POINTS, NONE.  WAIT_BEFORE_TRADE: NONE (or 0 PERCENT), 10 PERCENT DOWN ...",
    "Optional: a 7th part, the journey leg's hedge (PREMIUM ~5, 2.5 PERCENT, NONE); an 8th, its lots (the leg's when left out).",
    "Set the leg's ActionOnSlHit / ActionOnTargetHit to JOURNEY. A journey leg's .SL or .TGT rule needs its stop-loss / target.",
    "Example:",
    "  M.SL: SELL|PE|ATM|0.5 PERCENT|0.5 PERCENT|0 PERCENT,",
    "  M.TGT: SELL|PE|ITM 1|0.5 PERCENT|0.5 PERCENT|0 PERCENT,",
    "  M.SL.SL: SELL|CE|ATM|0.5 PERCENT|0.5 PERCENT|NONE,",
    "  M.SL.TGT: SELL|CE|ITM 1|0.5 PERCENT|0.5 PERCENT|NONE",
)


class TemplateError(ValueError):
    """A value the template cannot read."""


# --------------------------------------------------------------------------- #
# values
# --------------------------------------------------------------------------- #

def _blank(value: Any) -> bool:
    return value is None or str(value).strip().upper() in {"", "NONE", "NA", "N/A", "-", "NULL"}


def _number(text: Any, what: str) -> float:
    try:
        return float(str(text).strip().replace(",", ""))
    except ValueError:
        raise TemplateError(f"{what}: '{text}' is not a number") from None


def _clean(number: float) -> float | int:
    return int(number) if float(number).is_integer() else round(number, 4)


PROTECT_RE = re.compile(r"(?:LOCK\s*(?:RS\.?|₹)?\s*([\d.]+)\s*AT\s*(?:RS\.?|₹)?\s*([\d.]+))?\s*(?:,|THEN|AND)?\s*"
                        r"(?:TRAIL\s*(?:EVERY\s*)?(?:RS\.?|₹)?\s*([\d.]+)\s*BY\s*(?:RS\.?|₹)?\s*([\d.]+))?")


def protect(text: Any, what: str = "ProtectProfits") -> dict[str, Any] | None:
    """Protect The Profits: ``LOCK 1000 AT 0``, ``TRAIL 1000 BY 500``, both, or NONE -> the strategy's
    ``protect`` (the parts not used keep the page's defaults: reach 1000, lock 0, every 1000, trail 500)."""
    if _blank(text):
        return None
    m = PROTECT_RE.fullmatch(re.sub(r"(?<=\d),(?=\d)", "", str(text).strip().upper()))    # 1,000 is 1000
    if not m or not any(m.groups()):
        raise TemplateError(f"{what} '{text}' - write NONE, LOCK 1000 AT 0, TRAIL 1000 BY 500 "
                            "or LOCK 1000 AT 0 TRAIL 1000 BY 500")
    locked, trailed = m.group(1) is not None, m.group(3) is not None
    data = {"kind": "lock_trail" if locked and trailed else "lock" if locked else "trail",
            "reach": _clean(_number(m.group(1), what)) if locked else 1000,
            "lock": _clean(_number(m.group(2), what)) if locked else 0,
            "every": _clean(_number(m.group(3), what)) if trailed else 1000,
            "trail": _clean(_number(m.group(4), what)) if trailed else 500}
    try:
        Protect.from_dict(data)
    except SpecError as exc:
        raise TemplateError(f"{what} '{text}': {exc}") from None
    return data


def protect_text(data: Any) -> str:
    if not isinstance(data, dict) or data.get("kind") not in ("lock", "trail", "lock_trail"):
        return "NONE"
    lock = f"LOCK {_clean(float(data.get('reach') or 0))} AT {_clean(float(data.get('lock') or 0))}"
    trail = f"TRAIL {_clean(float(data.get('every') or 0))} BY {_clean(float(data.get('trail') or 0))}"
    return {"lock": lock, "trail": trail, "lock_trail": f"{lock} {trail}"}[data["kind"]]


def amount(text: Any, what: str, default: str = "pct") -> tuple[float, str] | None:
    """``30 PERCENT`` -> (30, "pct"); ``20 POINTS`` -> (20, "points"); NONE / 0 -> None."""
    if _blank(text):
        return None
    m = re.fullmatch(r"\s*(-?[\d.]+)\s*(%|PERCENT|PCT|POINTS?|PTS?|RS|₹|RUPEES?)?\s*", str(text).upper())
    if not m:
        raise TemplateError(f"{what}: '{text}' - write it like 30 PERCENT or 20 POINTS")
    value = _number(m.group(1), what)
    if value == 0:
        return None
    unit = m.group(2)
    return value, ("pct" if unit in ("%", "PERCENT", "PCT") else "points" if unit else default)


def amount_text(value: Any, kind: Any) -> str:
    if value in (None, "", 0, "0"):
        return "NONE"
    return f"{_clean(float(value))} {'PERCENT' if (kind or 'pct') == 'pct' else 'POINTS'}"


def clock(text: Any, what: str) -> str | None:
    """``09:20``, ``9:20``, ``09_20_00``, ``0920`` or an Excel time (a day's fraction) -> ``09:20``."""
    if _blank(text):
        return None
    raw = str(text).strip()
    try:
        fraction = float(raw)
        if 0 <= fraction < 1:
            minutes = round(fraction * 24 * 60)
            # Midnight (Excel's 0, the broker template's 00_00_00) means none.
            return f"{minutes // 60:02d}:{minutes % 60:02d}" if minutes else None
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})[:_.]?(\d{2})(?:[:_.]\d{2})?", raw)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise TemplateError(f"{what}: '{text}' - write a time like 09:20")
    if m.group(1) == "00" and m.group(2) == "00":
        return None  # the broker template's "00_00_00": none
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def strike(text: Any, option_type: str, what: str, hedge: bool = False) -> dict[str, Any]:
    """A strike rule's text -> the leg's strike fields (see the module notes)."""
    raw = re.sub(r"\s+", " ", str(text or "ATM").strip().upper())
    m = re.fullmatch(r"(ATM|ITM|OTM)\s*([+-]?\d+)?", raw)
    if m and not (m.group(1) == "ATM" and m.group(2) and raw.endswith("%")):
        depth = int(m.group(2) or 0)
        if m.group(1) == "ATM":
            offset = depth
        else:
            # Out of the money is above the index for a call, below it for a put.
            above = (m.group(1) == "OTM") == (option_type != "PE")
            offset = abs(depth) if above else -abs(depth)
        return {"strike_mode": "offset", "offset": offset, "strike_value": "", "strike_match": "near"}
    m = re.fullmatch(r"(?:ATM\s*)?([+-]?\s*[\d.]+)\s*(?:%|PERCENT|PCT)", raw)
    if m:
        return {"strike_mode": "atm_pct", "offset": 0, "strike_value": _clean(_number(m.group(1).replace(" ", ""), what)),
                "strike_match": "near"}
    m = re.fullmatch(r"(?:CLOSEST\s*)?(?:PREMIUM|PREM|CP)\s*(~|≈|>=|≥|<=|≤|=)?\s*([\d.]+)", raw)
    if m:
        match = {">=": "gte", "≥": "gte", "<=": "lte", "≤": "lte"}.get(m.group(1) or "~", "near")
        return {"strike_mode": "premium", "offset": 0, "strike_value": _clean(_number(m.group(2), what)), "strike_match": match}
    m = re.fullmatch(r"STRADDLE\s*WIDTH\s*([+-]?[\d.]+)", raw)
    if m:
        return {"strike_mode": "straddle_width", "offset": 0, "strike_value": _clean(_number(m.group(1), what)),
                "strike_match": "near"}
    m = re.fullmatch(r"(?:STRADDLE\s*PREMIUM|SP)\s*(~|≈|>=|≥|<=|≤|=)?\s*([\d.]+)\s*%?", raw)
    if m:
        match = {">=": "gte", "≥": "gte", "<=": "lte", "≤": "lte"}.get(m.group(1) or "~", "near")
        return {"strike_mode": "straddle_premium", "offset": 0, "strike_value": _clean(_number(m.group(2), what)),
                "strike_match": match}
    raise TemplateError(f"{what}: '{text}' - write ATM, OTM 2, ITM 1, ATM +1%, PREMIUM ~100, STRADDLE WIDTH 0.5 "
                        "or STRADDLE PREMIUM ~50%")


def strike_text(leg: dict[str, Any], hedge: bool = False) -> str:
    mode = leg.get("strike_mode") or "offset"
    value = leg.get("strike_value")
    match = {"gte": ">=", "lte": "<="}.get(leg.get("strike_match") or "near", "~")
    if mode == "offset":
        offset = int(leg.get("offset") or 0)
        if not offset:
            return "ATM"
        above = offset > 0
        otm = above == (leg.get("option_type") != "PE")
        return f"{'OTM' if otm else 'ITM'} {abs(offset)}"
    if mode == "atm_pct":
        number = _clean(float(value or 0))
        return f"{'+' if number > 0 else ''}{number} PERCENT" if hedge else f"ATM {'+' if number > 0 else ''}{number}%"
    if mode == "premium":
        return f"PREMIUM {match}{_clean(float(value or 0))}"
    if mode == "straddle_width":
        return f"STRADDLE WIDTH {_clean(float(value or 0))}"
    return f"STRADDLE PREMIUM {match}{_clean(float(value or 0))}%"


def wait(text: Any, side: str, what: str) -> dict[str, Any]:
    """``10 PERCENT DOWN`` -> Wait & Trade fields (no direction: down for a sell, up for a buy)."""
    if _blank(text):
        return {"wait": "", "wait_kind": "pct", "wait_dir": "up"}
    raw = str(text).strip().upper()
    direction = "up" if re.search(r"\bUP\b|↑", raw) else "down" if re.search(r"\bDOWN\b|↓", raw) else (
        "down" if side == "SELL" else "up")
    value = amount(re.sub(r"\bUP\b|\bDOWN\b|[↑↓]", "", raw), what)
    if value is None:
        return {"wait": "", "wait_kind": "pct", "wait_dir": "up"}
    return {"wait": _clean(value[0]), "wait_kind": value[1], "wait_dir": direction}


def wait_text(leg: dict[str, Any]) -> str:
    if leg.get("wait") in (None, "", 0, "0"):
        return "NONE"
    return f"{amount_text(leg['wait'], leg.get('wait_kind'))} {'DOWN' if leg.get('wait_dir') == 'down' else 'UP'}"


def action(text: Any, what: str) -> dict[str, Any] | str:
    """``1 RE_ENTRY`` -> {action, count}; ``JOURNEY`` -> "journey"; NONE -> {action: stop}."""
    if _blank(text) or str(text).strip().upper() in {"STOP", "0"}:
        return {"action": "stop"}
    raw = str(text).strip().upper().replace("-", "_").replace(" ", "_")
    if "JOURNEY" in raw:
        return "journey"
    m = re.fullmatch(r"_*(\d+)?_*(RE_?ENTRY|RE_?COST|RE_?EXECUTE)_*(\d+)?_*", raw)
    if not m:
        raise TemplateError(f"{what}: '{text}' - write NONE, 1 RE_ENTRY, 2 RE_COST, 1 RE_EXECUTE or JOURNEY")
    count = int(m.group(1) or m.group(3) or 1)
    if not 1 <= count <= 20:
        raise TemplateError(f"{what}: 1 to 20 times")
    kind = {"REENTRY": "re_entry", "RECOST": "re_cost", "REEXECUTE": "re_execute"}[m.group(2).replace("_", "")]
    return {"action": kind, "count": count}


def action_text(rule: Any) -> str:
    if not isinstance(rule, dict) or rule.get("action", "stop") == "stop":
        return "NONE"
    if rule["action"] == "next_leg":
        return "JOURNEY"
    return f"{rule.get('count') or 1} {rule['action'].upper()}"


def hedge(text: Any, option_type: str, lots: int, what: str) -> dict[str, Any] | None:
    """A hedge's text -> its fields: a strike rule (a % of the leg's own strike), LOTS n, SELL."""
    if _blank(text):
        return None
    raw = str(text).strip().upper()
    side = "SELL" if re.search(r"\bSELL\b", raw) else "BUY"
    m = re.search(r"\bLOTS?\s*(\d+)", raw)          # "LOTS 2", after the rule: "PREMIUM ~5 LOTS 2"
    count = int(m.group(1)) if m else lots
    rule = re.sub(r"\bLOTS?\s*\d+|\bSELL\b|\bBUY\b|[,;]", " ", raw).strip()
    if re.fullmatch(r"[+-]?\s*[\d.]+\s*(%|PERCENT|PCT)", rule):
        fields = {"strike_mode": "atm_pct", "offset": 0, "strike_value": _clean(_number(re.sub(r"[^\d.+-]", "", rule), what)),
                  "strike_match": "near"}
    else:
        fields = strike(rule, option_type, what, hedge=True)
    return {"side": side, "lots": count, **fields}


def hedge_text(h: Any, lots: int) -> str:
    if not isinstance(h, dict):
        return "NONE"
    text = strike_text(h, hedge=True)
    if int(h.get("lots") or 1) != lots:
        text += f" LOTS {int(h.get('lots') or 1)}"
    if (h.get("side") or "BUY") == "SELL":
        text += " SELL"
    return text


def trail(text: Any, what: str, step: Any = "", in_pct: Any = "") -> tuple[dict[str, Any] | None, str | None]:
    """A trailing stop-loss's text -> (its fields, a note). ``EVERY 10 PERCENT MOVE 5 PERCENT``, ``ON CLOSE``;
    the broker template's bare number is Y, with IndividualLegTrailStep as X (Symbol_Trail_IN(%) 1: %)."""
    if _blank(text) or str(text).strip() in {"0", "0.0"}:
        return None, None
    raw = str(text).strip().upper()
    if "CLOSE" in raw:
        return {"kind": "close"}, None
    m = re.fullmatch(r"PEAK\s+([\d.]+)\s*(%|PERCENT|PCT|POINTS?|PTS?|RS)?(?:\s+AFTER\s+([\d.]+)\s*(%|PERCENT|PCT|POINTS?|PTS?|RS)?)?",
                     re.sub(r"\s+", " ", raw))
    if m:
        unit = lambda u: "points" if u and u.startswith(("POINT", "PT", "RS")) else "pct"  # noqa: E731
        return {"kind": "peak", "x": _clean(_number(m.group(1), what)), "x_kind": unit(m.group(2)),
                "y": _clean(_number(m.group(3), what)) if m.group(3) else 0, "y_kind": unit(m.group(4))}, None
    found = re.findall(r"(-?[\d.]+)\s*(%|PERCENT|PCT|POINTS?|PTS?)?", raw)
    if len(found) >= 2:
        (x, xu), (y, yu) = found[:2]
        unit = lambda u: "points" if u and u.startswith(("POINT", "PT")) else "pct"  # noqa: E731
        return {"kind": "xy", "x": _clean(_number(x, what)), "x_kind": unit(xu), "y": _clean(_number(y, what)),
                "y_kind": unit(yu)}, None
    if len(found) == 1 and not _blank(step) and _number(step, f"{what} step") < 100000:
        unit = "pct" if str(in_pct).strip() in {"1", "YES", "TRUE"} else "points"
        x, y = _clean(_number(step, f"{what} step")), _clean(_number(found[0][0], what))
        return ({"kind": "xy", "x": x, "x_kind": unit, "y": y, "y_kind": unit},
                f"{what} read as: every {x} {unit} move the SL {y} {unit} (IndividualLegTrailStep and TrailSL) - check it")
    if len(found) == 1:
        return None, f"{what} {text} alone says no step - write EVERY 10 PERCENT MOVE 5 PERCENT; left out"
    raise TemplateError(f"{what}: '{text}' - write EVERY 10 PERCENT MOVE 5 PERCENT, or ON CLOSE")


def trail_text(t: Any) -> str:
    if not isinstance(t, dict) or t.get("kind") in (None, "", "off"):
        return "NONE"
    if t["kind"] == "close":
        return "ON CLOSE"
    if t["kind"] == "peak":
        after = f" AFTER {amount_text(t.get('y'), t.get('y_kind'))}" if t.get("y") else ""
        return f"PEAK {amount_text(t.get('x'), t.get('x_kind'))}{after}"
    return f"EVERY {amount_text(t.get('x'), t.get('x_kind'))} MOVE {amount_text(t.get('y'), t.get('y_kind'))}"


def days(text: Any, what: str) -> dict[str, Any]:
    if _blank(text) or str(text).strip().upper() in {"ALL", "EVERY DAY", "DAILY"}:
        return {"day_mode": "day", "weekdays": [0, 1, 2, 3, 4], "dte": [0, 1, 2, 3, 4]}
    raw = str(text).strip().upper()
    if "DTE" in raw:
        values = sorted({int(x) for x in re.findall(r"\d+", raw)})
        if not values or any(v > 10 for v in values):
            raise TemplateError(f"{what}: '{text}' - write DTE 0 1 2")
        return {"day_mode": "dte", "weekdays": [0, 1, 2, 3, 4], "dte": values}
    found = sorted({WEEKDAYS.index(w[:3]) for w in re.findall(r"[A-Z]+", raw) if w[:3] in WEEKDAYS})
    if not found:
        raise TemplateError(f"{what}: '{text}' - write MON TUE WED THU FRI or DTE 0 1 2")
    return {"day_mode": "day", "weekdays": found, "dte": [0, 1, 2, 3, 4]}


def days_text(s: dict[str, Any]) -> str:
    if s.get("day_mode") == "dte":
        return "DTE " + " ".join(str(d) for d in sorted(s.get("dte") or []))
    chosen = sorted(s.get("weekdays") or [0, 1, 2, 3, 4])
    return " ".join(WEEKDAYS[d] for d in chosen)


# --------------------------------------------------------------------------- #
# journeys (the journey PDF's format)
# --------------------------------------------------------------------------- #

def _leg(side: Any, option_type: Any, lots: int, strike_rule: Any, target: Any, sl: Any, wait_rule: Any,
         what: str, futures: bool = False) -> dict[str, Any]:
    side = str(side or "").strip().upper()
    if side not in {"BUY", "SELL"}:
        raise TemplateError(f"{what}: the side is BUY or SELL, not '{side}'")
    kind = "CE" if futures else str(option_type or "").strip().upper()
    if kind in {"CALL", "C"}:
        kind = "CE"
    if kind in {"PUT", "P"}:
        kind = "PE"
    if kind not in {"CE", "PE"}:
        raise TemplateError(f"{what}: the option type is CE or PE, not '{option_type}'")
    stop, tgt = amount(sl, f"{what} stop-loss"), amount(target, f"{what} target")
    return {"side": side, "option_type": kind, "lots": lots,
            **(strike("ATM", kind, what) if futures else strike(strike_rule, kind, what)),
            "sl": _clean(stop[0]) if stop else "", "sl_kind": stop[1] if stop else "pct",
            "target": _clean(tgt[0]) if tgt else "", "target_kind": tgt[1] if tgt else "pct",
            **wait(wait_rule, side, f"{what} wait before trade"), "on": "high" if side == "BUY" else "low"}


def journey(text: Any, lots: int, what: str, futures: bool = False) -> dict[str, dict[str, Any]]:
    """The journey text -> {path: journey leg}, e.g. {"M.SL": {...}, "M.SL.TGT": {...}}."""
    if _blank(text):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for rule in re.split(r"[,\n;]+", str(text)):
        if not rule.strip():
            continue
        if ":" not in rule:
            raise TemplateError(f"{what}: '{rule.strip()}' - each rule is PATH: SIDE|TYPE|STRIKE|TARGET|STOP_LOSS|WAIT")
        path, trade = rule.split(":", 1)
        path = re.sub(r"\s+", "", path.upper()).replace("TARGET", "TGT")
        if not re.fullmatch(r"M(\.(SL|TGT))+", path):
            raise TemplateError(f"{what}: the path '{path}' must start with M, then .SL or .TGT steps (M.SL, M.SL.TGT)")
        if path.count(".") > 5:
            raise TemplateError(f"{what}: '{path}' - a journey goes at most 5 legs deep")
        parts = [p.strip() for p in trade.split("|")]
        if len(parts) < 6:
            raise TemplateError(f"{what}: '{path}' needs 6 parts - SIDE|TYPE|STRIKE|TARGET|STOP_LOSS|WAIT")
        count = int(_number(parts[7], f"{what} {path} lots")) if len(parts) > 7 and not _blank(parts[7]) else lots
        leg = _leg(parts[0], parts[1], count, parts[2], parts[3], parts[4], parts[5], f"{what} {path}", futures)
        if len(parts) > 6 and not futures:
            h = hedge(parts[6], leg["option_type"], count, f"{what} {path} hedge")
            if h:
                leg["hedge"] = h
        if path in out:
            raise TemplateError(f"{what}: '{path}' is given twice")
        out[path] = leg
    for path in out:
        parent = path.rsplit(".", 1)[0]
        if parent != "M" and parent not in out:
            raise TemplateError(f"{what}: '{path}' follows '{parent}', which is not given")
    return out


def attach(leg: dict[str, Any], rules: dict[str, dict[str, Any]], path: str = "M") -> None:
    """Hang the journey's legs under ``leg``: its on_sl / on_tp next legs, as deep as given."""
    for step, key in (("SL", "on_sl"), ("TGT", "on_tp")):
        child = rules.get(f"{path}.{step}")
        if child is not None:
            child = dict(child)
            attach(child, rules, f"{path}.{step}")
            leg[key] = {"action": "next_leg", "leg": child}


def tidy(leg: dict[str, Any], who: str, notes: list[str]) -> None:
    """What follows a stop-loss or target needs one: a follow-up without it is left out (and said),
    through the journey's legs too."""
    for key, level, column in (("on_sl", "sl", "ActionOnSlHit"), ("on_tp", "target", "ActionOnTargetHit")):
        rule = leg.get(key)
        if not isinstance(rule, dict) or rule.get("action", "stop") == "stop":
            continue
        if leg.get(level) in (None, "", 0):
            notes.append(f"{who}: {column} {action_text(rule)} needs a {'stop-loss' if level == 'sl' else 'target'} "
                         "- left out")
            leg[key] = {"action": "stop"}
        elif rule.get("action") == "next_leg" and isinstance(rule.get("leg"), dict):
            tidy(rule["leg"], f"{who}>{'SL' if key == 'on_sl' else 'TGT'}", notes)


def journey_text(leg: dict[str, Any], futures: bool = False) -> str:
    rules: list[str] = []

    def walk(node: dict[str, Any], path: str) -> None:
        for key, step in (("on_sl", "SL"), ("on_tp", "TGT")):
            rule = node.get(key)
            if isinstance(rule, dict) and rule.get("action") == "next_leg" and isinstance(rule.get("leg"), dict):
                child = rule["leg"]
                parts = [child.get("side") or "SELL", "FUT" if futures else child.get("option_type") or "CE",
                         "ATM" if futures else strike_text(child), amount_text(child.get("target"), child.get("target_kind")),
                         amount_text(child.get("sl"), child.get("sl_kind")), wait_text(child)]
                extra_hedge = isinstance(child.get("hedge"), dict)
                if extra_hedge or int(child.get("lots") or 1) != int(leg.get("lots") or 1):
                    parts.append(hedge_text(child.get("hedge"), int(child.get("lots") or 1)) if extra_hedge else "NONE")
                    parts.append(str(int(child.get("lots") or 1)))
                rules.append(f"{path}.{step}: " + "|".join(str(p) for p in parts))
                walk(child, f"{path}.{step}")

    walk(leg, "M")
    return ", ".join(rules) if rules else "NONE"


# --------------------------------------------------------------------------- #
# rows <-> strategies
# --------------------------------------------------------------------------- #

def _key(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


ALIASES = {
    "STRATEGYNAME": "name", "PORTFOLIOSTRATEGYNAME": "name", "PORTFOLIO": "name", "NAME": "name", "STRATEGY": "name",
    "INDEX": "index", "UNDERLYING": "index", "INSTRUMENT": "instrument", "EXPIRY": "expiry", "SERIES": "expiry",
    "ENTRYTIME": "entry", "ENTRY": "entry", "EXITTIME": "exit", "EXIT": "exit", "TRADETYPE": "trade_type",
    "EXITDTE": "exit_dte", "HOLDDAYS": "hold", "DAYS": "days", "RBOSTART": "rbo_start", "RBOEND": "rbo_end",
    "RANGEENDTIMERBO": "rbo_end", "RANGEENDTIME": "rbo_end", "RBOON": "rbo_on", "MTMSTOPLOSS": "mtm_sl",
    "MTMTARGET": "mtm_target", "MULTIPLIER": "multiplier", "SLIPPAGE": "slippage", "HEDGELEGSENABLED": "hedge",
    "HEDGE": "hedge", "HEDGEDEPTHVALUETYPE": "hedge_type", "CARRYFORWARDDAYSSTBTBTST": "carry",
    "CARRYFORWARDDAYS": "carry", "WAITBEFORETRADEIN": "wait_in_pct", "INDIVIDUALLEGTRAILSTEP": "trail_step",
    "SYMBOLTRAILIN": "trail_in_pct", "MOVESLTOCOST": "to_cost", "TRAILTOCOST": "to_cost_broker",
    "PROTECTPROFITS": "protect", "PROTECTTHEPROFITS": "protect", "PROTECTPROFIT": "protect",
}
LEG_ALIASES = {
    "SIDE": "side", "OPTIONTYPE": "option_type", "TYPE": "option_type", "LOT": "lots", "LOTS": "lots",
    "STRIKE": "strike", "OPTIONCHAIN": "chain", "STRIKEDEPTH": "depth", "STOPLOSS": "sl", "SL": "sl",
    "TARGET": "target", "WAITBEFORETRADE": "wait", "WAITANDTRADE": "wait", "BREAKOUTON": "on", "HEDGE": "hedge",
    "HEDGEDEPTH": "hedge_depth", "ACTIONONSLHIT": "on_sl", "ACTIONONTARGETHIT": "on_tp", "JOURNEY": "journey",
    "INDEX": "index", "EXPIRY": "expiry", "TRAILSL": "trail",
}


def _columns(header: list[str]) -> tuple[dict[str, int], dict[int, dict[str, int]]]:
    top: dict[str, int] = {}
    legs: dict[int, dict[str, int]] = {}
    for i, name in enumerate(header):
        m = re.fullmatch(r"\s*L_?(\d)_?\s*(.+)", name, re.I)
        if m and 1 <= int(m.group(1)) <= MAX_LEGS and _key(m.group(2)) in LEG_ALIASES:
            legs.setdefault(int(m.group(1)), {})[LEG_ALIASES[_key(m.group(2))]] = i
            continue
        key = _key(name)
        key = "SLIPPAGE" if key.startswith("SLIPPAGE") else key
        if key in ALIASES:
            top.setdefault(ALIASES[key], i)
    return top, legs


def _strategy(row: list[str], top: dict[str, int], legs: dict[int, dict[str, int]], kind: str) -> tuple[dict[str, Any], list[str]]:
    """One row -> a saved strategy (the page's shape), and notes on what was read or left out."""
    notes: list[str] = []

    def get(where: dict[str, int], key: str) -> str:
        i = where.get(key)
        return str(row[i]).strip() if i is not None and i < len(row) and row[i] is not None else ""

    name = get(top, "name") or "Imported strategy"
    first_leg = legs.get(1, {})
    index = (get(top, "index") or get(first_leg, "index") or ("CRUDEOIL" if kind == "crude" else "NIFTY")).upper()
    index = {"NIFTY50": "NIFTY", "NIFTY 50": "NIFTY", "CRUDE": "CRUDEOIL", "CRUDE OIL": "CRUDEOIL"}.get(index, index)
    if kind == "crude" and index != "CRUDEOIL":
        raise TemplateError(f"{index} goes on the Options tab - the Crude tab takes CRUDEOIL")
    if kind == "options" and index not in {"NIFTY", "SENSEX"}:
        raise TemplateError(f"{index}: the Options tab takes NIFTY or SENSEX" + (" (CRUDEOIL: the Crude tab)" if index == "CRUDEOIL" else ""))
    futures = kind == "crude" and get(top, "instrument").upper().startswith("FUT")
    expiry = (get(top, "expiry") or get(first_leg, "expiry") or ("MONTHLY" if kind == "crude" else "WEEKLY")).upper()
    if expiry in {"CURRENT", "CURRENT WEEK", "CW"}:
        expiry = "MONTHLY" if kind == "crude" else "WEEKLY"
    elif expiry.startswith("NEXT") or re.fullmatch(r"\d{6,8}", expiry):
        notes.append(f"expiry {expiry}: the history stores the nearest expiry only - the current one is used")
        expiry = "MONTHLY" if kind == "crude" else "WEEKLY"
    if expiry not in {"WEEKLY", "WEEK", "MONTHLY", "MONTH"}:
        raise TemplateError(f"expiry '{expiry}' - write WEEKLY or MONTHLY")
    series = "FUT" if futures else ("WEEK" if expiry.startswith("WEEK") else "MONTH")
    if kind == "crude" and series == "WEEK":
        notes.append("crude oil options are monthly - MONTHLY used")
        series = "MONTH"
    entry = clock(get(top, "entry"), "EntryTime") or ("10:00" if kind == "crude" else "09:20")
    exit_ = clock(get(top, "exit"), "ExitTime") or ("23:00" if kind == "crude" else "15:15")

    # How long it is held: our TradeType, or the broker template's carry-forward days.
    trade_type, exit_dte, hold = "intraday", 0, 1
    raw_type = get(top, "trade_type").upper().replace(" ", "")
    carry = get(top, "carry")
    if raw_type:
        trade_type = ("overnight" if raw_type in {"STBT", "BTST", "STBT/BTST", "BTST/STBT", "OVERNIGHT", "NEXTDAY"}
                      else "positional" if raw_type.startswith("POS") else "intraday" if raw_type.startswith("INTRA") else None)
        if trade_type is None:
            raise TemplateError(f"TradeType '{get(top, 'trade_type')}' - write INTRADAY, STBT or POSITIONAL")
    elif carry and not _blank(carry) and _number(carry, "Carry_Forward_Days") > 0:
        days_carried = int(_number(carry, "Carry_Forward_Days"))
        if days_carried == 1:
            trade_type = "overnight"
        elif futures:
            trade_type, hold = "positional", days_carried
        else:
            trade_type = "overnight"
            notes.append(f"carried {days_carried} days: options positional trades exit N days before expiry here "
                         "(TradeType POSITIONAL + ExitDTE) - STBT (1 day) used")
    if trade_type == "positional":
        if futures:
            hold = int(_number(get(top, "hold") or hold, "HoldDays"))
        else:
            exit_dte = int(_number(get(top, "exit_dte") or 0, "ExitDTE"))

    rbo_end = clock(get(top, "rbo_end"), "RBO_End")
    rbo_start = clock(get(top, "rbo_start"), "RBO_Start") or (entry if rbo_end else None)
    breakout = None
    if rbo_end:
        on = get(top, "rbo_on").upper()
        breakout = {"start": rbo_start, "end": rbo_end, "on": "underlying" if on.startswith("INDEX") or on == "SPOT" else "premium"}
        if futures and breakout["on"] == "underlying":
            breakout["on"] = "premium"

    hedges_on = get(top, "hedge").upper() in {"1", "YES", "Y", "TRUE", "ON"}
    to_cost = get(top, "to_cost").upper() in {"1", "YES", "Y", "TRUE", "ON"}
    if not get(top, "to_cost") and get(top, "to_cost_broker").upper() in {"1", "YES", "Y", "TRUE", "ON"}:
        to_cost = True
        notes.append("TrailToCost read as Move SL to cost (any leg's stop-loss hit moves the others' to cost) - check it")
    hedge_type = get(top, "hedge_type").upper()
    wait_in_pct = get(top, "wait_in_pct")
    multiplier = int(_number(get(top, "multiplier") or 1, "Multiplier"))
    slippage = get(top, "slippage")
    sl, target = amount(get(top, "mtm_sl"), "MTM_StopLoss", "points"), amount(get(top, "mtm_target"), "MTM_Target", "points")

    out_legs: list[dict[str, Any]] = []
    for n in sorted(legs):
        cols = legs[n]
        side = get(cols, "side").upper()
        if not side:
            continue
        who = f"L{n}"
        lots = int(_number(get(cols, "lots") or 1, f"{who} lots"))
        option_type = get(cols, "option_type").upper()
        if futures:
            option_type = "CE"
        rule = get(cols, "strike")
        if not rule and get(cols, "chain"):
            rule = f"{get(cols, 'chain')} {get(cols, 'depth') or 0}"
        wait_value = get(cols, "wait")
        if wait_value and re.fullmatch(r"-?[\d.]+", wait_value) and wait_in_pct != "":
            wait_value = f"{wait_value} {'PERCENT' if wait_in_pct in {'1', 'YES', 'TRUE'} else 'POINTS'}"
        leg = _leg(side, option_type, lots, rule or "ATM", get(cols, "target"), get(cols, "sl"), wait_value, who, futures)
        if get(cols, "on"):
            leg["on"] = "low" if get(cols, "on").upper().startswith("L") else "high"
        trailing, note = trail(get(cols, "trail"), f"{who} TrailSL", get(top, "trail_step"), get(top, "trail_in_pct"))
        if note:
            notes.append(note)
        if trailing and trailing.get("kind") != "peak" and not leg["sl"]:
            notes.append(f"{who}: a trailing stop-loss needs L_{n}_StopLoss - left out")
        elif trailing:
            leg["trail"] = trailing
        if hedges_on and not futures:
            hedge_value = get(cols, "hedge")
            if not hedge_value and get(cols, "hedge_depth") and not _blank(get(cols, "hedge_depth")):
                depth = get(cols, "hedge_depth")
                hedge_value = (f"{depth} PERCENT" if hedge_type.startswith("PERC") else f"PREMIUM ~{depth}"
                               if hedge_type.startswith("PREM") else f"ATM {depth}")
            h = hedge(hedge_value, leg["option_type"], lots, f"{who} hedge")
            if h:
                leg["hedge"] = h
        rules = journey(get(cols, "journey"), lots, f"{who} journey", futures)
        for key, step, column in (("on_sl", "SL", "ActionOnSlHit"), ("on_tp", "TGT", "ActionOnTargetHit")):
            chosen = action(get(cols, key), f"{who} {column}")
            rule_given = f"M.{step}" in rules
            if chosen == "journey" or (rule_given and chosen == {"action": "stop"}):
                if not rule_given:
                    notes.append(f"{who}: {column} is JOURNEY but the journey has no M.{step} rule - stops there")
                    leg[key] = {"action": "stop"}
                    continue
                if chosen != "journey":
                    notes.append(f"{who}: the journey's M.{step} used (set {column} to JOURNEY to say so)")
                sub = {f"M{p[len(f'M.{step}'):]}": v for p, v in rules.items() if p.startswith(f"M.{step}")}
                child = dict(sub["M"])
                attach(child, sub)
                leg[key] = {"action": "next_leg", "leg": child}
            else:
                leg[key] = chosen
                if rule_given:
                    notes.append(f"{who}: {column} is {get(cols, key)} - the journey's M.{step} rules are not used")
        tidy(leg, who, notes)
        out_legs.append(leg)
    if not out_legs:
        raise TemplateError("no legs - fill L_1_Side (BUY or SELL)")
    if len(out_legs) > MAX_LEGS:
        raise TemplateError(f"at most {MAX_LEGS} legs")
    strategy = {
        "id": f"s{secrets.token_hex(5)}", "name": name[:80], "underlying": index, "series": series,
        "entry": entry, "exit": exit_, "legs": out_legs, "multiplier": multiplier,
        "slippage_pct": None if _blank(slippage) else _clean(_number(slippage, "Slippage_%")),
        **days(get(top, "days"), "Days"),
        "overall_sl": _clean(sl[0]) if sl else "", "overall_sl_kind": sl[1] if sl else "points",
        "overall_target": _clean(target[0]) if target else "", "overall_target_kind": target[1] if target else "points",
        "breakout": breakout, "trade_type": trade_type, "exit_dte": exit_dte, "hold": hold, "hold_unit": "day",
        "hedge": hedges_on and not futures, "move_sl_to_cost": to_cost and not futures, "style": "timed",
        "protect": protect(get(top, "protect")),
    }
    return strategy, notes


def read_rows(data: bytes) -> list[list[str]]:
    """The strategies' rows from an .xlsx (its Strategies sheet, or the first with a strategy name
    column) or a CSV (comma, semicolon or tab). The template's download (a .zip of the .xlsx and
    its guide) is read too, from the .xlsx inside."""
    if data[:2] == b"PK":
        data = _inner_xlsx(data)
        sheets = read_xlsx(io.BytesIO(data))
        for name in ["Strategies", *sheets]:
            rows = sheets.get(name) or []
            if rows and any(_key(c) in {"STRATEGYNAME", "PORTFOLIOSTRATEGYNAME", "NAME"} for c in rows[0]):
                return rows
        raise TemplateError("no sheet with a 'Strategy Name' column")
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def _inner_xlsx(data: bytes) -> bytes:
    """An .xlsx as it is; a plain .zip holding one (the template's download): that .xlsx."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if "[Content_Types].xml" in names:
                return data
            inner = [name for name in names if name.lower().endswith(".xlsx") and not name.startswith("__MACOSX")]
            if len(inner) == 1:
                return archive.read(inner[0])
    except zipfile.BadZipFile:
        raise TemplateError("the file is not a readable .xlsx") from None
    raise TemplateError("a .zip must hold one strategies .xlsx")


def bundle(xlsx: bytes, kind: str) -> bytes:
    """The template's download: the .xlsx and the guide to filling it (docs/BACKTEST_TEMPLATE.md), one .zip."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"backtest-template-{kind}.xlsx", xlsx)
        archive.writestr(GUIDE_NAME, GUIDE_FILE.read_bytes())
    return out.getvalue()


def import_strategies(data: bytes, kind: str) -> dict[str, Any]:
    """The file's strategies: {strategies, report: [{row, name, notes | error}]}."""
    rows = read_rows(data)
    if not rows:
        raise TemplateError("the file is empty")
    top, legs = _columns(rows[0])
    if "name" not in top:
        raise TemplateError("the first row must hold the column names (Strategy Name, L_1_Side ...)")
    strategies, report = [], []
    for number, row in enumerate(rows[1:], start=2):
        if not any(str(c).strip() for c in row):
            continue
        name = row[top["name"]].strip() if top["name"] < len(row) else ""
        try:
            strategy, notes = _strategy(row, top, legs, kind)
        except TemplateError as exc:
            report.append({"row": number, "name": name, "error": str(exc)})
            continue
        strategies.append(strategy)
        report.append({"row": number, "name": strategy["name"], "notes": notes})
    return {"strategies": strategies, "report": report}


def strategy_row(s: dict[str, Any], legs_count: int) -> list[Any]:
    futures = s.get("series") == "FUT"
    breakout = s.get("breakout") if isinstance(s.get("breakout"), dict) else None
    trade_type = s.get("trade_type") or "intraday"
    row: list[Any] = [
        s.get("name"), s.get("underlying"), ("FUTURES" if futures else "OPTIONS") if s.get("underlying") == "CRUDEOIL" else "",
        "" if futures else ("WEEKLY" if s.get("series") == "WEEK" else "MONTHLY"), s.get("entry"), s.get("exit"),
        {"intraday": "INTRADAY", "overnight": "STBT", "positional": "POSITIONAL"}.get(trade_type, "INTRADAY"),
        s.get("exit_dte") if trade_type == "positional" and not futures else "",
        s.get("hold") if trade_type == "positional" and futures else "",
        days_text(s), breakout.get("start") if breakout else "", breakout.get("end") if breakout else "",
        ("INDEX" if breakout.get("on") == "underlying" else "PREMIUM") if breakout else "",
        amount_text(s.get("overall_sl"), s.get("overall_sl_kind") or "points"),
        amount_text(s.get("overall_target"), s.get("overall_target_kind") or "points"),
        s.get("multiplier") or 1, "" if s.get("slippage_pct") in (None, "") else s.get("slippage_pct"),
        "YES" if s.get("hedge") is True else "NO", "YES" if s.get("move_sl_to_cost") is True else "NO",
        protect_text(s.get("protect")),
    ]
    legs = s.get("legs") or []
    for n in range(legs_count):
        if n >= len(legs):
            row += [""] * len(LEG_FIELDS)
            continue
        leg = legs[n]
        if s.get("smart_journey") is True:
            # A Smart Journey is not in StockMock's template: the legs go without what follows them.
            leg = {**leg, "on_sl": None, "on_tp": None}
        lots = int(leg.get("lots") or 1)
        row += [leg.get("side"), "" if futures else leg.get("option_type"), lots, "" if futures else strike_text(leg),
                amount_text(leg.get("sl"), leg.get("sl_kind")), amount_text(leg.get("target"), leg.get("target_kind")),
                trail_text(leg.get("trail")), wait_text(leg), ("HIGH" if leg.get("on") == "high" else "LOW") if breakout else "",
                hedge_text(leg.get("hedge"), lots) if s.get("hedge") is True else "NONE",
                action_text(leg.get("on_sl")), action_text(leg.get("on_tp")), journey_text(leg, futures)]
    return row


def header(legs_count: int) -> list[str]:
    return [*STRATEGY_COLUMNS, *[f"L_{n}_{field}" for n in range(1, legs_count + 1) for field in LEG_FIELDS]]


def template_workbook(strategies: list[dict[str, Any]], kind: str, title: str = "") -> bytes:
    """The strategies (or the examples) in the template, with how to fill it and the journey format."""
    legs_count = max([TEMPLATE_LEGS, *[len(s.get("legs") or []) for s in strategies]])
    rows = [[Cell(h, "head") for h in header(legs_count)], *[strategy_row(s, legs_count) for s in strategies]]
    widths = [26, 10, 11, 9, 9, 9, 11, 8, 9, 22, 9, 9, 9, 14, 14, 9, 9, 10, 10, 34] + [9, 8, 6, 18, 13, 13, 30, 17, 9, 16, 15, 15, 60] * legs_count
    how = [[Cell(title or "Backtest strategies - template", "title")],
           ["One row is one strategy. Import it on the Backtest page (Options or Crude tab): Import strategies. "
            "Columns may be in any order; a leg is used when its L_n_Side is filled; up to 6 legs (add L_5_..., L_6_... "
            "columns the same way). CSV works too (save this sheet as CSV)."],
           ["The broker template's columns are read as well (Portfolio (Strategy Name), L_1_OptionChain + L_1_StrikeDepth, "
            "EntryTime 09_16_00, Carry_Forward_Days, Range_End_time (RBO), Hedge_Legs_Enabled + HedgeDepth_Value_Type + "
            "L_1_HedgeDepth). The NEXT or a fixed expiry is not backtested: the import says so."],
           [f"The full guide - every column, the values each takes, worked examples and common mistakes: {GUIDE_NAME}, "
            "downloaded with this template (Template button), and in the project's docs folder."],
           [],
           [Cell("Column", "head"), Cell("What it is", "head"), Cell("Values", "head"), Cell("Example", "head")],
           *[list(item) for item in HELP]]
    journey_rows = [[Cell("Journey (L_n_Journey)", "title")], *[[line] for line in JOURNEY_HELP]]
    return workbook([Sheet("Strategies", rows, widths=widths, freeze=1),
                     Sheet("How to fill", how, widths=[34, 70, 70, 30]),
                     Sheet("Journey", journey_rows, widths=[120])])


def examples(kind: str) -> list[dict[str, Any]]:
    """Example strategies for the template: each feature at least once."""
    def leg(side, option_type, rule="ATM", sl="", target="", wait_rule="", lots=1, **extra):
        return {**_leg(side, option_type, lots, rule, target or "NONE", sl or "NONE", wait_rule or "NONE", "example",
                       kind == "crude" and extra.pop("futures", False)), **extra}

    base = {"multiplier": 1, "slippage_pct": None, "day_mode": "day", "weekdays": [0, 1, 2, 3, 4], "dte": [0, 1, 2, 3, 4],
            "overall_sl": "", "overall_sl_kind": "points", "overall_target": "", "overall_target_kind": "points",
            "breakout": None, "trade_type": "intraday", "exit_dte": 0, "hold": 1, "hedge": False, "move_sl_to_cost": False,
            "style": "timed", "protect": None}
    if kind == "crude":
        return [
            {**base, "name": "Crude short straddle 10:00", "underlying": "CRUDEOIL", "series": "MONTH", "entry": "10:00",
             "exit": "23:00", "legs": [leg("SELL", "CE", sl="30 PERCENT"), leg("SELL", "PE", sl="30 PERCENT")],
             "overall_target": 2, "overall_target_kind": "pct", "protect": protect("TRAIL 1000 BY 500")},
            {**base, "name": "Crude strangle STBT, hedged", "underlying": "CRUDEOIL", "series": "MONTH", "entry": "15:00",
             "exit": "15:00", "trade_type": "overnight", "hedge": True,
             "legs": [leg("SELL", "CE", "OTM 1", "40 PERCENT", hedge={"side": "BUY", "lots": 1, "strike_mode": "atm_pct", "offset": 0,
                                                                     "strike_value": 2.5, "strike_match": "near"}),
                      leg("SELL", "PE", "OTM 1", "40 PERCENT", hedge={"side": "BUY", "lots": 1, "strike_mode": "atm_pct", "offset": 0,
                                                                     "strike_value": -2.5, "strike_match": "near"})]},
            {**base, "name": "Crude futures breakout", "underlying": "CRUDEOIL", "series": "FUT", "entry": "10:00", "exit": "23:00",
             "breakout": {"start": "09:00", "end": "10:00", "on": "premium"},
             "legs": [{**leg("BUY", "CE", sl="1 PERCENT", target="2 PERCENT", futures=True), "on": "high",
                       "trail": {"kind": "close"}}]},
        ]
    straddle_journey = leg("SELL", "CE", sl="30 PERCENT")
    attach(straddle_journey, journey("M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE, M.SL.SL: SELL|CE|OTM 1|NONE|30 PERCENT|NONE", 1, "example"))
    return [
        {**base, "name": "Short straddle 09:20, SL to cost", "underlying": "NIFTY", "series": "WEEK", "entry": "09:20",
         "exit": "15:15", "legs": [leg("SELL", "CE", sl="30 PERCENT"), leg("SELL", "PE", sl="30 PERCENT")], "overall_target": 2,
         "overall_target_kind": "pct", "move_sl_to_cost": True},
        {**base, "name": "STBT straddle W&T 10%, hedged", "underlying": "NIFTY", "series": "WEEK", "entry": "09:20", "exit": "09:19",
         "trade_type": "overnight", "hedge": True, "overall_sl": 80, "overall_sl_kind": "pct",
         "legs": [leg("SELL", "CE", sl="30 PERCENT", wait_rule="10 PERCENT DOWN",
                      hedge={"side": "BUY", "lots": 1, "strike_mode": "premium", "offset": 0, "strike_value": 5, "strike_match": "near"}),
                  leg("SELL", "PE", sl="30 PERCENT", wait_rule="10 PERCENT DOWN",
                      hedge={"side": "BUY", "lots": 1, "strike_mode": "atm_pct", "offset": 0, "strike_value": -2.5, "strike_match": "near"})]},
        {**base, "name": "Iron condor 0-1 DTE", "underlying": "NIFTY", "series": "WEEK", "entry": "09:30", "exit": "15:15",
         "day_mode": "dte", "dte": [0, 1], "overall_sl": 3000, "overall_sl_kind": "points",
         "protect": protect("LOCK 1000 AT 0 TRAIL 1000 BY 500"),
         "legs": [leg("SELL", "CE", "OTM 2"), leg("BUY", "CE", "OTM 4"), leg("SELL", "PE", "OTM 2"), leg("BUY", "PE", "OTM 4")]},
        {**base, "name": "Straddle with a journey", "underlying": "NIFTY", "series": "WEEK", "entry": "09:20", "exit": "15:15",
         "legs": [straddle_journey, leg("SELL", "PE", sl="30 PERCENT", on_sl={"action": "re_entry", "count": 2})]},
        {**base, "name": "Index range breakout 09:15-09:30", "underlying": "NIFTY", "series": "WEEK", "entry": "09:30", "exit": "15:15",
         "breakout": {"start": "09:15", "end": "09:30", "on": "underlying"},
         "legs": [{**leg("BUY", "CE", sl="25 PERCENT", target="50 PERCENT"), "on": "high",
                   "trail": {"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"}},
                  {**leg("BUY", "PE", sl="25 PERCENT", target="50 PERCENT"), "on": "low",
                   "trail": {"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"}}]},
        {**base, "name": "Closest premium strangle, re-execute", "underlying": "NIFTY", "series": "WEEK", "entry": "09:20",
         "exit": "15:15", "weekdays": [0, 1, 4],
         "legs": [leg("SELL", "CE", "PREMIUM ~100", "40 PERCENT", on_sl={"action": "re_execute", "count": 1}),
                  leg("SELL", "PE", "PREMIUM ~100", "40 PERCENT", on_sl={"action": "re_execute", "count": 1})]},
        {**base, "name": "SENSEX positional, out 1 DTE", "underlying": "SENSEX", "series": "WEEK", "entry": "14:00",
         "exit": "15:00", "trade_type": "positional", "exit_dte": 1, "day_mode": "dte", "dte": [3],
         "legs": [leg("SELL", "CE", "STRADDLE WIDTH 0.5", "50 PERCENT"), leg("SELL", "PE", "STRADDLE WIDTH -0.5", "50 PERCENT")]},
    ]


__all__ = ["GUIDE_FILE", "TemplateError", "bundle", "examples", "import_strategies", "journey", "journey_text",
           "protect", "protect_text", "read_rows", "strategy_row", "template_workbook"]
