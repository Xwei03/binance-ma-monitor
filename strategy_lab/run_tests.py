#!/usr/bin/env python3
"""Isolated 15m/1h/4h/1d strategy research harness."""
from __future__ import annotations
import json
import argparse
from pathlib import Path
import numpy as np
import pandas as pd

OUT = Path("strategy_lab/results")
DATA = Path("strategy_lab/data")
FEE, SLIPPAGE, ATR_N, HOLD_BARS = 0.0005, 0.0002, 14, 24
RULES = {"15m":"15min", "1h":"1h", "4h":"4h", "1d":"1D"}

def synthetic_15m(n=32000, seed=20261216):
    rng = np.random.default_rng(seed)
    regime = np.resize(np.array([0.000035,0.00012,-0.000025,-0.00013,0.0,0.00016]), n)
    vol = np.resize(np.array([0.0008,0.0012,0.0009,0.0013,0.00055,0.0015]), n)
    ret = regime + rng.normal(0, vol, n)
    close = 40000*np.exp(np.cumsum(ret))
    op = np.r_[close[0], close[:-1]]
    wick = np.abs(rng.normal(0.00055,0.00025,n))*close
    return pd.DataFrame({
        "timestamp":pd.date_range("2025-01-01",periods=n,freq="15min",tz="UTC"),
        "open":op,"high":np.maximum(op,close)+wick,"low":np.minimum(op,close)-wick,
        "close":close,"volume":rng.lognormal(8.0,0.6,n)*(1+np.minimum(np.abs(ret)/0.002,2))
    })

def load_base(allow_synthetic=False):
    files = sorted(DATA.glob("*.csv"))
    if not files:
        if allow_synthetic:
            return synthetic_15m(), "synthetic_15m"
        raise RuntimeError(
            "No real market data found in strategy_lab/data/. "
            "Synthetic data is disabled for scheduled tests; "
            "use --allow-synthetic only for a software smoke test."
        )
    # One canonical 15m source avoids mixing symbols or timeframes. Filename should identify symbol.
    f = next((p for p in files if p.stem.lower().endswith(("_15m","-15m"))), None)
    if f is None:
        raise ValueError("Place one verified 15m CSV in strategy_lab/data/; filename must end in _15m.csv.")
    d = pd.read_csv(f)
    required = ["timestamp","open","high","low","close","volume"]
    if not set(required).issubset(d.columns):
        raise ValueError("CSV columns required: "+",".join(required))
    d["timestamp"] = pd.to_datetime(d.timestamp,utc=True)
    for c in required[1:]:
        d[c] = pd.to_numeric(d[c],errors="coerce")
    d = d.dropna(subset=required).sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
    if len(d)<500:
        raise ValueError("Need at least 500 clean 15m candles.")
    return d, "historical_csv_15m"

def aggregate(base, rule):
    if rule=="15min":
        return base.copy()
    z=base.set_index("timestamp")
    # Input timestamp is candle OPEN time; right-labelled/left-closed bars become available at close.
    out=z.resample(rule,label="right",closed="left").agg(
        open=("open","first"),high=("high","max"),low=("low","min"),
        close=("close","last"),volume=("volume","sum")).dropna().reset_index()
    return out

def enrich(d, higher):
    x=d.copy()
    prev=x.close.shift(1)
    tr=pd.concat([x.high-x.low,(x.high-prev).abs(),(x.low-prev).abs()],axis=1).max(axis=1)
    x["atr"]=tr.rolling(ATR_N,min_periods=ATR_N).mean()
    x["ema20"]=x.close.ewm(span=20,adjust=False).mean()
    x["ema50"]=x.close.ewm(span=50,adjust=False).mean()
    x["vol_ratio"]=x.volume/x.volume.rolling(20).mean().shift(1)
    mid=x.close.rolling(20).mean()
    sd=x.close.rolling(20).std(ddof=0)
    x["bb_width"]=(4*sd/mid).replace([np.inf,-np.inf],np.nan)
    x["bb_rank"]=x.bb_width.rolling(100,min_periods=80).apply(lambda a:float(np.mean(a<=a[-1])),raw=True)
    x["prior_high"]=x.high.rolling(20).max().shift(1)
    x["prior_low"]=x.low.rolling(20).min().shift(1)
    x["near_high"]=(x.prior_high-x.close).abs()<=0.8*x.atr
    x["near_low"]=(x.close-x.prior_low).abs()<=0.8*x.atr
    # Only completed higher-timeframe candles are merged onto each lower-timeframe candle.
    for label, h in higher.items():
        hh=h[["timestamp","close"]].copy()
        hh[label+"_ema20"]=hh.close.ewm(span=20,adjust=False).mean()
        hh[label+"_ema50"]=hh.close.ewm(span=50,adjust=False).mean()
        hh=hh[["timestamp",label+"_ema20",label+"_ema50"]]
        x=pd.merge_asof(x.sort_values("timestamp"),hh.sort_values("timestamp"),
                        on="timestamp",direction="backward",allow_exact_matches=True)
    return x

