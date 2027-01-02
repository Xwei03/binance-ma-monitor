import os, time, json, random, math, requests, pandas as pd
from datetime import datetime, timezone, timedelta
BASE = "https://openapi.okx.com"
PROXY = os.getenv("OKX_PROXY", "")
WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")
BJ_TZ = timezone(timedelta(hours=8))
STATE = "bus_state.json"
UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Mozilla/5.0 (X11; Linux x86_64) Chrome/119.0.0.0 Safari/537.36"
]
TF = {"1H": ("1H", 300, 73, 6), "1D": ("1D", 300, 72, 4)}
MAX_HOLD = {"1H": 100, "1D": 30}
CHASE_ATR = {"1H": 2.5, "1D": 1.5}
GAP_ATR = {"1H": 2.5, "1D": 2.5}
GAP_CAP = {"1H": 0.04, "1D": 0.10}
DEDUP_BARS, COOL_BARS = 8, 12
KEEP_SENT_DAYS, KEEP_RESULT_DAYS = 110, 7
MAX_SEND_PER_SCAN, MAX_LIVE, MIN_VOL, MAX_SHADOW = 20, 20, 10000000, 300
CN = {"1H": "1小时", "1D": "1天"}
DIR = {"LONG": "做多", "SHORT": "做空"}
TYP = {
    "PREPARE_R": "埋伏确认",
    "PREPARE_C": "埋伏候选",
    "TREND_R": "趋势确认",
    "TREND_C": "趋势候选",
    "BREAKOUT": "突破",
    "LAB_A": "实验室A基线突破",
    "LAB_B": "实验室B量能多周期",
    "LAB_C": "实验室C挤压预警",
    "LAB_D": "实验室D回踩确认",
    "LAB_E": "实验室E末端过滤",
    "LAB_F": "实验室F盈利保护",
    "LAB_G": "实验室G反转承接确认",
    "LAB_H": "实验室H假突破收回确认",
    "LAB_I": "实验室I突破末端过滤增强",
    "LAB_J": "实验室J假突破趋势确认",
    "LAB_K": "实验室K趋势突破位置量能过滤",
    "LAB_L": "实验室L最大止损距离过滤",
    "LAB_M": "实验室M Opus完整规则版",
    "LAB_N": "实验室N逆势突破结构确认",
    "LAB_O": "实验室O高波动追空过滤",
    "LAB_P": "实验室P突破末端过热过滤",
    "LAB_Q": "实验室Q震荡埋伏结构确认",
    "SLTP_CURRENT": "止盈止损对照-现行",
    "SLTP_OPUS": "止盈止损对照-Opus",
    "SLTP_STRUCTURE": "止盈止损对照-优化结构"
}
cache, btc_cache, stop, last_req = {}, {}, False, [0.0]
invalid_instruments = set()
review_diag_cache = {}

def hdr():
    return {"User-Agent": random.choice(UAS), "Accept": "application/json", "Referer": "https://www.okx.com/"}

def now_bj(): return datetime.now(BJ_TZ)
def log(*args): print(*args)

def valid_trade_levels(side, entry, sl, tp):
    try:
        entry, sl, tp = float(entry), float(sl), float(tp)
        if not all(math.isfinite(x) and x > 0 for x in (entry, sl, tp)):
            return False
        if side == "LONG":
            return sl < entry < tp
        if side == "SHORT":
            return tp < entry < sl
        return False
    except (TypeError, ValueError, OverflowError):
        return False

def tf_run(tf):
    return datetime.now(timezone.utc).hour == 0 if tf == "1D" else True

def throttle():
    wait = last_req[0] + (0.3 + random.random() * 0.3) - time.time()
    if wait > 0: time.sleep(wait)
    last_req[0] = time.time()

def get(path, p=None):
    global stop
    if stop: return
    for i in range(5):
        try:
            throttle()
            kw = {"params": p or {}, "timeout": 20, "headers": hdr()}
            if PROXY: kw["proxies"] = {"http": PROXY, "https": PROXY}
            r = requests.get(BASE + path, **kw)
            if r.status_code in (403, 451):
                stop = True
                log("[OKX_ACCESS_BLOCKED]", r.status_code, path)
                return
            if r.status_code == 418:
                time.sleep(min(10 * (i + 1), 30))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(min(3 * 2**i, 30))
                continue
            r.raise_for_status()
            x = r.json()
            if not isinstance(x, dict):
                log("[OKX_BAD_RESPONSE]", path, type(x).__name__)
                return
            if x.get("code") == "0":
                return x.get("data", [])
            if x.get("code") == "50011":
                time.sleep(min(3 * 2**i, 30))
                continue
            if x.get("code") == "51001" and path.endswith("/market/candles") and (p or {}).get("instId"):
                invalid_instruments.add(str((p or {}).get("instId")))
                log("[OKX_INVALID_INSTRUMENT]", (p or {}).get("instId"), x.get("code"), str(x.get("msg", ""))[:160])
                return
            log("[OKX_API_ERROR]", path, x.get("code"), str(x.get("msg", ""))[:160])
            return
        except requests.HTTPError as e:
            log("[OKX_HTTP_ERROR]", path, str(e)[:160])
            return
        except Exception as e:
            log("[OKX_REQUEST_RETRY]", path, type(e).__name__, str(e)[:160])
            if i < 4: time.sleep(min(2**i * 2, 20))
    log("[OKX_REQUEST_FAILED]", path)
    return

def coins():
    instruments = get("/api/v5/public/instruments", {"instType": "SWAP"})
    tickers = get("/api/v5/market/tickers", {"instType": "SWAP"})
    if not isinstance(instruments, list) or not isinstance(tickers, list):
        log("[COINS] OKX instruments/tickers unavailable")
        return []
    live = {
        x.get("instId") for x in instruments
        if x.get("instCategory") == "1"
        and x.get("settleCcy") == "USDT"
        and x.get("state") == "live"
        and str(x.get("instId", "")).endswith("-USDT-SWAP")
    }
    # OKX reports derivative 24h volume in base currency; multiplying by last
    # converts it to an approximate USDT notional, matching the legacy filter.
    vol = {}
    for x in tickers:
        try:
            vol[x["instId"]] = float(x.get("volCcy24h", 0) or 0) * float(x.get("last", 0) or 0)
        except (KeyError, TypeError, ValueError):
            continue
    valid = [s for s in live if vol.get(s, 0) >= MIN_VOL]
    log("[COINS] OKX USDT perpetual >= 10M USDT estimated turnover:", len(valid))
    return sorted(valid, key=lambda x: vol.get(x, 0), reverse=True)

def candles(sym, bar, n=300):
    k = (sym, bar, n)
    if k in cache and time.time() - cache[k][0] < 30: return cache[k][1]
    api_bar = "1Dutc" if bar == "1D" else bar
    x = get("/api/v5/market/candles", {
        "instId": sym, "bar": api_bar, "limit": str(min(int(n), 300))
    })
    if not isinstance(x, list) or not x: return
    try:
        rows = [
            [int(a[0]), float(a[1]), float(a[2]), float(a[3]), float(a[4]), float(a[5]), a[8]]
            for a in reversed(x)
        ]
        d = pd.DataFrame(rows, columns=["ts","o","h","l","c","v","ok"])
        d = d[d.ok == "1"].reset_index(drop=True)
        bar_ms = {"1D":86400000, "4H":14400000, "1H":3600000,
                  "15m":900000, "5m":300000, "1m":60000}.get(bar)
        if bar_ms and len(d):
            d = d[d.ts + bar_ms <= int(time.time() * 1000)].reset_index(drop=True)
        if len(d) < 12: return
        d = d.drop(columns=["ok"])
        cache[k] = (time.time(), d)
        return d
    except Exception as e:
        log("[OKX_KLINES_PARSE_ERROR]", sym, bar, type(e).__name__, str(e)[:160])
        return

def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def atr(d):
    p = d.c.shift()
    return pd.concat([d.h - d.l, (d.h - p).abs(), (d.l - p).abs()], axis=1).max(axis=1).rolling(14).mean()

def find_swing_levels(d, tf, p, side, use_close=True, av=None):
    n_l, n_r = 5, (2 if tf == "1H" else 3)
    look = 500 if tf == "1H" else 90
    arr_h, arr_l, arr_o, arr_c, arr_v = d.h.iloc[-look:-1].values, d.l.iloc[-look:-1].values, d.o.iloc[-look:-1].values, d.c.iloc[-look:-1].values, d.v.iloc[-look:-1].values
    m = len(arr_h)
    if m < n_l + n_r + 1: return []
    avg_vol = d.v.iloc[-21:-1].mean() or 1
    cands = []
    for i in range(n_l, m - n_r):
        if side == "res" and arr_h[i] >= arr_h[i-n_l:i].max() and arr_h[i] >= arr_h[i+1:i+n_r+1].max() and arr_h[i] > p:
            if arr_c[i+1:].max() > arr_h[i]: continue
            if use_close and av is not None:
                wick, body = arr_h[i] - max(arr_o[i], arr_c[i]), abs(arr_c[i] - arr_o[i])
                if wick > 2.0 * body and wick > 0.8 * av: continue
            price = arr_h[i]
            hits = int(((arr_h > price - price*0.005) & (arr_h < price + price*0.005)).sum())
            cands.append((price, (arr_v[i] / avg_vol) * (1 + (i/m)) + hits * 0.5, i))
        elif side == "sup" and arr_l[i] <= arr_l[i-n_l:i].min() and arr_l[i] <= arr_l[i+1:i+n_r+1].min() and arr_l[i] < p:
            if arr_c[i+1:].min() < arr_l[i]: continue
            if use_close and av is not None:
                wick, body = min(arr_o[i], arr_c[i]) - arr_l[i], abs(arr_c[i] - arr_o[i])
                if wick > 2.0 * body and wick > 0.8 * av: continue
            price = arr_l[i]
            hits = int(((arr_l > price - price*0.005) & (arr_l < price + price*0.005)).sum())
            cands.append((price, (arr_v[i] / avg_vol) * (1 + (i/m)) + hits * 0.5, i))
    if not cands: return []
    cands.sort(key=lambda x: -x[1])
    used, merged = [False] * len(cands), []
    for i in range(len(cands)):
        if used[i]: continue
        price, score, idx = cands[i][0], cands[i][1], cands[i][2]
        group, max_idx = [price], idx
        used[i] = True
        for j in range(i + 1, len(cands)):
            if not used[j] and abs(cands[j][0] - price) / price < 0.003:
                group.append(cands[j][0]); used[j] = True
                max_idx = max(max_idx, cands[j][2])
        merged.append((sum(group)/len(group), score, max_idx))
    merged = [x for x in merged if x[1] >= 0.5]
    merged.sort(key=lambda x: -x[2])
    return [(float(price), float(score)) for price, score, _ in merged]

def calc_sl(d, tf, p, side, a, sl_type="2k"):
    if sl_type == "2k":
        return min(d.l.iloc[-1], d.l.iloc[-2]) - 1.5 * a if side == "LONG" else max(d.h.iloc[-1], d.h.iloc[-2]) + 1.5 * a
    else:
        if side == "LONG":
            sup = find_swing_levels(d, tf, p, "sup", use_close=False)
            if not sup: return min(d.l.iloc[-1], d.l.iloc[-2]) - 1.5 * a
            return sup[0][0] - a
        else:
            res = find_swing_levels(d, tf, p, "res", use_close=False)
            if not res: return max(d.h.iloc[-1], d.h.iloc[-2]) + 1.5 * a
            return res[0][0] + a

def btc(bar):
    if bar in btc_cache: return btc_cache[bar]
    d = candles("BTC-USDT-SWAP", bar, 300)
    if d is None: return 0
    p, e20, e60 = d.c.iloc[-1], ema(d.c, 20).iloc[-1], ema(d.c, 60).iloc[-1]
    v = 15 if (e20 > e60 and p > e20) else -15 if (e20 < e60 and p < e20) else 0
    btc_cache[bar] = v
    return v

# 高精度大盘方向过滤
def get_btc_direction():
    try:
        d4 = candles("BTC-USDT-SWAP", "4H", 100)
        if d4 is None or len(d4) < 60:
            return "MID"
        p = d4.c.iloc[-1]
        e20s = ema(d4.c, 20)
        e60s = ema(d4.c, 60)
        e20 = e20s.iloc[-1]
        e60 = e60s.iloc[-1]
        a = atr(d4).iloc[-1]
        if pd.isna(a) or a <= 0:
            return "MID"
        diff = abs(e20 - e60)
        slope20 = e20 - e20s.iloc[-4]
        slope60 = e60 - e60s.iloc[-7]
        long_cond = (
            p > e20 and
            e20 > e60 and
            (diff > 0.22 * a or slope20 > 0.12 * a) and
            slope60 >= -0.05 * a
        )
        short_cond = (
            p < e20 and
            e20 < e60 and
            (diff > 0.22 * a or slope20 < -0.12 * a) and
            slope60 <= 0.05 * a
        )
        if long_cond:
            return "LONG"
        elif short_cond:
            return "SHORT"
        return "MID"
    except Exception:
        return "MID"

def get_btc_vol_status():
    try:
        d4 = candles("BTC-USDT-SWAP", "4H", 100)
        if d4 is None or len(d4) < 50: return "MID"
        a = atr(d4)
        recent_atr = a.iloc[-30:].dropna()
        if len(recent_atr) < 20: return "MID"
        current_atr = recent_atr.iloc[-1]
        pct_rank = (recent_atr < current_atr).mean()
        if pct_rank <= 0.35: return "LOW"
        if pct_rank >= 0.70: return "HIGH"
        return "MID"
    except Exception:
        return "MID"

def h4_filter(sym):
    d4 = candles(sym, "4H", 30)
    if d4 is None or len(d4) < 15: return 0
    a4 = atr(d4).iloc[-1]
    if pd.isna(a4) or a4 <= 0: return 0
    o, c, amp = d4.o.iloc[-1], d4.c.iloc[-1], d4.h.iloc[-1] - d4.l.iloc[-1]
    body = abs(c - o)
    if body < 0.5 * a4:
        return 0
    if amp > 1.5 * a4:
        return 1 if c > o else -1 if c < o else 0
    return 0

def bars_since(d, ts): return max(int(len(d[d.ts >= ts])) - 1, 0)

def load_state():
    defaults = {"sent":{}, "cool":{}, "live":[], "results":[], "shadow":[],
                "shadow_cool":{}, "sltp_compare":[], "sltp_cool":{},
                "score_observations":{}, "last_report":""}
    try:
        with open(STATE, encoding="utf8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return defaults
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"[STATE_READ_FAILED] {STATE}; refusing to overwrite existing state: {e}") from e
    if not isinstance(state, dict):
        raise RuntimeError(f"[STATE_INVALID] {STATE} root must be a JSON object; refusing to overwrite")
    for key, value in defaults.items():
        state.setdefault(key, value)
    return state

def save_state(st):
    with open(STATE + ".tmp", "w", encoding="utf8") as f: json.dump(st, f, ensure_ascii=False)
    os.replace(STATE + ".tmp", STATE)

