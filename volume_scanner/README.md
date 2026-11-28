# Volume scanner

Each weeknight this scans every US stock on NYSE, Nasdaq and NYSE American for unusual volume on a quiet price: volume well above the stock's own 200-day median while the price barely moved. Stocks that pass your company filters are emailed, together with any unusual options activity on them. Data comes from Yahoo Finance through `yfinance`, and ticker links in the email open Finviz.

## Folders

| Folder | Contents |
| --- | --- |
| `config/` | `config.json` (email and scan thresholds), `config.example.json` (template) and `filters.json` (company filters). |
| `src/` | The code, see below. |
| `history/` | `history.txt` (every emailed stock), `scanner_logs.log` and `preview.html` (last dry run). Files named `history_*.txt` are older histories with different columns. |

| File in `src/` | Role |
| --- | --- |
| `scanner.py` | Entry point: runs the steps in order. |
| `settings.py` | Paths, defaults, loading and checking `config.json` and `filters.json`. |
| `market_data.py` | Everything fetched from Yahoo Finance: stock list, prices, market status, fundamentals, options. |
| `signals.py` | Volume and price test, spread estimate, company filters, options activity. |
| `history.py` | Writing `history/history.txt`. |
| `email_report.py` | The HTML email and sending it. |

Run every command from this folder, the one holding `README.md`.

## Setup

1. Install dependencies: `python -m pip install -r requirements.txt`
2. Copy `config/config.example.json` to `config/config.json`. Fill in the Gmail account and a Gmail app password from <https://myaccount.google.com/apppasswords> (needs 2-Step Verification).
3. The Windows task `StockVolumeScanner` runs `python src\scanner.py` from this folder, Monday to Friday.

The US market closes at 22:00 Paris time. A run before the close scans the previous complete session instead of today's partial one.

## Commands

| Command | What it does |
| --- | --- |
| `python src\scanner.py` | Normal run. Scans, appends to `history/history.txt` and sends the email. |
| `python src\scanner.py --dry-run` | Scans, prints the list and writes `history/preview.html`. Sends nothing and leaves `history.txt` untouched. |

Run history and errors are in `history/scanner_logs.log`.

## How a stock is flagged

1. Preferreds, units, warrants, rights and other listings that are not common stock are dropped.
2. Volume ratio: the session's volume divided by the median volume of the previous `lookback_days` sessions (200) must be at least `volume_ratio_threshold`. The median ignores past spikes such as earnings days or index rebalances, which would inflate an average. Stocks listed for fewer than `lookback_days` sessions are skipped.
3. Price: the session's move must be within `price_change_threshold_pct`, up or down.
4. The stock must pass every filter in `config/filters.json`.
5. For the stocks left, the nearest options expiry is checked. A stock whose call or put volume is at least `options_oi_ratio_threshold` times the open interest also appears in the options table.

The email also shows a **Spread** column: the bid-ask spread in % of the price, estimated from daily highs and lows with the Corwin-Schultz method and averaged over the last 21 sessions. The quoted bid and ask read zero after the close, so they cannot be used. Treat the figure as a liquidity gauge. Below about 0.3% it is mostly noise; above 1% the stock is costly to trade.

## `config/config.json`

| Key | Meaning |
| --- | --- |
| `sender_email` | Gmail account that sends the email. |
| `app_password` | Gmail app password for that account. Spaces are ignored. |
| `recipient_email` | One address, or a list of addresses. |
| `smtp_server`, `smtp_port` | `smtp.gmail.com` and `465` for Gmail. |
| `volume_ratio_threshold` | Minimum volume ratio, for example `1.7` for 1.7 times the median. |
| `price_change_threshold_pct` | Maximum price move in %, up or down. |
| `lookback_days` | Number of sessions in the median volume and the normal daily move. `200` by default. |
| `options_oi_ratio_threshold` | Minimum options volume divided by open interest. |

## `config/filters.json`

Every `{ "min": ..., "max": ... }` pair is inclusive. Use `null` for no limit on that side. Unknown or missing keys stop the run with an error.

| Key | Meaning | Unit |
| --- | --- | --- |
| `market_cap_millions` | Market capitalisation | millions of USD (1000 = 1 billion) |
| `margins.gross`, `.operating`, `.net`, `.ebitda` | Trailing margins | % (10 means 10%) |
| `pe` | Trailing P/E | ratio |
| `ev_ebitda` | Enterprise value / EBITDA | ratio |
| `exclude_when_missing` | If `true`, a stock with no value for an active filter is dropped. If `false`, that filter is ignored for that stock. | true / false |

With `exclude_when_missing` set to `true`, a company with negative earnings has no trailing P/E and is dropped by any active `pe` filter. Banks and insurers usually have no EV/EBITDA and are dropped by any active `ev_ebitda` filter.

## `history/history.txt`

A CSV file with one line per emailed stock and session. A stock already recorded for that session is not added again. Its prices are the reference for checking later how past matches did.

| Column | Meaning |
| --- | --- |
| `Date` | Session scanned. |
| `Ticker`, `Name`, `Sector`, `Industry` | Identity. |
| `Close` | Closing price that session. |
| `PriceChangePct` | Move that session, in %. |
| `VolumeRatio`, `Volume`, `MedianVolume` | Session volume, the median over the previous `lookback_days`, and their ratio. |
| `SpreadPct` | Estimated bid-ask spread in %, averaged over the last 21 sessions. |
| `DailyMovePct` | The stock's normal daily move: standard deviation of its daily % changes over `lookback_days`. |
| `MarketChangePct` | SPY's move that session, in %. |
| `MarketCapMillions`, `PE` | Market cap in millions of USD, trailing P/E. |
