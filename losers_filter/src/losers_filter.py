"""Nightly stock losers scanner for US and European markets.

Screens the latest session's decliners on Yahoo Finance, applies the filters in
config/config.json and emails every market's matches in one message. Setup and
config reference: README.md.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import math
import smtplib
import ssl
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote as url_quote

import yfinance as yf
from yfinance import EquityQuery

BASE_DIR = Path(__file__).resolve().parent.parent  # this file sits in src/
CONFIG_DIR = BASE_DIR / "config"
HISTORY_DIR = BASE_DIR / "history"
CONFIG_PATH = CONFIG_DIR / "config.json"
SECRETS_PATH = CONFIG_DIR / "secrets.json"
STATE_PATH = HISTORY_DIR / "state.json"
LOG_PATH = HISTORY_DIR / "losers_filter.log"
PREVIEW_PATH = HISTORY_DIR / "preview.html"
HISTORY_PATH = HISTORY_DIR / "history.txt"

SCREENER_PAGE_SIZE = 250
SCREENER_MIN_AVG_VOLUME = 100  # shares a day, keeps out the certificates and dead lines Yahoo lists as stocks
REQUEST_DELAY_SECONDS = 0.2
RETRY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5
SUMMARY_MAX_CHARS = 400

log = logging.getLogger("losers_filter")


class ConfigError(Exception):
    """config.json or secrets.json is unusable."""


# --- Value helpers -----------------------------------------------------------


def num(value: Any) -> float | None:
    """Return value as a finite float. Yahoo also sends None, 'Infinity' and NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def fraction_to_pct(value: Any) -> float | None:
    number = num(value)
    return None if number is None else number * 100


def fmt_text(value: Any) -> str:
    return "-" if value in (None, "") else str(value)


def fmt_number(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f}"


def fmt_int(value: float | None) -> str:
    return "-" if value is None else f"{value:,.0f}"


def fmt_pct(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f}%"


def fmt_multiple(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f}x"


CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}


def currency_prefix(code: str | None) -> str:
    return CURRENCY_SYMBOLS.get(code, f"{code} ") if code else ""


def fmt_price(value: float | None, prefix: str) -> str:
    if value is None:
        return "-"
    return f"{'-' if value < 0 else ''}{prefix}{abs(value):,.2f}"


def fmt_large_money(value: float | None, prefix: str) -> str:
    if value is None:
        return "-"
    sign = "-" if value < 0 else ""
    size = abs(value)
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if size >= limit:
            return f"{sign}{prefix}{size / limit:.2f}{suffix}"
    return f"{sign}{prefix}{size:,.0f}"


def format_session(day: date) -> str:
    return f"{day:%a} {day.day} {day:%b %Y}"


# --- Report columns ----------------------------------------------------------


@dataclass(frozen=True)
class Column:
    label: str
    get: Callable[[dict], Any]
    fmt: Callable[..., str]
    numeric: bool = True
    currency_key: str | None = None  # for money columns, the row key holding their currency


def _num(key: str) -> Callable[[dict], float | None]:
    return lambda data: num(data.get(key))


def _pct(key: str) -> Callable[[dict], float | None]:
    return lambda data: fraction_to_pct(data.get(key))


def _text(key: str) -> Callable[[dict], Any]:
    return lambda data: data.get(key) or None


def _relative_volume(data: dict) -> float | None:
    volume, average = num(data.get("regularMarketVolume")), num(data.get("averageDailyVolume3Month"))
    return volume / average if volume is not None and average else None


def _from_52w_high(data: dict) -> float | None:
    price, high = num(data.get("regularMarketPrice")), num(data.get("fiftyTwoWeekHigh"))
    return (price / high - 1) * 100 if price is not None and high else None


def _target_upside(data: dict) -> float | None:
    target, price = num(data.get("targetMeanPrice")), num(data.get("regularMarketPrice"))
    return (target / price - 1) * 100 if target is not None and price else None


def _exchange_date(timestamp: Any, offset_ms: Any) -> date | None:
    seconds = num(timestamp)
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds + (num(offset_ms) or 0) / 1000, tz=timezone.utc).date()


def _earnings_date(data: dict) -> str | None:
    day = _exchange_date(data.get("earningsTimestamp"), data.get("gmtOffSetMilliseconds"))
    return day.isoformat() if day else None


