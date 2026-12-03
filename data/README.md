# Raw data

The dataset is about 200 MB and is CC0, so it is **not committed**. Fetch it with one command:

```
python etl/fetch_dataset.py
```

The script downloads Kaggle `andrewmvd/sp-500-stocks` **version 999** and checks a fingerprint
of each file. Please don't download "latest" from the Kaggle page while the fix is pending: the
newest version has prices for only 172 of 503 companies, and Apple is not one of them. See
`docs/dataset.md` for the full story and the list of versions I compared.

## Files

| File | Rows | Covers | Feeds |
|---|---|---|---|
| `sp500_stocks.csv` | 1,887,256 (1,783,262 with prices) | 4 Jan 2010 → 27 Nov 2024 | `FactMarketData` |
| `sp500_companies.csv` | 503 | — | `DimInstrument` |
| `sp500_index.csv` | 2,517 | 28 Nov 2014 → 27 Nov 2024 | `^GSPC` benchmark (N6, Q10) |

The stock file keeps a row for every company on every trading day, so about 104,000 of those
rows are blank padding. Skip them, count them, and don't reject them — detail in
`docs/dataset.md`.

## The old file

`all_stocks_5yr.csv` is the **old** source: Kaggle `camnugent/sandp500`, CC0, 619,040 rows,
505 tickers, 8 February 2013 → 7 February 2018. It has a plain `close` but no adjusted close,
which is exactly why we switched. It stays here until task N2 lands so the current ETL still
runs end to end; after that it can go.

## Generated data

`data/backtest/` holds the backtest sample that `etl/make_sample_backtest.py` produces
(strategies, trades, results). It is not committed either — regenerate it when you need it.
The rules and formulas are documented in `data/backtest/README.md`.
