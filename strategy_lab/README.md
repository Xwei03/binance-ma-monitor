# Strategy Lab (isolated branch)

This is an experimental research area. It is intentionally separate from the production monitor.

## Safety boundary
- Branch: `strategy-lab`
- No edits to `monitor.py`, `monitor.yml`, the production state file, or Feishu settings.
- No Feishu webhook, no messages, no exchange account, no orders.
- No scheduled workflow. The workflow is manual-only.
- Production remains on `main`; this branch is not merged.

## First test
The initial run uses deterministic synthetic OHLCV data to verify that indicator calculations, signal generation, next-candle entries, conservative same-candle stop handling, fees, slippage, and report generation work. **Synthetic performance is not evidence of a trading edge.**

Three candidates:
1. A — simple 20-candle breakout baseline.
2. B — breakout + relative-volume confirmation + completed 4h trend alignment.
3. C — volatility-compression early-watch candidate near a 20-candle range edge, aligned with trend. C is a watchlist alert, not a market entry recommendation.

## Historical test data
Put verified CSV files in `strategy_lab/data/` with columns:
`timestamp,open,high,low,close,volume`.
Timestamps are parsed as UTC. Use closed candles only. Include the symbol, timeframe and source in the filename/metadata when reporting results. Do not mix symbols/timeframes in one CSV.

Before drawing conclusions, use a chronological train/validation/test split, compare the same periods and symbols, include realistic fees/slippage, inspect individual signal candles, and run a lookahead-bias check. A successful synthetic run does not satisfy these steps.

## Run
```bash
pip install -r strategy_lab/requirements.txt
python strategy_lab/run_tests.py
```
