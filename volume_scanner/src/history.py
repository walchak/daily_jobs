"""history/history.txt: one line per emailed stock and session, the reference
for judging later how past matches did."""

from __future__ import annotations

import csv
import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

from settings import HISTORY_PATH, is_missing

log = logging.getLogger(__name__)

HISTORY_FIELDS = [
    "Date",
    "Ticker",
    "Name",
    "Sector",
    "Industry",
    "Close",
    "PriceChangePct",
    "VolumeRatio",
    "Volume",
    "MedianVolume",
    "SpreadPct",
    "DailyMovePct",
    "MarketChangePct",
    "MarketCapMillions",
    "PE",
]


def _header(path: Path) -> list[str] | None:
    with open(path, "r", newline="", encoding="utf-8") as f:
        return next(csv.reader(f), None)


def append_history(df: pd.DataFrame, market_change: float | None, path: Path = HISTORY_PATH) -> int:
    """Appends one line per flagged stock to history.txt and returns how many
    were added. A stock already recorded for that session is skipped, so
    re-running on the same day doesn't duplicate lines. Close is the actual
    close that day; compare it with adjusted closes later to include dividends.
    """
    if path.exists() and _header(path) not in (None, HISTORY_FIELDS):
        # The columns changed since this file was started: set it aside rather than mix two layouts.
        archive = path.with_name(f"{path.stem}_until_{datetime.now():%Y-%m-%d_%H%M%S}{path.suffix}")
        path.rename(archive)
        log.warning("history.txt columns changed, previous file kept as %s", archive.name)
    if not path.exists() or path.stat().st_size == 0:  # created even with no matches, so it is always there
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writeheader()
    if df.empty:
        return 0

    with open(path, "r", newline="", encoding="utf-8") as f:
        seen = {(r["Date"], r["Ticker"]) for r in csv.DictReader(f)}

    lines = []
    for _, row in df.iterrows():
        if (row["Date"], row["Ticker"]) in seen:
            continue
        line = {field: row.get(field) for field in HISTORY_FIELDS}
        line["MarketChangePct"] = market_change
        lines.append({key: "" if is_missing(value) else value for key, value in line.items()})

    if lines:
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writerows(lines)
    return len(lines)
