# Strategy Lab — isolated Binance real-market research

This research system runs from the `strategy-lab` branch. The workflow definition is on `main`, but its checkout explicitly targets `strategy-lab`.

## Production safety boundary

- Production remains on `main`; this lab is never merged automatically.
- Do not modify `monitor.py`, the production `monitor.yml`, `bus_state.json`, production caches, or Feishu settings.
- No Feishu webhook, no messages, no exchange account, and no orders.
- The lab uses public Binance market data only.
- One unified workflow performs symbol discovery, rolling-24h quote-volume filtering, K-line collection, A/B/C backtests and report upload. The old standalone hourly/daily WebSocket test workflows and helper script have been retired.
- The formal monitor continues to use its existing external alarm/manual trigger at the hour. The lab is scheduled separately and must not alter that schedule.

## Universe

- All active Binance USD-M contracts settled in USDT with perpetual contract types (`PERPETUAL` and `TRADIFI_PERPETUAL`); dated delivery contracts are excluded. When exchange metadata is available, the workflow filters `status=TRADING`, `quoteAsset=USDT`, and the perpetual contract type.
- Eligible only when rolling 24-hour quote turnover is at least 10,000,000 USDT (`quoteVolume` from the REST snapshot or `q` from WebSocket ticker events).
- The collector first attempts Binance public `exchangeInfo` and 24-hour ticker snapshots. If REST is region-blocked or unavailable, it falls back to official WebSocket discovery and per-symbol ticker streams. Missing ticker responses are reported as an incomplete universe; they are never silently treated as zero volume or as a complete scan.

## Data collection

- Historical 15m OHLCV: Binance public USD-M Futures archive at `data.binance.vision`, monthly ZIPs with SHA-256 checksum verification.
- Recent complete UTC days: daily archive ZIPs, retried until published.
- Latest candle: Binance USD-M market WebSocket `@kline_15m`; only events with `k.x == true` are accepted.
- Every run starts before the target candle close and evaluates after the close plus five minutes.
- 1h, 4h and 1d bars are aggregated from closed 15m bars. Higher-timeframe filters are matched by candle close time, so an unfinished higher-timeframe candle cannot leak into a signal.
- Per-symbol history, live updates, missing bars and coverage are kept separate; symbols are never concatenated into one price series.
- At the daily UTC 00:05 run, the workflow also uploads a seven-day real 15m OHLCV snapshot so individual signal windows can be inspected against the actual candles.
- The current eligible universe is applied to historical data. This creates survivorship bias and must be stated when interpreting results.

## Schedule

The single workflow starts listening ahead of each 15m close and completes evaluation five minutes after the close, at UTC minutes `:05`, `:20`, `:35`, and `:50`.
- Every slot: 15m.
- UTC `:05` slot: also 1h.
- Every fourth UTC hour at `:05`: also 4h.
- UTC 00:05: also 1d.

GitHub Actions may delay scheduled jobs. If a run starts outside its safe pre-close window or misses the closed event, it must report incomplete data rather than substitute an unfinished candle.

## Strategy candidates

1. A — 20-candle breakout baseline.
2. B — breakout + relative-volume confirmation + completed higher-timeframe trend alignment.
3. C — volatility-compression early-watch candidate near a 20-candle range edge, aligned with trend. Treat this as an experimental candidate, not a live entry recommendation.

Backtests use next-candle open entries, ATR 1.5 stop, ATR 2.5 target, maximum 24 bars, 0.05% fee per side and 0.02% slippage per side. If stop and target are both touched in one candle, stop is assumed first.

## Reports and interpretation

Artifacts include the eligible universe, collection coverage, per-symbol results, and aggregate A/B/C comparisons for each due timeframe. A run with missing ticker, insufficient history or missing target candles is marked incomplete and must not be treated as a full-market result.

Synthetic data is disabled by default. It can be used only with the explicit `--allow-synthetic` option for software smoke tests, never for strategy-performance claims.

Before any strategy change is considered, inspect the actual candles around the individual signals, not just the aggregate win rate. Compare the same symbols and sample windows, account for fees/slippage, and use chronological out-of-sample validation.
