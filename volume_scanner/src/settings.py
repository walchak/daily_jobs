"""Paths, defaults, config.json and filters.json, plus small helpers every module uses."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent  # this file sits in src/
CONFIG_DIR = BASE_DIR / "config"
HISTORY_DIR = BASE_DIR / "history"
CONFIG_PATH = CONFIG_DIR / "config.json"
FILTERS_PATH = CONFIG_DIR / "filters.json"
HISTORY_PATH = HISTORY_DIR / "history.txt"
PREVIEW_PATH = HISTORY_DIR / "preview.html"
LOG_PATH = HISTORY_DIR / "scanner_logs.log"

# Used for any key missing from config.json.
DEFAULTS = {
    "volume_ratio_threshold": 1.4,
    "price_change_threshold_pct": 0.5,
    "lookback_days": 200,
    "options_oi_ratio_threshold": 1.0,
}

FILTER_KEYS = ("market_cap_millions", "margins", "pe", "ev_ebitda", "exclude_when_missing")
MARGIN_KINDS = ("gross", "operating", "net", "ebitda")


def num(value: Any) -> float | None:
    """Return value as a finite float, or None. Yahoo also sends None, strings and NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


def setting(config: dict, key: str) -> Any:
    return config.get(key, DEFAULTS[key])


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"Missing {CONFIG_PATH}. Copy config/config.example.json to config/config.json "
            "and fill in your email settings."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
    # Gmail displays app passwords as "xxxx xxxx xxxx xxxx"; strip spaces
    # in case they were pasted in verbatim.
    config["app_password"] = config["app_password"].replace(" ", "")
    return config


def _check_keys(where: str, data: Any, expected: tuple[str, ...]) -> None:
    """Reject unknown or missing keys, so a typo cannot silently switch a filter off."""
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be a JSON object")
    unknown, missing = sorted(set(data) - set(expected)), sorted(set(expected) - set(data))
    problems = []
    if unknown:
        problems.append(f"unknown key(s) {unknown}")
    if missing:
        problems.append(f"missing key(s) {missing}")
    if problems:
        raise ValueError(f"{where}: {', '.join(problems)}")


def _check_bounds(where: str, bounds: Any) -> None:
    _check_keys(where, bounds, ("min", "max"))
    for key, value in bounds.items():
        if value is not None and num(value) is None:
            raise ValueError(f"{where}.{key} must be a number or null, got {value!r}")
    if bounds["min"] is not None and bounds["max"] is not None and bounds["min"] > bounds["max"]:
        raise ValueError(f"{where}: min is greater than max")


def load_filters(path: Path = FILTERS_PATH) -> dict:
    """Company filters. Every {"min", "max"} pair is inclusive, null means no
    limit on that side. Margins are in % (10 means 10%), market cap in millions
    of USD. With exclude_when_missing true, a stock with no value for an active
    filter is dropped (e.g. negative earnings have no P/E, banks have no
    EV/EBITDA); with false, that filter is skipped for that stock.
    """
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}.")
    with open(path, "r", encoding="utf-8") as f:
        filters = json.load(f)
    _check_keys(path.name, filters, FILTER_KEYS)
    for name in ("market_cap_millions", "pe", "ev_ebitda"):
        _check_bounds(f"{path.name} {name}", filters[name])
    _check_keys(f"{path.name} margins", filters["margins"], MARGIN_KINDS)
    for kind in MARGIN_KINDS:
        _check_bounds(f"{path.name} margins.{kind}", filters["margins"][kind])
    if not isinstance(filters["exclude_when_missing"], bool):
        raise ValueError(f"{path.name} exclude_when_missing must be true or false")
    return filters