def signals(x, higher_labels):
    up=(x.ema20>x.ema50)
    dn=(x.ema20<x.ema50)
    for lab in higher_labels:
        up &= x[lab+"_ema20"]>x[lab+"_ema50"]
        dn &= x[lab+"_ema20"]<x[lab+"_ema50"]
    brk_l=x.close>x.prior_high
    brk_s=x.close<x.prior_low
    return {
      "A_breakout_baseline":(brk_l,brk_s),
      "B_breakout_volume_mtf":(brk_l&(x.vol_ratio>=1.5)&up,brk_s&(x.vol_ratio>=1.5)&dn),
      "C_squeeze_early_watch":((x.bb_rank<=0.20)&x.near_high&up,(x.bb_rank<=0.20)&x.near_low&dn)
    }

def backtest(x, pair):
    longs,shorts=pair
    trades=[]
    idx=np.flatnonzero((longs|shorts).fillna(False).to_numpy())
    for i in idx:
        if i+1>=len(x) or pd.isna(x.atr.iloc[i]) or x.atr.iloc[i]<=0: continue
        side=1 if bool(longs.iloc[i]) else -1
        entry=float(x.open.iloc[i+1])*(1+SLIPPAGE*side)
        atr=float(x.atr.iloc[i]); stop=entry-side*1.5*atr; target=entry+side*2.5*atr
        end=min(i+1+HOLD_BARS,len(x)-1); exit_price=None; reason="time"; exit_i=end
        for j in range(i+1,end+1):
            hi,lo=float(x.high.iloc[j]),float(x.low.iloc[j])
            hit_sl=(lo<=stop) if side==1 else (hi>=stop)
            hit_tp=(hi>=target) if side==1 else (lo<=target)
            if hit_sl: exit_price,reason,exit_i=stop,"stop",j; break
            if hit_tp: exit_price,reason,exit_i=target,"target",j; break
        if exit_price is None: exit_price=float(x.close.iloc[exit_i])
        exit_price*=1-SLIPPAGE*side
        net=side*(exit_price/entry-1)-2*FEE
        trades.append((net,reason))
    if not trades:
        return {"trades":0,"win_rate_pct":None,"profit_factor":None,"net_return_pct":0.0,"max_drawdown_pct":0.0}
    r=np.array([t[0] for t in trades]); eq=np.cumprod(1+r); peak=np.maximum.accumulate(np.r_[1.,eq])[1:]
    wins=r[r>0]; losses=r[r<0]
    pf=float(wins.sum()/abs(losses.sum())) if len(losses) else ("infinite" if len(wins) else None)
    return {"trades":len(r),"win_rate_pct":round(float((r>0).mean()*100),2),
      "profit_factor":round(pf,3) if isinstance(pf,float) else pf,
      "net_return_pct":round(float((eq[-1]-1)*100),2),
      "max_drawdown_pct":round(float(abs((eq/peak-1).min())*100),2),
      "stop_count":sum(t[1]=="stop" for t in trades),"target_count":sum(t[1]=="target" for t in trades),
      "time_exit_count":sum(t[1]=="time" for t in trades)}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--timeframes",default="15m,1h,4h,1d",help="Comma-separated timeframes to backtest")
    parser.add_argument("--allow-synthetic",action="store_true",
                        help="Explicitly allow synthetic data for a software smoke test only")
    args=parser.parse_args()
    selected=[v.strip() for v in args.timeframes.split(",") if v.strip()]
    unknown=set(selected)-set(RULES)
    if unknown:
        raise ValueError("Unknown timeframes: "+",".join(sorted(unknown)))
    if not selected:
        raise ValueError("At least one timeframe must be selected.")
    OUT.mkdir(parents=True,exist_ok=True)
    base,mode=load_base(args.allow_synthetic)
    frames={tf:aggregate(base,rule) for tf,rule in RULES.items()}
    higher_map={"15m":["1h","4h","1d"],"1h":["4h","1d"],"4h":["1d"],"1d":[]}
    report={"mode":mode,"source_timeframe":"15m","timeframes":{},
      "warning":"Synthetic results are software smoke tests only, not evidence of a trading edge. Historical CSV must be verified and tested out-of-sample.",
      "assumptions":{"fee_per_side":FEE,"slippage_per_side":SLIPPAGE,"stop_atr":1.5,"target_atr":2.5,"max_hold_bars":HOLD_BARS,
      "timestamp_semantics":"CSV timestamp is UTC candle OPEN time; higher-timeframe bars are available only after close."}}
    for tf in selected:
        d=frames[tf]
        higher={h:frames[h] for h in higher_map[tf]}
        x=enrich(d,higher)
        report["timeframes"][tf]={"candles":len(x),"start":str(x.timestamp.iloc[0]),"end":str(x.timestamp.iloc[-1]),
          "variants":{k:backtest(x,v) for k,v in signals(x,higher_map[tf]).items()}}
    report["selected_timeframes"]=selected
    report["multi_timeframe_note"]="15m signals use completed 1h/4h/1d trend filters; 1h uses completed 4h/1d; 4h uses completed 1d; 1d is standalone."
    (OUT/"strategy_lab_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=="__main__": main()