COLUMNS: dict[str, Column] = {
    "symbol": Column("Symbol", _text("symbol"), fmt_text, numeric=False),
    "name": Column("Name", lambda d: d.get("longName") or d.get("shortName"), fmt_text, numeric=False),
    "exchange": Column("Exchange", _text("fullExchangeName"), fmt_text, numeric=False),
    "sector": Column("Sector", _text("sector"), fmt_text, numeric=False),
    "industry": Column("Industry", _text("industry"), fmt_text, numeric=False),
    "country": Column("Country", _text("country"), fmt_text, numeric=False),
    "currency": Column("Currency", _text("currency"), fmt_text, numeric=False),
    "financial_currency": Column("Reports in", _text("financialCurrency"), fmt_text, numeric=False),
    "price": Column("Price", _num("regularMarketPrice"), fmt_price, currency_key="currency"),
    "change_pct": Column("Change", _num("regularMarketChangePercent"), fmt_pct),
    "change": Column("Change amt", _num("regularMarketChange"), fmt_price, currency_key="currency"),
    "prev_close": Column("Prev close", _num("regularMarketPreviousClose"), fmt_price, currency_key="currency"),
    "day_low": Column("Day low", _num("regularMarketDayLow"), fmt_price, currency_key="currency"),
    "day_high": Column("Day high", _num("regularMarketDayHigh"), fmt_price, currency_key="currency"),
    "volume": Column("Volume", _num("regularMarketVolume"), fmt_int),
    "avg_volume": Column("Avg volume", _num("averageDailyVolume3Month"), fmt_int),
    "relative_volume": Column("Rel vol", _relative_volume, fmt_multiple),
    "market_cap": Column("Mkt cap", _num("marketCap"), fmt_large_money, currency_key="currency"),
    "enterprise_value": Column("EV", _num("enterpriseValue"), fmt_large_money, currency_key="currency"),
    "pe": Column("P/E", _num("trailingPE"), fmt_number),
    "forward_pe": Column("Fwd P/E", _num("forwardPE"), fmt_number),
    "ev_ebitda": Column("EV/EBITDA", _num("enterpriseToEbitda"), fmt_number),
    "ev_revenue": Column("EV/Sales", _num("enterpriseToRevenue"), fmt_number),
    "price_to_book": Column("P/B", _num("priceToBook"), fmt_number),
    "price_to_sales": Column("P/S", _num("priceToSalesTrailing12Months"), fmt_number),
    "gross_margin": Column("Gross mgn", _pct("grossMargins"), fmt_pct),
    "operating_margin": Column("Op mgn", _pct("operatingMargins"), fmt_pct),
    "net_margin": Column("Net mgn", _pct("profitMargins"), fmt_pct),
    "ebitda_margin": Column("EBITDA mgn", _pct("ebitdaMargins"), fmt_pct),
    "roe": Column("ROE", _pct("returnOnEquity"), fmt_pct),
    "revenue_growth": Column("Rev growth", _pct("revenueGrowth"), fmt_pct),
    "debt_to_equity": Column("D/E %", _num("debtToEquity"), fmt_number),
    "free_cash_flow": Column("FCF", _num("freeCashflow"), fmt_large_money, currency_key="financial_currency"),
    "dividend_yield": Column("Div yield", _pct("trailingAnnualDividendYield"), fmt_pct),
    "short_pct_float": Column("Short % float", _pct("shortPercentOfFloat"), fmt_pct),
    "high_52w": Column("52w high", _num("fiftyTwoWeekHigh"), fmt_price, currency_key="currency"),
    "low_52w": Column("52w low", _num("fiftyTwoWeekLow"), fmt_price, currency_key="currency"),
    "from_52w_high": Column("From 52w high", _from_52w_high, fmt_pct),
    "analyst_rating": Column("Analysts", _text("averageAnalystRating"), fmt_text, numeric=False),
    "target_price": Column("Target", _num("targetMeanPrice"), fmt_price, currency_key="currency"),
    "target_upside": Column("Upside", _target_upside, fmt_pct),
    "earnings_date": Column("Earnings", _earnings_date, fmt_text, numeric=False),
}


# --- Configuration -----------------------------------------------------------

MARGIN_KINDS = ("gross", "operating", "net", "ebitda")


def check_keys(where: str, data: Any, expected: tuple[str, ...]) -> None:
    """Reject unknown keys, so a typo cannot silently switch a filter off."""
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a JSON object")
    unknown, missing = sorted(set(data) - set(expected)), sorted(set(expected) - set(data))
    problems = []
    if unknown:
        problems.append(f"unknown key(s) {unknown}")
    if missing:
        problems.append(f"missing key(s) {missing}")
    if problems:
        raise ConfigError(f"{where}: {', '.join(problems)}")


def check_bounds(where: str, bounds: Any) -> None:
    check_keys(where, bounds, ("min", "max"))
    for key, value in bounds.items():
        if value is not None and num(value) is None:
            raise ConfigError(f"{where}.{key} must be a number or null, got {value!r}")
    if bounds["min"] is not None and bounds["max"] is not None and bounds["min"] > bounds["max"]:
        raise ConfigError(f"{where}: min is greater than max")


def check_non_empty_list(where: str, value: Any) -> None:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where} must be a non-empty list")


def check_bool(where: str, value: Any) -> None:
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false")


def check_text(where: str, value: Any) -> None:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where} must be a non-empty string")