def archive_history(st):
    """Append-only settlement archive; never replace a damaged ledger with an empty one."""
    path = "history_ledger.json"
    try:
        with open(path, encoding="utf8") as f:
            ledger = json.load(f)
    except FileNotFoundError:
        ledger = {"version": 1, "settled": {}, "daily": {}}
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"[LEDGER_READ_FAILED] {path}; refusing to overwrite existing history: {e}") from e
    if not isinstance(ledger, dict):
        raise RuntimeError(f"[LEDGER_INVALID] {path} root must be a JSON object; refusing to overwrite")
    ledger.setdefault("settled", {})
    ledger.setdefault("daily", {})
    for r in st.get("results", []):
        sig_ts = r.get("sig_ts") or r.get("alert_ts") or r.get("rec_ts") or r.get("ts", 0)
        reasons = ",".join(sorted(r.get("reasons", [])))
        key = "|".join(map(str, [int(bool(r.get("shadow"))), r.get("sym", ""),
            r.get("tf", ""), r.get("dir", ""), r.get("type", ""), sig_ts, reasons]))
        ledger["settled"].setdefault(key, r)
    with open(path + ".tmp", "w", encoding="utf8") as f:
        json.dump(ledger, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def archive_daily_snapshot(day, live, shadow_live, sltp_live):
    """Refresh UTC-day totals without silently resetting a damaged history ledger."""
    path = "history_ledger.json"
    try:
        with open(path, encoding="utf8") as f:
            ledger = json.load(f)
    except FileNotFoundError:
        ledger = {"version": 1, "settled": {}, "daily": {}}
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"[LEDGER_READ_FAILED] {path}; refusing to overwrite existing history: {e}") from e
    if not isinstance(ledger, dict):
        raise RuntimeError(f"[LEDGER_INVALID] {path} root must be a JSON object; refusing to overwrite")
    rows = list(ledger.setdefault("settled", {}).values())
    by_day = {}
    for row in rows:
        stamp = int(row.get("rec_ts", 0) / 1000) if row.get("rec_ts") else int(row.get("ts", 0))
        if stamp <= 0:
            continue
        settled_day = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d")
        bucket = by_day.setdefault(settled_day, {"formal": [], "shadow": []})
        bucket["shadow" if row.get("shadow") else "formal"].append(row)
    daily = ledger.setdefault("daily", {})
    count = lambda items: {k: sum(1 for r in items if r.get("result") == k)
                           for k in ("WIN", "LOSS", "BE", "TIMEOUT", "ERROR")}
    for settled_day, bucket in by_day.items():
        old = daily.get(settled_day, {})
        daily[settled_day] = {
            "updated_at": int(time.time()),
            "formal_settled": count(bucket["formal"]),
            "shadow_settled": count(bucket["shadow"]),
            "formal_active": old.get("formal_active"),
            "shadow_active": old.get("shadow_active"),
            "sltp_compare_active": old.get("sltp_compare_active")
        }
    daily[day] = {
        "updated_at": int(time.time()),
        "formal_settled": count(by_day.get(day, {}).get("formal", [])),
        "shadow_settled": count(by_day.get(day, {}).get("shadow", [])),
        "formal_active": len(live),
        "shadow_active": len(shadow_live),
        "sltp_compare_active": len(sltp_live)
    }
    with open(path + ".tmp", "w", encoding="utf8") as f:
        json.dump(ledger, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)

def _num(v, digits=None):
    """Use significant digits for prices; preserve fixed decimal precision when requested."""
    try:
        x = float(v)
        if pd.isna(x) or not math.isfinite(x): return None
        if digits is None:
            places = 7 - math.floor(math.log10(abs(x))) if x != 0 else 8
        else:
            places = int(digits)
        return round(x, places)
    except (TypeError, ValueError, OverflowError):
        return None

def _price(v):
    """Format exchange prices as plain decimals, never scientific notation."""
    try:
        x = float(v)
        if not math.isfinite(x): return "-"
        if x == 0: return "0"
        places = min(18, max(0, 14 - math.floor(math.log10(abs(x)))))
        return f"{x:.{places}f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError, OverflowError):
        return "-"

