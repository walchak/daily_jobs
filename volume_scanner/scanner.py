"""
Daily scan: find tickers (S&P 500 + Nasdaq 100) trading on unusually high
volume today relative to their own recent average, while price barely moved.
For tickers that clear that bar, also pull the nearest options chain and flag
unusually heavy call/put volume relative to open interest - a second,
independent signal that positioning (not just shares) is shifting.
Emails the results. Meant to be run once per day after market close via
Windows Task Scheduler.
"""

import json
import logging
import smtplib
import sys
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (personal research script)"}

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "scanner_logs.log"

# Single source of truth for every tunable threshold. config.json overrides
# these per-run; these values are only what's used when a key is missing
# from config.json (or when calling the functions directly, e.g. in tests).
# Change a threshold ONCE here (or in config.json) instead of hunting down
# every default scattered across function signatures.
DEFAULTS = {
    "volume_ratio_threshold": 1.4,
    "price_change_threshold_pct": 0.5,
    "lookback_days": 30,
    "options_oi_ratio_threshold": 1.0,
}

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"Missing {CONFIG_PATH}. Copy config.example.json to config.json "
            "and fill in your email settings."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
    # Gmail displays app passwords as "xxxx xxxx xxxx xxxx"; strip spaces
    # in case they were pasted in verbatim.
    config["app_password"] = config["app_password"].replace(" ", "")
    return config


def _fetch_html(url: str) -> str:
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.text


def get_sp500_table() -> pd.DataFrame:
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    return pd.read_html(StringIO(_fetch_html(url)))[0]


def get_nasdaq100_table() -> pd.DataFrame:
    # Wikipedia's Nasdaq-100 page no longer embeds the constituent table
    # (it now just links out to Nasdaq's site), so use Slickcharts instead.
    url = "https://www.slickcharts.com/nasdaq100"
    tables = pd.read_html(StringIO(_fetch_html(url)))
    for table in tables:
        if "Symbol" in table.columns:
            return table
    raise ValueError("Could not find a ticker column in the Nasdaq-100 page tables")


def get_universe_and_metadata() -> tuple[list[str], dict[str, dict]]:
    """Returns the combined ticker universe plus a Name/Sector/Industry lookup.

    S&P 500 constituents carry official GICS sector/sub-industry classifications
    straight from Wikipedia. Nasdaq-100-only tickers (not also in the S&P 500)
    don't have that, and get "N/A" here - find_volume_anomalies() results are
    later backfilled from yfinance for just the handful of flagged tickers.
    """
    sp500 = get_sp500_table()
    nasdaq100 = get_nasdaq100_table()

    meta: dict[str, dict] = {}
    for _, row in sp500.iterrows():
        symbol = str(row["Symbol"]).replace(".", "-")  # yfinance wants BRK-B, not BRK.B
        meta[symbol] = {
            "Name": row["Security"],
            "Sector": row["GICS Sector"],
            "Industry": row["GICS Sub-Industry"],
        }
    for _, row in nasdaq100.iterrows():
        symbol = str(row["Symbol"]).replace(".", "-")
        meta.setdefault(symbol, {"Name": row["Company"], "Sector": "N/A", "Industry": "N/A"})

    return sorted(meta.keys()), meta


def fetch_market_data(tickers: list[str], period: str = "2mo") -> dict[str, pd.DataFrame]:
    log.info("Downloading %d tickers, period=%s", len(tickers), period)
    raw = yf.download(
        tickers=tickers,
        period=period,
        interval="1d",
        group_by="ticker",
        threads=True,
        auto_adjust=True,
        progress=False,
    )

    data = {}
    for t in tickers:
        try:
            df = raw[t].dropna(how="all")
        except KeyError:
            continue
        if df.empty or "Volume" not in df.columns:
            continue
        data[t] = df
    log.info("Got usable data for %d/%d tickers", len(data), len(tickers))
    return data


