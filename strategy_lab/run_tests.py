#!/usr/bin/env python3
"""Isolated strategy research harness. Uses synthetic OHLCV only unless CSVs are supplied."""
from __future__ import annotations
import json, math
from pathlib import Path
import numpy as np
import pandas as pd

OUT = Path("strategy_lab/results")
DATA = Path("strategy_lab/data")
FEE = 0.0005
SLIPPAGE = 0.0002
ATR_N = 14
HOLD_BARS = 24

def synthetic_data(n=12000, seed=20261216):
    rng = np.random.default_rng(seed)
    # Alternating regimes make this a software smoke test, not a market-performance sample.
    regimes = np.repeat([0.00015, 0.00065, -0.00012, -0.0007, 0.0, 0.0009], n // 6 + 1)[:n]
    vol = np.repeat([0.002, 0.003, 0.0022, 0.0032, 0.0013, 0.004], n // 6 + 1)[:n]
    ret = regimes + rng.normal(0, vol, n)
    close = 40000 * np.exp(np.cumsum(ret))
    open_ = np.r_[close[0], close[:-1]]
    spread = np.abs(rng.normal(0.0014, 0.0007, n)) * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    volume = rng.lognormal(8.2, 0.65, n) * (1 + np.minimum(np.abs(ret) / 0.01, 2))
    ts = pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "open": open_, "high": high, "low": low, "close": close, "volume": volume})

def load_data():
    files = sorted(DATA.glob("*.csv"))
    if not files:
        return {"SYNTHETIC_SMOKE_TEST": synthetic_data()}, "synthetic"
    result = {}
    for f in files:
        d = pd.read_csv(f)
        required = {"timestamp", "open", "high", "low", "close", "volume"}
        if not required.issubset(d.columns):
            raise ValueError(f"{f}: required columns are {sorted(required)}")
        d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True)
        d = d.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
        for c in ["open", "high", "low", "close", "volume"]:
            d[c] = pd.to_numeric(d[c], errors="coerce")
        d = d.dropna(subset=list(required)).reset_index(drop=True)
        if len(d) < 500:
            raise ValueError(f"{f}: need at least 500 clean candles")
        result[f.stem] = d
    return result, "historical_csv"

def indicators(d):
    x = d.copy()
    pc = x.close.shift(1)
    tr = pd.concat([(x.high-x.low), (x.high-pc).abs(), (x.low-pc).abs()], axis=1).max(axis=1)
    x["atr"] = tr.rolling(ATR_N, min_periods=ATR_N).mean()
    x["ema20"] = x.close.ewm(span=20, adjust=False).mean()
    x["ema50"] = x.close.ewm(span=50, adjust=False).mean()
    x["ema200"] = x.close.ewm(span=200, adjust=False).mean()
    x["vol_ratio"] = x.volume / x.volume.rolling(20).mean().shift(1)
    # Prior completed 4h candle only: right-labelled/right-closed, then backward as-of.
    h = x.set_index("timestamp").resample("4h", label="right", closed="right").agg(
        open=("open","first"), high=("high","max"), low=("low","min"), close=("close","last")
    ).dropna()
    h["htf_ema20"] = h.close.ewm(span=20, adjust=False).mean()
    h["htf_ema50"] = h.close.ewm(span=50, adjust=False).mean()
    h = h[["htf_ema20","htf_ema50"]].reset_index()
    x = pd.merge_asof(x.sort_values("timestamp"), h.sort_values("timestamp"), on="timestamp", direction="backward", allow_exact_matches=True)
    mid = x.close.rolling(20).mean()
    sd = x.close.rolling(20).std(ddof=0)
    x["bb_width"] = (4 * sd / mid).replace([np.inf,-np.inf], np.nan)
    x["bb_width_rank"] = x.bb_width.rolling(100, min_periods=80).apply(
        lambda a: float(np.mean(a <= a[-1])), raw=True
    )
    x["prior_high"] = x.high.rolling(20).max().shift(1)
    x["prior_low"] = x.low.rolling(20).min().shift(1)
    x["near_high"] = (x.prior_high - x.close).abs() <= 0.8 * x.atr
    x["near_low"] = (x.close - x.prior_low).abs() <= 0.8 * x.atr
    return x

