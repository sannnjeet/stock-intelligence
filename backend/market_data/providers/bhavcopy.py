"""NSE's own end-of-day file, as a market-data provider.

**This is not a live feed and never claims to be.** Its capabilities declare
`delay_seconds` of a full day, so every quote it returns is labelled DELAYED
and the dashboard says so.

Why it exists anyway: the spec rules out scraping exchange websites for live
data (section 19), and on checking, every candidate free quote API is refused
by this project's own robots.txt-respecting fetcher - Yahoo and Stooq disallow
it, Alpha Vantage answers with an anti-bot interstitial. So there is no free
polled *live* route that can be taken without breaking the no-bypass rules.

What NSE does publish for download, from the same host this project already
uses for the security master, is ``sec_bhavdata_full_DDMMYYYY.csv``:

    SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE,
    LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS,
    NO_OF_TRADES, DELIV_QTY, DELIV_PER

That is exactly the baseline the movement scanner needs - previous close, the
day's range, traded volume for a volume baseline, and delivery percentage - and
it is free, official and robots-permitted. Live intraday quotes still require
the broker adapter, which is what the spec intends.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from backend.market_data.base import (
    Bar,
    MarketDataProvider,
    ProviderCapabilities,
    Quote,
)
from backend.sources.http import HttpFetcher
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, now_utc, to_utc

logger = get_logger(__name__)

BASE_URL = "https://nsearchives.nseindia.com/products/content/"

#: Columns the file must have, or it is not the file we think it is.
REQUIRED_COLUMNS = ("SYMBOL", "SERIES", "PREV_CLOSE", "CLOSE_PRICE", "TTL_TRD_QNTY")

#: NSE publishes the day's file after the session closes. Asking earlier gets a
#: 404, which is expected rather than an error worth alarming about.
PUBLISHED_AFTER = time(18, 30)

#: Equity series worth loading. The file also carries debt and ETF series.
EQUITY_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST"})


@dataclass(slots=True)
class DailyRow:
    """One security's end-of-day record, as NSE states it."""

    symbol: str
    series: str
    trading_date: date
    prev_close: float | None
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    last_price: float | None
    avg_price: float | None
    volume: int | None
    trades: int | None
    delivery_qty: int | None
    delivery_pct: float | None

    def to_quote(self, provider: str, as_of: datetime) -> Quote:
        return Quote(
            symbol=self.symbol,
            last_price=self.close if self.close is not None else self.last_price,
            as_of=as_of,
            provider=provider,
            # Always true for this provider: it is yesterday's close, not a
            # live price, and must never be presented as one.
            delayed=True,
            prev_close=self.prev_close,
            open=self.open,
            high=self.high,
            low=self.low,
            volume=self.volume,
            average_price=self.avg_price,
            exchange="NSE",
            raw={"series": self.series, "delivery_pct": self.delivery_pct},
        )


def _to_float(value: str | None) -> float | None:
    text = (value or "").strip()
    if not text or text in {"-", "NA"}:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _to_int(value: str | None) -> int | None:
    number = _to_float(value)
    return int(number) if number is not None else None


def _file_date(value: str | None) -> date | None:
    """The trading date a row states for itself, e.g. " 25-Sep-2026"."""
    text = (value or "").strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