def find_volume_anomalies(
    data: dict[str, pd.DataFrame],
    vol_ratio_threshold: float = DEFAULTS["volume_ratio_threshold"],
    price_change_threshold: float = DEFAULTS["price_change_threshold_pct"],
    lookback: int = DEFAULTS["lookback_days"],
) -> pd.DataFrame:
    rows = []
    for ticker, df in data.items():
        if len(df) < lookback + 1:
            continue

        today = df.iloc[-1]
        history = df.iloc[-(lookback + 1):-1]

        avg_volume = history["Volume"].mean()
        if avg_volume <= 0:
            continue

        today_volume = today["Volume"]
        volume_ratio = today_volume / avg_volume

        prev_close = history["Close"].iloc[-1]
        today_close = today["Close"]
        price_change_pct = (today_close - prev_close) / prev_close * 100

        if volume_ratio >= vol_ratio_threshold and abs(price_change_pct) <= price_change_threshold:
            rows.append(
                {
                    "Ticker": ticker,
                    "Date": df.index[-1].strftime("%Y-%m-%d"),
                    "Volume": int(today_volume),
                    "Avg20Volume": int(avg_volume),
                    "VolumeRatio": round(volume_ratio, 2),
                    "PriceChangePct": round(price_change_pct, 2),
                    "Close": round(today_close, 2),
                }
            )

    result = pd.DataFrame(rows)
    if not result.empty:
        result = result.sort_values("VolumeRatio", ascending=False).reset_index(drop=True)
    return result


def enrich_with_company_info(df: pd.DataFrame, meta: dict[str, dict]) -> pd.DataFrame:
    """Adds Name/Sector/Industry columns, falling back to yfinance for
    tickers the Wikipedia S&P 500 table doesn't cover. Only ever called on
    the small, already-filtered result set, so the per-ticker yfinance
    lookups are cheap.
    """
    if df.empty:
        return df

    df = df.copy()
    names, sectors, industries = [], [], []
    for ticker in df["Ticker"]:
        info = meta.get(ticker, {})
        name, sector, industry = info.get("Name"), info.get("Sector"), info.get("Industry")

        if not sector or sector == "N/A" or not industry or industry == "N/A":
            try:
                yf_info = yf.Ticker(ticker).info
                name = name or yf_info.get("longName") or yf_info.get("shortName")
                sector = yf_info.get("sector") or sector
                industry = yf_info.get("industry") or industry
            except Exception:
                log.warning("Could not fetch yfinance info for %s", ticker)

        names.append(name or ticker)
        sectors.append(sector or "N/A")
        industries.append(industry or "N/A")

    df.insert(1, "Name", names)
    df.insert(2, "Sector", sectors)
    df.insert(3, "Industry", industries)
    return df


