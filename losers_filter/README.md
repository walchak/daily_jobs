# Losers filter

Each weeknight this scans the USA and all European stock exchanges for the day's decliners, keeps the ones that pass your filters, and sends one email with a titled section for each market. Data comes from Yahoo Finance through `yfinance`.

## Folders

| Folder | Contents |
| --- | --- |
| `config/` | `config.json` (markets, filters, report, email) and `secrets.json` (SMTP password). |
| `src/` | `losers_filter.py` and `register_task.ps1`. |
| `history/` | `history.txt` (every match), `losers_filter.log`, `state.json` (last session emailed) and `preview.html` (last dry run). |

Run every command from this folder, the one holding `README.md`.

## Setup

1. Install dependencies: `python -m pip install -r requirements.txt`
2. Create a Gmail app password at <https://myaccount.google.com/apppasswords> (needs 2-Step Verification). Paste it into `config/secrets.json` as `smtp_password`, and set `email.username` and `email.from` in `config/config.json` to that same Gmail account.
3. Register the nightly task: `powershell -ExecutionPolicy Bypass -File src\register_task.ps1`. Pass `-Time 22:45` for a different hour.

The task runs only while you are logged in to Windows. If the PC was off at the scheduled time, the task runs as soon as it is available.

## Commands

| Command | What it does |
| --- | --- |
| `python src\losers_filter.py` | Normal run. Sends one email per trading day. |
| `python src\losers_filter.py --dry-run` | Scans, prints the list and writes `history/preview.html`. Sends nothing. |
| `python src\losers_filter.py --force` | Sends now, even if this session was already emailed or a market is open. |

A second normal run on the same trading day stops with `was already emailed, nothing sent`. That is expected. Use `--force` to send again.

Run history and errors are in `history/losers_filter.log`. If a scan fails, you get a failure email instead of the list.

Every match is also appended to `history/history.txt`, a CSV file with one line per stock and session: date, market, identity, price, drop, relative volume, market cap (millions, in the listing's currency), P/E, EV/EBITDA, margins, distance from the 52-week high and analyst target upside. A stock already recorded for that session is not added again. Dry runs, and `--force` runs while a market is still open, leave it untouched. Its prices are the reference for checking later how past matches did.

## `config/config.json`

Each entry in `markets` becomes one titled section of the email, in the order listed. Every `{ "min": ..., "max": ... }` pair is inclusive. Use `null` for no limit on that side. Unknown or misspelled keys stop the run with an error.

### `markets[].title` and `markets[].columns`

`title` is the section heading. `columns` lists the table columns for that section, in order. Names are listed under Available columns below.

### `markets[].universe`

| Key | Meaning |
| --- | --- |
| `regions` | Yahoo region codes to scan. |
| `exchanges` | Yahoo exchange codes to scan. USA: `NMS`, `NGM`, `NCM` (Nasdaq), `NYQ` (NYSE), `ASE` (NYSE American). Europe: `VIE` Vienna, `BRU` Brussels, `EBS` Swiss, `PRA` Prague, `GER` Xetra, `CPH` Copenhagen, `TAL` Tallinn, `MCE` Madrid, `HEL` Helsinki, `PAR` Paris, `LSE` London, `ATH` Athens, `BUD` Budapest, `ISE` Dublin, `ICE` Iceland, `MIL` Milan, `LIT` Vilnius, `RIS` Riga, `AMS` Amsterdam, `OSL` Oslo, `WSE` Warsaw, `LIS` Lisbon, `BVB` Bucharest, `STO` Stockholm. |
| `reference_symbols` | Indexes or funds used to detect the latest session and whether the market is still open. |
| `company_countries` | Countries a company may be based in. Companies from elsewhere are dropped, such as Intel listed on Xetra. An empty list means no restriction. |
| `one_listing_per_company` | If `true`, each company counts only on its most-traded listing in this market, so copies on other exchanges and less-traded share classes are ignored. |
| `filter_currency` | Currency used for the market cap filter. Listings in other currencies are converted at the current rate. |

To narrow Europe to fewer countries, remove them from `company_countries`. `company_countries` goes by Yahoo's `country` field, the company's legal home. The log line `rejected by {...}` shows how many stocks each rule removed.

The German regional venues (`FRA`, `MUN`, `STU`, `DUS`) and London's copy venues (`IOB`, `CXE`, `AQS`) are left out on purpose. They mostly hold thinly traded copies of stocks listed elsewhere. Listings averaging under 100 shares a day are also ignored.

### `markets[].filters`

| Key | Meaning | Unit |
| --- | --- | --- |
| `down_pct` | How far the stock fell in the latest session. `min` is required. | % (5 means down 5% or more) |
| `market_cap_millions` | Market capitalisation | millions of `filter_currency` (1000 = 1 billion) |
| `margins.gross`, `.operating`, `.net`, `.ebitda` | Trailing margins | % (10 means 10%) |
| `pe` | Trailing P/E | ratio |
| `ev_ebitda` | Enterprise value / EBITDA | ratio |
| `exclude_when_missing` | If `true`, a stock with no value for an active filter is dropped. If `false`, that filter is ignored for that stock. | true / false |

With `exclude_when_missing` set to `true`, a company with negative earnings has no trailing P/E and is dropped by any active `pe` filter. Banks and insurers usually have no EV/EBITDA and are dropped by any active `ev_ebitda` filter.

When `company_countries` is set, a listing Yahoo has no country for is always dropped, whatever `exclude_when_missing` says. That also keeps out leveraged trackers that Yahoo labels as stocks.

### `report`

These apply to the whole email.

| Key | Meaning |
| --- | --- |
| `subject` | Email subject. Placeholders: `{date}`, `{count}` (matches across all markets), `{scanned}`. |
| `sort_by` | Any column name. |
| `sort_order` | `"asc"` or `"desc"`. |
| `max_rows` | Maximum rows per market section, or `null` for all. |
| `include_business_summary` | Adds a short company description for each stock. |
| `include_criteria` | Adds a line listing the active filters under each section. |
| `send_when_empty` | Sends an email even when nothing matched in any market. |

If one market had no trading session that day, its section says so and the other market is still reported.

### Available columns

- Identity: `symbol`, `name`, `exchange`, `sector`, `industry`, `country`, `currency`, `financial_currency`
- Price: `price`, `change_pct`, `change`, `prev_close`, `day_low`, `day_high`, `high_52w`, `low_52w`, `from_52w_high`
- Volume: `volume`, `avg_volume`, `relative_volume`
- Size: `market_cap`, `enterprise_value`
- Valuation: `pe`, `forward_pe`, `ev_ebitda`, `ev_revenue`, `price_to_book`, `price_to_sales`
- Quality: `gross_margin`, `operating_margin`, `net_margin`, `ebitda_margin`, `roe`, `revenue_growth`, `debt_to_equity`, `free_cash_flow`
- Other: `dividend_yield`, `short_pct_float`, `analyst_rating`, `target_price`, `target_upside`, `earnings_date`

Prices and market caps are shown in each listing's own currency. Symbols link to Finviz in a market whose exchanges are all US ones, and to Yahoo Finance elsewhere, since Finviz covers only US listings.

### `email`

`smtp_host`, `smtp_port`, `security` (`"starttls"` or `"ssl"`), `username`, `from`, and `to` (a list of addresses). The password stays in `config/secrets.json`.