class NseBhavcopyProvider(MarketDataProvider):
    """End-of-day NSE data. Free, official, and explicitly delayed."""

    name = "nse_bhavcopy"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")
        self._cache: dict[date, dict[str, DailyRow]] = {}

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_quotes=True,
            supports_intraday=False,
            supports_streaming=False,
            supports_historical_daily=True,
            max_streaming_symbols=None,
            # A full trading day. This is what makes every quote DELAYED.
            delay_seconds=24 * 3600,
            covers_nse=True,
            covers_bse=False,
            limitations=[
                "END-OF-DAY ONLY - this is NSE's published daily file, not a live feed",
                "no intraday bars, so movement windows cannot be evaluated from it",
                "NSE only; BSE publishes no equivalent file to a plain request",
                "the day's file appears after about 18:30 IST",
            ],
        )

    def is_configured(self) -> bool:
        """Always: it needs no credentials, only network access."""
        return True

    # --- fetching -----------------------------------------------------------

    def url_for(self, day: date) -> str:
        return f"{BASE_URL}sec_bhavdata_full_{day:%d%m%Y}.csv"

    async def _get(self, url: str) -> str:
        fetcher = self.fetcher
        owns = fetcher is None
        if fetcher is None:
            fetcher = HttpFetcher()
        try:
            response = await fetcher.get(
                url, source_name=self.name, raw_suffix="csv", store_raw=False
            )
            return response.text or ""
        finally:
            if owns:
                await fetcher.close()

    async def load_day(self, day: date, *, use_cache: bool = True) -> dict[str, DailyRow]:
        """Every equity's record for ``day``, keyed by symbol.

        An empty result means NSE has not published that day's file - a
        holiday, a weekend, or simply too early in the evening. That is
        reported as "no data for this date", never as zero volume.
        """
        if use_cache and day in self._cache:
            return self._cache[day]

        try:
            text = await self._get(self.url_for(day))
        except Exception as exc:
            self._note_failure(f"{type(exc).__name__}: {exc}")
            logger.info(
                "no NSE end-of-day file for %s yet (%s); it is published after "
                "about %s IST on a trading day",
                day, exc, PUBLISHED_AFTER.strftime("%H:%M"),
            )
            return {}

        rows = self._parse(text, day)
        if rows:
            self._note_success()
            self._cache[day] = rows
        return rows

    def _parse(self, text: str, day: date) -> dict[str, DailyRow]:
        body = (text or "").strip()
        if not body or body.lstrip().lower().startswith(("<!doctype", "<html")):
            self._note_failure("NSE returned a web page instead of the CSV")
            return {}

        reader = csv.DictReader(io.StringIO(body))
        out: dict[str, DailyRow] = {}
        for raw in reader:
            # NSE pads this file's headers with spaces.
            row = {(k or "").strip().upper(): (v or "").strip() for k, v in raw.items() if k}
            if not out and any(column not in row for column in REQUIRED_COLUMNS):
                self._note_failure(
                    f"end-of-day file is missing expected columns; got {sorted(row)[:8]}"
                )
                return {}
            if not out:
                # The file states its own trading date. Asked for a holiday,
                # NSE has served the previous session's file, which was then
                # stored under the holiday's date - a whole fake session.
                stated = _file_date(row.get("DATE1"))
                if stated is not None and stated != day:
                    logger.warning(
                        "NSE's end-of-day file requested for %s is dated %s; not "
                        "stored (there was probably no session on %s)",
                        day, stated, day,
                    )
                    return {}

            symbol = row.get("SYMBOL", "").upper()
            series = row.get("SERIES", "").upper()
            if not symbol or series not in EQUITY_SERIES:
                continue

            out[symbol] = DailyRow(
                symbol=symbol,
                series=series,
                trading_date=day,
                prev_close=_to_float(row.get("PREV_CLOSE")),
                open=_to_float(row.get("OPEN_PRICE")),
                high=_to_float(row.get("HIGH_PRICE")),
                low=_to_float(row.get("LOW_PRICE")),
                close=_to_float(row.get("CLOSE_PRICE")),
                last_price=_to_float(row.get("LAST_PRICE")),
                avg_price=_to_float(row.get("AVG_PRICE")),
                volume=_to_int(row.get("TTL_TRD_QNTY")),
                trades=_to_int(row.get("NO_OF_TRADES")),
                delivery_qty=_to_int(row.get("DELIV_QTY")),
                delivery_pct=_to_float(row.get("DELIV_PER")),
            )
        return out

    async def latest_day(self, *, search_back_days: int = 7) -> tuple[date | None, dict[str, DailyRow]]:
        """The most recent published day, walking back from today.

        Walking back rather than assuming: a holiday, a weekend or an evening
        before publication all mean today's file does not exist, and none of
        them is an error.
        """
        today = now_utc().astimezone(IST).date()
        for offset in range(search_back_days + 1):
            day = today - timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            rows = await self.load_day(day)
            if rows:
                return day, rows
        return None, {}

    # --- provider interface -------------------------------------------------

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """End-of-day quotes. Symbols with no record are omitted."""
        day, rows = await self.latest_day()
        if not rows or day is None:
            return {}
        as_of = to_utc(datetime.combine(day, time(15, 30), tzinfo=IST))
        wanted = {s.strip().upper() for s in symbols}
        return {
            symbol: row.to_quote(self.name, as_of)
            for symbol, row in rows.items()
            if symbol in wanted
        }

    async def get_intraday(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        interval_seconds: int = 60,
    ) -> list[Bar]:
        """Not supported: this file has no intraday detail at all."""
        return []

    async def get_daily(self, symbol: str, start: date, end: date) -> list[Bar]:
        """Daily bars, one request per trading day in the range."""
        wanted = symbol.strip().upper()
        bars: list[Bar] = []
        day = start
        while day <= end:
            if day.weekday() < 5:
                rows = await self.load_day(day)
                row = rows.get(wanted)
                if row is not None:
                    bars.append(
                        Bar(
                            symbol=wanted,
                            ts=to_utc(datetime.combine(day, time(15, 30), tzinfo=IST)),
                            interval_seconds=24 * 3600,
                            open=row.open,
                            high=row.high,
                            low=row.low,
                            close=row.close,
                            volume=row.volume,
                            provider=self.name,
                            delayed=True,
                            vwap=row.avg_price,
                        )
                    )
            day += timedelta(days=1)
        return bars


__all__ = ["NseBhavcopyProvider", "DailyRow", "BASE_URL", "EQUITY_SERIES"]
