"""The HTML email: styles, tables, cards, and sending it through Gmail."""

from __future__ import annotations

import html
import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any
from urllib.parse import quote as url_quote

import pandas as pd

from market_data import US_EXCHANGES_LABEL
from settings import MARGIN_KINDS, is_missing, setting
from signals import SPREAD_WINDOW_DAYS

log = logging.getLogger(__name__)

# Plain look, shared with losers_filter: white page, Times New Roman, a rule
# under each section title and thin gray lines between rows.
FONT = "'Times New Roman',Times,serif"
TEXT, SECONDARY, TERTIARY = "#1d1d1f", "#6e6e73", "#86868b"
BLUE, GREEN, ORANGE, RED = "#0071e3", "#248a3d", "#c93400", "#d70015"
HAIRLINE = "#e3e3e3"
CELL = f"padding:10px 12px;border-top:1px solid {HAIRLINE};font-size:14px;color:{TEXT};"
NUM = "text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;"


def finviz_url(ticker: str) -> str:
    return "https://finviz.com/quote.ashx?t=" + url_quote(ticker)


def _ticker_link(ticker: str) -> str:
    return (
        f'<a href="{finviz_url(ticker)}" style="color:{BLUE};text-decoration:none;font-weight:700;">'
        f"{html.escape(ticker)}</a>"
    )


def _text(value: Any) -> str:
    return "&ndash;" if is_missing(value) or value in ("", "N/A") else html.escape(str(value))


def _pill(text: str, ratio: float, high: float, mid: float) -> str:
    """Bold ratio going from blue to orange to red as it gets more unusual.
    Thresholds are passed in because volume ratios and options volume/OI
    ratios sit on different scales.
    """
    color = RED if ratio >= high else ORANGE if ratio >= mid else BLUE
    return f'<span style="color:{color};font-weight:700;">{text}</span>'


def _th(label: str, align: str = "right") -> str:
    return (
        f'<th style="padding:10px 12px 8px;font-size:13px;font-weight:400;color:{TERTIARY};'
        f'text-align:{align};white-space:nowrap;">{label}</th>'
    )


def _table(headers: list[str], rows: str) -> str:
    return (
        '<div style="overflow-x:auto;">'
        f'<table style="width:100%;border-collapse:collapse;font-family:{FONT};">'
        f'<tr>{"".join(headers)}</tr>{rows}</table></div>'
    )


def _fmt_cap(millions: Any) -> str:
    if is_missing(millions):
        return "&ndash;"
    if millions >= 1e6:
        return f"${millions / 1e6:.2f}T"
    if millions >= 1e3:
        return f"${millions / 1e3:.1f}B"
    return f"${millions:,.0f}M"


def _fmt_pe(pe: Any) -> str:
    return "&ndash;" if is_missing(pe) else f"{pe:.1f}"


def _fmt_spread(pct: Any) -> str:
    return "&ndash;" if is_missing(pct) else f"{pct:.2f}%"


def _describe_bounds(label: str, bounds: dict, prefix: str = "", suffix: str = "") -> str | None:
    low, high = bounds["min"], bounds["max"]
    if low is None and high is None:
        return None

    def fmt(value: float) -> str:
        return f"{prefix}{value:,g}{suffix}"

    if low is not None and high is not None:
        return f"{label} {fmt(low)}&ndash;{fmt(high)}"
    if low is not None:
        return f"{label} &ge; {fmt(low)}"
    return f"{label} &le; {fmt(high)}"


def describe_filters(filters: dict) -> str:
    parts = [
        _describe_bounds("Mkt cap", filters["market_cap_millions"], prefix="$", suffix="M"),
        *(
            _describe_bounds(f"{kind.capitalize()} margin", filters["margins"][kind], suffix="%")
            for kind in MARGIN_KINDS
        ),
        _describe_bounds("P/E", filters["pe"]),
        _describe_bounds("EV/EBITDA", filters["ev_ebitda"]),
    ]
    return " &middot; ".join(part for part in parts if part)


def _result_row_html(row: pd.Series) -> str:
    chg = row["PriceChangePct"]
    chg_color, sign = (GREEN, "+") if chg >= 0 else (RED, "")
    ratio = _pill(f"{row['VolumeRatio']:.2f}&times;", row["VolumeRatio"], high=4, mid=3)
    small = "font-size:13px;margin-top:2px;"
    return (
        "<tr>"
        f'<td style="{CELL}">{_ticker_link(row["Ticker"])}'
        f'<div style="{small}color:{SECONDARY};">{_text(row["Name"])}</div></td>'
        f'<td style="{CELL}">{_text(row["Sector"])}'
        f'<div style="{small}color:{TERTIARY};">{_text(row["Industry"])}</div></td>'
        f'<td style="{CELL}{NUM}">{_fmt_cap(row["MarketCapMillions"])}</td>'
        f'<td style="{CELL}{NUM}">{_fmt_pe(row["PE"])}</td>'
        f'<td style="{CELL}{NUM}">{row["Volume"]:,}</td>'
        f'<td style="{CELL}{NUM}color:{TERTIARY};">{row["MedianVolume"]:,}</td>'
        f'<td style="{CELL}{NUM}">{ratio}</td>'
        f'<td style="{CELL}{NUM}color:{chg_color};font-weight:700;">{sign}{chg:.2f}%</td>'
        f'<td style="{CELL}{NUM}color:{SECONDARY};">{_fmt_spread(row["SpreadPct"])}</td>'
        f'<td style="{CELL}{NUM}">${row["Close"]:.2f}</td>'
        "</tr>"
    )


