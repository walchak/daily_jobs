"""Everything fetched from Yahoo Finance: the US stock list, daily prices,
market status, fundamentals and options chains."""

from __future__ import annotations

import logging
import time
from collections import Counter
from datetime import date
from typing import Any, Callable

import pandas as pd
import yfinance as yf
from yfinance import EquityQuery

log = logging.getLogger(__name__)

# Same universe query as losers_filter's USA market.
US_REGION = "us"
US_EXCHANGES = ["NMS", "NGM", "NCM", "NYQ", "ASE"]  # Nasdaq (3 tiers), NYSE, NYSE American
US_EXCHANGES_LABEL = "NYSE, Nasdaq, NYSE American"
SCREENER_PAGE_SIZE = 250
SCREENER_MIN_AVG_VOLUME = 100  # shares a day; keeps out dead lines Yahoo still lists

# Reference for the latest session date and for the market's own move that day.
MARKET_SYMBOL = "SPY"

DOWNLOAD_CHUNK_SIZE = 400
REQUEST_DELAY_SECONDS = 0.2
RETRY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5


def with_retries(action: Callable[[], Any], what: str) -> Any:
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if attempt == RETRY_ATTEMPTS:
                raise
            log.warning("%s failed (attempt %d of %d): %s", what, attempt, RETRY_ATTEMPTS, exc)
            time.sleep(RETRY_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable")


def fetch_us_listings() -> list[dict]:
    """Every actively traded US stock listing on Yahoo's screener, one quote each.

    Price change and market cap are filtered locally rather than in the query,
    because Yahoo's screener leaves some major stocks out of queries on those
    fields (found while building losers_filter).
    """
    query = EquityQuery(
        "and",
        [
            EquityQuery("is-in", ["region", US_REGION]),
            EquityQuery("is-in", ["exchange", *US_EXCHANGES]),
            EquityQuery("gte", ["avgdailyvol3m", SCREENER_MIN_AVG_VOLUME]),
        ],
    )
    quotes: list[dict] = []
    while True:
        offset = len(quotes)
        result = with_retries(
            lambda: yf.screen(
                query,
                size=SCREENER_PAGE_SIZE,
                offset=offset,
                sortField="avgdailyvol3m",
                sortAsc=False,
            ),
            f"Screener page at offset {offset}",
        )
        page = result.get("quotes", [])
        quotes.extend(page)
        if not page or len(quotes) >= result.get("total", 0):
            break

    stocks = {q["symbol"]: q for q in quotes if q.get("quoteType") == "EQUITY" and q.get("symbol")}
    log.info("Screener returned %d US listings, %d of them stocks", len(quotes), len(stocks))
    return list(stocks.values())


def fetch_market_data(tickers: list[str], sessions: int) -> dict[str, pd.DataFrame]:
    """Dividend-adjusted daily bars covering at least the last `sessions` trading days."""
    # About 250 sessions a year, plus room for holidays, missing bars and the
    # partial day dropped while the market is open.
    start = (pd.Timestamp.now() - pd.Timedelta(days=int(sessions * 1.5) + 30)).strftime("%Y-%m-%d")
    log.info("Downloading %d tickers since %s", len(tickers), start)
    data: dict[str, pd.DataFrame] = {}
    for first in range(0, len(tickers), DOWNLOAD_CHUNK_SIZE):
        chunk = tickers[first : first + DOWNLOAD_CHUNK_SIZE]
        raw = with_retries(
            lambda: yf.download(
                tickers=chunk,
                start=start,
                interval="1d",
                group_by="ticker",
                threads=True,
                auto_adjust=True,
                progress=False,
            ),
            f"Price download for tickers {first + 1}-{first + len(chunk)}",
        )
        for t in chunk:
            try:
                df = raw[t].dropna(how="all")
            except KeyError:
                continue
            if df.empty or "Volume" not in df.columns:
                continue
            data[t] = df
    log.info("Got usable data for %d/%d tickers", len(data), len(tickers))
    return data


def us_market_open() -> bool:
    """True while the US regular session is trading, when today's bar is still partial.

    The scheduled task runs at 21:45 CET, 15 minutes before the US close, so
    without this check it compared a partial day's volume, missing the close
    and its auction, with full-day volumes.
    """
    info = with_retries(lambda: yf.Ticker(MARKET_SYMBOL).info, "US market status")
    return info.get("marketState") == "REGULAR"


def drop_session(data: dict[str, pd.DataFrame], session_date: date) -> dict[str, pd.DataFrame]:
    """Remove the bars from session_date onwards, leaving the previous complete session last."""
    trimmed = {t: df[df.index.date < session_date] for t, df in data.items()}
    return {t: df for t, df in trimmed.items() if not df.empty}


def latest_session(data: dict[str, pd.DataFrame]) -> date | None:
    """The most recent trading day: SPY's last bar, or the most common last bar if SPY is missing."""
    market = data.get(MARKET_SYMBOL)
    if market is not None and not market.empty:
        return market.index[-1].date()
    last_days = Counter(df.index[-1].date() for df in data.values() if not df.empty)
    return last_days.most_common(1)[0][0] if last_days else None


def market_change_pct(data: dict[str, pd.DataFrame], session_date: date | None) -> float | None:
    """SPY's move on the session, recorded in history.txt so moves can later be judged against the market."""
    market = data.get(MARKET_SYMBOL)
    if market is None or len(market) < 2 or market.index[-1].date() != session_date:
        return None
    prev_close, close = market["Close"].iloc[-2], market["Close"].iloc[-1]
    return round((close - prev_close) / prev_close * 100, 2)


def fetch_info(symbol: str) -> dict | None:
    """Yahoo's fundamentals for symbol, or None if they stay unavailable."""

    def fetch() -> dict:
        info = yf.Ticker(symbol).info
        if not info or not info.get("quoteType"):
            raise ValueError("empty response")
        return info

    try:
        return with_retries(fetch, f"Fundamentals for {symbol}")
    except Exception as exc:
        log.warning("Giving up on fundamentals for %s: %s", symbol, exc)
        return None


def fetch_options_snapshot(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Pulls the nearest-expiry options chain (calls + puts) for each ticker.

    Only meant to be called on the small list of tickers that already
    cleared the volume and company filters: one yfinance round-trip per
    ticker is fine for a handful of names, not for the full universe.

    Only the nearest expiry is used because that's where same-day positioning
    shows up fastest; further-out expiries dilute the "opened today" signal
    with pre-existing longer-dated positions.
    """
    snapshot: dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        try:
            tk = yf.Ticker(ticker)
            expiries = tk.options
            if not expiries:
                continue
            nearest_expiry = expiries[0]
            chain = tk.option_chain(nearest_expiry)

            calls = chain.calls.assign(Type="Call")
            puts = chain.puts.assign(Type="Put")
            combined = pd.concat([calls, puts], ignore_index=True)
            combined["Expiry"] = nearest_expiry
            snapshot[ticker] = combined
        except Exception:
            log.warning("Could not fetch option chain for %s", ticker)
    return snapshot