def make_signals(x):
    # A: basic 20-bar close breakout, used only as a research baseline.
    a_long = x.close > x.prior_high
    a_short = x.close < x.prior_low
    # B: breakout + relative volume + completed higher-timeframe trend alignment.
    trend_up = (x.ema20 > x.ema50) & (x.htf_ema20 > x.htf_ema50)
    trend_dn = (x.ema20 < x.ema50) & (x.htf_ema20 < x.htf_ema50)
    b_long = a_long & (x.vol_ratio >= 1.5) & trend_up
    b_short = a_short & (x.vol_ratio >= 1.5) & trend_dn
    # C: squeeze watchlist candidate; proximity is an alert candidate, not an entry.
    squeeze = x.bb_width_rank <= 0.20
    c_long = squeeze & x.near_high & trend_up
    c_short = squeeze & x.near_low & trend_dn
    return {"A_breakout_baseline": (a_long,a_short),
            "B_breakout_volume_mtf": (b_long,b_short),
            "C_squeeze_early_watch": (c_long,c_short)}

def backtest(x, sig):
    longs, shorts = sig
    trades = []
    # Signal is known only at candle close; enter at next candle open with adverse slippage.
    for i in np.flatnonzero((longs | shorts).fillna(False).to_numpy()):
        if i + 1 >= len(x) or pd.isna(x.atr.iloc[i]) or x.atr.iloc[i] <= 0:
            continue
        side = 1 if bool(longs.iloc[i]) else -1
        entry = float(x.open.iloc[i+1]) * (1 + SLIPPAGE * side)
        atr = float(x.atr.iloc[i])
        stop = entry - side * 1.5 * atr
        target = entry + side * 2.5 * atr
        exit_price, reason, exit_i = None, "time", min(i+1+HOLD_BARS, len(x)-1)
        for j in range(i+1, min(i+1+HOLD_BARS, len(x))):
            hi, lo = float(x.high.iloc[j]), float(x.low.iloc[j])
            hit_sl = lo <= stop if side == 1 else hi >= stop
            hit_tp = hi >= target if side == 1 else lo <= target
            if hit_sl:  # conservative if both levels occur inside the same candle
                exit_price, reason, exit_i = stop, "stop", j
                break
            if hit_tp:
                exit_price, reason, exit_i = target, "target", j
                break
        if exit_price is None:
            exit_price = float(x.close.iloc[exit_i])
        exit_price *= (1 - SLIPPAGE * side)
        gross = side * (exit_price / entry - 1)
        net = gross - 2*FEE
        trades.append({"signal_time": str(x.timestamp.iloc[i]), "entry_time": str(x.timestamp.iloc[i+1]),
                       "side": "long" if side==1 else "short", "net_return": net, "exit": reason})
    if not trades:
        return {"trades":0,"win_rate_pct":None,"profit_factor":None,"net_return_pct":0.0,"max_drawdown_pct":0.0}
    r = np.array([t["net_return"] for t in trades], dtype=float)
    equity = np.cumprod(1+r)
    peak = np.maximum.accumulate(np.r_[1.0,equity])[1:]
    dd = equity/peak-1
    wins, losses = r[r>0], r[r<0]
    pf = float(wins.sum()/abs(losses.sum())) if len(losses) and abs(losses.sum())>0 else (None if not len(wins) else "infinite")
    return {"trades":len(r),"win_rate_pct":round(float((r>0).mean()*100),2),
            "profit_factor":round(pf,3) if isinstance(pf,float) else pf,
            "net_return_pct":round(float((equity[-1]-1)*100),2),
            "max_drawdown_pct":round(float(abs(dd.min())*100),2),
            "stop_count":sum(t["exit"]=="stop" for t in trades),
            "target_count":sum(t["exit"]=="target" for t in trades),
            "time_exit_count":sum(t["exit"]=="time" for t in trades)}

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    datasets, mode = load_data()
    report = {"mode":mode,"warning":"Synthetic results are software smoke tests only, not evidence of trading edge. CSV results require verified exchange, symbol, timeframe, date range and fees.",
              "assumptions":{"fee_per_side":FEE,"slippage_per_side":SLIPPAGE,"stop_atr":1.5,"target_atr":2.5,"max_hold_bars":HOLD_BARS},
              "datasets":{}}
    for name, raw in datasets.items():
        x = indicators(raw)
        variants = make_signals(x)
        report["datasets"][name] = {"candles":len(x),"start":str(x.timestamp.iloc[0]),"end":str(x.timestamp.iloc[-1]),
                                    "variants":{k:backtest(x,v) for k,v in variants.items()}}
    (OUT/"strategy_lab_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__ == "__main__":
    main()
