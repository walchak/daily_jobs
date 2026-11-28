"""The scan itself: quote pre-filter, volume and price test, spread estimate,
company filters and options activity."""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from datetime import date
from typing import Iterable

import numpy as np
import pandas as pd

from market_data import MARKET_SYMBOL, REQUEST_DELAY_SECONDS, fetch_info
from settings import DEFAULTS, MARGIN_KINDS, num

log = logging.getLogger(__name__)

# The screener's daily change is unadjusted, while the scan itself uses
# dividend-adjusted closes. Pre-filtering with this much slack keeps an
# ex-dividend day from ruling a stock out before the real check runs.
PREFILTER_SLACK_PCT = 1.0
# Yahoo's suffixes for preferreds (BAC-PL, DCOM-P), units (KCA-UN), warrants and rights.
# Share classes such as BRK-B or MKC-V are common stock and do not match.
NON_COMMON_SUFFIX = re.compile(r"-(P[A-Z]{0,2}|U|UN|W|WS|WT|R|RI|RT)$")

# Sessions averaged in the spread estimate: one month, as in Corwin and Schultz (2012).
SPREAD_WINDOW_DAYS = 21

MARGIN_INFO_KEYS = {
    "gross": "grossMargins",
    "operating": "operatingMargins",
    "net": "profitMargins",
    "ebitda": "ebitdaMargins",
}


def first_failure(values: Iterable[tuple[str, float | None, dict]], exclude_when_missing: bool) -> str | None:
    """Return the name of the first filter failed, or None if they all pass."""
    for name, value, bounds in values:
        low, high = bounds["min"], bounds["max"]
        if low is None and high is None:
            continue
        if value is None:
            if exclude_when_missing:
                return name
            continue
        if (low is not None and value < low) or (high is not None and value > high):
            return name
    return None


def prefilter_candidates(
    quotes: list[dict], price_change_threshold: float | None, filters: dict
) -> tuple[list[str], dict[str, str], Counter]:
    """Cheap checks on the screener quote, so price history is only downloaded
    for stocks that can still qualify. Returns (tickers, name lookup, rejection counts).
    With price_change_threshold None the price check is skipped, for when the
    quote's change is from a session still in progress rather than the one scanned.
    """
    names: dict[str, str] = {}
    rejected: Counter = Counter()
    cap_bounds = filters["market_cap_millions"]
    for quote in quotes:
        symbol = quote["symbol"]
        change = num(quote.get("regularMarketChangePercent"))
        if (
            price_change_threshold is not None
            and change is not None
            and abs(change) > price_change_threshold + PREFILTER_SLACK_PCT
        ):
            rejected["price_moved"] += 1
            continue
        cap = num(quote.get("marketCap"))
        # Yahoo labels preferreds, baby bonds, depositary shares and leveraged
        # single-stock ETFs as stocks too. They come with no market cap in the
        # quote, so a missing cap means it is not a company's common stock.
        if cap is None or NON_COMMON_SUFFIX.search(symbol):
            rejected["not_common_stock"] += 1
            continue
        if first_failure([("market_cap_millions", cap / 1e6, cap_bounds)], False):
            rejected["market_cap_millions"] += 1
            continue
        names[symbol] = quote.get("longName") or quote.get("shortName") or symbol
    return sorted(names), names, rejected