def fetch_options_snapshot(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Pulls the nearest-expiry options chain (calls + puts) for each ticker.

    Only meant to be called on the small list of tickers that already
    cleared the volume-anomaly filter - same cost tradeoff as
    enrich_with_company_info: one yfinance round-trip per ticker is fine for
    a handful of names, not for the full 500+ universe.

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


def _badge_color(ratio: float, high: float, mid: float) -> str:
    """Traffic-light color for a ratio badge. Thresholds are passed in
    (rather than hardcoded) because volume ratios and options volume/OI
    ratios sit on different scales - both tables share this one function.
    """
    if ratio >= high:
        return "#b91c1c"  # red - very unusual
    if ratio >= mid:
        return "#c2410c"  # orange
    return "#15803d"  # green - meets threshold but modest


def _result_row_html(index: int, row: pd.Series) -> str:
    bg = "#ffffff" if index % 2 == 0 else "#f9fafb"
    chg = row["PriceChangePct"]
    chg_color = "#15803d" if chg >= 0 else "#b91c1c"
    chg_sign = "+" if chg >= 0 else ""
    ratio_color = _badge_color(row["VolumeRatio"], high=4, mid=3)

    cell = "padding:10px 12px;border-top:1px solid #e4e7eb;"
    return f"""
    <tr style="background:{bg};">
      <td style="{cell}font-weight:600;color:#0b1f3a;">{row['Ticker']}</td>
      <td style="{cell}color:#1f2933;">{row['Name']}</td>
      <td style="{cell}color:#52606d;font-size:12px;">{row['Sector']}</td>
      <td style="{cell}color:#52606d;font-size:12px;">{row['Industry']}</td>
      <td style="{cell}text-align:right;color:#1f2933;">{row['Volume']:,}</td>
      <td style="{cell}text-align:right;color:#9aa5b1;">{row['Avg20Volume']:,}</td>
      <td style="{cell}text-align:right;">
        <span style="background:{ratio_color};color:#ffffff;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;">{row['VolumeRatio']:.2f}x</span>
      </td>
      <td style="{cell}text-align:right;color:{chg_color};font-weight:600;">{chg_sign}{row['PriceChangePct']:.2f}%</td>
      <td style="{cell}text-align:right;color:#1f2933;">${row['Close']:.2f}</td>
    </tr>"""


def _options_row_html(index: int, row: pd.Series) -> str:
    bg = "#ffffff" if index % 2 == 0 else "#f9fafb"
    call_color = _badge_color(row["CallVolOIRatio"], high=2, mid=1)
    put_color = _badge_color(row["PutVolOIRatio"], high=2, mid=1)
    pc_ratio = "n/a" if row["PutCallVolRatio"] is None else f"{row['PutCallVolRatio']:.2f}"

    cell = "padding:10px 12px;border-top:1px solid #e4e7eb;"
    return f"""
    <tr style="background:{bg};">
      <td style="{cell}font-weight:600;color:#0b1f3a;">{row['Ticker']}</td>
      <td style="{cell}text-align:right;color:#1f2933;">{row['CallVolume']:,}</td>
      <td style="{cell}text-align:right;color:#9aa5b1;">{row['CallOI']:,}</td>
      <td style="{cell}text-align:right;">
        <span style="background:{call_color};color:#ffffff;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;">{row['CallVolOIRatio']:.2f}x</span>
      </td>
      <td style="{cell}text-align:right;color:#1f2933;">{row['PutVolume']:,}</td>
      <td style="{cell}text-align:right;color:#9aa5b1;">{row['PutOI']:,}</td>
      <td style="{cell}text-align:right;">
        <span style="background:{put_color};color:#ffffff;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;">{row['PutVolOIRatio']:.2f}x</span>
      </td>
      <td style="{cell}text-align:right;color:#52606d;">{pc_ratio}</td>
    </tr>"""


def build_email_body(
    df: pd.DataFrame,
    run_date: str,
    config: dict,
    options_df: pd.DataFrame | None = None,
) -> str:
    vol_threshold = config.get("volume_ratio_threshold", DEFAULTS["volume_ratio_threshold"])
    price_threshold = config.get("price_change_threshold_pct", DEFAULTS["price_change_threshold_pct"])
    options_threshold = config.get("options_oi_ratio_threshold", DEFAULTS["options_oi_ratio_threshold"])
    font = "'Segoe UI', Arial, sans-serif"

    header = f"""
    <div style="background:#0b1f3a;padding:20px 24px;border-radius:8px 8px 0 0;">
      <h2 style="color:#ffffff;margin:0;font-size:19px;font-family:{font};">Unusual Volume Scanner</h2>
      <p style="color:#9fb3c8;margin:6px 0 0;font-size:13px;font-family:{font};">
        {run_date} &middot; S&amp;P 500 + Nasdaq 100 &middot; volume &ge; {vol_threshold:g}x 20-day avg, price move within {price_threshold:g}%
      </p>
    </div>"""

    if df.empty:
        body = f"""
        <div style="border:1px solid #e4e7eb;border-top:none;border-radius:0 0 8px 8px;padding:24px;font-family:{font};">
          <p style="color:#52606d;margin:0;">No tickers matched today's criteria.</p>
        </div>"""
    else:
        rows_html = "".join(_result_row_html(i, row) for i, row in df.iterrows())
        head_cell = "padding:10px 12px;font-size:12px;text-transform:uppercase;letter-spacing:0.04em;color:#52606d;text-align:{align};"
        body = f"""
        <div style="border:1px solid #e4e7eb;border-top:none;border-radius:0 0 8px 8px;overflow:hidden;">
          <table style="width:100%;border-collapse:collapse;font-family:{font};font-size:13px;">
            <thead>
              <tr style="background:#f5f7fa;">
                <th style="{head_cell.format(align="left")}">Ticker</th>
                <th style="{head_cell.format(align="left")}">Name</th>
                <th style="{head_cell.format(align="left")}">Sector</th>
                <th style="{head_cell.format(align="left")}">Industry</th>
                <th style="{head_cell.format(align="right")}">Volume</th>
                <th style="{head_cell.format(align="right")}">Avg 20D Vol</th>
                <th style="{head_cell.format(align="right")}">Vol Ratio</th>
                <th style="{head_cell.format(align="right")}">Price Chg</th>
                <th style="{head_cell.format(align="right")}">Close</th>
              </tr>
            </thead>
            <tbody>{rows_html}</tbody>
          </table>
        </div>"""

    # Options section only renders when there's something to show - it's a
    # secondary signal layered on top of the volume-flagged tickers above,
    # not a standalone scan (see fetch_options_snapshot's docstring).
    options_section = ""
    if options_df is not None and not options_df.empty:
        head_cell = "padding:10px 12px;font-size:12px;text-transform:uppercase;letter-spacing:0.04em;color:#52606d;text-align:{align};"
        options_rows_html = "".join(_options_row_html(i, row) for i, row in options_df.iterrows())
        options_section = f"""
        <div style="margin-top:20px;">
          <h3 style="font-family:{font};font-size:15px;color:#0b1f3a;margin:0 0 4px;">Unusual Options Activity</h3>
          <p style="font-family:{font};font-size:12px;color:#9aa5b1;margin:0 0 10px;">
            Nearest expiry &middot; volume &ge; {options_threshold:g}x open interest on either side
          </p>
          <div style="border:1px solid #e4e7eb;border-radius:8px;overflow:hidden;">
            <table style="width:100%;border-collapse:collapse;font-family:{font};font-size:13px;">
              <thead>
                <tr style="background:#f5f7fa;">
                  <th style="{head_cell.format(align="left")}">Ticker</th>
                  <th style="{head_cell.format(align="right")}">Call Vol</th>
                  <th style="{head_cell.format(align="right")}">Call OI</th>
                  <th style="{head_cell.format(align="right")}">Call Vol/OI</th>
                  <th style="{head_cell.format(align="right")}">Put Vol</th>
                  <th style="{head_cell.format(align="right")}">Put OI</th>
                  <th style="{head_cell.format(align="right")}">Put Vol/OI</th>
                  <th style="{head_cell.format(align="right")}">Put/Call Vol</th>
                </tr>
              </thead>
              <tbody>{options_rows_html}</tbody>
            </table>
          </div>
        </div>"""

    footer = f"""
    <p style="color:#9aa5b1;font-size:11px;font-family:{font};margin-top:14px;">
      Data via Yahoo Finance. Volume ratio = today's volume &divide; trailing 20-day average.
      Vol/OI ratio = today's options volume &divide; standing open interest (a proxy for "new"
      activity, since public data doesn't expose open-vs-close intent). Not investment advice.
    </p>"""

    return f'<div style="max-width:900px;margin:0 auto;">{header}{body}{options_section}{footer}</div>'


def send_email(subject: str, html_body: str, config: dict) -> None:
    # recipient_email may be a single address (str) or several (list) in
    # config.json; normalize to a list so both forms work the same way.
    recipients = config["recipient_email"]
    if isinstance(recipients, str):
        recipients = [recipients]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = config["sender_email"]
    msg["To"] = ", ".join(recipients)  # header value must be a string, not a list
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP_SSL(config.get("smtp_server", "smtp.gmail.com"), config.get("smtp_port", 465)) as server:
        server.login(config["sender_email"], config["app_password"])
        server.sendmail(config["sender_email"], recipients, msg.as_string())

    log.info("Email sent to %s", ", ".join(recipients))


def main() -> int:
    try:
        config = load_config()
        universe, meta = get_universe_and_metadata()
        data = fetch_market_data(universe)
        results = find_volume_anomalies(
            data,
            vol_ratio_threshold=config.get("volume_ratio_threshold", DEFAULTS["volume_ratio_threshold"]),
            price_change_threshold=config.get("price_change_threshold_pct", DEFAULTS["price_change_threshold_pct"]),
            lookback=config.get("lookback_days", DEFAULTS["lookback_days"]),
        )
        results = enrich_with_company_info(results, meta)

        # Options check only runs against tickers the volume scan already
        # flagged - see fetch_options_snapshot's docstring for why.
        options_results = pd.DataFrame()
        if not results.empty:
            options_snapshot = fetch_options_snapshot(results["Ticker"].tolist())
            options_results = summarize_options_activity(
                options_snapshot,
                oi_ratio_threshold=config.get("options_oi_ratio_threshold", DEFAULTS["options_oi_ratio_threshold"]),
            )

        run_date = datetime.now().strftime("%Y-%m-%d")
        subject = f"Volume scan {run_date}: {len(results)} tickers flagged"
        body = build_email_body(results, run_date, config, options_df=options_results)
        send_email(subject, body, config)

        log.info(
            "Run complete: %d tickers flagged, %d with unusual options activity",
            len(results),
            len(options_results),
        )
        return 0
    except Exception:
        log.exception("Scanner run failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
