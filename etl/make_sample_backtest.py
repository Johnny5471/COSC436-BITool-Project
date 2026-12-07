"""
Generate the backtest source data: strategies.csv, trades.csv, results.csv.

    python etl/make_sample_backtest.py                       # 8 trades per strategy, quick check
    python etl/make_sample_backtest.py --max-trades 0 --all-tickers   # the full run for the report

This is a *simulated source system*: the warehouse's FactTrades comes from these
files, and the reconciliation check (validate.py check 7) compares the
warehouse's own summary of the trades against results.csv. So the formulas here
and the ones in sql/03_load_dw.sql (view v_strategy_performance) must agree.

Prices come from etl/load_staging.extract() + transform(), so the backtest and
the ETL read exactly the same file and skip the same blank rows. That is the
point of N4: previously this script re-read the old CSV on its own and drifted
out of sync with the warehouse.

Capital (the fix that makes the numbers believable):

  * Each strategy starts with $100,000 (InitialCapital, also written to
    strategies.csv so DimStrategy.InitialCapital matches).
  * A new position buys floor(5% of capital / entry price) shares. If the price
    is so high that one share costs more than 5% of capital, the trade is
    skipped rather than over-spending.
  * A strategy never holds more than 20 open positions at once; further entry
    signals are skipped until one closes.
  * Exposure is therefore bounded *at cost*: 20 positions x 5% = at most 100%
    of capital. The script reports both peak exposure at cost (must be <= 100%)
    and peak exposure marked to market, which can exceed 100% simply because
    prices rose while the positions were open.

Trading rules are unchanged from the original sample: enter and exit at that
day's real Close, side BUY, quantity > 0, one open trade per strategy per
symbol, every trade force-closed on the symbol's last bar, symbols with fewer
than 50 bars skipped. Signals use the unadjusted Close, because that is the
price a trader actually pays; sizing uses the same price.

results.csv formulas (identical to v_strategy_performance):

  * total_pnl    = sum over trades of quantity * (exit_price - entry_price)
  * total_return = total_pnl / capital
  * max_drawdown = min(equity / running_max(equity) - 1), equity = capital +
                   cumulative realised P&L by exit date
  * sharpe       = mean(r) / sample_std(r) * sqrt(252), r = daily realised P&L
                   / capital, over every TRADING day from the first entry to the
                   last exit (zero on days with no exit), risk-free rate 0
  * win_rate     = fraction of trades with positive P&L

Deterministic: same input file, same output files.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

import load_staging

ROOT = Path(__file__).resolve().parent.parent
CAPITAL = 100_000
POSITION_PCT = 0.05          # each entry commits 5% of the starting capital
MAX_OPEN_POSITIONS = 20      # so exposure cannot exceed 20 x 5% = 100% of capital
LOOKBACK = 50                # longest warm-up: the 50-day SMA
BENCHMARK_SYMBOLS = {"^GSPC"}   # an index is a benchmark, not something we trade

STRATEGIES = [
    {"strategy_name": "SMA Crossover 20/50", "strategy_type": "Trend following",
     "description": "Long when the 20-day SMA crosses above the 50-day SMA; exit when it crosses back below.",
     "parameters": f"fast=20, slow=50, position_pct=5%, max_open={MAX_OPEN_POSITIONS}",
     "trader_name": "TrendBot", "trader_type": "System"},
    {"strategy_name": "RSI 14 Mean Reversion", "strategy_type": "Mean reversion",
     "description": "Long when RSI(14) falls below 30 and crosses back above; exit at RSI 70.",
     "parameters": f"rsi=14, oversold=30, overbought=70, position_pct=5%, max_open={MAX_OPEN_POSITIONS}",
     "trader_name": "ReversionBot", "trader_type": "System"},
    {"strategy_name": "20-Day Breakout", "strategy_type": "Breakout",
     "description": "Long when the close breaks above the highest close of the previous 20 days; exit 10 days later.",
     "parameters": f"channel=20, hold=10, position_pct=5%, max_open={MAX_OPEN_POSITIONS}",
     "trader_name": "BreakoutBot", "trader_type": "System"},
]


def sma_crossover(bars):
    """(entry index, exit index) pairs. One open trade per symbol."""
    fast = bars.close.rolling(20).mean()
    slow = bars.close.rolling(50).mean()
    above = (fast > slow) & slow.notna()
    trades, entry = [], None
    for i in range(1, len(bars)):
        if entry is None and above.iloc[i] and not above.iloc[i - 1]:
            entry = i
        elif entry is not None and not above.iloc[i]:
            trades.append((entry, i)); entry = None
    if entry is not None:
        trades.append((entry, len(bars) - 1))          # force-close on the last bar
    return trades


def rsi_mean_reversion(bars):
    """Long on RSI(14) < 30 crossing back above 30; exit at RSI > 70."""
    delta = bars.close.diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs))
    trades, entry = [], None
    for i in range(len(rsi)):
        if rsi.isna().iloc[i]:
            continue
        if entry is None and rsi.iloc[i] < 30 and (i == 0 or rsi.iloc[i] > rsi.iloc[i - 1]):
            entry = i
        elif entry is not None and rsi.iloc[i] > 70:
            trades.append((entry, i)); entry = None
    if entry is not None:
        trades.append((entry, len(bars) - 1))          # force-close on the last bar
    return trades


def twenty_day_breakout(bars):
    """Long on a close above the highest close of the previous 20 days; exit 10 days later."""
    high20 = bars.close.shift(1).rolling(20).max()
    trades, i = [], 20
    while i < len(bars) - 1:
        if bars.close.iloc[i] > high20.iloc[i]:
            exit_i = min(i + 10, len(bars) - 1)
            trades.append((i, exit_i))
            i = exit_i + 1                                       # one open trade at a time
        else:
            i += 1
    return trades


RULES = {"SMA Crossover 20/50": sma_crossover, "RSI 14 Mean Reversion": rsi_mean_reversion,
         "20-Day Breakout": twenty_day_breakout}


def size_position(capital, price):
    """floor(5% of capital / price). 0 means the trade is not affordable and is skipped."""
    if price is None or price <= 0 or np.isnan(price):
        return 0
    return int(np.floor(capital * POSITION_PCT / price))


def simulate(strategy, symbol_bars, max_trades, capital=CAPITAL):
    """Turn raw entry/exit signals into sized, capital-constrained trades.

    Walks every signal in time order across all symbols, because the 20-open-
    position limit is a portfolio-level constraint, not a per-symbol one.
    Returns (trades, skipped_for_capital, skipped_for_limit).
    """
    signals = []
    for sym, bars in symbol_bars.items():
        for entry_i, exit_i in RULES[strategy](bars):
            signals.append((bars.date[entry_i], bars.date[exit_i], sym, entry_i, exit_i,
                            float(bars.close[entry_i]), float(bars.close[exit_i])))
    signals.sort(key=lambda s: (s[0], s[2], s[1]))          # by entry date, then symbol

    trades = []
    open_positions = {}          # symbol -> (exit_date, quantity, entry_price)
    skipped_capital = skipped_limit = 0

    for entry_date, exit_date, sym, entry_i, exit_i, entry_price, exit_price in signals:
        # Close everything whose exit day is on or before this entry day. A trade
        # held from entry up to (not including) exit, so an exit on the same day
        # frees the slot for the new entry.
        for s in [s for s, (xd, _, _) in open_positions.items() if xd <= entry_date]:
            del open_positions[s]

        if max_trades and len(trades) >= max_trades:
            break
        if sym in open_positions:            # at most one open trade per strategy per symbol
            continue
        if len(open_positions) >= MAX_OPEN_POSITIONS:
            skipped_limit += 1
            continue
        qty = size_position(capital, entry_price)
        if qty <= 0:
            skipped_capital += 1
            continue

        trades.append({"strategy_name": strategy, "symbol": sym, "side": "BUY",
                       "entry_date": entry_date, "exit_date": exit_date, "quantity": qty,
                       "entry_price": entry_price, "exit_price": exit_price,
                       "daily_values": list(zip(bars.date[entry_i:exit_i], bars.adj[entry_i:exit_i]))})
        open_positions[sym] = (exit_date, qty, entry_price)

    return trades, skipped_capital, skipped_limit


def exposure_report(trades, capital=CAPITAL):
    """Peak concurrent exposure, as a fraction of capital.

    Two numbers, because the sizing rule constrains two different things:

    * at_cost - sum of entry prices of the open positions. This is what the
      5%-per-position, 20-position rule actually bounds: 20 x 5% = 100% of
      capital, so <= 1.0 is the pass condition.
    * at_market - the same positions valued at their CURRENT close, measured
      over the days they are open. This can exceed 1.0 simply because prices
      rose while the positions were held. It is marked-to-market exposure, not
      over-spending, and is what the report should quote if it shows an
      exposure-over-capital chart.

    Returns (peak_at_cost, peak_at_market), both as fractions of capital.
    """
    if not trades:
        return 0.0, 0.0

    cost_events = []
    for t in trades:
        value = t["quantity"] * t["entry_price"]
        cost_events.append((t["entry_date"], value))
        cost_events.append((t["exit_date"], -value))
    cost_events.sort(key=lambda e: (e[0], e[1]))     # exits before entries on a day
    running = peak_cost = 0.0
    for _, delta in cost_events:
        running += delta
        peak_cost = max(peak_cost, running)

    # Mark-to-market exposure. The sizing rule bounds what we SPEND, but a
    # position's value moves with the market, so exposure at market is measured
    # on the adjusted close: it is the economically meaningful value of the
    # holding, and it stays comparable if a company splits while we hold it.
    by_day = {}
    for t in trades:
        for day, adj in t["daily_values"]:
            by_day[day] = by_day.get(day, 0.0) + t["quantity"] * adj
    peak_market = max(by_day.values()) if by_day else 0.0
    return peak_cost / capital, peak_market / capital


def results_for(name, t, trading_days, capital=CAPITAL):
    """Same formulas as dw.v_strategy_performance. trading_days covers the whole
    file; the daily series is sliced to first entry .. last exit."""
    pnl = t.quantity * (t.exit_price - t.entry_price)
    daily_pnl = pnl.groupby(t.exit_date).sum()
    days = [d for d in trading_days if t.entry_date.min() <= d <= t.exit_date.max()]
    r = daily_pnl.reindex(days, fill_value=0.0) / capital
    equity = capital + daily_pnl.reindex(days, fill_value=0.0).cumsum()
    drawdown = (equity / equity.cummax() - 1).min()
    std = r.std()                     # pandas: sample std (ddof=1), matches STDDEV_SAMP
    sharpe = r.mean() / std * np.sqrt(252) if std > 0 else 0.0
    return {"strategy_name": name, "start_date": t.entry_date.min(), "end_date": t.exit_date.max(),
            "num_trades": len(t), "win_rate": round(float((pnl > 0).mean()), 4),
            "total_pnl": round(float(pnl.sum()), 6), "total_return": round(float(pnl.sum() / capital), 6),
            "max_drawdown": round(float(drawdown), 6), "sharpe": round(float(sharpe), 6)}


def main():
    p = argparse.ArgumentParser(description="Generate the simulated backtest source CSVs.")
    p.add_argument("--csv", type=Path, default=ROOT / "data" / "sp500_stocks.csv")
    p.add_argument("--out", type=Path, default=ROOT / "data" / "backtest")
    p.add_argument("--max-trades", type=int, default=8,
                   help="trades per strategy; 0 means no limit (the full backtest)")
    p.add_argument("--all-tickers", action="store_true",
                   help="trade every ticker with enough history, not just the default few")
    p.add_argument("--capital", type=float, default=CAPITAL,
                   help=f"starting capital per strategy (default {CAPITAL:,})")
    args = p.parse_args()

    # Same reader as the ETL: blank calendar rows are dropped the same way, and
    # the backtest can never see a bar the warehouse did not.
    raw = load_staging.extract(args.csv)
    clean, _, info = load_staging.transform(raw)
    # Close prices used for the sizing rule. Trading strategies are simulated
    # on the UNADJUSTED close, but a split halves that price without halving
    # the position's real value, so an exposure figure built from raw closes
    # would be wrong. Adjusted close keeps the series comparable across splits.
    df = (clean[["ticker", "trade_date", "close_price", "adj_close"]]
          .rename(columns={"ticker": "symbol", "trade_date": "date", "close_price": "close",
                           "adj_close": "adj"})
          .dropna(subset=["close"])
          .drop_duplicates(["symbol", "date"])
          .sort_values(["symbol", "date"]))
    df["adj"] = df["adj"].fillna(df["close"])
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df[~df.symbol.isin(BENCHMARK_SYMBOLS)]
    trading_days = sorted(df.date.unique())

    symbols = sorted(df.symbol.unique()) if args.all_tickers else ["AAPL", "MSFT", "NVDA", "AMZN"]
    symbols = [s for s in symbols if s in set(df.symbol)]
    by_symbol = {k: g.reset_index(drop=True) for k, g in df.groupby("symbol")}
    skipped = [s for s in symbols if s not in by_symbol or len(by_symbol[s]) < LOOKBACK]
    symbol_bars = {s: by_symbol[s] for s in symbols if s in by_symbol and len(by_symbol[s]) >= LOOKBACK}

    rows = []
    print(f"Prices: {len(df):,} bars, {df.symbol.nunique()} tickers, "
          f"{trading_days[0]}..{trading_days[-1]}; {info['blank_skipped']:,} blank rows skipped by the loader")
    print(f"Tickers traded: {len(symbol_bars)} (skipped {len(skipped)} with < {LOOKBACK} bars)")
    for s in STRATEGIES:
        name = s["strategy_name"]
        trades, skip_cap, skip_lim = simulate(name, symbol_bars, args.max_trades, args.capital)
        peak_cost, peak_market = exposure_report(trades, args.capital)
        rows.extend(trades)
        print(f"  {name}: {len(trades):,} trades, peak exposure {peak_cost * 100:.1f}% at cost, "
              f"{peak_market * 100:.1f}% at market"
              f" (skipped {skip_cap} unaffordable, {skip_lim} over the {MAX_OPEN_POSITIONS}-position limit)")

    trades = pd.DataFrame(rows).sort_values(["strategy_name", "symbol", "entry_date"])
    results = pd.DataFrame([results_for(n, g, trading_days, args.capital)
                            for n, g in trades.groupby("strategy_name")])

    args.out.mkdir(parents=True, exist_ok=True)
    strategies = pd.DataFrame(STRATEGIES)
    strategies["initial_capital"] = args.capital
    strategies.to_csv(args.out / "strategies.csv", index=False)
    trades.drop(columns=["daily_values"]).to_csv(args.out / "trades.csv", index=False)
    results.to_csv(args.out / "results.csv", index=False)
    print(f"\nWrote {len(STRATEGIES)} strategies, {len(trades):,} trades, {len(results)} results to {args.out}")
    print("\nResults (capital ${:,.0f} per strategy):".format(args.capital))
    print(results[["strategy_name", "num_trades", "win_rate", "total_return", "max_drawdown", "sharpe"]]
          .to_string(index=False))
    if skipped:
        print(f"\nSkipped tickers (fewer than {LOOKBACK} bars): {', '.join(skipped[:15])}"
              + (f" ... and {len(skipped) - 15} more" if len(skipped) > 15 else ""))


if __name__ == "__main__":
    main()