def corwin_schultz_spread(df: pd.DataFrame, window: int = SPREAD_WINDOW_DAYS) -> float | None:
    """Bid-ask spread estimated from daily highs and lows, in % of the price
    (Corwin and Schultz, 2012). None without `window` + 1 clean bars.

    The quoted bid and ask read zero once the market closes, so the spread is
    estimated instead. A day's high-low range holds both volatility and the
    spread; over two days the volatility part doubles while the spread part
    does not, which separates them. Each pair of consecutive days gives one
    estimate, after shifting the second day's high and low by any overnight
    gap from the first day's close. Single estimates are noisy and can come
    out negative, so the last `window` are averaged and a negative average
    counts as 0. Zeroing each negative estimate before averaging, the paper's
    other variant, read 0.1% spreads as 0.5-0.9% in simulations, because the
    clipped noise grows with volatility. Below about 0.3% the estimate is
    mostly noise; it is meant to tell liquid stocks from illiquid ones.
    """
    bars = df[["High", "Low", "Close"]].dropna().iloc[-(window + 1):]
    if len(bars) < window + 1:
        return None
    high, low = bars["High"], bars["Low"]
    high_t, low_t, close_t = high.shift(1), low.shift(1), bars["Close"].shift(1)
    gap = (close_t - high).clip(lower=0) - (low - close_t).clip(lower=0)
    high_t1, low_t1 = high + gap, low + gap
    k = 3 - 2 * np.sqrt(2)
    with np.errstate(divide="ignore", invalid="ignore"):
        beta = np.log(high_t / low_t) ** 2 + np.log(high_t1 / low_t1) ** 2
        gamma = np.log(np.maximum(high_t, high_t1) / np.minimum(low_t, low_t1)) ** 2
        alpha = (np.sqrt(2 * beta) - np.sqrt(beta)) / k - np.sqrt(gamma / k)
        spreads = 2 * (np.exp(alpha) - 1) / (1 + np.exp(alpha))
    spreads = spreads.replace([np.inf, -np.inf], np.nan).dropna()
    return max(float(spreads.mean()), 0.0) * 100 if not spreads.empty else None


def find_volume_anomalies(
    data: dict[str, pd.DataFrame],
    vol_ratio_threshold: float = DEFAULTS["volume_ratio_threshold"],
    price_change_threshold: float = DEFAULTS["price_change_threshold_pct"],
    lookback: int = DEFAULTS["lookback_days"],
    session_date: date | None = None,
) -> pd.DataFrame:
    """Stocks whose session volume is at least vol_ratio_threshold times the
    median of the previous `lookback` sessions, with the price within
    price_change_threshold %. The median keeps old spikes (earnings days,
    index rebalances, option expiries) from inflating the baseline. Stocks
    with fewer than `lookback` sessions of history are skipped.
    """
    rows = []
    for ticker, df in data.items():
        if ticker == MARKET_SYMBOL or len(df) < lookback + 1:
            continue
        # A stock that didn't trade in the latest session would otherwise be
        # judged on an old day's bar.
        if session_date is not None and df.index[-1].date() != session_date:
            continue

        today = df.iloc[-1]
        history = df.iloc[-(lookback + 1):-1]

        median_volume = history["Volume"].median()
        if not median_volume > 0:  # also false for NaN
            continue

        today_volume = today["Volume"]
        today_close = today["Close"]
        if pd.isna(today_volume) or pd.isna(today_close):
            continue
        volume_ratio = today_volume / median_volume

        prev_close = history["Close"].iloc[-1]
        price_change_pct = (today_close - prev_close) / prev_close * 100

        if volume_ratio >= vol_ratio_threshold and abs(price_change_pct) <= price_change_threshold:
            # The stock's normal daily move: standard deviation of its daily %
            # changes over the same lookback window, ending the session before.
            daily_returns = df["Close"].pct_change(fill_method=None).iloc[-(lookback + 1):-1] * 100
            daily_move = daily_returns.std()
            spread = corwin_schultz_spread(df)
            rows.append(
                {
                    "Ticker": ticker,
                    "Date": df.index[-1].strftime("%Y-%m-%d"),
                    "Volume": int(today_volume),
                    "MedianVolume": int(median_volume),
                    "VolumeRatio": round(volume_ratio, 2),
                    "PriceChangePct": round(price_change_pct, 2),
                    "DailyMovePct": round(daily_move, 2) if pd.notna(daily_move) else None,
                    "SpreadPct": None if spread is None else round(spread, 3),
                    "Close": round(today_close, 2),
                }
            )

    result = pd.DataFrame(rows)
    if not result.empty:
        result = result.sort_values("VolumeRatio", ascending=False).reset_index(drop=True)
    return result


