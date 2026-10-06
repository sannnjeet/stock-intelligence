"""Dhan's instrument list: which Dhan security id is which stock or index.

Dhan identifies everything by its own ``SECURITY_ID``. The detailed list is a
public 35 MB CSV (no login needed); it is downloaded at most once a day and
cut down to what this system uses - NSE stocks (matched to our securities by
ISIN), NSE and BSE indices, each index's option lot size, and MCX commodity
futures (every listed month) - kept as a small JSON file in ``data/dhan/``.
"""

from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from backend.config import paths
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
CACHE_DIR = paths.DATA_DIR / "dhan"
CACHE_FILE = CACHE_DIR / "instruments.json"
MAX_AGE_SECONDS = 20 * 3600

#: The indices the dashboard follows, with Dhan's id and segment.
#: ``fno_segment`` is where their options trade (for expired-options history);
#: ``upstox`` is the index's Upstox instrument key (live quotes without Dhan).
INDICES: dict[str, dict[str, Any]] = {
    "NIFTY": {"id": 13, "segment": "IDX_I", "name": "NIFTY 50", "fno_segment": "NSE_FNO",
              "upstox": "NSE_INDEX|Nifty 50"},
    "BANKNIFTY": {"id": 25, "segment": "IDX_I", "name": "NIFTY BANK", "fno_segment": "NSE_FNO",
                  "upstox": "NSE_INDEX|Nifty Bank"},
    "FINNIFTY": {"id": 27, "segment": "IDX_I", "name": "NIFTY FIN SERVICE", "fno_segment": "NSE_FNO",
                 "upstox": "NSE_INDEX|Nifty Fin Service"},
    "MIDCPNIFTY": {"id": 442, "segment": "IDX_I", "name": "NIFTY MIDCAP SELECT", "fno_segment": "NSE_FNO",
                   "upstox": "NSE_INDEX|NIFTY MID SELECT"},
    "SENSEX": {"id": 51, "segment": "IDX_I", "name": "SENSEX", "fno_segment": "BSE_FNO",
               "upstox": "BSE_INDEX|SENSEX"},
    "BANKEX": {"id": 69, "segment": "IDX_I", "name": "BANKEX", "fno_segment": "BSE_FNO",
               "upstox": "BSE_INDEX|BANKEX"},
    "INDIAVIX": {"id": 21, "segment": "IDX_I", "name": "INDIA VIX", "fno_segment": None,
                 "upstox": "NSE_INDEX|India VIX"},
}

#: Lot sizes if the list cannot be read (as published in late 2026).
FALLBACK_LOTS = {"NIFTY": 65, "BANKNIFTY": 30, "FINNIFTY": 60, "MIDCPNIFTY": 120, "SENSEX": 20, "BANKEX": 30}


@dataclass(slots=True)
class Instruments:
    #: NSE symbol -> Dhan security id (equities)
    by_symbol: dict[str, int] = field(default_factory=dict)
    #: ISIN -> Dhan security id (NSE equities)
    by_isin: dict[str, int] = field(default_factory=dict)
    #: index key -> nearest option lot size
    lots: dict[str, int] = field(default_factory=dict)
    #: MCX commodity -> its futures contracts: [{"id", "expiry", "name"}], nearest first
    commodities: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: NSE symbol -> name, for the stocks (EQ, BE series) and ETFs a backtest can pick
    names: dict[str, str] = field(default_factory=dict)
    #: NSE symbols that are ETFs
    etfs: list[str] = field(default_factory=list)
    fetched_at: float = 0.0

    def equity_id(self, symbol: str | None = None, isin: str | None = None) -> int | None:
        if isin and isin in self.by_isin:
            return self.by_isin[isin]
        if symbol:
            return self.by_symbol.get(symbol.upper())
        return None

    def lot_size(self, underlying: str) -> int:
        return int(self.lots.get(underlying) or FALLBACK_LOTS.get(underlying) or 1)


