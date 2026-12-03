# Our dataset (task N1)

This page explains where the warehouse's data comes from, what we checked when we
downloaded it, and what to watch out for. Everything below was measured on the actual
files, not copied from the Kaggle page.

## What we downloaded

The whole warehouse is built on one Kaggle dataset:
[andrewmvd/sp-500-stocks](https://www.kaggle.com/datasets/andrewmvd/sp-500-stocks),
published by Larxel.

- **Licence: CC0 1.0 (public domain).** We can use and redistribute it freely, and we owe
  nobody an attribution. Still cite it in the report.
- **Pinned version: `versions/999`**, published 29 November 2024. Its last price is
  27 November 2024.
- It gives us three files: `sp500_stocks.csv` (daily prices), `sp500_companies.csv`
  (company details) and `sp500_index.csv` (the S&P 500 itself, for the benchmark).

To get the files, run this from the repo root:

```
python etl/fetch_dataset.py
```

The script downloads that exact version and checks a SHA-256 fingerprint of each file. If
Kaggle ever changes what version 999 contains, the script stops with an error instead of
quietly handing us different data. You need `pip install kagglehub`, but no Kaggle account.

## Before you download from the Kaggle page: don't use "latest"

This dataset is re-published by a robot every day, and **the current version is broken**.
In the newest one (version 1023) two thirds of the companies have no prices at all. The rows
are all there — one row per company per trading day — but the price fields are blank, so the
file loads without any error and you only notice much later.

I measured several versions to find one that is complete:

| Version | Companies with prices | Rows with prices |
|---|---|---|
| **999 (the one we use)** | **502 of 503** | **1,783,262** |
| 995 | 501 | 1,776,623 |
| 985 | 222 | 785,409 |
| 1000 | 172 | 628,565 |
| 1023 (today's "latest") | 172 of 503 | 617,831 |

In version 1023 the missing companies include Apple, Alphabet, JPMorgan, Exxon, 3M, Coca-Cola,
Johnson & Johnson, Walmart and AMD. A warehouse built from it would look fine until someone
opened the dashboard and asked where half the index went. That is why the fetch script pins a
version and checks the fingerprints.

## The price file (`sp500_stocks.csv`)

This is the source of our main fact table, `FactMarketData`.

Columns, in this order:

```
Date,Symbol,Adj Close,Close,High,Low,Open,Volume
```

What the file contains:

| | |
|---|---|
| Rows in the file | 1,887,256 |
| Rows that actually have prices | **1,783,262** |
| Rows with every price field blank | **103,994** |
| Companies | 503 (502 with prices; `PYPL` has rows but no prices) |
| Trading days | 3,752 |
| Date range | **4 January 2010 → 27 November 2024** |
| Duplicate date/company pairs | 0 |
| Companies with the full 2010–2024 history | 430 |

Three things Dan needs to know when generalising the loader (task N2):

1. **Match columns by name, never by position.** `Adj Close` is the *third* column here, and
   in the old dataset there was no adjusted close at all. The headers are written in Title
   Case with a space in them (`Adj Close`, `Symbol`, `Date`), so the alias lookup has to be
   case-insensitive.
2. **The 103,994 blank rows are not errors.** They are how the file lays out its calendar:
   every company gets a row for every trading day, and dates before a company listed are
   empty. Skip them and count them in the load report. Don't send them to the reject table,
   or the report will claim we rejected a hundred thousand good rows.
3. `Volume` reads as a decimal (`3640265.0`), not a whole number.

The good news is that this file **has an adjusted close**, which the old dataset did not. That
is what makes `DailyReturn` (computed with `LAG` over `AdjClose` in task D2) trustworthy.
Without it, every stock split looks like a 50–85% crash. The other dataset we considered
(`darkmatternet/...25-years`) has no adjusted close and no index file, which is why we passed
on it.

## The company file (`sp500_companies.csv`)

This fills `DimInstrument` — company name, sector, industry, exchange, headquarters.

It has 503 rows, exactly matching the 503 companies in the price file, and these columns:

```
Exchange,Symbol,Shortname,Longname,Sector,Industry,Currentprice,Marketcap,Ebitda,
Revenuegrowth,City,State,Country,Fulltimeemployees,Longbusinesssummary,Weight
```

- **11 sectors**: Technology, Industrials, Financial Services, Healthcare, Consumer Cyclical,
  Consumer Defensive, Utilities, Real Estate, Communication Services, Energy, Basic Materials.
- **114 industries**, which gives us the sector → industry hierarchy for the roll-up and
  drill-down queries.
- **Exchange is a code, not a name**: `NYQ` (349 companies), `NMS` (152), `BTS` (1), `NGM` (1).
  Either translate them (NYQ = NYSE, NMS = NASDAQ) or store the raw code — but pick one and
  write it down in `docs/schema_contract.md`, because the schema requires this column to be
  `NOT NULL`.
- **20 companies have no state**: ACN, LIN, ETN, CB, MDT, TT, AON, NXPI, JCI, TEL, GRMN, ACGL,
  WTW, SW, STX, PNR, EG, AMCR, APTV, ALLE. Headquarters is built from city, state and country,
  so build it from whatever is present and fall back to `'Unknown'` — which task D2 already
  does with `COALESCE`.
- **There is no asset-class column anywhere in this dataset.** The warehouse default is the
  only thing that fills it, so task D6's staging default (`'Equity'`) is doing real work, and
  `^GSPC` has to be tagged `'Index'` explicitly.
- **Tickers already use dashes**: `BRK-B`, `BF-B`. Task N3 still says "turn `BRK.B` into
  `BRK-B`", but there is nothing to turn — that step can be dropped.

## The index file (`sp500_index.csv`)

This is our benchmark for task N6 and dashboard question Q10 ("did our strategies beat the
market?").

Columns are `Date,S&P500` — note the `&` in the column name, which means it needs double
quotes in SQL: `"S&P500"`.

It has 2,517 rows, no gaps, running from **28 November 2014 to 27 November 2024**.

That start date matters. **The benchmark begins in late 2014, not 2010.** Any chart that
compares a strategy's cumulative return with the index can only start in 2014, so:

- Q10 and the slide should say "2014–2024 benchmark window".
- Limitations (task C4) should mention it, so it reads as a known boundary rather than an
  oversight.

The values are index points, so they load as `Close` with asset class `Index` and sector
`Index`, and they must be kept out of the backtest (task N6).

## How much data this puts in the warehouse

| | |
|---|---|
| `FactMarketData` | about 1.78 million rows, plus one for `^GSPC` |
| `DimInstrument` | 504 rows (503 companies + the index) |
| Incremental-load demo (task J6), five trading days | about 5 × 502 ≈ 2,500 new rows |

## For Caleb (report section C2, and limitations in C4)

Why this dataset is better than the old one, in plain terms:

- Every company in the index has a sector and an industry, so sector analysis covers the whole
  index rather than a handful of firms.
- Prices are **split- and dividend-adjusted**, so returns are real returns, not artifacts of
  stock splits.
- Fifteen years of daily history (2010–2024) under a CC0 licence.

What we must be honest about:

- **Survivorship bias.** We only have companies that were in the index in November 2024. Firms
  that were dropped before that are invisible, which flatters any backtest.
- **The data stops at 27 November 2024.** Do not write "updated daily" or "up to today"
  anywhere in the report — the claim in the task plan is out of date.
- **The benchmark only starts in 2014.**
- **Daily bars only**, so intraday behaviour is out of scope.
- One company (`PYPL`) appears in the company file but has no prices.

## Open decisions

1. Exchange: vendor code (`NYQ`) or readable name (`NYSE`)? Needed for the `NOT NULL` column.
   Owner: Daniel (D1), agree before the schema is pushed.
2. Do we drop `all_stocks_5yr.csv` (the old source) once N2 lands, or keep it for comparison in
   the report? Owner: Dan (N2) and Caleb (C2).