def apply_company_filters(
    df: pd.DataFrame, filters: dict, names: dict[str, str]
) -> tuple[pd.DataFrame, Counter]:
    """Fetches fundamentals for the stocks the volume scan flagged and keeps
    those passing filters.json. Also fills in Name/Sector/Industry and the
    market cap and P/E shown in the email. One yfinance request per stock,
    which is fine for the handful flagged, not for the whole universe.
    """
    rejected: Counter = Counter()
    if df.empty:
        return df, rejected

    exclude = filters["exclude_when_missing"]
    kept = []
    for _, row in df.iterrows():
        ticker = row["Ticker"]
        info = fetch_info(ticker)
        time.sleep(REQUEST_DELAY_SECONDS)
        if info is None and exclude:
            rejected["no_fundamentals"] += 1
            continue
        info = info or {}

        cap = num(info.get("marketCap"))
        cap_millions = cap / 1e6 if cap is not None else None
        pe = num(info.get("trailingPE"))
        values = [
            ("market_cap_millions", cap_millions, filters["market_cap_millions"]),
            ("pe", pe, filters["pe"]),
            ("ev_ebitda", num(info.get("enterpriseToEbitda")), filters["ev_ebitda"]),
        ]
        for kind in MARGIN_KINDS:
            fraction = num(info.get(MARGIN_INFO_KEYS[kind]))
            values.append((f"{kind}_margin", None if fraction is None else fraction * 100, filters["margins"][kind]))

        reason = first_failure(values, exclude)
        if reason:
            rejected[reason] += 1
            continue

        kept.append(
            {
                "Ticker": ticker,
                "Name": info.get("longName") or info.get("shortName") or names.get(ticker, ticker),
                "Sector": info.get("sector") or "N/A",
                "Industry": info.get("industry") or "N/A",
                "MarketCapMillions": None if cap_millions is None else round(cap_millions),
                "PE": None if pe is None else round(pe, 1),
                **{key: value for key, value in row.items() if key != "Ticker"},
            }
        )

    return pd.DataFrame(kept), rejected


def summarize_options_activity(
    snapshot: dict[str, pd.DataFrame],
    oi_ratio_threshold: float = DEFAULTS["options_oi_ratio_threshold"],
) -> pd.DataFrame:
    """Flags tickers where today's options volume is unusually large relative
    to standing open interest.

    yfinance (and public data generally) doesn't expose whether a trade
    opened or closed a position, so "volume / open interest" is the closest
    available proxy for "how much of today's activity looks new": a ratio
    near or above 1.0 means today's volume alone is comparable to (or bigger
    than) every contract left open from prior days. PutCallVolRatio is a
    simple directional skew on top of that (high = put-heavy/bearish tilt,
    low = call-heavy/bullish tilt).
    """
    rows = []
    for ticker, df in snapshot.items():
        calls = df[df["Type"] == "Call"]
        puts = df[df["Type"] == "Put"]

        call_volume = calls["volume"].fillna(0).sum()
        put_volume = puts["volume"].fillna(0).sum()
        call_oi = calls["openInterest"].fillna(0).sum()
        put_oi = puts["openInterest"].fillna(0).sum()

        call_oi_ratio = call_volume / call_oi if call_oi > 0 else 0.0
        put_oi_ratio = put_volume / put_oi if put_oi > 0 else 0.0
        put_call_vol_ratio = put_volume / call_volume if call_volume > 0 else None

        if call_oi_ratio >= oi_ratio_threshold or put_oi_ratio >= oi_ratio_threshold:
            rows.append(
                {
                    "Ticker": ticker,
                    "CallVolume": int(call_volume),
                    "PutVolume": int(put_volume),
                    "CallOI": int(call_oi),
                    "PutOI": int(put_oi),
                    "CallVolOIRatio": round(call_oi_ratio, 2),
                    "PutVolOIRatio": round(put_oi_ratio, 2),
                    "PutCallVolRatio": round(put_call_vol_ratio, 2) if put_call_vol_ratio is not None else None,
                }
            )

    result = pd.DataFrame(rows)
    if not result.empty:
        result["_maxRatio"] = result[["CallVolOIRatio", "PutVolOIRatio"]].max(axis=1)
        result = result.sort_values("_maxRatio", ascending=False).drop(columns="_maxRatio").reset_index(drop=True)
    return result