def check_column_names(names: list[str]) -> None:
    unknown = [name for name in names if name not in COLUMNS]
    if unknown:
        raise ConfigError(f"unknown report column(s) {unknown}. Valid columns: {sorted(COLUMNS)}")


def validate_universe(where: str, universe: Any) -> None:
    check_keys(
        where,
        universe,
        ("regions", "exchanges", "reference_symbols", "company_countries", "one_listing_per_company", "filter_currency"),
    )
    for name in ("regions", "exchanges", "reference_symbols"):
        check_non_empty_list(f"{where}.{name}", universe[name])
    if not isinstance(universe["company_countries"], list):
        raise ConfigError(f"{where}.company_countries must be a list of countries, empty for no restriction")
    check_bool(f"{where}.one_listing_per_company", universe["one_listing_per_company"])
    check_text(f"{where}.filter_currency", universe["filter_currency"])


def validate_filters(where: str, filters: Any) -> None:
    check_keys(
        where,
        filters,
        ("down_pct", "market_cap_millions", "margins", "pe", "ev_ebitda", "exclude_when_missing"),
    )
    for name in ("down_pct", "market_cap_millions", "pe", "ev_ebitda"):
        check_bounds(f"{where}.{name}", filters[name])
    if filters["down_pct"]["min"] is None or filters["down_pct"]["min"] < 0:
        raise ConfigError(f"{where}.down_pct.min must be a number of 0 or more")
    check_keys(f"{where}.margins", filters["margins"], MARGIN_KINDS)
    for kind in MARGIN_KINDS:
        check_bounds(f"{where}.margins.{kind}", filters["margins"][kind])
    check_bool(f"{where}.exclude_when_missing", filters["exclude_when_missing"])


def validate_market(where: str, market: Any) -> None:
    check_keys(where, market, ("title", "universe", "filters", "columns"))
    check_text(f"{where}.title", market["title"])
    validate_universe(f"{where}.universe", market["universe"])
    validate_filters(f"{where}.filters", market["filters"])
    check_non_empty_list(f"{where}.columns", market["columns"])
    check_column_names(market["columns"])


def validate_report(report: Any) -> None:
    check_keys(
        "report",
        report,
        (
            "subject",
            "sort_by",
            "sort_order",
            "max_rows",
            "include_business_summary",
            "include_criteria",
            "send_when_empty",
        ),
    )
    check_column_names([report["sort_by"]])
    if report["sort_order"] not in ("asc", "desc"):
        raise ConfigError('report.sort_order must be "asc" or "desc"')
    max_rows = report["max_rows"]
    if max_rows is not None and (not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 1):
        raise ConfigError("report.max_rows must be a positive whole number or null")
    for name in ("include_business_summary", "include_criteria", "send_when_empty"):
        check_bool(f"report.{name}", report[name])
    try:
        report["subject"].format(date="", count=0, scanned=0)
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        raise ConfigError(
            f"report.subject is invalid ({exc!r}). Allowed placeholders: {{date}}, {{count}}, {{scanned}}"
        ) from exc


def validate_email(email: Any) -> None:
    check_keys("email", email, ("smtp_host", "smtp_port", "security", "username", "from", "to"))
    if email["security"] not in ("starttls", "ssl"):
        raise ConfigError('email.security must be "starttls" or "ssl"')
    if not isinstance(email["to"], list) or not email["to"]:
        raise ConfigError("email.to must be a non-empty list of addresses")


def validate_config(config: Any) -> None:
    check_keys("config", config, ("markets", "report", "email"))
    check_non_empty_list("markets", config["markets"])
    for index, market in enumerate(config["markets"]):
        validate_market(f"markets[{index}]", market)
    validate_report(config["report"])
    validate_email(config["email"])


def load_config(path: Path) -> dict:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    validate_config(config)
    return config


def load_password() -> str:
    try:
        secrets = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read {SECRETS_PATH}: {exc}") from exc
    password = secrets.get("smtp_password") if isinstance(secrets, dict) else None
    if not password:
        raise ConfigError(f"No SMTP password: fill in smtp_password in {SECRETS_PATH}")
    return password


# --- Data fetching -----------------------------------------------------------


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


def market_status(symbols: list[str]) -> tuple[date, bool]:
    """Return the latest session date across the symbols, and whether any of their markets is open."""

    def fetch(symbol: str) -> tuple[date, str]:
        info = yf.Ticker(symbol).info
        session = _exchange_date(info.get("regularMarketTime"), info.get("gmtOffSetMilliseconds"))
        state = info.get("marketState")
        if session is None or not state:
            raise ValueError(f"Yahoo returned no market time for {symbol}")
        return session, state

    statuses = [with_retries(lambda: fetch(symbol), f"Market status for {symbol}") for symbol in symbols]
    return max(day for day, _ in statuses), any(state == "REGULAR" for _, state in statuses)