def _options_row_html(row: pd.Series) -> str:
    calls = _pill(f"{row['CallVolOIRatio']:.2f}&times;", row["CallVolOIRatio"], high=2, mid=1)
    puts = _pill(f"{row['PutVolOIRatio']:.2f}&times;", row["PutVolOIRatio"], high=2, mid=1)
    pc_ratio = "&ndash;" if is_missing(row["PutCallVolRatio"]) else f"{row['PutCallVolRatio']:.2f}"
    return (
        "<tr>"
        f'<td style="{CELL}">{_ticker_link(row["Ticker"])}</td>'
        f'<td style="{CELL}{NUM}">{row["CallVolume"]:,}</td>'
        f'<td style="{CELL}{NUM}color:{TERTIARY};">{row["CallOI"]:,}</td>'
        f'<td style="{CELL}{NUM}">{calls}</td>'
        f'<td style="{CELL}{NUM}">{row["PutVolume"]:,}</td>'
        f'<td style="{CELL}{NUM}color:{TERTIARY};">{row["PutOI"]:,}</td>'
        f'<td style="{CELL}{NUM}">{puts}</td>'
        f'<td style="{CELL}{NUM}color:{SECONDARY};">{pc_ratio}</td>'
        "</tr>"
    )


def _card(title: str, subtitle: str, content: str) -> str:
    return (
        '<div style="margin-bottom:32px;">'
        f'<div style="padding:0 12px 8px;border-bottom:2px solid {TEXT};">'
        f'<span style="font-size:19px;font-weight:700;color:{TEXT};">{title}</span>'
        f'<span style="font-size:14px;color:{TERTIARY};margin-left:8px;">{subtitle}</span></div>'
        f"{content}</div>"
    )


def _page(content: str) -> str:
    """White page as a full-width table, since some clients drop body styles."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#ffffff" '
        f'style="background-color:#ffffff;font-family:{FONT};">'
        '<tr><td style="padding:28px 14px;">'
        f'<div style="max-width:1040px;margin:0 auto;">{content}</div>'
        "</td></tr></table>"
    )


def build_email_body(
    df: pd.DataFrame,
    run_date: str,
    config: dict,
    options_df: pd.DataFrame | None = None,
    filters: dict | None = None,
) -> str:
    vol_threshold = setting(config, "volume_ratio_threshold")
    price_threshold = setting(config, "price_change_threshold_pct")
    options_threshold = setting(config, "options_oi_ratio_threshold")
    lookback = setting(config, "lookback_days")

    criteria = describe_filters(filters) if filters else ""
    header = (
        '<div style="padding:0 12px 24px;">'
        f'<div style="font-size:14px;color:{TERTIARY};letter-spacing:0.04em;">{run_date}</div>'
        f'<div style="font-size:32px;font-weight:700;color:{TEXT};margin-top:2px;">Unusual volume</div>'
        f'<div style="font-size:15px;color:{SECONDARY};margin-top:6px;line-height:1.5;">'
        f"US stocks on {US_EXCHANGES_LABEL} trading &ge; {vol_threshold:g}&times; their {lookback}-day median volume "
        f"with the price within {price_threshold:g}%.</div>"
        + (f'<div style="font-size:13px;color:{TERTIARY};margin-top:4px;">{criteria}</div>' if criteria else "")
        + "</div>"
    )

    if df.empty:
        results = f'<p style="margin:0;padding:12px 12px 4px;font-size:15px;color:{SECONDARY};">No tickers matched today&rsquo;s criteria.</p>'
    else:
        results = _table(
            [
                _th("Company", "left"), _th("Sector", "left"), _th("Mkt cap"), _th("P/E"),
                _th("Volume"), _th(f"{lookback}-day median"), _th("Ratio"), _th("Change"),
                _th("Spread"), _th("Close"),
            ],
            "".join(_result_row_html(row) for _, row in df.iterrows()),
        )
    count = f"{len(df)} match" + ("" if len(df) == 1 else "es")
    cards = _card("Matches", count, results)

    # Options section only renders when there's something to show - it's a
    # secondary signal layered on top of the volume-flagged tickers above,
    # not a standalone scan (see fetch_options_snapshot's docstring).
    if options_df is not None and not options_df.empty:
        options = _table(
            [
                _th("Ticker", "left"), _th("Call vol"), _th("Call OI"), _th("Call vol/OI"),
                _th("Put vol"), _th("Put OI"), _th("Put vol/OI"), _th("Put/call"),
            ],
            "".join(_options_row_html(row) for _, row in options_df.iterrows()),
        )
        cards += _card(
            "Unusual options activity",
            f"Nearest expiry, volume &ge; {options_threshold:g}&times; open interest on either side",
            options,
        )

    footer = (
        f'<div style="padding:0 12px;font-size:12px;line-height:1.6;color:{TERTIARY};">'
        f"Data from Yahoo Finance, tickers open on Finviz. Ratio is the session&rsquo;s volume divided by the "
        f"median volume of the previous {lookback} sessions. Spread is the bid-ask spread estimated from daily "
        f"highs and lows (Corwin&ndash;Schultz), averaged over the last {SPREAD_WINDOW_DAYS} sessions. "
        "Vol/OI is options volume divided by open interest, a proxy for new positions since public data does "
        "not say whether trades open or close them. Not investment advice.</div>"
    )
    return _page(header + cards + footer)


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
