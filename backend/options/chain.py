"""The option chain, live from Dhan, and what its open interest says.

* **Chain** - every strike of one expiry: call and put price, OI and its
  change, volume, implied volatility, Greeks, best bid/ask. Cached 5 seconds
  per underlying and expiry (Dhan allows one chain request every 3 seconds),
  so everyone watching costs one request.
* **Analysis** - put-call ratio (OI and volume), max pain (the strike where
  option buyers as a whole would collect least at expiry), the strikes with
  the most call and put OI (often read as resistance and support), the ATM
  strike and its IV, and each strike's OI build-up:
  price up + OI up = long build-up, price down + OI up = short build-up,
  price up + OI down = short covering, price down + OI down = long unwinding.
  These are conventional readings of the data, not predictions.
"""

from __future__ import annotations

from typing import Any

from backend.market_data import live
from backend.market_data.dhan_client import DhanClient
from backend.market_data.dhan_instruments import INDICES, instruments

UNDERLYINGS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
EXPIRY_TTL = 600.0
CHAIN_TTL = 5.0


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


#: Option chains outside the indices: MCX crude oil (its underlying id in Dhan's list).
OTHER_CHAINS = {"CRUDEOIL": {"id": 294, "segment": "MCX_COMM"}}


def _meta(underlying: str) -> dict[str, Any]:
    return INDICES[underlying] if underlying in INDICES else OTHER_CHAINS[underlying]


async def expiries(underlying: str) -> list[str]:
    meta = _meta(underlying)

    async def produce() -> list[str]:
        async with DhanClient() as dhan:
            answer = await dhan.post("/optionchain/expirylist", {"UnderlyingScrip": meta["id"], "UnderlyingSeg": meta["segment"]})
        return sorted(str(day) for day in (answer or {}).get("data") or [])

    return await live.cache.get(f"expiries|{underlying}", EXPIRY_TTL, produce)


def _side(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not data:
        return None
    greeks = data.get("greeks") or {}
    oi = _num(data.get("oi"))
    previous_oi = _num(data.get("previous_oi"))
    ltp = _num(data.get("last_price"))
    previous_price = _num(data.get("previous_close_price"))
    return {
        "ltp": ltp,
        "change": round(ltp - previous_price, 2) if ltp is not None and previous_price else None,
        "oi": oi,
        "oi_change": (oi - previous_oi) if oi is not None and previous_oi is not None else None,
        "volume": _num(data.get("volume")),
        "iv": _num(data.get("implied_volatility")),
        "delta": _num(greeks.get("delta")),
        "theta": _num(greeks.get("theta")),
        "gamma": _num(greeks.get("gamma")),
        "vega": _num(greeks.get("vega")),
        "bid": _num(data.get("top_bid_price")),
        "ask": _num(data.get("top_ask_price")),
    }


def parse_chain(answer: dict[str, Any]) -> tuple[float | None, list[dict[str, Any]]]:
    data = (answer or {}).get("data") or {}
    spot = _num(data.get("last_price"))
    rows = []
    for strike, sides in (data.get("oc") or {}).items():
        price = _num(strike)
        if price is None:
            continue
        rows.append({"strike": price, "ce": _side((sides or {}).get("ce")), "pe": _side((sides or {}).get("pe"))})
    rows.sort(key=lambda row: row["strike"])
    return spot, rows


def buildup(side: dict[str, Any] | None) -> str | None:
    if not side or side.get("oi_change") in (None, 0) or side.get("change") in (None, 0):
        return None
    up_price, up_oi = side["change"] > 0, side["oi_change"] > 0
    if up_price and up_oi:
        return "Long build-up"
    if not up_price and up_oi:
        return "Short build-up"
    if up_price and not up_oi:
        return "Short covering"
    return "Long unwinding"


def max_pain(rows: list[dict[str, Any]]) -> float | None:
    strikes = [row["strike"] for row in rows]
    if not strikes:
        return None
    best, best_pain = None, None
    for settle in strikes:
        pain = 0.0
        for row in rows:
            ce_oi = (row["ce"] or {}).get("oi") or 0
            pe_oi = (row["pe"] or {}).get("oi") or 0
            pain += ce_oi * max(settle - row["strike"], 0) + pe_oi * max(row["strike"] - settle, 0)
        if best_pain is None or pain < best_pain:
            best, best_pain = settle, pain
    return best


def analyse_chain(spot: float | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    ce_oi = sum((row["ce"] or {}).get("oi") or 0 for row in rows)
    pe_oi = sum((row["pe"] or {}).get("oi") or 0 for row in rows)
    ce_vol = sum((row["ce"] or {}).get("volume") or 0 for row in rows)
    pe_vol = sum((row["pe"] or {}).get("volume") or 0 for row in rows)
    atm = min(rows, key=lambda row: abs(row["strike"] - spot))["strike"] if rows and spot else None
    atm_row = next((row for row in rows if row["strike"] == atm), None)
    ivs = [side["iv"] for side in ((atm_row or {}).get("ce"), (atm_row or {}).get("pe")) if side and side.get("iv")]

    def top(key: str) -> float | None:
        best = max(rows, key=lambda row: (row[key] or {}).get("oi") or 0, default=None)
        return best["strike"] if best and (best[key] or {}).get("oi") else None

    for row in rows:
        row["ce_buildup"] = buildup(row["ce"])
        row["pe_buildup"] = buildup(row["pe"])
    return {
        "pcr_oi": round(pe_oi / ce_oi, 2) if ce_oi else None,
        "pcr_volume": round(pe_vol / ce_vol, 2) if ce_vol else None,
        "max_pain": max_pain(rows),
        "atm_strike": atm,
        "atm_iv": round(sum(ivs) / len(ivs), 2) if ivs else None,
        "resistance": top("ce"),
        "support": top("pe"),
        "total_ce_oi": ce_oi,
        "total_pe_oi": pe_oi,
        "note": (
            "PCR above 1 means more put than call open interest. Max pain, support and "
            "resistance are conventional readings of open interest, not predictions."
        ),
    }


async def live_chain(underlying: str, expiry: str) -> dict[str, Any]:
    meta = _meta(underlying)

    async def produce() -> dict[str, Any]:
        async with DhanClient() as dhan:
            answer = await dhan.post(
                "/optionchain", {"UnderlyingScrip": meta["id"], "UnderlyingSeg": meta["segment"], "Expiry": expiry}
            )
        spot, rows = parse_chain(answer)
        return {"spot": spot, "rows": rows}

    chain = await live.cache.get(f"chain|{underlying}|{expiry}", CHAIN_TTL, produce)
    rows = [dict(row) for row in chain["rows"]]
    lot = (await instruments()).lot_size(underlying)
    return {
        "underlying": underlying,
        "expiry": expiry,
        "spot": chain["spot"],
        "lot_size": lot,
        "rows": rows,
        "analysis": analyse_chain(chain["spot"], rows),
        "source": "Dhan, live",
    }


__all__ = ["UNDERLYINGS", "analyse_chain", "buildup", "expiries", "live_chain", "max_pain", "parse_chain"]