def parse_master(text: str) -> Instruments:
    out = Instruments(fetched_at=time.time())
    nearest: dict[str, tuple[str, int]] = {}
    for row in csv.DictReader(io.StringIO(text)):
        exchange, segment, instrument = row.get("EXCH_ID"), row.get("SEGMENT"), row.get("INSTRUMENT")
        if exchange == "NSE" and segment == "E" and instrument == "EQUITY":
            try:
                security_id = int(row["SECURITY_ID"])
            except (KeyError, ValueError):
                continue
            symbol = (row.get("UNDERLYING_SYMBOL") or "").upper()
            # Prefer the regular EQ series when a symbol trades in several.
            if symbol and (symbol not in out.by_symbol or row.get("SERIES") == "EQ"):
                out.by_symbol[symbol] = security_id
            if row.get("ISIN") and (row["ISIN"] not in out.by_isin or row.get("SERIES") == "EQ"):
                out.by_isin[row["ISIN"]] = security_id
            kind, series = row.get("INSTRUMENT_TYPE"), row.get("SERIES")
            if symbol and ((kind == "ES" and series in {"EQ", "BE"}) or kind == "ETF"):
                out.names.setdefault(symbol, (row.get("DISPLAY_NAME") or row.get("SYMBOL_NAME") or symbol).strip())
                if kind == "ETF" and symbol not in out.etfs:
                    out.etfs.append(symbol)
        elif exchange == "MCX" and instrument == "FUTCOM":
            try:
                security_id = int(row["SECURITY_ID"])
            except (KeyError, ValueError):
                continue
            commodity = (row.get("UNDERLYING_SYMBOL") or "").upper()
            if commodity and row.get("SM_EXPIRY_DATE"):
                out.commodities.setdefault(commodity, []).append({
                    "id": security_id,
                    "expiry": row["SM_EXPIRY_DATE"][:10],
                    "name": row.get("DISPLAY_NAME") or row.get("SYMBOL_NAME") or commodity,
                })
        elif instrument == "OPTIDX":
            underlying = (row.get("UNDERLYING_SYMBOL") or "").upper()
            if underlying in FALLBACK_LOTS:
                expiry = row.get("SM_EXPIRY_DATE") or "9999"
                try:
                    lot = int(float(row.get("LOT_SIZE") or 0))
                except ValueError:
                    continue
                if lot and (underlying not in nearest or expiry < nearest[underlying][0]):
                    nearest[underlying] = (expiry, lot)
    out.lots = {key: lot for key, (_, lot) in nearest.items()}
    for contracts in out.commodities.values():
        contracts.sort(key=lambda c: c["expiry"])
    out.etfs.sort()
    return out


def _save(instruments: Instruments) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(
        json.dumps(
            {
                "fetched_at": instruments.fetched_at,
                "by_symbol": instruments.by_symbol,
                "by_isin": instruments.by_isin,
                "lots": instruments.lots,
                "commodities": instruments.commodities,
                "names": instruments.names,
                "etfs": instruments.etfs,
            }
        ),
        encoding="utf-8",
    )


def _load_cache() -> Instruments | None:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return Instruments(
        by_symbol={k: int(v) for k, v in data.get("by_symbol", {}).items()},
        by_isin={k: int(v) for k, v in data.get("by_isin", {}).items()},
        lots={k: int(v) for k, v in data.get("lots", {}).items()},
        commodities=data.get("commodities") or {},
        names=data.get("names") or {},
        etfs=data.get("etfs") or [],
        # A copy saved before commodities and ETFs were kept is refreshed at once.
        fetched_at=float(data.get("fetched_at") or 0) if "etfs" in data else 0.0,
    )


_current: Instruments | None = None


async def instruments(*, transport: httpx.AsyncBaseTransport | None = None) -> Instruments:
    """The instrument map, refreshed from Dhan's list at most once a day.

    A failed download keeps the last good copy: an old id map is far better
    than none (ids of listed stocks do not change).
    """
    global _current
    if _current is None:
        _current = _load_cache()
    if _current is not None and time.time() - _current.fetched_at < MAX_AGE_SECONDS:
        return _current
    try:
        async with httpx.AsyncClient(timeout=120, transport=transport) as client:
            response = await client.get(
                MASTER_URL, headers={"User-Agent": "StockIntelligence/0.1 (personal research tool; +local)"}
            )
            response.raise_for_status()
        fresh = parse_master(response.content.decode("utf-8", errors="replace"))
        if fresh.by_symbol:
            _current = fresh
            _save(fresh)
            logger.info(
                "dhan instruments: %d NSE stocks, lots %s", len(fresh.by_symbol), fresh.lots
            )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("dhan instruments: could not refresh the list (%s)", type(exc).__name__)
    return _current or Instruments(lots=dict(FALLBACK_LOTS))


def reset_cache() -> None:
    """Forget the in-memory copy (tests)."""
    global _current
    _current = None


__all__ = ["INDICES", "Instruments", "instruments", "parse_master", "FALLBACK_LOTS"]
