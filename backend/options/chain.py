"""The option chain, live from Dhan or Upstox, and what its open interest says.

* **Chain** - every strike of one expiry: call and put price, OI and its
  change, volume, implied volatility, Greeks, best bid/ask. From Dhan while its
  token works; otherwise from Upstox (free, the analytics token): its option
  chain for the indices, and for MCX crude oil - which Upstox's chain does not
  cover - each listed option's quote, with the IV worked out from the price
  (no Greeks or OI change there). Cached 5 seconds per underlying and expiry, so
  everyone watching costs one request.
* **Analysis** - put-call ratio (OI and volume), max pain (the strike where
  option buyers as a whole would collect least at expiry), the strikes with
  the most call and put OI (often read as resistance and support), the ATM
  strike and its IV, and each strike's OI build-up:
  price up + OI up = long build-up, price down + OI up = short build-up,
  price up + OI down = short covering, price down + OI down = long unwinding.
  These are conventional readings of the data, not predictions.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from backend.market_data import dhan_client, live, upstox_client
from backend.market_data.dhan_client import DhanClient, DhanError, DhanNotConfigured
from backend.market_data.dhan_instruments import INDICES, instruments
from backend.market_data.upstox_client import MAX_KEYS, UpstoxClient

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


def _use_dhan() -> bool:
    """Ask Dhan first - unless it is not set up, or failed a moment ago and Upstox can answer."""
    return dhan_client.configured() and not live.dhan_resting()


async def expiries(underlying: str) -> list[str]:
    """The expiries listed from today on: Dhan's, or Upstox's contract list."""
    if _use_dhan():
        try:
            return await _dhan_expiries(underlying)
        except DhanError:
            if not upstox_client.configured():
                raise
            live.note_dhan_failure()
    if upstox_client.configured():
        return await _upstox_expiries(underlying)
    raise DhanNotConfigured("neither DHAN_ACCESS_TOKEN nor UPSTOX_ANALYTICS_TOKEN is set in .env")


async def _dhan_expiries(underlying: str) -> list[str]:
    meta = _meta(underlying)

    async def produce() -> list[str]:
        async with DhanClient() as dhan:
            answer = await dhan.post("/optionchain/expirylist", {"UnderlyingScrip": meta["id"], "UnderlyingSeg": meta["segment"]})
        return sorted(str(day) for day in (answer or {}).get("data") or [])

    return await live.cache.get(f"expiries|{underlying}", EXPIRY_TTL, produce)


async def _upstox_expiries(underlying: str) -> list[str]:
    from backend.market_data import upstox_history

    listed = (await upstox_history.contracts()).get(underlying) or []
    today = date.today().isoformat()
    return sorted({c["expiry"] for c in listed if c["expiry"] >= today})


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


def _upstox_side(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """One side of an Upstox chain row: ``close_price`` is the previous close, ``prev_oi`` the previous OI."""
    if not data:
        return None
    market = data.get("market_data") or {}
    greeks = data.get("option_greeks") or {}
    ltp = _num(market.get("ltp"))
    previous_price = _num(market.get("close_price"))
    oi = _num(market.get("oi"))
    previous_oi = _num(market.get("prev_oi"))
    return {
        "ltp": ltp,
        "change": round(ltp - previous_price, 2) if ltp is not None and previous_price else None,
        "oi": oi,
        "oi_change": (oi - previous_oi) if oi is not None and previous_oi is not None else None,
        "volume": _num(market.get("volume")),
        # Upstox's instrument key: the page's live ticks for this option (backend/market_data/live_hub.py).
        "key": data.get("instrument_key"),
        "iv": _num(greeks.get("iv")),
        "delta": _num(greeks.get("delta")),
        "theta": _num(greeks.get("theta")),
        "gamma": _num(greeks.get("gamma")),
        "vega": _num(greeks.get("vega")),
        "bid": _num(market.get("bid_price")),
        "ask": _num(market.get("ask_price")),
    }


def parse_upstox_chain(answer: dict[str, Any]) -> tuple[float | None, list[dict[str, Any]]]:
    """Upstox's option chain (a list of strikes) in the same rows as Dhan's."""
    spot = None
    rows = []
    for item in (answer or {}).get("data") or []:
        if not isinstance(item, dict):
            continue
        strike = _num(item.get("strike_price"))
        if strike is None:
            continue
        spot = spot if spot is not None else _num(item.get("underlying_spot_price"))
        rows.append({"strike": strike, "ce": _upstox_side(item.get("call_options")),
                     "pe": _upstox_side(item.get("put_options"))})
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


async def _dhan_chain(underlying: str, expiry: str) -> dict[str, Any]:
    meta = _meta(underlying)

    async def produce() -> dict[str, Any]:
        async with DhanClient() as dhan:
            answer = await dhan.post(
                "/optionchain", {"UnderlyingScrip": meta["id"], "UnderlyingSeg": meta["segment"], "Expiry": expiry}
            )
        spot, rows = parse_chain(answer)
        return {"spot": spot, "rows": rows}

    return await live.cache.get(f"chain|{underlying}|{expiry}", CHAIN_TTL, produce)


async def _upstox_chain(underlying: str, expiry: str) -> dict[str, Any]:
    if underlying == "CRUDEOIL":
        return await _upstox_quote_chain(underlying, expiry)

    async def produce() -> dict[str, Any]:
        async with UpstoxClient() as upstox:
            answer = await upstox.get("/v2/option/chain", {"instrument_key": INDICES[underlying]["upstox"],
                                                           "expiry_date": expiry})
        spot, rows = parse_upstox_chain(answer)
        return {"spot": spot, "rows": rows}

    return await live.cache.get(f"upchain|{underlying}|{expiry}", CHAIN_TTL, produce)


async def _upstox_quote_chain(underlying: str, expiry: str) -> dict[str, Any]:
    """A chain from each listed option's quote (Upstox's chain does not cover MCX):
    the futures they are on is the spot, and the IV is worked out from each price."""
    from backend.market_data import upstox_history

    listed = [c for c in (await upstox_history.contracts()).get(underlying) or [] if c["expiry"] == expiry]

    async def produce() -> dict[str, Any]:
        future = next((c["underlying"] for c in listed if c.get("underlying")), None)
        keys = [c["key"] for c in listed] + ([future] if future else [])
        quotes: dict[str, dict[str, Any]] = {}
        async with UpstoxClient() as upstox:
            for start in range(0, len(keys), MAX_KEYS):
                answer = await upstox.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[start:start + MAX_KEYS])})
                for quote in ((answer or {}).get("data") or {}).values():
                    if isinstance(quote, dict) and quote.get("instrument_token"):
                        quotes[str(quote["instrument_token"])] = quote
        spot = _num((quotes.get(future) or {}).get("last_price")) if future else None
        closes = {"CRUDEOIL": time(23, 30)}
        expiry_at = datetime.combine(date.fromisoformat(expiry), closes.get(underlying, time(15, 30)),
                                     tzinfo=upstox_history.IST)
        years = max((expiry_at - datetime.now(upstox_history.IST)).total_seconds() / (365 * 86400), 1 / (365 * 24 * 60))
        by_strike: dict[float, dict[str, Any]] = {}
        for contract in listed:
            quote = quotes.get(contract["key"])
            if not quote:
                continue
            view = live.quote_view(live.from_upstox(quote))
            depth = quote.get("depth") or {}
            side_key = "ce" if contract["type"] == "CE" else "pe"
            by_strike.setdefault(contract["strike"], {"strike": contract["strike"], "ce": None, "pe": None})[side_key] = {
                "ltp": view["last"], "change": view["change"], "oi": _num(quote.get("oi")), "oi_change": None,
                "volume": _num(quote.get("volume")), "key": contract["key"],
                "iv": upstox_history.implied_vol(contract["type"], view["last"], spot, contract["strike"], years)
                if spot and view["last"] else None,
                "delta": None, "theta": None, "gamma": None, "vega": None,
                "bid": _num(((depth.get("buy") or [{}])[0] or {}).get("price")),
                "ask": _num(((depth.get("sell") or [{}])[0] or {}).get("price")),
            }
        return {"spot": spot, "rows": sorted(by_strike.values(), key=lambda row: row["strike"])}

    return await live.cache.get(f"upchain|{underlying}|{expiry}", CHAIN_TTL, produce)


async def _with_keys(rows: list[dict[str, Any]], underlying: str, expiry: str) -> None:
    """Each option's Upstox instrument key where the chain lacks it (Dhan's): its live ticks on the page."""
    if not upstox_client.configured() or not any(
            side and not side.get("key") for row in rows for side in (row.get("ce"), row.get("pe"))):
        return
    from backend.market_data import upstox_history

    try:
        listed = (await upstox_history.contracts()).get(underlying) or []
    except Exception:  # noqa: BLE001 - the chain is shown without ticks then
        return
    by = {(float(c["strike"]), c["type"]): c["key"] for c in listed if c.get("expiry") == expiry}
    for row in rows:
        for side, kind in (("ce", "CE"), ("pe", "PE")):
            data = row.get(side)
            if data and not data.get("key") and (key := by.get((float(row["strike"]), kind))):
                row[side] = {**data, "key": key}


async def live_chain(underlying: str, expiry: str) -> dict[str, Any]:
    """One expiry's chain with its analysis: Dhan's, or Upstox's when Dhan is not there."""
    chain = None
    source = "Dhan, live"
    if _use_dhan():
        try:
            chain = await _dhan_chain(underlying, expiry)
        except DhanError:
            if not upstox_client.configured():
                raise
            live.note_dhan_failure()
    if chain is None:
        if not upstox_client.configured():
            raise DhanNotConfigured("neither DHAN_ACCESS_TOKEN nor UPSTOX_ANALYTICS_TOKEN is set in .env")
        chain = await _upstox_chain(underlying, expiry)
        source = "Upstox, live"
    rows = [dict(row) for row in chain["rows"]]
    await _with_keys(rows, underlying, expiry)
    lot = (await instruments()).lot_size(underlying)
    return {
        "underlying": underlying,
        "expiry": expiry,
        "spot": chain["spot"],
        "lot_size": lot,
        "rows": rows,
        "analysis": analyse_chain(chain["spot"], rows),
        "source": source,
    }


__all__ = ["UNDERLYINGS", "analyse_chain", "buildup", "expiries", "live_chain", "max_pain", "parse_chain",
           "parse_upstox_chain"]