def fx_rates(currencies: set[str], target: str) -> dict[str, float]:
    """Return the rate converting each currency into the target. A currency with no rate is left out."""

    def fetch(currency: str) -> float:
        rate = num(yf.Ticker(f"{currency}{target}=X").info.get("regularMarketPrice"))
        if not rate:
            raise ValueError(f"Yahoo returned no rate for {currency}{target}")
        return rate

    rates = {target: 1.0}
    for currency in sorted(currencies - {target}):
        try:
            rates[currency] = with_retries(lambda: fetch(currency), f"FX rate {currency}{target}")
        except Exception as exc:
            log.warning("No %s to %s rate, stocks in %s cannot be evaluated: %s", currency, target, currency, exc)
    return rates


def fetch_listings(market: dict) -> list[dict]:
    """Return every actively traded listing in the market.

    The drop and market cap filters run locally, because Yahoo's screener leaves some
    major stocks out of any query on those two fields, Allianz among them.
    """
    universe = market["universe"]
    query = EquityQuery(
        "and",
        [
            EquityQuery("is-in", ["region", *universe["regions"]]),
            EquityQuery("is-in", ["exchange", *universe["exchanges"]]),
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
            return quotes


def fetch_info(symbol: str) -> dict | None:
    """Return Yahoo's fundamentals for symbol, or None if it stays unavailable."""

    def fetch() -> dict:
        info = yf.Ticker(symbol).info
        if not info or not info.get("quoteType"):
            raise ValueError("empty response")
        return info

    try:
        return with_retries(fetch, f"Fundamentals for {symbol}")
    except Exception as exc:
        log.warning("Giving up on %s: %s", symbol, exc)
        return None


# --- Filtering ---------------------------------------------------------------

PENCE_PRICE_FIELDS = (
    "regularMarketPrice",
    "regularMarketChange",
    "regularMarketPreviousClose",
    "regularMarketDayLow",
    "regularMarketDayHigh",
    "fiftyTwoWeekHigh",
    "fiftyTwoWeekLow",
    "targetMeanPrice",
)


def build_row(quote: dict, info: dict) -> dict:
    merged = {**info, **{key: value for key, value in quote.items() if value is not None}}
    if merged.get("currency") == "GBp":  # London quotes prices in pence but market cap in pounds
        for key in PENCE_PRICE_FIELDS:
            value = num(merged.get(key))
            if value is not None:
                merged[key] = value / 100
        merged["currency"] = "GBP"
    row = {name: column.get(merged) for name, column in COLUMNS.items()}
    row["business_summary"] = merged.get("longBusinessSummary")
    return row


FilterValues = Iterable[tuple[str, "float | None", dict]]


def market_cap_values(
    row: dict, filters: dict, rates: dict[str, float]
) -> Iterator[tuple[str, float | None, dict]]:
    market_cap, rate = row["market_cap"], rates.get(row["currency"])
    cap_millions = None if market_cap is None or rate is None else market_cap * rate / 1e6
    yield "market_cap_millions", cap_millions, filters["market_cap_millions"]


def fundamental_filter_values(row: dict, filters: dict) -> Iterator[tuple[str, float | None, dict]]:
    yield "pe", row["pe"], filters["pe"]
    yield "ev_ebitda", row["ev_ebitda"], filters["ev_ebitda"]
    for kind in MARGIN_KINDS:
        yield f"{kind}_margin", row[f"{kind}_margin"], filters["margins"][kind]


def first_failure(values: FilterValues, exclude_when_missing: bool) -> str | None:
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


def is_decliner(quote: dict, filters: dict) -> bool:
    row = build_row(quote, {})
    drop = None if row["change_pct"] is None else -row["change_pct"]
    return quote.get("quoteType") == "EQUITY" and first_failure([("down_pct", drop, filters["down_pct"])], True) is None


def company_key(row: dict) -> str:
    return (row["name"] or row["symbol"]).casefold()


def traded_value(row: dict, rates: dict[str, float]) -> float:
    return (row["avg_volume"] or 0) * (row["price"] or 0) * rates.get(row["currency"], 0)


def primary_symbols(listings: list[dict], rates: dict[str, float]) -> dict[str, str]:
    """Map each company to the symbol of its most-traded listing."""
    best: dict[str, tuple[float, str]] = {}
    for quote in listings:
        row = build_row(quote, {})
        key, value = company_key(row), traded_value(row, rates)
        if key not in best or value > best[key][0]:
            best[key] = (value, row["symbol"])
    return {key: symbol for key, (_, symbol) in best.items()}


def quote_rejection(
    quote: dict, filters: dict, session: date, rates: dict[str, float], primary: dict[str, str]
) -> str | None:
    """Check what the screener quote already tells us, before spending a fundamentals request."""
    day = _exchange_date(quote.get("regularMarketTime"), quote.get("gmtOffSetMilliseconds"))
    if day is not None and day != session:  # did not trade in the latest session, its change is old
        return "stale_quote"
    row = build_row(quote, {})
    if primary.get(company_key(row), row["symbol"]) != row["symbol"]:
        return "secondary_listing"
    # A market cap missing from the quote is rechecked once the fundamentals are in.
    return first_failure(market_cap_values(row, filters, rates), exclude_when_missing=False)


def is_foreign_company(row: dict, universe: dict) -> bool:
    """True for a listing not confirmed as a company from the market's accepted countries.

    No country on Yahoo counts as not confirmed, which also keeps leveraged trackers out.
    """
    allowed = universe["company_countries"]
    return bool(allowed) and row["country"] not in allowed


def evaluate(listings: list[dict], market: dict, session: date) -> tuple[list[dict], list[str], int]:
    """Return (rows passing the filters, symbols that could not be evaluated, stocks considered)."""
    filters, universe = market["filters"], market["universe"]
    quotes = [quote for quote in listings if is_decliner(quote, filters)]
    one_listing = universe["one_listing_per_company"]
    priced = listings if one_listing and quotes else quotes
    rates = fx_rates({build_row(quote, {})["currency"] for quote in priced} - {None}, universe["filter_currency"])
    primary = primary_symbols(listings, rates) if one_listing else {}

    matches: list[dict] = []
    skipped: list[str] = []
    rejected: Counter[str] = Counter()
    considered = requested = 0
    for quote in quotes:
        symbol = quote["symbol"]
        reason = quote_rejection(quote, filters, session, rates, primary)
        if reason:
            rejected[reason] += 1
            continue
        requested += 1
        info = fetch_info(symbol)
        time.sleep(REQUEST_DELAY_SECONDS)
        if info is None:
            skipped.append(symbol)
            continue
        row = build_row(quote, info)
        if row["currency"] not in rates:
            skipped.append(symbol)
            continue
        if is_foreign_company(row, universe):
            rejected["company_country"] += 1
            continue
        reason = first_failure(market_cap_values(row, filters, rates), filters["exclude_when_missing"])
        if reason:
            rejected[reason] += 1
            continue
        considered += 1
        reason = first_failure(fundamental_filter_values(row, filters), filters["exclude_when_missing"])
        if reason:
            rejected[reason] += 1
        else:
            matches.append(row)
    if requested and len(skipped) == requested:
        raise RuntimeError(f"Yahoo returned no fundamentals for any of the {requested} candidates")
    log.info(
        "%s: %d listings, %d decliners, %d matched, %d skipped, rejected by %s",
        market["title"],
        len(listings),
        len(quotes),
        len(matches),
        len(skipped),
        dict(rejected.most_common()),
    )
    return matches, skipped, considered


def sort_rows(rows: list[dict], report: dict) -> list[dict]:
    key = report["sort_by"]
    present = [row for row in rows if row[key] is not None]
    present.sort(key=lambda row: row[key], reverse=report["sort_order"] == "desc")
    return present + [row for row in rows if row[key] is None]


# --- Report rendering --------------------------------------------------------

# Plain look, shared with volume_scanner: white page, Times New Roman, a rule
# under each section title and thin gray lines between rows.
FONT = "'Times New Roman',Times,serif"
TEXT, SECONDARY, TERTIARY = "#1d1d1f", "#6e6e73", "#86868b"
BLUE, RED = "#0071e3", "#d70015"
HAIRLINE = "#e3e3e3"
CELL = f"padding:10px 12px;border-top:1px solid {HAIRLINE};font-size:14px;color:{TEXT};"
NUM = "text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;"
# Finviz covers only US listings, so other markets link to Yahoo.
FINVIZ_EXCHANGES = {"NMS", "NGM", "NCM", "NYQ", "ASE"}


@dataclass
class Section:
    """One market's block in the email."""

    title: str
    intro: str
    columns: list[str]
    rows: list[dict]
    notes: list[str]
    matches: int = 0
    scanned: int = 0
    session: date | None = None
    all_rows: list[dict] = field(default_factory=list)  # every match, rows holds only those shown
    finviz: bool = False  # link symbols to Finviz instead of Yahoo


def describe_bounds(label: str, bounds: dict, unit: str = "") -> str | None:
    low, high = bounds["min"], bounds["max"]
    if low is not None and high is not None:
        return f"{label} {low:g}{unit} to {high:g}{unit}"
    if low is not None:
        return f"{label} at least {low:g}{unit}"
    if high is not None:
        return f"{label} at most {high:g}{unit}"
    return None


def describe_filters(market: dict) -> str:
    filters, currency = market["filters"], market["universe"]["filter_currency"]
    parts = [
        describe_bounds("Down", filters["down_pct"], "%"),
        describe_bounds(f"Market cap ({currency} millions)", filters["market_cap_millions"]),
        describe_bounds("P/E", filters["pe"]),
        describe_bounds("EV/EBITDA", filters["ev_ebitda"]),
    ]
    parts += [describe_bounds(f"{kind.capitalize()} margin", filters["margins"][kind], "%") for kind in MARGIN_KINDS]
    return "; ".join(part for part in parts if part)


def report_notes(market: dict, report: dict, total: int, shown: int, skipped: list[str]) -> list[str]:
    notes = []
    if shown < total:
        notes.append(f"Showing the first {shown} of {total} matches (report.max_rows).")
    if skipped:
        notes.append(f"Could not evaluate {len(skipped)} stock(s), Yahoo returned no data: {', '.join(skipped)}.")
    if report["include_criteria"]:
        notes.append(f"Filters: {describe_filters(market)}.")
    return notes


def summary_text(row: dict) -> str:
    summary = row["business_summary"] or "No description available."
    return summary if len(summary) <= SUMMARY_MAX_CHARS else summary[: SUMMARY_MAX_CHARS - 3].rstrip() + "..."


def cell_text(name: str, row: dict) -> str:
    column = COLUMNS[name]
    if column.currency_key:
        return column.fmt(row[name], currency_prefix(row[column.currency_key]))
    return column.fmt(row[name])


def quote_url(symbol: str, finviz: bool) -> str:
    if finviz:
        return "https://finviz.com/quote.ashx?t=" + url_quote(symbol)
    return "https://finance.yahoo.com/quote/" + url_quote(symbol)


def html_cell(name: str, row: dict, section: Section) -> str:
    column, value = COLUMNS[name], row[name]
    text = html.escape(cell_text(name, row))
    style = CELL + (NUM if column.numeric else "")
    if name == "symbol" and value:
        text = (
            f'<a href="{quote_url(value, section.finviz)}" style="color:{BLUE};text-decoration:none;'
            f'font-weight:600;">{text}</a>'
        )
        if "name" in section.columns:  # the name sits under the symbol rather than in its own column
            text += f'<div style="font-size:12px;margin-top:2px;color:{SECONDARY};">{html.escape(cell_text("name", row))}</div>'
            style += "min-width:170px;"
    elif column.numeric and value is not None and value < 0:
        style += f"color:{RED};"
    if name == "change_pct":
        style += "font-weight:600;"
    return f'<td style="{style}">{text}</td>'


def section_html(section: Section, report: dict) -> str:
    columns = [name for name in section.columns if not (name == "name" and "symbol" in section.columns)]
    title = (
        f'<div style="padding:0 12px 8px;border-bottom:2px solid {TEXT};"><div style="font-size:19px;font-weight:700;color:{TEXT};">'
        f"{html.escape(section.title)}</div>"
        f'<div style="font-size:14px;color:{SECONDARY};margin-top:3px;">{html.escape(section.intro)}</div></div>'
    )
    parts = [title]
    if section.rows:
        header = "".join(
            f'<th style="padding:10px 12px 8px;font-size:13px;font-weight:400;color:{TERTIARY};white-space:nowrap;'
            f'text-align:{"right" if COLUMNS[name].numeric else "left"};">'
            f'{html.escape("Company" if name == "symbol" and "name" in section.columns else COLUMNS[name].label)}</th>'
            for name in columns
        )
        body = "".join(
            "<tr>" + "".join(html_cell(name, row, section) for name in columns) + "</tr>" for row in section.rows
        )
        parts.append(
            f'<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-family:{FONT};">'
            f"<tr>{header}</tr>{body}</table></div>"
        )
    if report["include_business_summary"] and section.rows:
        parts.append(
            f'<div style="padding:18px 12px 4px;border-top:1px solid {HAIRLINE};font-size:16px;font-weight:700;color:{TEXT};">'
            "What they do</div>"
        )
        parts += [
            f'<p style="margin:0;padding:6px 12px;font-size:14px;line-height:1.5;color:{SECONDARY};">'
            f'<b style="color:{TEXT};">{html.escape(fmt_text(row["symbol"]))}</b> {html.escape(summary_text(row))}</p>'
            for row in section.rows
        ]
    if section.notes:
        parts.append(
            f'<div style="padding:12px 12px 6px;{"border-top:1px solid " + HAIRLINE + ";" if section.rows else ""}">'
            + "".join(
                f'<div style="font-size:12px;line-height:1.5;color:{TERTIARY};margin-bottom:4px;">{html.escape(note)}</div>'
                for note in section.notes
            )
            + "</div>"
        )
    return f'<div style="margin-bottom:32px;">{"".join(parts)}</div>'


def render_html(date_label: str, sections: list[Section], report: dict) -> str:
    matches = sum(section.matches for section in sections)
    header = (
        '<div style="padding:0 12px 24px;">'
        f'<div style="font-size:14px;color:{TERTIARY};letter-spacing:0.04em;">{html.escape(date_label)}</div>'
        f'<div style="font-size:32px;font-weight:700;color:{TEXT};margin-top:2px;">Stock losers</div>'
        f'<div style="font-size:15px;color:{SECONDARY};margin-top:6px;">'
        f'{matches} match{"" if matches == 1 else "es"} across {len(sections)} market{"" if len(sections) == 1 else "s"}.</div>'
        "</div>"
    )
    footer = (
        f'<div style="padding:0 12px;font-size:12px;line-height:1.6;color:{TERTIARY};">'
        "Data from Yahoo Finance. US symbols open on Finviz, the others on Yahoo Finance. Not investment advice.</div>"
    )
    sections_html = "".join(section_html(section, report) for section in sections)
    # White page as a full-width table, since some clients drop body styles.
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#ffffff" '
        f'style="background-color:#ffffff;font-family:{FONT};">'
        '<tr><td style="padding:28px 14px;">'
        f'<div style="max-width:1080px;margin:0 auto;">{header}{sections_html}{footer}</div>'
        "</td></tr></table>"
    )


def section_text(section: Section, report: dict) -> list[str]:
    lines = [section.title, section.intro, ""]
    if section.rows:
        columns = [COLUMNS[name] for name in section.columns]
        table = [[column.label for column in columns]]
        table += [[cell_text(name, row) for name in section.columns] for row in section.rows]
        widths = [max(len(cells[i]) for cells in table) for i in range(len(columns))]
        for cells in table:
            aligned = (
                cell.rjust(width) if column.numeric else cell.ljust(width)
                for cell, width, column in zip(cells, widths, columns)
            )
            lines.append("  ".join(aligned).rstrip())
        lines.append("")
    if report["include_business_summary"] and section.rows:
        lines += [f"{fmt_text(row['symbol'])}: {summary_text(row)}\n" for row in section.rows]
    return lines + section.notes


def render_text(heading: str, sections: list[Section], report: dict) -> str:
    lines = [heading, ""]
    for index, section in enumerate(sections):
        if index:
            lines += ["", "=" * 72, ""]
        lines += section_text(section, report)
    return "\n".join(lines)


# --- Email and state ---------------------------------------------------------


def send_email(config: dict, password: str, subject: str, text: str, html_body: str | None = None) -> None:
    email = config["email"]
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = email["from"]
    message["To"] = ", ".join(email["to"])
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    message.set_content(text)
    if html_body:
        message.add_alternative(html_body, subtype="html")

    def deliver() -> None:
        context = ssl.create_default_context()
        if email["security"] == "ssl":
            client = smtplib.SMTP_SSL(email["smtp_host"], email["smtp_port"], timeout=30, context=context)
        else:
            client = smtplib.SMTP(email["smtp_host"], email["smtp_port"], timeout=30)
        with client as smtp:
            if email["security"] == "starttls":
                smtp.starttls(context=context)
            smtp.login(email["username"], password)
            smtp.send_message(message)

    with_retries(deliver, "Sending email")
    log.info("Email sent to %s: %s", message["To"], subject)


# history.txt columns after Date and Market: (header, row key).
HISTORY_COLUMNS = (
    ("Symbol", "symbol"),
    ("Name", "name"),
    ("Exchange", "exchange"),
    ("Sector", "sector"),
    ("Industry", "industry"),
    ("Country", "country"),
    ("Currency", "currency"),
    ("Price", "price"),
    ("ChangePct", "change_pct"),
    ("RelVolume", "relative_volume"),
    ("MarketCapMillions", "market_cap"),
    ("PE", "pe"),
    ("EvEbitda", "ev_ebitda"),
    ("GrossMarginPct", "gross_margin"),
    ("OperatingMarginPct", "operating_margin"),
    ("NetMarginPct", "net_margin"),
    ("FromHigh52wPct", "from_52w_high"),
    ("TargetUpsidePct", "target_upside"),
)
HISTORY_FIELDS = ["Date", "Market", *(header for header, _ in HISTORY_COLUMNS)]


def history_value(key: str, row: dict) -> Any:
    value = row[key]
    if value is None:
        return ""
    if key == "market_cap":  # in the listing's currency, see Currency
        return round(value / 1e6)
    return round(value, 2) if isinstance(value, float) else value


def append_history(sections: list[Section], path: Path = HISTORY_PATH) -> int:
    """Append one line per match to history.txt and return how many were added.

    A symbol already recorded for that market and session is skipped, so a
    --force re-run adds nothing twice. Price is the session's close, the
    reference for judging later how each match did.
    """
    if not path.exists() or path.stat().st_size == 0:  # created even with no matches, so it is always there
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writeheader()
    with open(path, newline="", encoding="utf-8") as f:
        seen = {(r["Date"], r["Market"], r["Symbol"]) for r in csv.DictReader(f)}

    lines = []
    for section in sections:
        for row in section.all_rows:
            key = (section.session.isoformat(), section.title, row["symbol"])
            if key in seen:
                continue
            seen.add(key)
            line = {header: history_value(name, row) for header, name in HISTORY_COLUMNS}
            lines.append({"Date": key[0], "Market": section.title, **line})
    if lines:
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writerows(lines)
    return len(lines)


def state_path_for(config_path: Path) -> Path:
    """Each config remembers its own last emailed session."""
    if config_path.resolve() == CONFIG_PATH:
        return STATE_PATH
    return HISTORY_DIR / f"state_{config_path.stem}.json"


def last_sent_session(state_path: Path) -> str | None:
    try:
        return json.loads(state_path.read_text(encoding="utf-8")).get("last_session_sent")
    except (OSError, ValueError, AttributeError):
        return None


def record_sent_session(state_path: Path, session: date) -> None:
    state_path.write_text(json.dumps({"last_session_sent": session.isoformat()}), encoding="utf-8")


# --- Main --------------------------------------------------------------------


def scan_market(market: dict, report: dict, session: date) -> Section:
    log.info("%s: scanning session %s", market["title"], session)
    matches, skipped, scanned = evaluate(fetch_listings(market), market, session)
    ordered = sort_rows(matches, report)
    shown = ordered if report["max_rows"] is None else ordered[: report["max_rows"]]
    if matches:
        intro = f"{len(matches)} of {scanned} decliners passed your filters."
    else:
        intro = f"None of the {scanned} decliners passed your filters."
    notes = report_notes(market, report, len(matches), len(shown), skipped)
    finviz = set(market["universe"]["exchanges"]) <= FINVIZ_EXCHANGES
    return Section(
        market["title"], intro, market["columns"], shown, notes, len(matches), scanned, session, ordered, finviz
    )


def closed_market_section(market: dict, session: date, latest: date) -> Section:
    log.info("%s: no session on %s, last session was %s", market["title"], latest, session)
    intro = f"No trading session on {format_session(latest)}. The last session was {format_session(session)}."
    return Section(market["title"], intro, market["columns"], [], [])


def scan(config: dict, password: str | None, dry_run: bool, force: bool, state_path: Path) -> None:
    markets, report = config["markets"], config["report"]
    statuses = [market_status(market["universe"]["reference_symbols"]) for market in markets]
    latest = max(session for session, _ in statuses)
    routine_run = not (dry_run or force)
    if routine_run and any(is_open for _, is_open in statuses):
        log.info("A market is still open, nothing sent")
        return
    if routine_run and last_sent_session(state_path) == latest.isoformat():
        log.info("Session %s was already emailed, nothing sent", latest)
        return

    sections = [
        scan_market(market, report, session) if session == latest else closed_market_section(market, session, latest)
        for market, (session, _) in zip(markets, statuses)
    ]
    if not dry_run and not any(is_open for _, is_open in statuses):  # a --force run mid-session has partial moves
        added = append_history(sections)
        log.info("Added %d line(s) to %s", added, HISTORY_PATH.name)

    matches = sum(section.matches for section in sections)
    if not matches and not report["send_when_empty"] and not dry_run:
        log.info("No matches and send_when_empty is false, nothing sent")
        if routine_run:
            record_sent_session(state_path, latest)
        return

    date_label = format_session(latest)
    subject = report["subject"].format(
        date=date_label, count=matches, scanned=sum(section.scanned for section in sections)
    )
    heading = f"Stock losers, {date_label}"
    text_body = render_text(heading, sections, report)
    html_body = render_html(date_label, sections, report)

    if dry_run:
        PREVIEW_PATH.write_text(f'<!doctype html><meta charset="utf-8"><body style="margin:0">{html_body}', encoding="utf-8")
        log.info("Dry run, no email sent. Subject: %s. Preview: %s", subject, PREVIEW_PATH)
        if sys.stdout is not None:
            print(text_body)
        return

    send_email(config, password, subject, text_body, html_body)
    if routine_run:
        record_sent_session(state_path, latest)


def setup_logging() -> None:
    HISTORY_DIR.mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    ]
    if sys.stdout is not None:  # None under pythonw.exe, which the scheduled task uses
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan stocks for losers and email the matches.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="path to the JSON config")
    parser.add_argument("--dry-run", action="store_true", help="scan and write preview.html, send nothing")
    parser.add_argument("--force", action="store_true", help="send even if this session was already emailed")
    args = parser.parse_args()
    setup_logging()

    config = password = None
    try:
        config = load_config(args.config)
        password = None if args.dry_run else load_password()
        scan(config, password, args.dry_run, args.force, state_path_for(args.config))
    except Exception as exc:
        log.exception("Scan failed")
        if password:
            try:
                send_email(
                    config,
                    password,
                    f"Losers scanner FAILED, {date.today():%d %b %Y}",
                    f"Tonight's scan failed: {exc}\n\nDetails are in {LOG_PATH}",
                )
            except Exception:
                log.exception("Could not send the failure email")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
