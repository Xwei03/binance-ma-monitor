#!/usr/bin/env python3
"""Multi-symbol, multi-timeframe strategy lab. Real closed Binance candles by default."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd

OUT=Path("strategy_lab/results")
DATA=Path("strategy_lab/data")
FEE,SLIPPAGE,ATR_N,HOLD_BARS=0.0005,0.0002,14,24
RULES={"15m":"15min","1h":"1h","4h":"4h","1d":"1D"}
HIGHER={"15m":["1h","4h","1d"],"1h":["4h","1d"],"4h":["1d"],"1d":[]}
VARIANTS=("A_breakout_baseline","B_breakout_volume_mtf","C_squeeze_early_watch")

def synthetic_15m(n=32000,seed=20261216):
    rng=np.random.default_rng(seed)
    regime=np.resize(np.array([.000035,.00012,-.000025,-.00013,0,.00016]),n)
    vol=np.resize(np.array([.0008,.0012,.0009,.0013,.00055,.0015]),n)
    ret=regime+rng.normal(0,vol,n)
    close=40000*np.exp(np.cumsum(ret)); op=np.r_[close[0],close[:-1]]
    wick=np.abs(rng.normal(.00055,.00025,n))*close
    return pd.DataFrame({"timestamp":pd.date_range("2025-01-01",periods=n,freq="15min",tz="UTC"),
      "open":op,"high":np.maximum(op,close)+wick,"low":np.minimum(op,close)-wick,
      "close":close,"volume":rng.lognormal(8,.6,n)*(1+np.minimum(np.abs(ret)/.002,2))})

def load_bases(allow_synthetic=False):
    bases={}; skipped={}
    universe_file=DATA.parent/"universe.txt"
    if not universe_file.exists():
        raise RuntimeError("Missing current eligible universe file; run the Binance discovery stage first.")
    symbols=[s.strip().upper() for s in universe_file.read_text().splitlines() if s.strip()]
    if not symbols:
        raise RuntimeError("Eligible Binance universe is empty; refusing to backtest.")
    for symbol in symbols:
        f=DATA/f"{symbol}_15m.csv"
        if not f.exists():
            skipped[symbol]="missing collected 15m data file"; continue
        try:
            d=pd.read_csv(f)
            req=["timestamp","open","high","low","close","volume"]
            if not set(req).issubset(d.columns):
                skipped[symbol]="missing required columns"; continue
            d["timestamp"]=pd.to_datetime(d.timestamp,utc=True,errors="coerce")
            for col in req[1:]: d[col]=pd.to_numeric(d[col],errors="coerce")
            d=d.dropna(subset=req).sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
            d=d[d.timestamp+pd.Timedelta(minutes=15)<=pd.Timestamp.now(tz="UTC")]
            if len(d)<500:
                skipped[symbol]=f"only {len(d)} closed 15m bars; minimum is 500"; continue
            bases[symbol]=d
        except Exception as exc:
            skipped[symbol]=f"{type(exc).__name__}: {exc}"
    if not bases and allow_synthetic:
        bases["SYNTHETIC_ONLY"]=synthetic_15m()
        return bases,skipped,"synthetic_15m"
    if not bases:
        raise RuntimeError("No current eligible symbol has 500 or more verified closed 15m candles.")
    return bases,skipped,"binance_usdm_public_data"


def aggregate(base,rule):
    if rule=="15min":
        return base.copy()
    z=base.set_index("timestamp")
    required_bars={"1h":4,"4h":16,"1D":96}[rule]
    d=z.resample(rule,label="right",closed="left").agg(
      open=("open","first"),high=("high","max"),low=("low","min"),
      close=("close","last"),volume=("volume","sum"),bars=("close","count")).dropna().reset_index()
    # Discard partial higher-timeframe candles; only complete groups of 15m bars are valid.
    d=d[d.bars==required_bars].drop(columns=["bars"]).reset_index(drop=True)
    # Keep candle timestamps at their OPEN; the close time is open + timeframe.
    d["timestamp"]=d.timestamp-pd.Timedelta(rule)
    return d


def enrich(d,higher,timeframe):
    x=d.copy()
    x["decision_time"]=x.timestamp+pd.Timedelta(RULES[timeframe])
    prev=x.close.shift(1)
    tr=pd.concat([x.high-x.low,(x.high-prev).abs(),(x.low-prev).abs()],axis=1).max(axis=1)
    x["atr"]=tr.rolling(ATR_N,min_periods=ATR_N).mean()
    x["ema20"]=x.close.ewm(span=20,adjust=False).mean()
    x["ema50"]=x.close.ewm(span=50,adjust=False).mean()
    x["vol_ratio"]=x.volume/x.volume.rolling(20).mean().shift(1)
    mid=x.close.rolling(20).mean(); sd=x.close.rolling(20).std(ddof=0)
    x["bb_width"]=(4*sd/mid).replace([np.inf,-np.inf],np.nan)
    x["bb_rank"]=x.bb_width.rolling(100,min_periods=80).rank(pct=True)
    x["prior_high"]=x.high.rolling(20).max().shift(1)
    x["prior_low"]=x.low.rolling(20).min().shift(1)
    x["near_high"]=(x.prior_high-x.close).abs()<=.8*x.atr
    x["near_low"]=(x.close-x.prior_low).abs()<=.8*x.atr
    for label,h in higher.items():
        hh=h[["timestamp","close"]].copy()
        hh[label+"_ema20"]=hh.close.ewm(span=20,adjust=False).mean()
        hh[label+"_ema50"]=hh.close.ewm(span=50,adjust=False).mean()
        hh["close_time"]=hh.timestamp+pd.Timedelta(RULES[label])
        hh=hh[["close_time",label+"_ema20",label+"_ema50"]]
        x=pd.merge_asof(x.sort_values("decision_time"),hh.sort_values("close_time"),
          left_on="decision_time",right_on="close_time",direction="backward",allow_exact_matches=True)
        x=x.drop(columns=["close_time"])
    return x.sort_values("timestamp").reset_index(drop=True)

def signals(x,higher_labels):
    up=x.ema20>x.ema50; dn=x.ema20<x.ema50
    for lab in higher_labels:
        up &= x[lab+"_ema20"]>x[lab+"_ema50"]
        dn &= x[lab+"_ema20"]<x[lab+"_ema50"]
    long=x.close>x.prior_high; short=x.close<x.prior_low
    return {
      "A_breakout_baseline":(long,short),
      "B_breakout_volume_mtf":(long&(x.vol_ratio>=1.5)&up,short&(x.vol_ratio>=1.5)&dn),
      "C_squeeze_early_watch":((x.bb_rank<=.20)&x.near_high&up,(x.bb_rank<=.20)&x.near_low&dn)
    }

def backtest(x,pair):
    longs,shorts=pair; trades=[]; trade_samples=[]; sample_count=0; next_free=0
    idx=np.flatnonzero((longs|shorts).fillna(False).to_numpy())
    for i in idx:
        if i+1>=len(x) or i+1<next_free or pd.isna(x.atr.iloc[i]) or x.atr.iloc[i]<=0: continue
        side=1 if bool(longs.iloc[i]) else -1
        entry_bar=i+1
        raw_entry=float(x.open.iloc[entry_bar])
        entry=raw_entry*(1+SLIPPAGE*side)
        atr=float(x.atr.iloc[i]); stop=entry-side*1.5*atr; target=entry+side*2.5*atr
        end=min(i+HOLD_BARS,len(x)-1); exit_price=None; reason="time"; exit_i=end
        for j in range(entry_bar,end+1):
            hi,lo=float(x.high.iloc[j]),float(x.low.iloc[j])
            hit_sl=(lo<=stop) if side==1 else (hi>=stop)
            hit_tp=(hi>=target) if side==1 else (lo<=target)
            if hit_sl: exit_price,reason,exit_i=stop,"stop",j; break
            if hit_tp: exit_price,reason,exit_i=target,"target",j; break
        if exit_price is None: exit_price=float(x.close.iloc[exit_i])
        exit_price*=1-SLIPPAGE*side
        net=side*(exit_price/entry-1)-2*FEE
        trades.append((net,reason))
        next_free=exit_i+1
        sample_count+=1
        trade_samples.append({
          "signal_time":x.timestamp.iloc[i].isoformat(),"side":"LONG" if side==1 else "SHORT",
          "signal_candle":{"open":float(x.open.iloc[i]),"high":float(x.high.iloc[i]),"low":float(x.low.iloc[i]),"close":float(x.close.iloc[i]),"volume":float(x.volume.iloc[i])},
          "prior_range":{"high":None if pd.isna(x.prior_high.iloc[i]) else float(x.prior_high.iloc[i]),"low":None if pd.isna(x.prior_low.iloc[i]) else float(x.prior_low.iloc[i])},
          "atr":atr,"relative_volume":None if pd.isna(x.vol_ratio.iloc[i]) else float(x.vol_ratio.iloc[i]),
          "indicator_context":{
            col:float(x[col].iloc[i]) for col in x.columns
            if (col in ("ema20","ema50","bb_width","bb_rank","vol_ratio")
                or col.endswith("_ema20") or col.endswith("_ema50"))
            and pd.notna(x[col].iloc[i])
          },
          "entry_time":x.timestamp.iloc[entry_bar].isoformat(),
          "entry_candle":{"open":float(x.open.iloc[entry_bar]),"high":float(x.high.iloc[entry_bar]),"low":float(x.low.iloc[entry_bar]),"close":float(x.close.iloc[entry_bar])},
          "entry_price_with_slippage":round(entry,12),"stop":round(stop,12),"target":round(target,12),
          "exit_time":x.timestamp.iloc[exit_i].isoformat(),
          "exit_candle":{"open":float(x.open.iloc[exit_i]),"high":float(x.high.iloc[exit_i]),"low":float(x.low.iloc[exit_i]),"close":float(x.close.iloc[exit_i])},
          "exit_price_with_slippage":round(exit_price,12),"exit_reason":reason,"net_return_pct":round(net*100,4)
        })
        if len(trade_samples)>50:
            trade_samples.pop(0)
    if not trades:
        return {"trades":0,"win_rate_pct":None,"profit_factor":None,"net_return_pct":0.0,
          "max_drawdown_pct":0.0,"gross_profit_pct":0.0,"gross_loss_pct":0.0,"trade_samples":[]}
    r=np.array([t[0] for t in trades]); eq=np.cumprod(1+r)
    peak=np.maximum.accumulate(np.r_[1.,eq])[1:]
    wins=r[r>0]; losses=r[r<0]
    gp=float(wins.sum()*100); gl=float(abs(losses.sum())*100)
    pf=gp/gl if gl else ("infinite" if gp else None)
    return {"trades":len(r),"win_rate_pct":round(float((r>0).mean()*100),2),
      "profit_factor":round(pf,3) if isinstance(pf,float) else pf,
      "net_return_pct":round(float((eq[-1]-1)*100),2),
      "max_drawdown_pct":round(float(abs((eq/peak-1).min())*100),2),
      "gross_profit_pct":round(gp,3),"gross_loss_pct":round(gl,3),
      "stop_count":sum(t[1]=="stop" for t in trades),
      "target_count":sum(t[1]=="target" for t in trades),
      "time_exit_count":sum(t[1]=="time" for t in trades),
      "trade_samples":trade_samples[-50:],"trade_samples_truncated":sample_count>50}
def summarize(rows):
    if not rows: return {"symbols_tested":0,"total_trades":0}
    valid=[v for v in rows.values() if v.get("trades",0)>0]
    total=sum(v.get("trades",0) for v in rows.values())
    gp=sum(v.get("gross_profit_pct",0) for v in rows.values())
    gl=sum(v.get("gross_loss_pct",0) for v in rows.values())
    return {
      "symbols_tested":len(rows),"total_trades":total,
      "mean_net_return_pct":round(float(np.mean([v["net_return_pct"] for v in rows.values()])),2),
      "median_net_return_pct":round(float(np.median([v["net_return_pct"] for v in rows.values()])),2),
      "mean_win_rate_pct":round(float(np.mean([v["win_rate_pct"] for v in valid if v["win_rate_pct"] is not None])),2) if valid else None,
      "combined_profit_factor":round(gp/gl,3) if gl else ("infinite" if gp else None),
      "mean_max_drawdown_pct":round(float(np.mean([v["max_drawdown_pct"] for v in rows.values()])),2)
    }

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--timeframes",default="15m,1h,4h,1d")
    ap.add_argument("--allow-synthetic",action="store_true")
    args=ap.parse_args()
    selected=[v.strip() for v in args.timeframes.split(",") if v.strip()]
    if not selected or set(selected)-set(RULES): raise ValueError("Invalid --timeframes")
    OUT.mkdir(parents=True,exist_ok=True)
    bases,skipped,mode=load_bases(args.allow_synthetic)
    collection_path=OUT/"collection_report.json"
    collection=json.loads(collection_path.read_text()) if collection_path.exists() else None
    per_tf={}
    frames_by_symbol={symbol:{k:aggregate(base,rule) for k,rule in RULES.items()}
                      for symbol,base in bases.items()}
    for tf in selected:
        per_symbol={}
        for symbol,frames in frames_by_symbol.items():
            d=frames[tf]
            if len(d)<100:
                skipped.setdefault(symbol,{})[tf]=f"only {len(d)} bars; minimum is 100 for this timeframe"
                continue
            higher={h:frames[h] for h in HIGHER[tf]}
            x=enrich(d,higher,tf)
            per_symbol[symbol]={"candles":len(x),"start":x.timestamp.iloc[0].isoformat(),
              "end":x.timestamp.iloc[-1].isoformat(),
              "variants":{name:backtest(x,pair) for name,pair in signals(x,HIGHER[tf]).items()}}
        variants={}
        for name in VARIANTS:
            rows={s:v["variants"][name] for s,v in per_symbol.items()}
            variants[name]={"summary":summarize(rows),"by_symbol":rows}
        per_tf[tf]={"symbols_tested":len(per_symbol),"by_symbol":per_symbol,"variants":variants}
    report={
      "mode":mode,"source":"Binance USD-M Futures public 15m klines (Data Vision monthly/daily archives + closed WebSocket candles)",
      "universe_filter":"all Binance USD-M USDT perpetuals with rolling 24h quote turnover q >= 10,000,000 USDT",
      "historical_universe_note":"Current eligible universe is applied to historical data; survivorship bias is present.",
      "timeframes":per_tf,"selected_timeframes":selected,
      "current_eligible_symbols":sorted(bases),
      "skipped_symbols":skipped,
      "data_quality":collection,
      "assumptions":{"fee_per_side":FEE,"slippage_per_side":SLIPPAGE,"stop_atr":1.5,"target_atr":2.5,
        "max_hold_bars":HOLD_BARS,"same_candle_stop_target":"stop first",
        "position_overlap":"one open position per symbol/strategy/timeframe; signals during an open trade are skipped",
        "higher_timeframe_alignment":"Only completed higher-timeframe candles are merged."},
      "warnings":[
        "Current-universe filtering creates survivorship bias in historical results.",
        "The initial history window is six completed monthly archives; daily timeframe has a much smaller sample than 15m.",
        "Results are exploratory and are not live-trading validation. Inspect individual signals against their actual candles before changing production."
      ]
    }
    (OUT/"strategy_lab_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"mode":mode,"symbols_tested":len(bases),"timeframes":{k:v["symbols_tested"] for k,v in per_tf.items()},
      "skipped_symbols":len(skipped),"report":"strategy_lab/results/strategy_lab_report.json"},ensure_ascii=False))
    for tf, tf_result in per_tf.items():
        for name, result in tf_result["variants"].items():
            print(f"SUMMARY {tf} {name}: {json.dumps(result['summary'], ensure_ascii=False)}")
if __name__=="__main__": main()