def review_diagnostics(d, signal_ts, timeframe="1H"):
    """Closed-candle diagnostics only; descriptive fields, never used to create live signals."""
    if d is None or len(d) < 30: return {}
    x = d.reset_index(drop=True).copy()
    c, h, l, o, v = x.c, x.h, x.l, x.o, x.v
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, 200)
    a = atr(x)
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - 100 / (1 + rs)
    rsi = rsi.where(loss != 0, 100)
    macd_line = ema(c, 12) - ema(c, 26)
    macd_signal = ema(macd_line, 9)
    macd_hist = macd_line - macd_signal
    up, down = h.diff(), -l.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    prev_c = c.shift(1)
    tr = pd.concat([(h-l), (h-prev_c).abs(), (l-prev_c).abs()], axis=1).max(axis=1)
    atr_w = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    di_plus = 100 * plus_dm.ewm(alpha=1/14, adjust=False, min_periods=14).mean() / atr_w.replace(0, float("nan"))
    di_minus = 100 * minus_dm.ewm(alpha=1/14, adjust=False, min_periods=14).mean() / atr_w.replace(0, float("nan"))
    dx = 100 * (di_plus-di_minus).abs() / (di_plus+di_minus).replace(0, float("nan"))
    adx = dx.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    vol_avg = v.rolling(20, min_periods=5).mean()
    rel_vol = v / vol_avg.replace(0, float("nan"))
    atr_rank = a.rolling(100, min_periods=20).apply(
        lambda z: float((z <= z[-1]).sum()) * 100.0 / len(z), raw=True
    )

    # UTC-day anchored VWAP and previous UTC-day high/low.
    day_key = (x.ts // 86400000).astype("int64")
    typical = (h + l + c) / 3
    pv = typical * v
    cum_pv = pv.groupby(day_key).cumsum()
    cum_v = v.groupby(day_key).cumsum().replace(0, float("nan"))
    vwap = cum_pv / cum_v
    daily = x.assign(day=day_key).groupby("day").agg(pdh=("h", "max"), pdl=("l", "min"))
    daily["prev_pdh"], daily["prev_pdl"] = daily.pdh.shift(1), daily.pdl.shift(1)
    prev_map_h, prev_map_l = daily.prev_pdh.to_dict(), daily.prev_pdl.to_dict()

    # Confirmed 5-left/5-right pivots. A pivot is not exposed until all five
    # right-hand candles have closed, preventing look-ahead/repainting.
    swing_highs, swing_lows = [], []
    last_highs, last_lows, bos_events, struct_bias = [], [], [], []
    for i in range(len(x)):
        pivot_i = i - 5
        if pivot_i >= 5:
            wh = h.iloc[pivot_i-5:pivot_i+6]
            wl = l.iloc[pivot_i-5:pivot_i+6]
            ph, pl = h.iloc[pivot_i], l.iloc[pivot_i]
            if ph >= wh.max() and int((wh == ph).sum()) == 1:
                swing_highs.append((pivot_i, float(ph)))
            if pl <= wl.min() and int((wl == pl).sum()) == 1:
                swing_lows.append((pivot_i, float(pl)))
        hs = [z[1] for z in swing_highs[-2:]]
        ls = [z[1] for z in swing_lows[-2:]]
        last_highs.append(swing_highs[-1][1] if swing_highs else None)
        last_lows.append(swing_lows[-1][1] if swing_lows else None)
        if len(hs) == 2 and len(ls) == 2 and hs[-1] > hs[-2] and ls[-1] > ls[-2]:
            struct_bias.append("BULLISH")
        elif len(hs) == 2 and len(ls) == 2 and hs[-1] < hs[-2] and ls[-1] < ls[-2]:
            struct_bias.append("BEARISH")
        else:
            struct_bias.append("MIXED")
        prev_close = c.iloc[i-1] if i else float("nan")
        sh, sl = last_highs[-1], last_lows[-1]
        if sh is not None and c.iloc[i] > sh and (pd.isna(prev_close) or prev_close <= sh):
            bos_events.append("BREAK_UP")
        elif sl is not None and c.iloc[i] < sl and (pd.isna(prev_close) or prev_close >= sl):
            bos_events.append("BREAK_DOWN")
        else:
            bos_events.append("NONE")

    # Build completed 4H and UTC-daily candles from closed 1H bars; no extra API calls.
    htf_bias, daily_bias = ["N/A"] * len(x), ["N/A"] * len(x)
    if len(x) > 1 and int(x.ts.iloc[1] - x.ts.iloc[0]) == 3600000:
        bucket = (x.ts // 14400000).astype("int64")
        h4 = x.assign(bucket=bucket).groupby("bucket").agg(
            o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"), v=("v", "sum")
        )
        h4["ema20"], h4["ema50"] = ema(h4.c, 20), ema(h4.c, 50)
        h4["bias"] = ["UP" if q.c > q.ema50 and q.ema20 > q.ema50 else "DOWN" if q.c < q.ema50 and q.ema20 < q.ema50 else "FLAT" for _, q in h4.iterrows()]
        day_bucket = (x.ts // 86400000).astype("int64")
        day = x.assign(bucket=day_bucket).groupby("bucket").agg(c=("c", "last"))
        # 1H history spans about 12 days; use a short daily EMA pair so daily context is measurable without extra API calls.
        day["ema5"], day["ema10"] = ema(day.c, 5), ema(day.c, 10)
        day["bias"] = ["UP" if q.c > q.ema10 and q.ema5 > q.ema10 else "DOWN" if q.c < q.ema10 and q.ema5 < q.ema10 else "FLAT" for _, q in day.iterrows()]
        for i, ts in enumerate(x.ts):
            completed4 = int(ts // 14400000) - (0 if (int(ts) + 3600000) % 14400000 == 0 else 1)
            eligible4 = h4[h4.index <= completed4]
            eligible_d = day[day.index < int(ts // 86400000)]
            if len(eligible4): htf_bias[i] = str(eligible4.iloc[-1].bias)
            if len(eligible_d): daily_bias[i] = str(eligible_d.iloc[-1].bias)

    def candle_info(i):
        op, hi, lo, cl = float(o.iloc[i]), float(h.iloc[i]), float(l.iloc[i]), float(c.iloc[i])
        rng = max(hi-lo, 0.0)
        body = abs(cl-op)
        upper = hi-max(op,cl)
        lower = min(op,cl)-lo
        direction = "bull" if cl > op else "bear" if cl < op else "flat"
        pattern = "NONE"
        if rng <= 0:
            pattern = "FLAT"
        elif i > 0:
            po, pc = float(o.iloc[i-1]), float(c.iloc[i-1])
            if cl > op and pc < po and cl >= po and op <= pc: pattern = "BULLISH_ENGULFING"
            elif cl < op and pc > po and op >= pc and cl <= po: pattern = "BEARISH_ENGULFING"
            elif body/rng <= .10: pattern = "DOJI"
            elif lower >= 2*body and upper/rng <= .15: pattern = "HAMMER"
            elif upper >= 2*body and lower/rng <= .15: pattern = "SHOOTING_STAR"
            elif body/rng >= .90: pattern = "BULLISH_MARUBOZU" if cl > op else "BEARISH_MARUBOZU"
            elif hi < float(h.iloc[i-1]) and lo > float(l.iloc[i-1]): pattern = "INSIDE_BAR"
            elif hi > float(h.iloc[i-1]) and lo < float(l.iloc[i-1]): pattern = "OUTSIDE_BAR"
            elif pd.notna(a.iloc[i]) and rng >= 1.8*float(a.iloc[i]): pattern = "WIDE_RANGE_BULL" if cl > op else "WIDE_RANGE_BEAR"
        prev = float(c.iloc[i-1]) if i else None
        return {
            "direction": direction, "body_pct": _num(body/rng*100 if rng else 0, 2),
            "upper_wick_pct": _num(upper/rng*100 if rng else 0, 2),
            "lower_wick_pct": _num(lower/rng*100 if rng else 0, 2),
            "range_atr": _num(rng/float(a.iloc[i]) if pd.notna(a.iloc[i]) and a.iloc[i] else None, 3),
            "close_position_pct": _num((cl-lo)/rng*100 if rng else 50, 2),
            "gap_pct": _num((op-prev)/prev*100 if prev else None, 3),
            "pattern": pattern
        }

    # Select the signal candle (latest completed bar at/before signal timestamp).
    eligible_idx = [i for i, ts in enumerate(x.ts) if int(ts) <= int(signal_ts)]
    if not eligible_idx: return {}
    i = eligible_idx[-1]
    ci = candle_info(i)
    rv = _num(rel_vol.iloc[i], 3)
    rsi_v, mh, mh_prev = rsi.iloc[i], macd_hist.iloc[i], macd_hist.iloc[i-1] if i else float("nan")
    dp, dm, ax = di_plus.iloc[i], di_minus.iloc[i], adx.iloc[i]
    e20v, e50v, e200v = e20.iloc[i], e50.iloc[i], e200.iloc[i]
    htf = htf_bias[i]
    bull_vol = ci["direction"] == "bull"
    bear_vol = ci["direction"] == "bear"
    # Five 20-point pillars, split into measurable sub-factors. Directional, descriptive only.
    e20_prev3, rsi_prev3, adx_prev3 = e20.iloc[max(0, i-3)], rsi.iloc[max(0, i-3)], adx.iloc[max(0, i-3)]
    long_trend_parts = {"ema20_over_50":6 if e20v > e50v else 0, "ema50_over_200":6 if e50v > e200v else 0,
                        "close_over_ema20":4 if c.iloc[i] > e20v else 0, "ema20_rising":4 if e20v > e20_prev3 else 0}
    short_trend_parts = {"ema20_under_50":6 if e20v < e50v else 0, "ema50_under_200":6 if e50v < e200v else 0,
                         "close_under_ema20":4 if c.iloc[i] < e20v else 0, "ema20_falling":4 if e20v < e20_prev3 else 0}
    mh_prev2 = macd_hist.iloc[i-2] if i >= 2 else float("nan")
    rsi_num = float(rsi_v) if pd.notna(rsi_v) else None
    long_rsi = 6 if rsi_num is not None and 50 <= rsi_num <= 70 else 3 if rsi_num is not None and (45 <= rsi_num < 50 or 70 < rsi_num < 75) else 0
    short_rsi = 6 if rsi_num is not None and 30 <= rsi_num <= 50 else 3 if rsi_num is not None and (25 < rsi_num < 30 or 50 < rsi_num <= 55) else 0
    long_mom_parts = {"rsi_zone":long_rsi, "macd_positive":4 if pd.notna(mh) and mh > 0 else 0,
                      "macd_hist_rising":4 if pd.notna(mh) and pd.notna(mh_prev) and mh > mh_prev else 0,
                      "rsi_rising":3 if pd.notna(rsi_v) and pd.notna(rsi_prev3) and rsi_v > rsi_prev3 else 0,
                      "macd_acceleration":3 if pd.notna(mh) and pd.notna(mh_prev) and pd.notna(mh_prev2) and (mh-mh_prev) > (mh_prev-mh_prev2) else 0}
    short_mom_parts = {"rsi_zone":short_rsi, "macd_negative":4 if pd.notna(mh) and mh < 0 else 0,
                       "macd_hist_falling":4 if pd.notna(mh) and pd.notna(mh_prev) and mh < mh_prev else 0,
                       "rsi_falling":3 if pd.notna(rsi_v) and pd.notna(rsi_prev3) and rsi_v < rsi_prev3 else 0,
                       "macd_acceleration":3 if pd.notna(mh) and pd.notna(mh_prev) and pd.notna(mh_prev2) and (mh-mh_prev) < (mh_prev-mh_prev2) else 0}
    adx_num = float(ax) if pd.notna(ax) else None
    adx_points = 8 if adx_num is not None and adx_num >= 25 else 6 if adx_num is not None and adx_num >= 20 else 3 if adx_num is not None and adx_num >= 15 else 0
    adx_rising = 6 if pd.notna(ax) and pd.notna(adx_prev3) and ax > adx_prev3 else 0
    long_strength_parts = {"adx_strength":adx_points, "di_direction":6 if pd.notna(dp) and pd.notna(dm) and dp > dm else 0, "adx_rising":adx_rising}
    short_strength_parts = {"adx_strength":adx_points, "di_direction":6 if pd.notna(dp) and pd.notna(dm) and dm > dp else 0, "adx_rising":adx_rising}
    rv_num = float(rv) if rv is not None else None
    rv_points = 7 if rv_num is not None and rv_num >= 1.5 else 5 if rv_num is not None and rv_num >= 1.2 else 3 if rv_num is not None and rv_num >= 1.0 else 1 if rv_num is not None and rv_num >= .8 else 0
    close_pos = float(ci.get("close_position_pct") or 50)
    candle_long = 7 if bull_vol and close_pos >= 70 else 5 if bull_vol and close_pos >= 55 else 2 if bull_vol else 0
    candle_short = 7 if bear_vol and close_pos <= 30 else 5 if bear_vol and close_pos <= 45 else 2 if bear_vol else 0
    bos = bos_events[i]
    long_volume_parts = {"relative_volume":rv_points, "price_volume_confirmation":candle_long,
                         "breakout_volume_confirmation":6 if bos == "BREAK_UP" and rv_num is not None and rv_num >= 1.2 else 3 if bos == "BREAK_UP" else 0}
    short_volume_parts = {"relative_volume":rv_points, "price_volume_confirmation":candle_short,
                          "breakout_volume_confirmation":6 if bos == "BREAK_DOWN" and rv_num is not None and rv_num >= 1.2 else 3 if bos == "BREAK_DOWN" else 0}
    local_bias = "UP" if e20v > e50v and c.iloc[i] > e20v else "DOWN" if e20v < e50v and c.iloc[i] < e20v else "FLAT"
    daily = daily_bias[i]
    if htf == "N/A":
        long_mtf_parts = {"h1_h4_alignment":4, "h4_structure":3, "daily_alignment":3}
        short_mtf_parts = dict(long_mtf_parts)
    else:
        long_mtf_parts = {"h1_h4_alignment":8 if local_bias == "UP" and htf == "UP" else 0 if local_bias == "DOWN" and htf == "DOWN" else 4,
                          "h4_structure":6 if htf == "UP" else 0 if htf == "DOWN" else 3,
                          "daily_alignment":6 if daily == "UP" else 0 if daily == "DOWN" else 3}
        short_mtf_parts = {"h1_h4_alignment":8 if local_bias == "DOWN" and htf == "DOWN" else 0 if local_bias == "UP" and htf == "UP" else 4,
                           "h4_structure":6 if htf == "DOWN" else 0 if htf == "UP" else 3,
                           "daily_alignment":6 if daily == "DOWN" else 0 if daily == "UP" else 3}
    part_sum = lambda z: int(sum(z.values()))
    long_parts = {"trend":long_trend_parts, "momentum":long_mom_parts, "strength":long_strength_parts, "volume":long_volume_parts, "multi_timeframe":long_mtf_parts}
    short_parts = {"trend":short_trend_parts, "momentum":short_mom_parts, "strength":short_strength_parts, "volume":short_volume_parts, "multi_timeframe":short_mtf_parts}
    long_trend, short_trend = part_sum(long_trend_parts), part_sum(short_trend_parts)
    long_mom, short_mom = part_sum(long_mom_parts), part_sum(short_mom_parts)
    long_strength, short_strength = part_sum(long_strength_parts), part_sum(short_strength_parts)
    long_volume, short_volume = part_sum(long_volume_parts), part_sum(short_volume_parts)
    long_htf, short_htf = part_sum(long_mtf_parts), part_sum(short_mtf_parts)
    atrp = atr_rank.iloc[i]
    if pd.notna(atrp) and atrp >= 90: regime = "HIGH_VOLATILITY"
    elif c.iloc[i] > e200v and e200.iloc[i] > e200.iloc[max(0,i-5)] and pd.notna(ax) and ax >= 20: regime = "TREND_UP"
    elif c.iloc[i] < e200v and e200.iloc[i] < e200.iloc[max(0,i-5)] and pd.notna(ax) and ax >= 20: regime = "TREND_DOWN"
    else: regime = "RANGE"
    recent = []
    for j in range(max(0, i-4), i+1):
        z = candle_info(j)
        recent.append({"bars_ago": i-j, "ts": int(x.ts.iloc[j]), "o": _num(o.iloc[j]), "h": _num(h.iloc[j]),
                       "l": _num(l.iloc[j]), "c": _num(c.iloc[j]), "pattern": z["pattern"],
                       "direction": z["direction"], "body_pct": z["body_pct"],
                       "upper_wick_pct": z["upper_wick_pct"], "lower_wick_pct": z["lower_wick_pct"],
                       "close_position_pct": z["close_position_pct"], "rel_volume": _num(rel_vol.iloc[j],3)})
    day = int(day_key.iloc[i])
    return {
        "version": "opus_style_diagnostics_v1",
        "signal_candle_ts": int(x.ts.iloc[i]),
        "candle": ci,
        "trend": {"ema20": _num(e20v), "ema50": _num(e50v), "ema200": _num(e200v),
                  "ema20_gt_50": bool(e20v > e50v), "ema50_gt_200": bool(e50v > e200v),
                  "market_regime": regime, "htf_4h_bias": htf},
        "momentum": {"rsi14": _num(rsi_v,2), "macd": _num(macd_line.iloc[i]),
                     "macd_signal": _num(macd_signal.iloc[i]), "macd_hist": _num(mh)},
        "strength": {"adx14": _num(ax,2), "di_plus": _num(dp,2), "di_minus": _num(dm,2)},
        "volume_volatility": {"relative_volume20": rv, "atr14": _num(a.iloc[i]),
                              "atr_percentile100": _num(atrp,1)},
        "structure": {"bias": struct_bias[i], "last_confirmed_swing_high": _num(last_highs[i]),
                      "last_confirmed_swing_low": _num(last_lows[i]), "bos_event": bos_events[i],
                      "pivot_confirmation_bars": 5},
        "levels": {"vwap_utc_day": None if timeframe == "1D" else _num(vwap.iloc[i]),
                   "previous_utc_day_high": _num(prev_map_h.get(day)),
                   "previous_utc_day_low": _num(prev_map_l.get(day))},
        "scores": {"long": int(long_trend+long_mom+long_strength+long_volume+long_htf),
                   "short": int(short_trend+short_mom+short_strength+short_volume+short_htf),
                   "long_factors": {"trend":int(long_trend), "momentum":int(long_mom), "strength":int(long_strength), "volume":int(long_volume), "multi_timeframe":int(long_htf)},
                   "short_factors": {"trend":int(short_trend), "momentum":int(short_mom), "strength":int(short_strength), "volume":int(short_volume), "multi_timeframe":int(short_htf)},
                   "long_subscores":long_parts, "short_subscores":short_parts,
                   "note":"Five pillars, each 20 points, with directional sub-scores. Research only; not a live trigger."},
        "score_metrics": {"ema20":_num(e20v), "ema50":_num(e50v), "ema200":_num(e200v),
                          "ema20_slope_3":_num(e20v-e20_prev3), "rsi14":_num(rsi_v,2),
                          "rsi14_change_3":_num(rsi_v-rsi_prev3,2) if pd.notna(rsi_v) and pd.notna(rsi_prev3) else None,
                          "macd_hist":_num(mh), "macd_hist_prev":_num(mh_prev), "adx14":_num(ax,2),
                          "adx14_prev3":_num(adx_prev3,2), "di_plus":_num(dp,2), "di_minus":_num(dm,2),
                          "relative_volume20":rv, "close_position_pct":_num(close_pos,2),
                          "bos_event":bos, "local_bias":local_bias, "h4_bias":htf, "daily_bias":daily},
        "recent_candles": recent
    }


def record_score_observation(st, sym, tf, d):
    """Store both directional Opus-style scores for every scanned closed candle, including sub-threshold candidates."""
    if d is None or len(d) < 30:
        return
    sig_ts = int(d.ts.iloc[-1])
    diag_key = (sym, tf, sig_ts)
    diagnostics = review_diag_cache.get(diag_key)
    if diagnostics is None:
        diagnostics = review_diagnostics(d, sig_ts, tf)
        if len(review_diag_cache) > 2000:
            review_diag_cache.clear()
        review_diag_cache[diag_key] = diagnostics
    scores = diagnostics.get("scores") or {}
    if not scores:
        return
    key = f"{sym}|{tf}|{sig_ts}"
    obs = st.setdefault("score_observations", {})
    if key not in obs:
        obs[key] = {
            "key": key, "sym": sym, "tf": tf, "signal_ts": sig_ts, "close": float(d.c.iloc[-1]), "atr14": (diagnostics.get("volume_volatility") or {}).get("atr14"),
            "long_score": int(scores.get("long", 0)),
            "short_score": int(scores.get("short", 0)),
            "long_factors": scores.get("long_factors", {}),
            "short_factors": scores.get("short_factors", {}),
            "long_subscores": scores.get("long_subscores", {}),
            "short_subscores": scores.get("short_subscores", {}),
            "score_metrics": diagnostics.get("score_metrics", {}),
            "market_regime": (diagnostics.get("trend") or {}).get("market_regime"),
            "htf_4h_bias": (diagnostics.get("trend") or {}).get("htf_4h_bias"),
            "rsi14": (diagnostics.get("momentum") or {}).get("rsi14"),
            "adx14": (diagnostics.get("strength") or {}).get("adx14"),
            "relative_volume20": (diagnostics.get("volume_volatility") or {}).get("relative_volume20")
        }
    if len(obs) > 20000:
        oldest = sorted(obs, key=lambda k: int(obs[k].get("signal_ts", 0)))[:len(obs)-20000]
        for k in oldest:
            obs.pop(k, None)


def review_pack(d):
    e20, e60, e120, a14 = ema(d.c, 20), ema(d.c, 60), ema(d.c, 120), atr(d)
    rows = []
    for i, r in d.iterrows():
        vals = [e20.iloc[i], e60.iloc[i], e120.iloc[i], a14.iloc[i]]
        rows.append({
            "ts": int(r.ts), "o": float(r.o), "h": float(r.h), "l": float(r.l),
            "c": float(r.c), "v": float(r.v),
            "ema20": None if pd.isna(vals[0]) else float(vals[0]),
            "ema60": None if pd.isna(vals[1]) else float(vals[1]),
            "ema120": None if pd.isna(vals[2]) else float(vals[2]),
            "atr14": None if pd.isna(vals[3]) else float(vals[3])
        })
    return rows

def archive_evicted_reviews(records):
    """Persist closed review records before the bounded live state is trimmed."""
    if not records:
        return
    path = "kline_review_archive.json"
    try:
        with open(path, encoding="utf8") as f:
            archive = json.load(f)
    except FileNotFoundError:
        archive = {"version": 1, "records": []}
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"[REVIEW_ARCHIVE_READ_FAILED] {path}; refusing to overwrite: {e}") from e
    if not isinstance(archive, dict) or not isinstance(archive.get("records", []), list):
        raise RuntimeError(f"[REVIEW_ARCHIVE_INVALID] {path}; refusing to overwrite")
    saved = {str(x.get("id")): x for x in archive.get("records", []) if isinstance(x, dict) and x.get("id")}
    for item in records:
        if isinstance(item, dict) and item.get("id") and item.get("status") != "ACTIVE":
            saved[str(item["id"])] = item
    archive["version"] = 1
    archive["records"] = list(saved.values())
    with open(path + ".tmp", "w", encoding="utf8") as f:
        json.dump(archive, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def trim_review_records(st):
    # Keep formal/live reviews separately from shadow experiments so shadow
    # traffic cannot evict the records needed for production post-mortems.
    now = int(time.time())
    cutoff = now - 30 * 86400
    records = st.get("kline_review", [])
    live_active = [x for x in records if x.get("category", "live") == "live" and x.get("status") == "ACTIVE"]
    live_closed = [x for x in records if x.get("category", "live") == "live" and x.get("status") != "ACTIVE"
                   and int(x.get("closed_at", x.get("created_at", 0)) or 0) >= cutoff]
    live_lost = [x for x in records if x.get("category", "live") == "live" and x.get("status") == "TRACKING_LOST"
                 and int(x.get("created_at", 0) or 0) >= cutoff]
    shadow_active = [x for x in records if x.get("category") == "shadow" and x.get("status") == "ACTIVE"]
    shadow_lost = [x for x in records if x.get("category") == "shadow" and x.get("status") == "TRACKING_LOST"
                   and int(x.get("created_at", 0) or 0) >= cutoff]
    shadow_closed = [x for x in records if x.get("category") == "shadow" and x.get("status") not in ("ACTIVE", "TRACKING_LOST")]
    live_closed.sort(key=lambda x: int(x.get("closed_at", x.get("created_at", 0)) or 0))
    shadow_closed.sort(key=lambda x: int(x.get("closed_at", x.get("created_at", 0)) or 0))
    kept = live_active + live_closed[-600:] + live_lost + shadow_active + shadow_closed[-300:] + shadow_lost
    kept_ids = {str(x.get("id")) for x in kept if x.get("id")}
    evicted = [x for x in records if x.get("id") and str(x.get("id")) not in kept_ids]
    # Closed shadow detail used to disappear after the 300-record cap. Archive
    # every evicted closed review before removing it from the compact state.
    archive_evicted_reviews(evicted)
    seen, unique = set(), []
    for item in kept:
        rid = item.get("id")
        if rid not in seen:
            unique.append(item)
            seen.add(rid)
    st["kline_review"] = unique


def review_id(s, is_shadow=False):
    return "|".join([s["sym"], s["tf"], s["dir"], s["type"], str(int(s.get("sent_ts") or s.get("anchor") or 0)), "shadow" if is_shadow else "live"])

def review_start(st, s, d, is_shadow=False, reasons=None):
    if d is None or len(d) == 0: return
    rid = review_id(s, is_shadow)
    records = st.setdefault("kline_review", [])
    if any(x.get("id") == rid for x in records): return
    rows = review_pack(d)
    sig_ts = int(s.get("sent_ts") or s.get("anchor") or d.ts.iloc[-1])
    pre_rows = [row for row in rows if int(row["ts"]) <= sig_ts][-100:]
    post_rows = [row for row in rows if int(row["ts"]) > sig_ts][-200:]
    diag_key = (s["sym"], s["tf"], sig_ts)
    diagnostics = review_diag_cache.get(diag_key)
    if diagnostics is None:
        diagnostics = review_diagnostics(d, sig_ts, s.get("tf", "1H"))
        if len(review_diag_cache) > 2000:
            review_diag_cache.clear()
        review_diag_cache[diag_key] = diagnostics
    records.append({
        "id": rid, "sym": s["sym"], "tf": s["tf"], "dir": s["dir"], "type": s["type"],
        "category": "shadow" if is_shadow else "live", "reasons": list(reasons or []),
        "score": int(s.get("score", 0)), "signal_ts": sig_ts,
        "created_at": int(time.time()), "entry": float(s.get("entry", 0)),
        "sl": float(s.get("sl", 0)), "tp": float(s.get("tp", 0)),
        "rr": float(s.get("rr", 0) or 0), "status": "ACTIVE",
        "opus_score": int((diagnostics.get("scores") or {}).get("long" if s.get("dir") == "LONG" else "short", 0)),
        "opus_factors": (diagnostics.get("scores") or {}).get("long_factors" if s.get("dir") == "LONG" else "short_factors", {}),
        "opus_score_detail": (diagnostics.get("scores") or {}).get("long_subscores" if s.get("dir") == "LONG" else "short_subscores", {}),
        "opus_score_metrics": diagnostics.get("score_metrics", {}),
        "score_key": f"{s['sym']}|{s['tf']}|{sig_ts}",
        "diagnostics": diagnostics,
        "pre": pre_rows, "post": post_rows
    })
    trim_review_records(st)



def review_update(st, s, d, is_shadow=False):
    rid = review_id(s, is_shadow)
    item = next((x for x in st.get("kline_review", []) if x.get("id") == rid), None)
    if item is None:
        review_start(st, s, d, is_shadow, s.get("reasons", []))
        item = next((x for x in st.get("kline_review", []) if x.get("id") == rid), None)
    if item is None: return
    sig_ts = int(item["signal_ts"])
    item["pre"] = [x for x in item.get("pre", []) if int(x.get("ts", 0)) <= sig_ts][-100:]
    packed = review_pack(d)
    known = {int(x["ts"]) for x in item.get("post", [])}
    new_rows = [x for x in packed if int(x["ts"]) > sig_ts and int(x["ts"]) not in known]
    item.setdefault("post", []).extend(new_rows)
    item["post"].sort(key=lambda x: int(x["ts"]))
    item["post"] = item["post"][-200:]
def review_finish(st, s, result, is_shadow=False, exit_ts=None):
    rid = review_id(s, is_shadow)
    item = next((x for x in st.get("kline_review", []) if x.get("id") == rid), None)
    if item is None and is_shadow:
        legacy_id = "|".join([s["sym"], s["tf"], s["dir"], s["type"], str(int(s.get("sent_ts") or s.get("anchor") or 0)), "shadow"])
        item = next((x for x in st.get("kline_review", []) if x.get("id") == legacy_id), None)
    if item:
        if exit_ts is not None:
            item["post"] = [x for x in item.get("post", []) if int(x.get("ts", 0)) <= int(exit_ts)]
        item["status"] = result
        item["closed_at"] = int(time.time())
        item["closed_ts"] = int(exit_ts) if exit_ts is not None else int(time.time() * 1000)

def write_review_export(st):
    archive_records = []
    try:
        with open("kline_review_archive.json", encoding="utf8") as f:
            archive_records = json.load(f).get("records", [])
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError, AttributeError, TypeError) as e:
        raise RuntimeError(f"[REVIEW_ARCHIVE_READ_FAILED] kline_review_archive.json: {e}") from e
    merged = {str(x.get("id")): x for x in archive_records if isinstance(x, dict) and x.get("id")}
    merged.update({str(x.get("id")): x for x in st.get("kline_review", []) if isinstance(x, dict) and x.get("id")})
    payload = {
        "format": "okx_usdt_swap_kline_review_v3",
        "updated_at": int(time.time()),
        "description": "Up to 100 closed candles at or before signal_ts in pre; only candles after signal_ts in post; OHLCV, EMA20/60/120 and ATR14. Each new record includes signal-time diagnostics: candle anatomy, EMA20/50/200, RSI, MACD, ADX/DI, relative volume, ATR percentile, confirmed BOS structure, 4H bias from closed 1H bars, UTC VWAP/previous-day levels, five-factor descriptive scores, and the last five closed candles. Diagnostics do not create or filter live signals.",
        "records": list(merged.values()),
        "records_note": "Includes compact current records plus append-only archived closed/tracking-lost reviews; deduplicated by review id.",
        "score_observations": list(st.get("score_observations", {}).values()),
        "score_observations_note": "Both directional five-pillar scores, each pillar's sub-scores, and raw indicator metrics are recorded for every scanned closed candle including sub-60 observations. Scores are research only, not live triggers."
    }
    with open("kline_review_export.json.tmp", "w", encoding="utf8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace("kline_review_export.json.tmp", "kline_review_export.json")

def sdk(sym, tf, side, typ): return f"{sym}|{tf}|{side}|{typ}"

# 精确判断影子单是否已存在
def shadow_exists(st, sym, tf, side=None, reason=None):
    for x in st.get("shadow", []):
        if x.get("sym") != sym or x.get("tf") != tf:
            continue
        if side and x.get("dir") != side:
            continue
        if reason and reason not in x.get("reasons", []):
            continue
        return True
    return False

def too_soon(st, sym, tf, side, typ, d, bars):
    raw = st.get("cool", {}).get(sdk(sym, tf, side, typ)) or st.get("sent", {}).get(sdk(sym, tf, side, typ))
    if not raw: return False
    ts = raw.get("ts", 0) if isinstance(raw, dict) else raw
    return bars_since(d, int(ts)) < bars

def mark(st, sym, tf, side, typ, d, where="sent"):
    st.setdefault(where, {})[sdk(sym, tf, side, typ)] = int(d.ts.iloc[-1])

def rec(st, s, r, mfe=None, mfe_pct=None, mae=None, mae_pct=None):
    e = {"sym": s["sym"], "tf": s["tf"], "dir": s["dir"], "type": s["type"], "result": r, "ts": int(time.time()), "rec_ts": int(time.time()*1000), "score": s.get("score", 0)}
    for k_src, k_dst in [("alert_ts", "alert_ts"), ("sent_ts", "sig_ts"), ("entry", "entry"), ("sl", "sl"), ("tp", "tp")]:
        if s.get(k_src): e[k_dst] = float(s[k_src]) if "entry" in k_src or "sl" in k_src or "tp" in k_src else int(s[k_src])
    if mfe is not None: e["mfe"] = round(float(mfe) * 100, 2)
    if mfe_pct is not None: e["mfe_pct"] = round(min(float(mfe_pct), 1.0) * 100, 1)
    if mae is not None: e["mae"] = round(float(mae) * 100, 2)
    if mae_pct is not None: e["mae_pct"] = round(min(float(mae_pct), 1.0) * 100, 1)
    st.setdefault("results", []).append(e)

def rec_shadow(st, sym, tf, side, typ, p, sl, tp, reasons, d, score, tp2=None):
    if len(st.get("shadow", [])) >= MAX_SHADOW: return
    if not valid_trade_levels(side, p, sl, tp): return
    key = f"{sym}|{tf}|{side}|{typ}|{','.join(sorted(reasons))}"
    cool = st.setdefault("shadow_cool", {})
    if key in cool and bars_since(d, int(cool[key])) < 12: return
    if abs(p - sl) < 1e-12 or abs(p - tp) < 1e-12: return
    if tp2 is not None and not ((tp2 > tp > p) if side == "LONG" else (tp2 < tp < p)): return
    a_now = atr(d).iloc[-1]
    sig_ts = int(d.ts.iloc[-1])
    diag = review_diag_cache.get((sym, tf, sig_ts)) or review_diagnostics(d, sig_ts, tf)
    ds = diag.get("scores") or {}
    shadow = {"sym": sym, "tf": tf, "dir": side, "type": typ, "reasons": list(reasons), "entry": float(p), "sl": float(sl), "tp": float(tp), "tp2": float(tp2) if tp2 is not None else None, "orig_sl": float(sl), "score": int(score), "opus_score": int(ds.get("long" if side == "LONG" else "short", 0)), "opus_factors": ds.get("long_factors" if side == "LONG" else "short_factors", {}), "opus_score_detail": diag.get("scores", {}).get("long_subscores" if side == "LONG" else "short_subscores", {}), "opus_score_metrics": diag.get("score_metrics", {}), "score_key": f"{sym}|{tf}|{sig_ts}", "ts": int(time.time()), "sent_ts": sig_ts, "a": float(a_now) if not pd.isna(a_now) else 0.0}
    st.setdefault("shadow", []).append(shadow)
    review_start(st, shadow, d, True, reasons)
    cool[key] = int(d.ts.iloc[-1])

def rec_sltp_compare(st, sym, tf, side, variant, entry, sl, tp, tp2, reasons, d, score, signal_type):
    """Independent paired SL/TP experiment pool; does not consume the A-L shadow capacity."""
    if not valid_trade_levels(side, entry, sl, tp): return
    sig_ts = int(d.ts.iloc[-1])
    key = f"{sym}|{tf}|{side}|{variant}|{sig_ts}"
    if any(x.get("compare_key") == key for x in st.get("sltp_compare", [])): return
    cool = st.setdefault("sltp_cool", {})
    cool_key = f"{sym}|{tf}|{side}|{variant}"
    if cool_key in cool and bars_since(d, int(cool[cool_key])) < 12: return
    diag = review_diag_cache.get((sym, tf, sig_ts)) or review_diagnostics(d, sig_ts, tf)
    ds = diag.get("scores") or {}
    side_key = "long" if side == "LONG" else "short"
    factor_key = side_key + "_factors"
    item = {"sym":sym, "tf":tf, "dir":side, "type":variant, "source_type":signal_type,
            "reasons":list(reasons), "entry":float(entry), "sl":float(sl), "orig_sl":float(sl),
            "tp":float(tp), "tp2":float(tp2) if tp2 else None, "score":int(score),
            "opus_score":int(ds.get(side_key, 0)), "opus_factors":ds.get(factor_key, {}),
            "opus_score_detail":ds.get(side_key + "_subscores", {}), "opus_score_metrics":diag.get("score_metrics", {}),
            "score_key":f"{sym}|{tf}|{sig_ts}",
            "ts":int(time.time()), "sent_ts":sig_ts, "a":float(atr(d).iloc[-1]),
            "compare_key":key}
    st.setdefault("sltp_compare", []).append(item)
    review_start(st, item, d, True, reasons)
    cool[cool_key] = sig_ts

def post(txt):
    if not WEBHOOK: return False
    for i in range(3):
        try:
            r = requests.post(WEBHOOK, json={"msg_type": "text", "content": {"text": txt}}, timeout=15)
            try: res = r.json()
            except Exception: res = {}
            if r.status_code == 200 and res.get("code") == 0: return True
            if r.status_code == 429: time.sleep(min(5 * 2**i, 30)); continue
            return False
        except Exception: time.sleep(2 * (i + 1))
    return False

def post_long(lines, max_len=2000, gap=2.0):
    prefix, limit = "🚨 警报 日报", max_len - 100
    batches, current = [], ""
    for raw in lines:
        line = str(raw)
        while len(line) > limit:
            if current: batches.append(current); current = ""
            batches.append(line[:limit]); line = line[limit:]
        if line and current and len(current) + len(line) + 1 > limit:
            batches.append(current); current = ""
        if line: current = current + "\n" + line if current else line
    if current: batches.append(current)
    ok, total = True, len(batches)
    for i, batch in enumerate(batches, 1):
        msg = f"{prefix}（第{i}/{total}批）\n{batch}"
        if len(msg) > max_len: return False
        if not post(msg): ok = False
        if i < total: time.sleep(gap)
    return ok

def restore_orphaned_tracking(st):
    """Rebuild recent orphaned trackers from their durable K-line review records."""
    now_ms = int(time.time() * 1000)
    pools = {
        "live": st.setdefault("live", []),
        "shadow": st.setdefault("shadow", []),
        "sltp_compare": st.setdefault("sltp_compare", [])
    }
    active_ids = set()
    for pool_name, rows in pools.items():
        is_shadow = pool_name != "live"
        active_ids.update(review_id(x, is_shadow) for x in rows)

    settled = {}
    for row in st.get("results", []):
        key = (bool(row.get("shadow")), row.get("sym"), row.get("tf"), row.get("dir"),
               row.get("type"), int(row.get("sig_ts") or 0))
        settled[key] = row
    try:
        with open("history_ledger.json", encoding="utf8") as f:
            ledger_rows = json.load(f).get("settled", {}).values()
        for row in ledger_rows:
            key = (bool(row.get("shadow")), row.get("sym"), row.get("tf"), row.get("dir"),
                   row.get("type"), int(row.get("sig_ts") or 0))
            settled[key] = row
    except (OSError, ValueError, TypeError):
        pass

    restored = 0
    for item in st.get("kline_review", []):
        if item.get("status") not in ("ACTIVE", "TRACKING_LOST"):
            continue
        tf = item.get("tf")
        if tf not in TF:
            continue
        sig_ts = int(item.get("signal_ts") or 0)
        typ = item.get("type", "")
        is_shadow = item.get("category") == "shadow"
        result_key = (is_shadow, item.get("sym"), tf, item.get("dir"), typ, sig_ts)
        settled_row = settled.get(result_key)
        # Reconcile against the durable settlement ledger before applying the
        # holding-window guard. Old reviews can be settled even after MAX_HOLD.
        if settled_row:
            item["status"] = settled_row.get("result", "ERROR")
            item["closed_at"] = int(settled_row.get("rec_ts", now_ms) / 1000)
            item["closed_ts"] = int(settled_row.get("rec_ts", now_ms))
            item["settlement_reconciled_at"] = int(time.time())
            continue
        # A confirmed OKX 51001 means the contract ID no longer exists.
        # Keep the outcome unknown; do not repeatedly recreate an untrackable order.
        if item.get("tracking_lost_reason") == "OKX_51001_INSTRUMENT_NOT_FOUND":
            continue

        bar_ms = 3600000 if tf == "1H" else 86400000
        age_bars = (now_ms - sig_ts) / bar_ms if sig_ts else float("inf")
        if age_bars < 0 or age_bars >= MAX_HOLD.get(tf, 0):
            continue

        pool_name = "live" if not is_shadow else ("sltp_compare" if typ.startswith("SLTP_") else "shadow")
        tracker_id = review_id({
            "sym": item.get("sym"), "tf": tf, "dir": item.get("dir"),
            "type": typ, "sent_ts": sig_ts
        }, is_shadow)
        if tracker_id in active_ids:
            if item.get("status") == "TRACKING_LOST":
                item["status"] = "ACTIVE"
                item["tracking_recovered_at"] = int(time.time())
                item["tracking_recovered_from"] = "existing_active_pool"
            continue

        entry, sl, tp = item.get("entry"), item.get("sl"), item.get("tp")
        if not valid_trade_levels(item.get("dir"), entry, sl, tp):
            continue
        tracker = {
            "sym": item.get("sym"), "tf": tf, "dir": item.get("dir"), "type": typ,
            "entry": float(entry), "sl": float(sl), "tp": float(tp),
            "score": int(item.get("score", 0) or 0), "sent_ts": sig_ts,
            "alert_ts": int(item.get("created_at", 0) or 0) * 1000,
            "reasons": list(item.get("reasons", [])),
            "opus_score": int(item.get("opus_score", 0) or 0),
            "opus_factors": item.get("opus_factors", {}),
            "opus_score_detail": item.get("opus_score_detail", {}),
            "opus_score_metrics": item.get("opus_score_metrics", {}),
            "score_key": item.get("score_key", "")
        }
        if pool_name == "sltp_compare":
            tracker.update({
                "orig_sl": float(sl), "tp2": item.get("tp2"),
                "source_type": item.get("source_type"),
                "compare_key": "|".join([str(item.get("sym")), tf, str(item.get("dir")), typ, str(sig_ts)])
            })
        elif pool_name == "shadow":
            tracker.update({
                "orig_sl": float(sl), "tp2": item.get("tp2"),
                "best_fav": float(entry), "managed_ts": sig_ts, "a": 0.0
            })
        pools[pool_name].append(tracker)
        active_ids.add(tracker_id)
        item["status"] = "ACTIVE"
        item["tracking_recovered_at"] = int(time.time())
        item["tracking_recovered_from"] = "TRACKING_LOST" if item.get("tracking_lost_at") else "orphaned_active"
        restored += 1

    if restored:
        log(f"[TRACKING_RECOVERY] restored {restored} recent trackers from K-line review records")


def clean(st):
    c = (int(time.time()) - KEEP_SENT_DAYS * 86400) * 1000
    is_keep = lambda v: v.get("ts", 0) >= c if isinstance(v, dict) else v >= c
    for k in ["sent", "cool", "shadow_cool", "sltp_cool"]: st[k] = {k2: v for k2, v in st.get(k, {}).items() if is_keep(v)}
    kc = int(time.time()) - KEEP_RESULT_DAYS * 86400
    st["results"] = [r for r in st.get("results", []) if r.get("ts", 0) >= kc]
    kr_cut = int(time.time()) - 30 * 86400
    reviews = st.get("kline_review", [])
    for item in reviews:
        sig_ts = int(item.get("signal_ts", 0) or 0)
        if sig_ts:
            # Migrate legacy rows that were incorrectly stored in pre after the signal.
            pre_rows = item.get("pre", []) or []
            post_rows = item.get("post", []) or []
            moved_to_post = [x for x in pre_rows if int(x.get("ts", 0)) > sig_ts]
            item["pre"] = [x for x in pre_rows if int(x.get("ts", 0)) <= sig_ts][-100:]
            # Merge migrated rows with post, de-duplicate by candle timestamp, and sort.
            post_by_ts = {}
            for row in post_rows + moved_to_post:
                row_ts = int(row.get("ts", 0))
                if row_ts > sig_ts:
                    post_by_ts[row_ts] = row
            item["post"] = [post_by_ts[row_ts] for row_ts in sorted(post_by_ts)[-200:]]
    st["kline_review"] = reviews
    # Reviews can outlive their tracking entries if an active pool was truncated.
    # Mark these as tracking-lost, not WIN/LOSS, and retain their K-line evidence.
    active_ids = {review_id(x, False) for x in st.get("live", [])}
    active_ids.update(review_id(x, True) for x in st.get("shadow", []))
    active_ids.update(review_id(x, True) for x in st.get("sltp_compare", []))
    for item in st.get("kline_review", []):
        if item.get("status") == "ACTIVE" and item.get("id") not in active_ids:
            item["status"] = "TRACKING_LOST"
            item["tracking_lost_at"] = int(time.time())
    trim_review_records(st)

def sltp_compare_summary(st):
    """All-time settled comparison from the append-only ledger, plus current open variants."""
    variants = ("SLTP_CURRENT", "SLTP_OPUS", "SLTP_STRUCTURE")
    labels = {"SLTP_CURRENT": "现行", "SLTP_OPUS": "Opus", "SLTP_STRUCTURE": "优化结构"}
    try:
        with open("history_ledger.json", encoding="utf8") as f:
            settled = list(json.load(f).get("settled", {}).values())
    except (OSError, ValueError, TypeError):
        settled = list(st.get("results", []))
    settled = [r for r in settled if r.get("type") in variants]
    active = st.get("sltp_compare", [])
    active_counts = {v: sum(1 for x in active if x.get("type") == v) for v in variants}
    grouped = {}
    for r in settled:
        key = (r.get("sym"), r.get("tf"), r.get("dir"), r.get("source_type"), r.get("sig_ts"))
        grouped.setdefault(key, set()).add(r.get("type"))
    complete = sum(1 for found in grouped.values() if set(variants).issubset(found))
    lines = [f"\n🧪 SL/TP独立对照（累计结算；完整三组配对{complete}组）"]
    for v in variants:
        rows = [r for r in settled if r.get("type") == v]
        w = sum(1 for r in rows if r.get("result") == "WIN")
        l = sum(1 for r in rows if r.get("result") == "LOSS")
        be = sum(1 for r in rows if r.get("result") == "BE")
        to = sum(1 for r in rows if r.get("result") == "TIMEOUT")
        err = sum(1 for r in rows if r.get("result") in ("ERROR", "TRACKING_LOST"))
        n = w + l
        lines.append(f"  {labels[v]}：胜{w}/负{l}/保本{be}/超时{to}/异常{err} 胜率{(w/n*100) if n else 0:.0f}% 在跟{active_counts[v]}")
    lines.append("  注：仅比较同一信号的不同止盈止损；胜率按胜/(胜+负)，样本未成熟不选优。")
    return lines


def daily_report(st):
    n = datetime.now(timezone.utc); today = n.strftime("%Y-%m-%d")
    if st.get("last_report") == today or n.hour >= 12: return
    cut = int(time.time()) - 86400
    rs = [r for r in st.get("results", []) if r["ts"] >= cut and not r.get("shadow")]
    sh = [r for r in st.get("results", []) if r["ts"] >= cut and r.get("shadow")]
    L = ["宝宝巴士🚌上车就赚", "📊 每日统计（滚动24小时，非UTC自然日）"]
    tw, tl, te, tto, tbe = 0, 0, 0, 0, 0
    combos = [(tf, t, f"{tf}{TYP[t]}") for tf in ("1H", "1D") for t in ("PREPARE_R", "PREPARE_C", "TREND_R", "TREND_C", "BREAKOUT")]
    lv = st.get("live", [])
    for tf, typ, lb in combos:
        sub = [r for r in rs if r.get("tf") == tf and r.get("type") == typ]
        w, l, be, e, to = [sum(1 for r in sub if r["result"] == x) for x in ["WIN", "LOSS", "BE", "ERROR", "TIMEOUT"]]
        p = sum(1 for x in lv if x.get("tf") == tf and x.get("type") == typ)
        wm, lm, tm, lmp = [[r["mfe" if i != 3 else "mfe_pct"] for r in sub if r["result"] == res and ("mfe" in r if i != 3 else "mfe_pct" in r)] for i, res in enumerate(["WIN", "LOSS", "TIMEOUT", "LOSS"])]
        wa, la, lpa, ta = [sum(x)/len(x) if x else 0 for x in [wm, lm, lmp, tm]]
        t = w + l; tw += w; tl += l; tbe += be; te += e; tto += to
        L.append(f"警报 {lb}：止盈{w} 保本{be} 止损{l} 超时{to}(不计胜率) 在追{p} 胜率{(w/t*100) if t else 0:.0f}% MFE均 胜{wa:.2f}% 负{la:.2f}%({lpa:.0f}%) 超{ta:.2f}%")
    allwm, alllm, alltm, alllmp = [[r["mfe" if i != 3 else "mfe_pct"] for r in rs if r["result"] == res and ("mfe" in r if i != 3 else "mfe_pct" in r)] for i, res in enumerate(["WIN", "LOSS", "TIMEOUT", "LOSS"])]
    wa, la, lpa, ta = [sum(x)/len(x) if x else 0 for x in [allwm, alllm, alllmp, alltm]]
    L.append(f"警报 合计：止盈{tw} 保本{tbe} 止损{tl} 超时{tto}(不计胜率) 在追{len(lv)} 胜率{(tw/(tw+tl)*100) if (tw+tl) else 0:.0f}% MFE均 胜{wa:.2f}% 负{la:.2f}%({lpa:.0f}%) 超{ta:.2f}%")
    L.append(f"警报 统计时间：{now_bj().strftime('%Y-%m-%d %H:%M:%S')}")
    live_long = [x for x in lv if x.get("dir") == "LONG"]
    live_short = [x for x in lv if x.get("dir") == "SHORT"]
    live_long_symbols = len({x.get("sym") for x in live_long})
    live_short_symbols = len({x.get("sym") for x in live_short})
    L.append(f"正式信号同向集中（在追笔数/币种数）：多{len(live_long)}/{live_long_symbols} 空{len(live_short)}/{live_short_symbols}")
    if sh or st.get("shadow") or st.get("sltp_compare"):
        L.append(f"\n👻 影子单统计（策略实验室A-Q）")
        open_sh = st.get("shadow", [])
        long_sh = [x for x in open_sh if x.get("dir") == "LONG"]
        short_sh = [x for x in open_sh if x.get("dir") == "SHORT"]
        long_symbols = len({x.get("sym") for x in long_sh})
        short_symbols = len({x.get("sym") for x in short_sh})
        L.append(f"  同向集中（在追笔数/币种数）：多{len(long_sh)}/{long_symbols} 空{len(short_sh)}/{short_symbols}")
        groups = {}
        for r in sh:
            for reason in r.get("reasons", ["?"]):
                group_key = f"{reason} / {TYP.get(r.get('source_type'), r.get('source_type'))}" if r.get("source_type") else reason
                groups.setdefault(group_key, []).append(r)
        for k, sb in sorted(groups.items()):
            w, l, be = (sum(1 for r in sb if r["result"] == x) for x in ("WIN", "LOSS", "BE"))
            ma = sum([r["mfe"] for r in sb if "mfe" in r]) / max(sum(1 for r in sb if "mfe" in r), 1)
            L.append(f"  【影子组[{k}]：盈{w} 损{l} 保本{be} 胜率{(w/(w+l)*100) if (w+l) else 0:.0f}% MFE均{ma:.2f}%】")
            for r in sb:
                t_open = datetime.fromtimestamp((r.get("alert_ts") or r.get("sig_ts"))/1000, BJ_TZ).strftime("%m-%d %H:%M") if (r.get("alert_ts") or r.get("sig_ts")) else ""
                t_close = datetime.fromtimestamp(r["rec_ts"]/1000, BJ_TZ).strftime("%m-%d %H:%M") if r.get("rec_ts") else ""
                mae = f" 险情{r.get('mae_pct',0):.0f}%" if "mae_pct" in r else ""
                L.append(f"    {r['tf']}{TYP.get(r['type'],r['type'])} {r['sym'].replace('-USDT-SWAP','')} {DIR.get(r.get('dir',''),'?')} 入{_price(r.get('entry',0))} 损{_price(r.get('orig_sl', r.get('sl',0)))} 盈{_price(r.get('tp',0))} 影子组[{k}] MFE={r.get('mfe',0):.2f}% 进度{r.get('mfe_pct',0):.0f}%{mae} 开:{t_open} {'超时:' if r['result']=='TIMEOUT' else '平:'}{t_close}")
        sh_live = st.get("shadow", [])
        L.append(f"  影子在跟：{len(sh_live)}/{MAX_SHADOW} 条（明细不在日报展开）")
        L.append(f"  止盈止损平行对照在跟：{len(st.get('sltp_compare', []))}/1200 条（独立池，不占A-L影子容量）")
        L.extend(sltp_compare_summary(st))
    for title, sub_list, sort_key in [("🏆 止盈明细（{}条，按分数降序）：", [r for r in rs if r["result"]=="WIN" and "mfe" in r], lambda x:-x.get("score",0)),
                                      ("⏰ 超时明细（{}条，按止盈进度降序）：", [r for r in rs if r["result"]=="TIMEOUT" and "mfe" in r], lambda x:-x.get("mfe_pct",0)),
                                      ("📋 止损明细（{}条，按止盈进度降序，止盈=100%）：", [r for r in rs if r["result"]=="LOSS" and "mfe" in r], lambda x:-x.get("mfe_pct",0))]:
        if sub_list:
            sub_list.sort(key=sort_key)
            L.append(f"\n" + title.format(len(sub_list)))
            for r in sub_list:
                t_str = datetime.fromtimestamp((r.get("alert_ts") or r.get("sig_ts"))/1000, BJ_TZ).strftime("%m-%d %H:%M") if (r.get("alert_ts") or r.get("sig_ts")) else ""
                tail = f"扫损{datetime.fromtimestamp(r['rec_ts']/1000,BJ_TZ).strftime('%m-%d %H:%M')}" if r["result"]=="LOSS" and r.get("rec_ts") else (f"超时{datetime.fromtimestamp(r['rec_ts']/1000,BJ_TZ).strftime('%m-%d %H:%M')}" if r["result"]=="TIMEOUT" and r.get("rec_ts") else "")
                mae_str = f" 险情{r.get('mae_pct',0):.0f}%" if "mae_pct" in r else ""
                L.append(f"  {r['tf']}{TYP.get(r['type'],r['type'])} {r['sym'].replace('-USDT-SWAP','')} {DIR.get(r.get('dir',''),'?')} 分数{r.get('score',0)} 入场{_price(r.get('entry',0))} 止损{_price(r.get('sl',0))} 止盈{_price(r.get('tp',0))} MFE={r.get('mfe',0):.2f}% 进度{r.get('mfe_pct',0):.0f}%{mae_str} 开仓{t_str} {tail}")
    L.append(f"\n📋 正式在追：{len(lv)}条（明细不在日报展开，系统继续跟踪）")
    if post_long(L):
        st["last_report"] = today
        archive_daily_snapshot(today, lv, st.get("shadow", []), st.get("sltp_compare", []))
        log("DAILY_REPORT", tw, tl, te, tto, len(lv))

def try_res(sym, bar, side, sl, tp, ts0, ts1):
    bar_ms = {"1m":60000, "5m":300000, "15m":900000, "1H":3600000}
    d = candles(sym, bar, min(int((ts1 - ts0) / bar_ms[bar]) + 10, 300))
    if d is None: return "UNKNOWN"
    f = d[(d.ts > ts0) & (d.ts <= ts1)]
    if len(f) == 0: return "UNKNOWN"
    for _, r in f.iterrows():
        hs, ht = (r.l <= sl, r.h >= tp) if side == "LONG" else (r.h >= sl, r.l <= tp)
        if hs and ht: return "UNKNOWN"
        if ht: return "WIN"
        if hs: return "LOSS"
    return "UNKNOWN"

def resolve(sym, side, sl, tp, ts0, ts1, tf):
    for b in (["1H"] if tf == "1D" else ["1m", "5m", "15m"]):
        r = try_res(sym, b, side, sl, tp, ts0, ts1)
        if r in ("WIN", "LOSS"): return r
    return "UNKNOWN"

def prepare(d, tf, sym, st, sl_type="2k"):
    if d is None or len(d) < 210: return
    p = d.c.iloc[-1]
    a = atr(d); av = a.iloc[-1]; base = a.iloc[-21:-1].mean()
    if pd.isna(av) or pd.isna(base): return
    e20, e60, e120 = ema(d.c, 20), ema(d.c, 60), ema(d.c, 120)
    vr, vr3, ar = d.v.iloc[-1] / max(d.v.iloc[-21:-1].mean(), 1e-12), d.v.iloc[-3:].mean() / max(d.v.iloc[-13:-3].mean(), 1e-12), av / base
    body = abs(p - d.o.iloc[-1]) / max(d.h.iloc[-1] - d.l.iloc[-1], av * .01)
    bs, h4_bias = btc(TF[tf][0]), h4_filter(sym)
    out = []
    gap_max = min(1.5 * av / p, (0.02 if tf == "1H" else 0.06))
    disc_l, disc_s = (0.985 if tf == "1H" else 0.97), (1.015 if tf == "1H" else 1.03)
    for side in ("LONG", "SHORT"):
        if (side == "LONG" and p <= d.o.iloc[-1]) or (side == "SHORT" and p >= d.o.iloc[-1]): continue
        if (side == "LONG" and h4_bias == -1) or (side == "SHORT" and h4_bias == 1): continue
        d_e20 = (p - e20.iloc[-1]) / p if side == "LONG" else (e20.iloc[-1] - p) / p
        if d_e20 < 0 or d_e20 > gap_max: continue
        if abs(e20.iloc[-1] - e60.iloc[-1]) > 1.0 * av or abs(e20.iloc[-1] - e60.iloc[-1]) < 0.2 * av: continue
        if (side == "LONG" and e20.iloc[-1] <= e60.iloc[-1]) or (side == "SHORT" and e20.iloc[-1] >= e60.iloc[-1]): continue
        if vr >= 2.0 or ar > 1.6 or body >= .65: continue
        if (side == "LONG" and bs < 0) or (side == "SHORT" and bs > 0): continue
        if (side == "LONG" and (p < e20.iloc[-1] or (e20.iloc[-1] - e20.iloc[-4]) < 0.05 * av)) or (side == "SHORT" and (p > e20.iloc[-1] or (e20.iloc[-4] - e20.iloc[-1]) < 0.05 * av)): continue
        s = (18 if ar <= 1.0 else 14 if ar <= 1.2 else 10 if ar <= 1.5 else 6)
        s += (22 if d_e20 <= (.005 if tf=="1H" else .015) else 18 if d_e20 <= (.010 if tf=="1H" else .030) else 12 if d_e20 <= (.020 if tf=="1H" else .060) else 4)
        s += 23 + (14 if (.7 <= vr < 2.0 and vr3 >= 1.0) else 8 if (.6 <= vr < 2.0 and vr3 >= 0.9) else 4)
        s += 8 if ((bs > 0) if side=="LONG" else (bs < 0)) else 4 if bs == 0 else 0
        s += 5 if (body < .35 and ar <= 1) else 3 if body < .45 else 0
        need, need_rr = (73 if tf == "1H" else 72), (1.5 if tf == "1H" else 2.0)
        sl = calc_sl(d, tf, p, side, av, sl_type)
        if sl is None: continue
        risk = (p - sl) if side == "LONG" else (sl - p)
        if risk <= 0: continue
        cands = find_swing_levels(d, tf, p, "res" if side=="LONG" else "sup", use_close=False, av=av)
        has_wall = bool(cands)
        if cands and s >= need:
            price1, _ = cands[0]
            cd1 = price1 * (disc_l if side=="LONG" else disc_s)
            tp_r = None
            if (cd1 > p and side=="LONG") or (cd1 < p and side=="SHORT"):
                rr_r = (cd1 - p) / risk if side == "LONG" else (p - cd1) / risk
                if rr_r >= need_rr:
                    tp_r = cd1
                    out.append({"sym": sym, "tf": tf, "dir": side, "type": "PREPARE_R", "score": int(s), "entry": p, "sl": sl, "tp": cd1, "rr": rr_r, "anchor": int(d.ts.iloc[-11]), "hi": 0.0, "lo": 0.0, "vr": vr})
            if tp_r is None and len(cands) > 1:
                for price_x, _ in cands[1:]:
                    cdx = price_x * (disc_l if side=="LONG" else disc_s)
                    if (cdx > p and side=="LONG") or (cdx < p and side=="SHORT"):
                        rr_c = (cdx - p) / risk if side == "LONG" else (p - cdx) / risk
                        if rr_c >= need_rr:
                            out.append({"sym": sym, "tf": tf, "dir": side, "type": "PREPARE_C", "score": int(s), "entry": p, "sl": sl, "tp": cdx, "rr": rr_c, "anchor": int(d.ts.iloc[-11]), "hi": 0.0, "lo": 0.0, "vr": vr})
                            break
        elif not has_wall and s >= need:
            tp = p + 2.0 * risk if side=="LONG" else p - 2.0 * risk
            rr = (tp - p) / risk if side == "LONG" else (p - tp) / risk
            if rr >= need_rr:                out.append({"sym": sym, "tf": tf, "dir": side, "type": "PREPARE_R", "score": int(s), "entry": p, "sl": sl, "tp": tp, "rr": rr, "anchor": int(d.ts.iloc[-11]), "hi": 0.0, "lo": 0.0, "vr": vr})
    valid = [x for x in out if valid_trade_levels(x["dir"], x["entry"], x["sl"], x["tp"])]
    return max(valid, key=lambda x: x["score"]) if valid else None

def normal(d, tf, sym, st, sl_type="2k"):
    if d is None or len(d) < 210: return
    p = d.c.iloc[-1]
    e20s, e60s, e120s = ema(d.c, 20), ema(d.c, 60), ema(d.c, 120)
    e20, e60, e120 = e20s.iloc[-1], e60s.iloc[-1], e120s.iloc[-1]
    a, aa = atr(d).iloc[-1], atr(d).iloc[-6:-1].mean()
    if pd.isna(a) or pd.isna(aa): return
    vr = d.v.iloc[-1] / max(d.v.iloc[-21:-1].mean(), 1e-12)
    body = abs(p - d.o.iloc[-1]) / max(d.h.iloc[-1] - d.l.iloc[-1], a * .01)
    bs, h4_bias = btc(TF[tf][0]), h4_filter(sym)
    out, gap_max, chase_atr = [], min(2.5 * a / p, (0.04 if tf == "1H" else 0.10)), (2.5 if tf == "1H" else 1.5)
    disc_l, disc_s = (0.985 if tf == "1H" else 0.97), (1.015 if tf == "1H" else 1.03)
    def add(side, typ, sl, tp, need_rr):
        if not valid_trade_levels(side, p, sl, tp): return
        if (side == "LONG" and p <= d.o.iloc[-1]) or (side == "SHORT" and p >= d.o.iloc[-1]): return
        if (side == "LONG" and h4_bias == -1) or (side == "SHORT" and h4_bias == 1): return
        if (side == "LONG" and bs < 0) or (side == "SHORT" and bs > 0): return
        if sl == p or tp == p: return
        rr = (tp - p) / (p - sl) if side == "LONG" else (p - tp) / (sl - p)
        if rr <= 0: return
        v = (5 if vr >= 5 else 15 if vr >= 4 else 25 if vr >= 2.5 else 30 if vr >= 1.5 else 15 if vr >= 1.0 else 5) if "TREND" in typ else (30 if 2 <= vr < 2.5 else 25 if 2.5 <= vr < 3 else 15 if vr >= 3 else 20 if vr >= 1.5 else 10 if vr >= 1.2 else 0)
        s = v + (25 if body >= .6 else 12 if body >= .45 else 0) + (20 if a > aa * 1.05 else 0) + (6 if bs == 0 else min(max(bs if side == "LONG" else -bs, 0), 15))
        if (side == "LONG" and p > e20) or (side == "SHORT" and p < e20): s += 10
        if rr >= need_rr and s >= TF[tf][2]:
            out.append({"sym": sym, "tf": tf, "dir": side, "type": typ, "score": int(s), "entry": p, "sl": sl, "tp": tp, "rr": rr, "vr": vr})
    for side, cond, disc in [("LONG", p > e20 and p > e120 and e20 > e60 and abs(e20-e60) >= 0.1*a and e20s.iloc[-1] > e20s.iloc[-4] and (p - e20)/p < gap_max, disc_l),
                             ("SHORT", p < e20 and p < e120 and e20 < e60 and abs(e20-e60) >= 0.1*a and e20s.iloc[-1] < e20s.iloc[-4] and (e20 - p)/p < gap_max, disc_s)]:
        if cond:
            sl_c = calc_sl(d, tf, p, side, a, sl_type)
            if sl_c is not None:
                risk = (p - sl_c) if side == "LONG" else (sl_c - p)
                if risk > 0:
                    cands = find_swing_levels(d, tf, p, "res" if side == "LONG" else "sup", use_close=False, av=a)
                    has_wall = bool(cands)
                    tp_r = None
                    if cands:
                        price1, _ = cands[0]
                        tp_temp = min(price1 * disc, p + 5 * a) if side == "LONG" else max(price1 * disc, p - 5 * a)
                        if (tp_temp > p and side == "LONG") or (tp_temp < p and side == "SHORT"):
                            if (tp_temp - p if side == "LONG" else p - tp_temp) / risk >= 1.5:
                                tp_r = tp_temp
                                add(side, "TREND_R", sl_c, tp_r, 1.5)
                    if tp_r is None and len(cands) > 1:
                        for price_x, _ in cands[1:]:
                            tp_temp = min(price_x * disc, p + 5 * a) if side == "LONG" else max(price_x * disc, p - 5 * a)
                            if (tp_temp > p and side == "LONG") or (tp_temp < p and side == "SHORT"):
                                if (tp_temp - p if side == "LONG" else p - tp_temp) / risk >= 1.5:
                                    add(side, "TREND_C", sl_c, tp_temp, 1.5)
                                    break
                    if not has_wall:
                        tp_c = p + 2.0 * risk if side == "LONG" else p - 2.0 * risk
                        add(side, "TREND_R", sl_c, tp_c, 1.5)
    hi, lo = d.h.iloc[-12:-2].max(), d.l.iloc[-12:-2].min()
    real_body = abs(p - d.o.iloc[-1]); real_body_safe = max(real_body, a * 0.01)
    uw, lw = d.h.iloc[-1] - max(p, d.o.iloc[-1]), min(p, d.o.iloc[-1]) - d.l.iloc[-1]
    if d.c.iloc[-2] > hi and d.l.iloc[-1] > hi and d.c.iloc[-1] > hi and real_body >= 0.2 * a and d.c.iloc[-1] <= hi + chase_atr * a and 1.5 <= vr < 8.0 and uw < real_body_safe * 0.5:
        if sl_type == "2k":
            sl_c = min(d.l.iloc[-1], d.l.iloc[-2]) - 1.5 * a
        else:
            sl_c = hi - 0.2 * a
        if p > sl_c: add("LONG", "BREAKOUT", sl_c, p + 2.0 * (p - sl_c), 2.0)
    if d.c.iloc[-2] < lo and d.h.iloc[-1] < lo and d.c.iloc[-1] < lo and real_body >= 0.2 * a and d.c.iloc[-1] >= lo - chase_atr * a and 1.5 <= vr < 8.0 and lw < real_body_safe * 0.5:
        if sl_type == "2k":
            sl_c = max(d.h.iloc[-1], d.h.iloc[-2]) + 1.5 * a
        else:
            sl_c = lo + 0.2 * a
        if sl_c > p: add("SHORT", "BREAKOUT", sl_c, p - 2.0 * (sl_c - p), 2.0)
    return max(out, key=lambda x: x["score"]) if out else None

def signal(d, tf, sym, st, sl_type="2k"):
    p, n = prepare(d, tf, sym, st, sl_type), normal(d, tf, sym, st, sl_type)
    if p and n: return p if p["score"] >= n["score"] else n
    return p or n

def opus_full_shadow(st, sym, tf, d):
    """Independent M shadow: deterministic Opus-style five-pillar rules, no AI/API calls."""
    if d is None or len(d) < 210:
        return
    sig_ts = int(d.ts.iloc[-1])
    diag = review_diag_cache.get((sym, tf, sig_ts))
    if diag is None:
        diag = review_diagnostics(d, sig_ts, tf)
        review_diag_cache[(sym, tf, sig_ts)] = diag
    scores = diag.get("scores") or {}
    if not scores:
        return
    long_score, short_score = int(scores.get("long", 0)), int(scores.get("short", 0))
    # Trigger only on a fresh cross through 70, not every candle that remains above it.
    prev_d = d.iloc[:-1].reset_index(drop=True)
    if len(prev_d) < 210:
        return
    prev_diag = review_diagnostics(prev_d, int(prev_d.ts.iloc[-1]), tf)
    prev_scores = prev_diag.get("scores") or {}
    prev_long, prev_short = int(prev_scores.get("long", 0)), int(prev_scores.get("short", 0))
    candidates = []
    if long_score >= 70 and prev_long < 70 and long_score > short_score:
        candidates.append(("LONG", long_score))
    if short_score >= 70 and prev_short < 70 and short_score > long_score:
        candidates.append(("SHORT", short_score))
    if not candidates:
        return
    regime = (diag.get("trend") or {}).get("market_regime", "RANGE")
    # Reject only a signal that directly opposes the diagnosed trend regime.
    candidates = [(side, score) for side, score in candidates
                  if not ((regime == "TREND_UP" and side == "SHORT")
                          or (regime == "TREND_DOWN" and side == "LONG"))]
    if not candidates:
        return
    side, score = candidates[0]
    reason = "策略实验室-M Opus完整规则版"
    if shadow_exists(st, sym, tf, side=side, reason=reason):
        return
    entry = float(d.c.iloc[-1])
    atr_now = float(atr(d).iloc[-1])
    if not math.isfinite(atr_now) or atr_now <= 0:
        return
    risk = 1.5 * atr_now
    sl = entry - risk if side == "LONG" else entry + risk
    tp1 = entry + 1.5 * risk if side == "LONG" else entry - 1.5 * risk
    tp2 = entry + 3.0 * risk if side == "LONG" else entry - 3.0 * risk
    if not valid_trade_levels(side, entry, sl, tp1):
        return
    rec_shadow(st, sym, tf, side, "LAB_M", entry, sl, tp1, [reason], d, score, tp2=tp2)


def strategy_lab_shadow(st, sym, tf, d):
    """Run isolated A-F shadow experiments on the same closed OKX candles."""
    if d is None or len(d) < 120:
        return
    duration = 3600000 if tf == "1H" else 86400000
    base = d.rename(columns={"ts":"timestamp","o":"open","h":"high","l":"low","c":"close","v":"volume"}).copy()
    base["decision_time"] = base["timestamp"] + duration
    prev = base.close.shift(1)
    tr = pd.concat([
        base.high-base.low,
        (base.high-prev).abs(),
        (base.low-prev).abs()
    ], axis=1).max(axis=1)
    base["atr"] = tr.rolling(14, min_periods=14).mean()
    base["ema20"] = base.close.ewm(span=20, adjust=False).mean()
    base["ema50"] = base.close.ewm(span=50, adjust=False).mean()
    base["vol_ratio"] = base.volume / base.volume.rolling(20).mean().shift(1)
    mid = base.close.rolling(20).mean()
    sd = base.close.rolling(20).std(ddof=0)
    base["bb_width"] = (4 * sd / mid).replace([float("inf"), float("-inf")], float("nan"))
    base["bb_rank"] = base.bb_width.rolling(100, min_periods=80).rank(pct=True)
    base["prior_high"] = base.high.rolling(20).max().shift(1)
    base["prior_low"] = base.low.rolling(20).min().shift(1)
    base["near_high"] = (base.prior_high-base.close).abs() <= .8*base.atr
    base["near_low"] = (base.close-base.prior_low).abs() <= .8*base.atr
    higher_labels = []
    higher_frames = {}
    higher_complete = True
    if tf == "1H":
        higher_frames["4h"] = candles(sym, "4H", 100)
        higher_frames["1d"] = candles(sym, "1D", 300)
    for label, higher in higher_frames.items():
        if higher is None or len(higher) < 55:
            higher_complete = False
            continue
        h = higher.rename(columns={"ts":"timestamp","c":"close"}).copy()
        h[label+"_ema20"] = h.close.ewm(span=20, adjust=False).mean()
        h[label+"_ema50"] = h.close.ewm(span=50, adjust=False).mean()
        h["close_time"] = h.timestamp + (14400000 if label == "4h" else 86400000)
        base = pd.merge_asof(
            base.sort_values("decision_time"),
            h[["close_time",label+"_ema20",label+"_ema50"]].sort_values("close_time"),
            left_on="decision_time", right_on="close_time",
            direction="backward", allow_exact_matches=True
        ).drop(columns=["close_time"])
        higher_labels.append(label)
    row = base.iloc[-1]
    required = ["atr","ema20","ema50","vol_ratio","bb_rank","prior_high","prior_low"]
    if any(pd.isna(row[k]) for k in required) or float(row["atr"]) <= 0:
        return
    up = bool(row["ema20"] > row["ema50"]) and higher_complete
    dn = bool(row["ema20"] < row["ema50"]) and higher_complete
    for label in higher_labels:
        up = up and bool(row[label+"_ema20"] > row[label+"_ema50"])
        dn = dn and bool(row[label+"_ema20"] < row[label+"_ema50"])
    close = float(row["close"])
    atr_now = float(row["atr"])
    candidates = []
    if close > float(row["prior_high"]):
        candidates.append(("LAB_A","LONG"))
    if close < float(row["prior_low"]):
        candidates.append(("LAB_A","SHORT"))
    if close > float(row["prior_high"]) and float(row["vol_ratio"]) >= 1.5 and up:
        candidates.append(("LAB_B","LONG"))
    if close < float(row["prior_low"]) and float(row["vol_ratio"]) >= 1.5 and dn:
        candidates.append(("LAB_B","SHORT"))
    if float(row["bb_rank"]) <= .20 and bool(row["near_high"]) and up:
        candidates.append(("LAB_C","LONG"))
    if float(row["bb_rank"]) <= .20 and bool(row["near_low"]) and dn:
        candidates.append(("LAB_C","SHORT"))

    # D: breakout followed by a controlled retest/reclaim.
    retest_rows = base.iloc[-4:-1]
    for _, prior in retest_rows.iterrows():
        level = prior.get("prior_high")
        if up and pd.notna(level) and float(prior["close"]) > float(level):
            if float(row["low"]) <= float(level) + 0.25*atr_now and float(row["low"]) >= float(level) - 0.25*atr_now and close > float(level) and close > float(row["open"]):
                candidates.append(("LAB_D", "LONG")); break
    for _, prior in retest_rows.iterrows():
        level = prior.get("prior_low")
        if dn and pd.notna(level) and float(prior["close"]) < float(level):
            if float(row["high"]) >= float(level) - 0.25*atr_now and float(row["high"]) <= float(level) + 0.25*atr_now and close < float(level) and close < float(row["open"]):
                candidates.append(("LAB_D", "SHORT")); break

    # E: keep baseline breakout as control, reject stretched/impulsive late entries.
    last3 = base.iloc[-3:]
    prev_close = float(base.close.iloc[-4])
    rising3 = bool(last3.close.diff().dropna().gt(0).all())
    falling3 = bool(last3.close.diff().dropna().lt(0).all())
    body_atr = abs(float(row["close"]) - float(row["open"])) / atr_now
    impulse_long = close > float(row["open"]) and body_atr >= 1.5 and float(row["vol_ratio"]) >= 1.5
    impulse_short = close < float(row["open"]) and body_atr >= 1.5 and float(row["vol_ratio"]) >= 1.5
    long_exhausted = (rising3 and close - prev_close >= 2.0*atr_now) or (close - float(row["ema20"]) >= 1.8*atr_now) or impulse_long
    short_exhausted = (falling3 and prev_close - close >= 2.0*atr_now) or (float(row["ema20"]) - close >= 1.8*atr_now) or impulse_short
    if close > float(row["prior_high"]) and not long_exhausted:
        candidates.append(("LAB_E", "LONG"))
    if close < float(row["prior_low"]) and not short_exhausted:
        candidates.append(("LAB_E", "SHORT"))

    # F: clone A baseline entries and test break-even/profit-locking exits.
    candidates.extend(("LAB_F", side) for variant, side in list(candidates) if variant == "LAB_A")

    # G: paired A-breakout filter. Require directional candle acceptance and
    # at least one independent confirmation (volume expansion or EMA20 support).
    # All inputs are from the just-closed candle; no future bars or fabricated CVD.
    g_confirmed = []
    for variant, side in list(candidates):
        if variant != "LAB_A":
            continue
        directional_body = (
            close > float(row["open"]) if side == "LONG"
            else close < float(row["open"])
        )
        ema_support = (
            close > float(row["ema20"]) if side == "LONG"
            else close < float(row["ema20"])
        )
        volume_confirm = float(row["vol_ratio"]) >= 1.20
        if directional_body and (ema_support or volume_confirm):
            g_confirmed.append(("LAB_G", side))
    candidates.extend(g_confirmed)

    # H: false-breakout reclaim; only closed candles are used.
    h_confirmed = []
    for _, sweep in base.iloc[-5:-1].iterrows():
        level_hi, level_lo = sweep.get("prior_high"), sweep.get("prior_low")
        sweep_atr, sweep_vr = sweep.get("atr"), sweep.get("vol_ratio")
        if pd.isna(sweep_atr) or float(sweep_atr) <= 0:
            continue
        upper_wick = float(sweep["high"]) - max(float(sweep["open"]), float(sweep["close"]))
        lower_wick = min(float(sweep["open"]), float(sweep["close"])) - float(sweep["low"])
        sweep_body = abs(float(sweep["close"]) - float(sweep["open"]))
        vol_ok = pd.notna(sweep_vr) and float(sweep_vr) >= 1.20
        now_vol_ok = float(row["vol_ratio"]) >= 1.20
        if pd.notna(level_hi):
            level = float(level_hi)
            swept = float(sweep["high"]) > level + 0.10*float(sweep_atr)
            rejected = upper_wick >= max(0.20*float(sweep_atr), 0.50*sweep_body) or float(sweep["close"]) > level
            if swept and rejected and close < level and close < float(row["open"]) and (vol_ok or now_vol_ok):
                h_confirmed.append(("LAB_H", "SHORT"))
                break
        if pd.notna(level_lo):
            level = float(level_lo)
            swept = float(sweep["low"]) < level - 0.10*float(sweep_atr)
            rejected = lower_wick >= max(0.20*float(sweep_atr), 0.50*sweep_body) or float(sweep["close"]) < level
            if swept and rejected and close > level and close > float(row["open"]) and (vol_ok or now_vol_ok):
                h_confirmed.append(("LAB_H", "LONG"))
                break
    candidates.extend(h_confirmed)

    # I: stricter paired filter for A breakouts; reject stretched or climactic candles.
    i_confirmed = []
    body_now = abs(close - float(row["open"]))
    stretch = abs(close - float(row["ema20"])) / atr_now
    climax = body_now >= 1.25*atr_now and float(row["vol_ratio"]) >= 1.50
    for variant, side in list(candidates):
        if variant != "LAB_A":
            continue
        aligned = (close > float(row["ema20"])) if side == "LONG" else (close < float(row["ema20"]))
        if aligned and stretch <= 1.50 and not climax:
            i_confirmed.append(("LAB_I", side))
    candidates.extend(i_confirmed)

    # J: H-style sweep/reclaim must be followed by a separate closed-candle
    # continuation, with EMA20 slope and price aligned. Uses only rows through -1.
    j_confirmed = []
    reclaim = base.iloc[-2]
    reclaim_atr = reclaim.get("atr")
    if pd.notna(reclaim_atr) and float(reclaim_atr) > 0:
        reclaim_close = float(reclaim["close"])
        reclaim_open = float(reclaim["open"])
        reclaim_high = float(reclaim["high"])
        reclaim_low = float(reclaim["low"])
        for _, sweep in base.iloc[-6:-2].iterrows():
            level_hi, level_lo = sweep.get("prior_high"), sweep.get("prior_low")
            sweep_atr, sweep_vr = sweep.get("atr"), sweep.get("vol_ratio")
            if pd.isna(sweep_atr) or float(sweep_atr) <= 0:
                continue
            upper_wick = float(sweep["high"]) - max(float(sweep["open"]), float(sweep["close"]))
            lower_wick = min(float(sweep["open"]), float(sweep["close"])) - float(sweep["low"])
            sweep_body = abs(float(sweep["close"]) - float(sweep["open"]))
            vol_ok = pd.notna(sweep_vr) and float(sweep_vr) >= 1.20
            reclaim_vol_ok = pd.notna(reclaim.get("vol_ratio")) and float(reclaim["vol_ratio"]) >= 1.20
            if pd.notna(level_hi):
                level = float(level_hi)
                swept = float(sweep["high"]) > level + 0.10*float(sweep_atr)
                rejected = upper_wick >= max(0.20*float(sweep_atr), 0.50*sweep_body) or float(sweep["close"]) > level
                trend_ok = close < float(row["ema20"]) and float(row["ema20"]) < float(base["ema20"].iloc[-3])
                if swept and rejected and reclaim_close < level and reclaim_close < reclaim_open and (vol_ok or reclaim_vol_ok) and close < reclaim_low and trend_ok:
                    j_confirmed.append(("LAB_J", "SHORT")); break
            if pd.notna(level_lo):
                level = float(level_lo)
                swept = float(sweep["low"]) < level - 0.10*float(sweep_atr)
                rejected = lower_wick >= max(0.20*float(sweep_atr), 0.50*sweep_body) or float(sweep["close"]) < level
                trend_ok = close > float(row["ema20"]) and float(row["ema20"]) > float(base["ema20"].iloc[-3])
                if swept and rejected and reclaim_close > level and reclaim_close > reclaim_open and (vol_ok or reclaim_vol_ok) and close > reclaim_high and trend_ok:
                    j_confirmed.append(("LAB_J", "LONG")); break
    candidates.extend(j_confirmed)

    # N: only accept a breakout when the closed 4H trend agrees and the
    # breakout candle confirms direction with volume. Shadow-only; no live gate.
    h4_up = bool("4h_ema20" in row.index and pd.notna(row.get("4h_ema20"))
                 and pd.notna(row.get("4h_ema50")) and row["4h_ema20"] > row["4h_ema50"])
    h4_dn = bool("4h_ema20" in row.index and pd.notna(row.get("4h_ema20"))
                 and pd.notna(row.get("4h_ema50")) and row["4h_ema20"] < row["4h_ema50"])
    if close > float(row["prior_high"]) and h4_up and close > float(row["open"]) and float(row["vol_ratio"]) >= 1.20:
        candidates.append(("LAB_N", "LONG"))
    if close < float(row["prior_low"]) and h4_dn and close < float(row["open"]) and float(row["vol_ratio"]) >= 1.20:
        candidates.append(("LAB_N", "SHORT"))

    # O: isolate the oversold/high-volatility short-chase risk.
    delta = base.close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi_now = float((100 - 100/(1+rs)).iloc[-1]) if pd.notna(rs.iloc[-1]) else 50.0
    atr_rank = float((base["atr"].rolling(100, min_periods=20).apply(
        lambda z: float((z <= z[-1]).sum())/len(z), raw=True
    )).iloc[-1]) if pd.notna(base["atr"].rolling(100, min_periods=20).apply(
        lambda z: float((z <= z[-1]).sum())/len(z), raw=True
    ).iloc[-1]) else 0.5
    if close < float(row["prior_low"]) and not (rsi_now < 35 and atr_rank >= 0.90):
        candidates.append(("LAB_O", "SHORT"))

    # P: exclude climactic/overextended breakouts, testing the A baseline.
    stretch_now = abs(close - float(row["ema20"])) / atr_now
    body_now = abs(close - float(row["open"])) / atr_now
    if close > float(row["prior_high"]) and rsi_now < 72 and stretch_now < 1.80 and not (body_now >= 1.50 and float(row["vol_ratio"]) >= 1.50):
        candidates.append(("LAB_P", "LONG"))
    if close < float(row["prior_low"]) and rsi_now > 28 and stretch_now < 1.80 and not (body_now >= 1.50 and float(row["vol_ratio"]) >= 1.50):
        candidates.append(("LAB_P", "SHORT"))

    # Q: conservative early-entry shadow; require directional EMA structure,
    # ADX strength, and a non-exhausted candle before treating a setup as ready.
    up_move = bool(float(row["ema20"]) > float(row["ema50"]) and close > float(row["ema20"]))
    down_move = bool(float(row["ema20"]) < float(row["ema50"]) and close < float(row["ema20"]))
    adx_up, adx_down = base.high.diff(), -base.low.diff()
    pdm = adx_up.where((adx_up > adx_down) & (adx_up > 0), 0.0)
    mdm = adx_down.where((adx_down > adx_up) & (adx_down > 0), 0.0)
    tr_s = pd.concat([base.high-base.low, (base.high-prev).abs(), (base.low-prev).abs()], axis=1).max(axis=1)
    atr_s = tr_s.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    dip = 100*pdm.ewm(alpha=1/14, adjust=False, min_periods=14).mean()/atr_s.replace(0,float("nan"))
    dim = 100*mdm.ewm(alpha=1/14, adjust=False, min_periods=14).mean()/atr_s.replace(0,float("nan"))
    dx = 100*(dip-dim).abs()/(dip+dim).replace(0,float("nan"))
    adx_now = float(dx.ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]) if pd.notna(dx.ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]) else 0.0
    if adx_now >= 18 and up_move and close > float(row["open"]) and float(row["vol_ratio"]) >= 0.90 and stretch_now <= 1.25:
        candidates.append(("LAB_Q", "LONG"))
    if adx_now >= 18 and down_move and close < float(row["open"]) and float(row["vol_ratio"]) >= 0.90 and stretch_now <= 1.25:
        candidates.append(("LAB_Q", "SHORT"))

    # Shadow fills use the just-closed signal candle's close; no exchange order is sent.
    signal_ts = int(row["timestamp"])
    shadow_bar = d.copy()
    shadow_bar.loc[shadow_bar.index[-1], "ts"] = signal_ts
    for variant, side in candidates:
        reason = {"LAB_D":"策略实验室-D回踩确认", "LAB_E":"策略实验室-E末端过滤", "LAB_F":"策略实验室-F盈利保护", "LAB_G":"策略实验室-G反转承接确认", "LAB_H":"策略实验室-H假突破收回确认", "LAB_I":"策略实验室-I突破末端过滤增强", "LAB_J":"策略实验室-J假突破趋势确认", "LAB_N":"策略实验室-N逆势突破结构确认", "LAB_O":"策略实验室-O高波动追空过滤", "LAB_P":"策略实验室-P突破末端过热过滤", "LAB_Q":"策略实验室-Q震荡埋伏结构确认"}.get(variant, "策略实验室-" + variant[-1])
        if shadow_exists(st, sym, tf, side=side, reason=reason):
            continue
        sl = close - 1.5*atr_now if side == "LONG" else close + 1.5*atr_now
        tp = close + 2.5*atr_now if side == "LONG" else close - 2.5*atr_now
        rec_shadow(st, sym, tf, side, variant, close, sl, tp, [reason], shadow_bar, 0)

def send_signal(st, s):
    if not valid_trade_levels(s.get("dir"), s.get("entry"), s.get("sl"), s.get("tp")):
        log(f"[INVALID_SIGNAL] blocked {s.get('sym')} {s.get('tf')} {s.get('dir')} entry={s.get('entry')} sl={s.get('sl')} tp={s.get('tp')}")
        return False
    t = TYP.get(s["type"], s["type"])
    txt = f"宝宝巴士🚌上车就赚\n🚨 警报 {t}  {CN[s['tf']]}  {s['sym']}\n{DIR[s['dir']]}  {TYP.get(s['type'], s['type'])}  分数{s['score']}  盈亏比{s['rr']:.2f}\n入场{_price(s['entry'])}  止损{_price(s['sl'])}  止盈{_price(s['tp'])}\n{now_bj().strftime('%Y-%m-%d %H:%M:%S')}"
    if post(txt):
        key = sdk(s["sym"], s["tf"], s["dir"], s["type"])
        st.setdefault("sent", {})[key] = int(s["sent_ts"])
        s["alert_ts"], s["be_sent"] = int(time.time() * 1000), False
        if key not in {sdk(x.get("sym",""), x.get("tf",""), x.get("dir",""), x.get("type","")) for x in st.get("live", [])}:
            st.setdefault("live", []).append({k: s[k] for k in ("sym","tf","dir","type","entry","sl","tp","score","rr","hi","lo","sent_ts","alert_ts","be_sent") if k in s})
            review_data = candles(s["sym"], TF[s["tf"]][0], TF[s["tf"]][1])
            review_start(st, s, review_data, False)
        return True
    return False

def managed_shadow_exit(s, f):
    """LAB_F: conservative bar-close BE/trailing management; changes apply next candle."""
    entry = float(s.get("entry", 0) or 0)
    orig_sl = float(s.get("orig_sl", s.get("sl", 0)) or 0)
    risk = abs(entry - orig_sl)
    side = s.get("dir")
    if entry <= 0 or risk <= 0 or side not in ("LONG", "SHORT"):
        return None
    best = float(s.get("best_fav", entry) or entry)
    sl, tp = float(s.get("sl", orig_sl)), float(s.get("tp", 0))
    last_managed_ts = int(s.get("managed_ts", s.get("sent_ts", 0)) or 0)
    fresh = f[f.ts > last_managed_ts]
    for _, r in fresh.iterrows():
        hs = (r.l <= sl) if side == "LONG" else (r.h >= sl)
        ht = (r.h >= tp) if side == "LONG" else (r.l <= tp)
        if hs:
            s["sl"], s["best_fav"], s["managed_ts"], s["managed_exit_ts"] = sl, best, int(r.ts), int(r.ts)
            pnl = (sl - entry) if side == "LONG" else (entry - sl)
            eps = max(entry * 1e-8, 1e-12)
            return "WIN" if pnl > eps else "BE" if abs(pnl) <= eps else "LOSS"
        if ht:
            s["sl"], s["best_fav"], s["managed_ts"], s["managed_exit_ts"] = sl, best, int(r.ts), int(r.ts)
            return "WIN"
        fav = float(r.h if side == "LONG" else r.l)
        best = max(best, fav) if side == "LONG" else min(best, fav)
        move = (best - entry) if side == "LONG" else (entry - best)
        new_sl = None
        if move >= 1.5 * risk:
            new_sl = entry + 0.5 * risk if side == "LONG" else entry - 0.5 * risk
        elif move >= risk:
            new_sl = entry
        if new_sl is not None:
            sl = max(sl, new_sl) if side == "LONG" else min(sl, new_sl)
        last_managed_ts = int(r.ts)
    s["sl"], s["best_fav"], s["managed_ts"] = sl, best, last_managed_ts
    return None


def check_live(st, is_shadow=False, pool_name=None):
    pool_key, keep = (pool_name or ("shadow" if is_shadow else "live")), []
    for s in st.get(pool_key) or []:
        tf = s.get("tf")
        if tf not in TF:
            keep.append(s)
            continue
        d = candles(s["sym"], TF[tf][0], 300)
        if d is None:
            if s.get("sym") in invalid_instruments:
                log(f"[TRACKING_LOST] OKX instrument no longer exists: {s.get('sym')} {tf} {s.get('dir')}")
                rid = review_id(s, is_shadow)
                item = next((x for x in st.get("kline_review", []) if x.get("id") == rid), None)
                if item is not None:
                    item["status"] = "TRACKING_LOST"
                    item["tracking_lost_at"] = int(time.time())
                    item["tracking_lost_reason"] = "OKX_51001_INSTRUMENT_NOT_FOUND"
                continue
            keep.append(s)
            continue
        side0 = s.get("dir")
        entry0, sl0, tp0 = float(s.get("entry", 0) or 0), float(s.get("sl", 0) or 0), float(s.get("tp", 0) or 0)
        if is_shadow and s.get("type") == "LAB_F":
            # LAB_F may keep its original protective stop, move to breakeven,
            # or lock profit. Validate the managed stop against the ORIGINAL
            # risk boundary, not against entry alone.
            orig_sl0 = float(s.get("orig_sl", sl0) or 0)
            levels_ok = (
                all(math.isfinite(v) and v > 0 for v in (entry0, sl0, tp0, orig_sl0))
                and (
                    (side0 == "LONG" and orig_sl0 < entry0 and orig_sl0 <= sl0 < tp0)
                    or (side0 == "SHORT" and tp0 < sl0 <= orig_sl0 and orig_sl0 > entry0)
                )
            )
        else:
            levels_ok = valid_trade_levels(side0, entry0, sl0, tp0)
        if not levels_ok:
            log(f"[INVALID_TRACKED] closed as ERROR {s.get('sym')} {tf} {s.get('dir')}")
            if is_shadow:
                st.setdefault("results", []).append({
                    "sym": s.get("sym"), "tf": tf, "dir": s.get("dir"), "type": s.get("type"),
                    "result": "ERROR", "ts": int(time.time()), "rec_ts": int(time.time() * 1000),
                    "score": s.get("score", 0), "opus_score": s.get("opus_score", 0),
                    "opus_factors": s.get("opus_factors", {}), "opus_score_detail": s.get("opus_score_detail", {}), "opus_score_metrics": s.get("opus_score_metrics", {}), "score_key": s.get("score_key"),
                    "sig_ts": s.get("sent_ts"), "entry": s.get("entry"), "sl": s.get("sl"), "tp": s.get("tp"),
                    "shadow": True, "reasons": s.get("reasons", [])
                })
            else:
                rec(st, s, "ERROR")
            review_finish(st, s, "ERROR", is_shadow)
            continue
        f = d[d.ts > int(s.get("sent_ts") or s.get("anchor") or d.ts.iloc[-1])]
        if len(f) == 0: keep.append(s); continue
        sl, tp, side, typ, ent, tp_v = s["sl"], s["tp"], s["dir"], s.get("type",""), s.get("entry",0) or 0, s.get("tp",0) or 0
        res_status, exit_ts = None, None
        if is_shadow and typ == "LAB_F":
            res_status = managed_shadow_exit(s, f)
            if res_status is not None and s.get("managed_exit_ts"):
                exit_ts = int(s["managed_exit_ts"])
        else:
            for _, r in f.iterrows():
                hs, ht = (r.l <= sl) if side == "LONG" else (r.h >= sl), (r.h >= tp) if side == "LONG" else (r.l <= tp)
                if hs and ht:
                    res_status = {"LOSS":"LOSS", "WIN":"WIN"}.get(resolve(s["sym"], side, sl, tp, int(r.ts), int(r.ts) + (86400000 if tf=="1D" else 3600000), tf), "UNKNOWN")
                    if res_status != "UNKNOWN": exit_ts = int(r.ts)
                    break
                elif hs:
                    res_status, exit_ts = "LOSS", int(r.ts)
                    break
                elif ht:
                    res_status, exit_ts = "WIN", int(r.ts)
                    break
        if res_status == "UNKNOWN":
            review_update(st, s, d, is_shadow)
            keep.append(s)
            continue
        # A timeout is an exit at the final candle inside the configured
        # holding window. Never include later candles in MFE/MAE or review data.
        timed_out = (
            res_status is None
            and bars_since(d, int(s.get("sent_ts") or s.get("anchor") or d.ts.iloc[-1])) >= MAX_HOLD.get(tf, 100)
        )
        if timed_out:
            hold_bars = MAX_HOLD.get(tf, 100)
            if len(f) >= hold_bars:
                exit_ts = int(f.ts.iloc[hold_bars - 1])
                res_status = "TIMEOUT"
        if exit_ts is not None:
            f = f[f.ts <= exit_ts]
            review_update(st, s, d[d.ts <= exit_ts], is_shadow)
        else:
            review_update(st, s, d, is_shadow)
        mfe = ((f.h.max() - ent) / ent) if (side == "LONG" and ent) else ((ent - f.l.min()) / ent) if ent else 0
        mfe_pct = ((f.h.max() - ent) if side=="LONG" else (ent - f.l.min())) / ((tp_v - ent) if side=="LONG" else (ent - tp_v)) if (ent and tp_v and tp_v!=ent) else 0
        if res_status in ("LOSS", "WIN", "BE") or bars_since(d, int(s.get("sent_ts") or s.get("anchor") or d.ts.iloc[-1])) >= MAX_HOLD.get(tf, 100):
            if not is_shadow:
                if res_status in ("LOSS", "WIN"): mark(st, s["sym"], tf, side, typ, d, "cool")
                _risk = abs(ent - sl) if ent and sl else 0
                _mae_p = (max(0.0, ent - f.l.min()) if side == "LONG" else max(0.0, f.h.max() - ent)) if _risk > 0 else 0
                mae = _mae_p / ent if ent else 0
                mae_pct = _mae_p / _risk if _risk > 0 else 0
                rec(st, s, res_status if res_status in ("LOSS", "WIN") else "TIMEOUT", mfe, mfe_pct, mae, mae_pct)
            else:
                _risk = abs(ent - s.get("orig_sl", s.get("sl", 0))) if ent else 0
                _mae_p = (max(0.0, ent - f.l.min()) if side == "LONG" else max(0.0, f.h.max() - ent)) if _risk > 0 else 0
                st.setdefault("results", []).append({
                    "sym": s["sym"], "tf": tf, "dir": side, "type": typ, "result": res_status if res_status in ("LOSS", "WIN", "BE") else "TIMEOUT",
                    "ts": int(time.time()), "rec_ts": int(time.time()*1000), "score": s.get("score",0),
                    "opus_score": s.get("opus_score",0), "opus_factors": s.get("opus_factors",{}), "opus_score_detail": s.get("opus_score_detail",{}), "opus_score_metrics": s.get("opus_score_metrics",{}),
                    "score_key": s.get("score_key") or (str(s.get("sym")) + "|" + str(tf) + "|" + str(s.get("sent_ts"))),
                    "alert_ts": s.get("alert_ts"), "sig_ts": s.get("sent_ts"),
                    "entry": s.get("entry",0), "sl": s.get("sl",0), "orig_sl": s.get("orig_sl", s.get("sl",0)), "tp": tp, "tp2": s.get("tp2"), "source_type": s.get("source_type"), "mfe": round(mfe*100,2),
                    "tp2_mfe_pct": round(max(0.0, ((f.h.max() - ent) if side == "LONG" else (ent - f.l.min())) / abs(float(s.get("tp2")) - ent) * 100), 1) if s.get("tp2") and ent else None,
                    "mfe_pct": round(min(mfe_pct,1.0)*100,1), "mae": round((_mae_p / ent if ent else 0)*100,2), "mae_pct": round(min(_mae_p / _risk, 1.0)*100,1) if _risk>0 else 0,
                    "shadow": True, "reasons": s.get("reasons", [])
                })
            review_finish(st, s, res_status if res_status in ("LOSS", "WIN", "BE") else "TIMEOUT", is_shadow, exit_ts)
            continue
        keep.append(s)
    # Capacity limits apply to new entries, never by evicting existing open trackers.
    # Every accepted signal must remain tracked until settlement or explicit timeout.
    st[pool_key] = keep

def scan():
    btc_cache.clear()
    st = load_state(); archive_history(st); restore_orphaned_tracking(st); clean(st)
    check_live(st, False); check_live(st, True); check_live(st, True, "sltp_compare")
    archive_history(st)
    archive_daily_snapshot(datetime.now(timezone.utc).strftime("%Y-%m-%d"), st.get("live", []), st.get("shadow", []), st.get("sltp_compare", []))
    save_state(st); daily_report(st)
    ss = coins()
    if not ss:
        save_state(st)
        write_review_export(st)
        return
    for tf, (bar, n, _, _) in TF.items():
        if stop or not tf_run(tf): continue
        hits = []
        for sym in ss:
            if stop: break
            try:
                dd = candles(sym, bar, n)
                if dd is None:
                    continue
                # Record both long/short scores for every scanned closed candle, even when no existing strategy signal fires.
                record_score_observation(st, sym, tf, dd)
                # 影子单三：策略实验室 A-F；独立于正式信号，直接使用同一批 OKX K线。
                try:
                    strategy_lab_shadow(st, sym, tf, dd)
                except Exception as lab_error:
                    log(f"[LAB_SHADOW] {sym} {tf} {type(lab_error).__name__} {lab_error}")
                # M: independent full Opus-style rule shadow; never depends on formal signal.
                try:
                    opus_full_shadow(st, sym, tf, dd)
                except Exception as opus_error:
                    log(f"[OPUS_M_SHADOW] {sym} {tf} {type(opus_error).__name__} {opus_error}")
                # 信号只算一次
                s = signal(dd, tf, sym, st, sl_type="2k")
                if not s:
                    continue
                # Three paired SL/TP shadows: identical source signal and close entry;
                # only the stop/target map changes. Kept outside A-L shadow capacity.
                entry_cmp, side_cmp = float(s["entry"]), s["dir"]
                atr_cmp = atr(dd).iloc[-1]
                if pd.notna(atr_cmp) and float(atr_cmp) > 0:
                    atr_cmp = float(atr_cmp)
                    opus_sl = entry_cmp - 1.5*atr_cmp if side_cmp == "LONG" else entry_cmp + 1.5*atr_cmp
                    opus_risk = abs(entry_cmp - opus_sl)
                    opus_tp1 = entry_cmp + 1.5*opus_risk if side_cmp == "LONG" else entry_cmp - 1.5*opus_risk
                    opus_tp2 = entry_cmp + 3.0*opus_risk if side_cmp == "LONG" else entry_cmp - 3.0*opus_risk
                    rec_sltp_compare(st, sym, tf, side_cmp, "SLTP_CURRENT", entry_cmp, float(s["sl"]), float(s["tp"]),
                                     None, ["止盈止损对照-现行"], dd, s["score"], s["type"])
                    rec_sltp_compare(st, sym, tf, side_cmp, "SLTP_OPUS", entry_cmp, opus_sl, opus_tp1,
                                     opus_tp2, ["止盈止损对照-Opus"], dd, s["score"], s["type"])
                    swing_side = "sup" if side_cmp == "LONG" else "res"
                    swing_levels = find_swing_levels(dd, tf, entry_cmp, swing_side, use_close=False)
                    if swing_levels:
                        swing_sl = swing_levels[0][0] - atr_cmp if side_cmp == "LONG" else swing_levels[0][0] + atr_cmp
                        if valid_trade_levels(side_cmp, entry_cmp, swing_sl, float(s["tp"])):
                            rec_sltp_compare(st, sym, tf, side_cmp, "SLTP_STRUCTURE", entry_cmp, swing_sl, float(s["tp"]),
                                             None, ["止盈止损对照-优化结构"], dd, s["score"], s["type"])
                # K/L are shadow-only tests derived from the actual formal signal.
                # They never alter the production signal or Feishu message.
                a_sig = atr(dd).iloc[-1]
                if pd.notna(a_sig) and float(a_sig) > 0:
                    a_sig = float(a_sig)
                    ema20_sig = float(ema(dd.c, 20).iloc[-1])
                    close_sig = float(dd.c.iloc[-1])
                    vol_base = float(dd.v.iloc[-21:-1].mean()) if len(dd) >= 21 else 0.0
                    vol_ratio_sig = float(dd.v.iloc[-1]) / vol_base if vol_base > 0 else 0.0
                    stretch_sig = abs(close_sig - ema20_sig) / a_sig
                    risk_atr_sig = abs(float(s["entry"]) - float(s["sl"])) / a_sig
                    body_atr_sig = abs(float(dd.c.iloc[-1]) - float(dd.o.iloc[-1])) / a_sig
                    # K: trend/breakout signal must not be extended and needs
                    # at least ordinary volume; reject oversized impulse candles.
                    if (s["type"] in ("TREND_R", "TREND_C", "BREAKOUT")
                        and stretch_sig <= 1.50 and vol_ratio_sig >= 1.00
                        and body_atr_sig <= 1.50
                        and ((s["dir"] == "LONG" and close_sig >= ema20_sig)
                             or (s["dir"] == "SHORT" and close_sig <= ema20_sig))):
                        rec_shadow(st, sym, tf, s["dir"], "LAB_K", s["entry"], s["sl"], s["tp"],
                                   ["策略实验室-K趋势突破位置量能过滤"], dd, s["score"])
                    # L: isolate a maximum stop-distance rule. Signals needing
                    # more than 3 ATR of risk are excluded from this shadow group.
                    if risk_atr_sig <= 3.00:
                        rec_shadow(st, sym, tf, s["dir"], "LAB_L", s["entry"], s["sl"], s["tp"],
                                   ["策略实验室-L最大止损距离过滤"], dd, s["score"])
                # 1. 实盘系统
                if not (too_soon(st, s["sym"], tf, s["dir"], s["type"], dd, DEDUP_BARS) or any(lv.get("sym")==s["sym"] and lv.get("tf")==tf for lv in st.get("live", []))):
                    key = sdk(s["sym"], tf, s["dir"], s["type"])
                    if not (key in st.get("cool", {}) and bars_since(dd, int(st["cool"][key])) < COOL_BARS):
                        s["sent_ts"] = int(dd.ts.iloc[-1])
                        hits.append(s)
                # 已停用：大盘方向过滤版、低波禁发版。保留历史记录与未结算单跟踪。
            except Exception as e: log(f"[SCAN] {sym} {tf} {type(e).__name__} {e}")
        hits.sort(key=lambda x: -x["score"])
        cnt = 0
        # MAX_LIVE is a global cap across both timeframes; never evict existing trackers.
        remaining_slots = max(0, MAX_LIVE - len(st.get("live", [])))
        send_limit = min(MAX_SEND_PER_SCAN, remaining_slots)
        for s in hits[:send_limit]:
            if send_signal(st, s):
                cnt += 1
            time.sleep(.3)
        save_state(st)
        log(f"[{tf}] hits {len(hits)} sent {cnt}")
    write_review_export(st)
    archive_history(st)
    save_state(st)
    print(now_bj().strftime("%H:%M:%S"), "完成")

if __name__ == "__main__": scan()