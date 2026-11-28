"""Daily unusual-volume scan of US stocks. Entry point: python src\\scanner.py [--dry-run]

Modules in src/:
  settings.py     paths, defaults, config.json and filters.json
  market_data.py  everything fetched from Yahoo Finance
  signals.py      volume and price test, spread estimate, company filters, options activity
  history.py      history/history.txt
  email_report.py the HTML email and sending it
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

import pandas as pd

from settings import HISTORY_DIR, HISTORY_PATH, LOG_PATH, PREVIEW_PATH, load_config, load_filters, setting

HISTORY_DIR.mkdir(exist_ok=True)
logging.basicConfig(filename=LOG_PATH, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scanner")

from email_report import build_email_body, send_email  # noqa: E402  (after logging is set up)
from history import append_history  # noqa: E402
from market_data import (  # noqa: E402
    MARKET_SYMBOL,
    drop_session,
    fetch_market_data,
    fetch_options_snapshot,
    fetch_us_listings,
    latest_session,
    market_change_pct,
    us_market_open,
)
from signals import (  # noqa: E402
    SPREAD_WINDOW_DAYS,
    apply_company_filters,
    find_volume_anomalies,
    prefilter_candidates,
    summarize_options_activity,
)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Daily unusual-volume scan of US stocks.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and write preview.html; send no email and leave history.txt untouched.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config()
        filters = load_filters()
        vol_threshold = setting(config, "volume_ratio_threshold")
        price_threshold = setting(config, "price_change_threshold_pct")
        lookback = setting(config, "lookback_days")

        market_open = us_market_open()
        listings = fetch_us_listings()
        # While the market is open the quote's change is today's partial move,
        # not the previous session's that gets scanned, so only the cap check applies.
        candidates, names, prefiltered = prefilter_candidates(
            listings, None if market_open else price_threshold, filters
        )
        log.info(
            "%d stocks left after the quote pre-filter, rejected by %s",
            len(candidates),
            dict(prefiltered.most_common()),
        )

        data = fetch_market_data([MARKET_SYMBOL, *candidates], sessions=max(lookback, SPREAD_WINDOW_DAYS) + 2)
        session_date = latest_session(data)
        if market_open and session_date == pd.Timestamp.now(tz="America/New_York").date():
            log.info("US market still open, %s is partial: scanning the previous session", session_date)
            data = drop_session(data, session_date)
            session_date = latest_session(data)
        flagged = find_volume_anomalies(
            data,
            vol_ratio_threshold=vol_threshold,
            price_change_threshold=price_threshold,
            lookback=lookback,
            session_date=session_date,
        )
        results, rejected = apply_company_filters(flagged, filters, names)
        log.info(
            "%d stocks flagged by volume and price, %d passed the company filters, rejected by %s",
            len(flagged),
            len(results),
            dict(rejected.most_common()),
        )

        # Options check only runs against tickers that passed everything
        # above - see fetch_options_snapshot's docstring for why.
        options_results = pd.DataFrame()
        if not results.empty:
            options_snapshot = fetch_options_snapshot(results["Ticker"].tolist())
            options_results = summarize_options_activity(
                options_snapshot, oi_ratio_threshold=setting(config, "options_oi_ratio_threshold")
            )

        run_date = (session_date or datetime.now().date()).isoformat()
        subject = f"Volume scan {run_date}: {len(results)} tickers flagged"
        body = build_email_body(results, run_date, config, options_df=options_results, filters=filters)

        if args.dry_run:
            PREVIEW_PATH.write_text(f'<!doctype html><meta charset="utf-8"><body style="margin:0">{body}', encoding="utf-8")
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            print(subject)
            print(results.to_string(index=False) if not results.empty else "No matches.")
            print(f"Preview written to {PREVIEW_PATH}. No email sent, history.txt untouched.")
            log.info("Dry run, nothing sent: %s", subject)
            return 0

        added = append_history(results, market_change_pct(data, session_date))
        log.info("Added %d line(s) to %s", added, HISTORY_PATH.name)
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
