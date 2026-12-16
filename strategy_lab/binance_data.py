#!/usr/bin/env python3
"""Read-only Binance USD-M data collector for the isolated strategy lab."""
from __future__ import annotations
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pandas as pd
import websocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BASE = "wss://fstream.binance.com/market/stream"
ARCHIVE = "https://data.binance.vision/data/futures/um"
THRESHOLD = 10_000_000
MONTHS = 6
MAX_STREAMS = 800
DISCOVERY_SECONDS = 8
TICKER_WAIT_SECONDS = 12
CONNECT_ATTEMPTS = 3
COLUMNS = ["open_ms","open","high","low","close","volume","close_ms","quote_volume","trades","taker_base","taker_quote","ignore"]
DATA = Path("strategy_lab/data")
HISTORY = Path("strategy_lab/history")
LIVE = Path("strategy_lab/live")
DAILY_ARCHIVES = Path("strategy_lab/daily_archive")
OUT = Path("strategy_lab/results")


def is_crypto_usdt_perpetual(row):
    """Accept only active crypto USD-M USDT perpetual contracts."""
    if not isinstance(row, dict):
        return False
    symbol = row.get("symbol")
    return (
        row.get("status") == "TRADING"
        and row.get("quoteAsset") == "USDT"
        and row.get("contractType") == "PERPETUAL"
        and isinstance(symbol, str)
        and symbol.endswith("USDT")
        and "_" not in symbol
    )

def utc_now():
    return datetime.now(timezone.utc)

def get_bytes(url, timeout=12):
    req = Request(url, headers={"User-Agent":"strategy-lab-readonly/1.0"})
    with urlopen(req, timeout=timeout) as response:
        return response.read()

def read_archive(url, missing_ok=False):
    try:
        payload = get_bytes(url)
    except HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raise
    check_text = get_bytes(url + ".CHECKSUM").decode("utf-8", "replace").strip()
    checksum = check_text.split()[0] if check_text else ""
    if len(checksum) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in checksum):
        raise ValueError("Missing or invalid Binance SHA256 checksum for " + url)
    actual = hashlib.sha256(payload).hexdigest()
    if actual.lower() != checksum.lower():
        raise ValueError("SHA256 mismatch for " + url)
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise ValueError(f"No CSV inside {url}")
        with zf.open(names[0]) as stream:
            df = pd.read_csv(stream, header=None, names=COLUMNS)
    if df.empty:
        return df
    df["open_ms"] = pd.to_numeric(df["open_ms"], errors="coerce")
    for col in ["open","high","low","close","volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open_ms","open","high","low","close","volume"])
    df["timestamp"] = pd.to_datetime(df["open_ms"].astype("int64"), unit="ms", utc=True)
    return df[["timestamp","open","high","low","close","volume"]]

def month_starts(count):
    now = utc_now()
    first = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    vals = []
    cur = first
    for _ in range(count):
        cur = (cur - timedelta(days=1)).replace(day=1)
        vals.append(cur)
    return sorted(vals)

def month_url(symbol, month):
    ym = month.strftime("%Y-%m")
    name = f"{symbol}-15m-{ym}.zip"
    return f"{ARCHIVE}/monthly/klines/{symbol}/15m/{name}"

def day_url(symbol, day):
    ds = day.strftime("%Y-%m-%d")
    name = f"{symbol}-15m-{ds}.zip"
    return f"{ARCHIVE}/daily/klines/{symbol}/15m/{name}"


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def discover_symbols():
    url = BASE + "?streams=!markPrice@arr@1s"
    print("Discovering Binance USD-M USDT perpetuals...")
    ws = websocket.create_connection(url, timeout=10)
    ws.settimeout(2)
    symbols = set()
    raw_items = 0
    deadline = time.time() + DISCOVERY_SECONDS
    try:
        while time.time() < deadline:
            try:
                msg = json.loads(ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            payload = msg.get("data", msg) if isinstance(msg, dict) else msg
            if isinstance(payload, dict):
                payload = [payload]
            if not isinstance(payload, list):
                continue
            raw_items += len(payload)
            for item in payload:
                if not isinstance(item, dict):
                    continue
                symbol = item.get("s")
                if (item.get("st") == 1 and isinstance(symbol, str)
                        and symbol.endswith("USDT") and "_" not in symbol):
                    symbols.add(symbol.upper())
    finally:
        ws.close()
    if not symbols:
        raise RuntimeError("No USD-M USDT symbols discovered from Binance mark-price stream.")
    return sorted(symbols), raw_items


def fetch_ticker_batch(batch_id, symbols):
    expected = {f"{s.lower()}@ticker": s for s in symbols}
    latest, errors = {}, []
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        remaining = set(expected) - set(latest)
        if not remaining:
            break
        ws = None
        try:
            ws = websocket.create_connection(BASE, timeout=10)
            ws.settimeout(2)
            ws.send(json.dumps({"method":"SUBSCRIBE","params":sorted(remaining),"id":batch_id*10+attempt}))
            deadline = time.time() + TICKER_WAIT_SECONDS
            while time.time() < deadline and set(expected) - set(latest):
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(msg, dict) or msg.get("code") is not None:
                    if isinstance(msg, dict) and msg.get("code") is not None:
                        errors.append(str(msg))
                    continue
                stream, data = msg.get("stream"), msg.get("data", {})
                if stream not in expected or not isinstance(data, dict) or data.get("e") != "24hrTicker":
                    continue
                try:
                    quote_volume = float(data.get("q", "nan"))
                except (TypeError, ValueError):
                    continue
                if pd.notna(quote_volume):
                    latest[stream] = {
                        "symbol":expected[stream],
                        "quote_volume_24h_usdt":quote_volume,
                        "event_time":data.get("E")
                    }
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            print(f"Ticker batch {batch_id}: {errors[-1]}")
        finally:
            if ws is not None:
                try: ws.close()
                except Exception: pass
        if set(expected)-set(latest) and attempt < CONNECT_ATTEMPTS:
            time.sleep(attempt*2)
    missing = sorted(expected[s] for s in set(expected)-set(latest))
    return {"batch":batch_id,"tickers":latest,"missing_symbols":missing,"errors":errors}

def discover():
    exchange_info_error = None
    try:
        info = json.loads(get_bytes("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=8))
        rows = info.get("symbols", [])
        symbols = sorted({
            row["symbol"] for row in rows
            if is_crypto_usdt_perpetual(row)
        })
        if not symbols:
            raise RuntimeError("Binance exchangeInfo returned no active crypto USDT PERPETUAL contracts.")
        symbol_source = "Binance USD-M /fapi/v1/exchangeInfo: TRADING + USDT + PERPETUAL only (TRADIFI_PERPETUAL excluded)"
        raw_count = len(rows)
    except Exception as exc:
        # Fail closed: without exchangeInfo we cannot reliably distinguish
        # crypto PERPETUAL contracts from TRADIFI_PERPETUAL (stocks/commodities).
        # Never fall back to the broad mark-price stream for the strategy universe.
        raise RuntimeError(
            "Cannot verify crypto-only USD-M PERPETUAL universe from exchangeInfo; "
            "refusing an unclassified market universe. " + f"{type(exc).__name__}: {exc}"
        ) from exc

    ticker_map = {}
    ticker_rest_error = None
    try:
        ticker_rows = json.loads(get_bytes("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=8))
        symbol_set = set(symbols)
        for item in ticker_rows:
            symbol = item.get("symbol")
            if symbol not in symbol_set:
                continue
            try:
                quote_volume = float(item.get("quoteVolume", "nan"))
            except (TypeError, ValueError):
                continue
            if pd.notna(quote_volume):
                ticker_map[symbol] = {
                    "symbol":symbol,
                    "quote_volume_24h_usdt":quote_volume,
                    "event_time":item.get("closeTime"),
                    "source":"Binance REST /fapi/v1/ticker/24hr"
                }
    except Exception as exc:
        ticker_rest_error = f"{type(exc).__name__}: {exc}"

    rest_ticker_count = len(ticker_map)
    received_symbols = {value["symbol"] for value in ticker_map.values()}
    missing_before_ws = sorted(set(symbols) - received_symbols)
    ticker_results = []
    if missing_before_ws:
        batches = list(chunks(missing_before_ws, MAX_STREAMS))
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(batches)))) as pool:
            futures = [pool.submit(fetch_ticker_batch, i + 1, batch) for i, batch in enumerate(batches)]
            for future in concurrent.futures.as_completed(futures):
                ticker_results.append(future.result())
        for result in ticker_results:
            ticker_map.update(result["tickers"])

    missing = sorted(set(symbols) - {value["symbol"] for value in ticker_map.values()})
    if ticker_rest_error:
        ticker_source = "Binance per-symbol WebSocket @ticker fallback"
    elif missing_before_ws:
        ticker_source = "Binance REST 24hr snapshot + per-symbol WebSocket fallback"
    else:
        ticker_source = "Binance REST /fapi/v1/ticker/24hr snapshot"

    eligible_tickers = sorted(
        [x for x in ticker_map.values() if x["quote_volume_24h_usdt"] >= THRESHOLD],
        key=lambda x: x["symbol"]
    )
    eligible = [x["symbol"] for x in eligible_tickers]
    if not eligible:
        raise RuntimeError("No eligible symbols; refusing to run an empty or guessed universe.")

    DATA.mkdir(parents=True, exist_ok=True)
    (DATA.parent / "universe.txt").write_text("\n".join(eligible) + "\n", encoding="utf-8")
    (DATA.parent / "universe.json").write_text(json.dumps({
        "as_of": utc_now().isoformat(),
        "symbol_source": symbol_source,
        "exchange_info_rest_error": exchange_info_error,
        "volume_source": ticker_source,
        "ticker_rest_error": ticker_rest_error,
        "window": "rolling 24 hours",
        "threshold_usdt": THRESHOLD,
        "discovered_symbols": len(symbols),
        "ticker_received": len(ticker_map),
        "ticker_rest_received": rest_ticker_count,
        "ticker_websocket_fallback_count": len(ticker_map) - rest_ticker_count,
        "ticker_missing": missing,
        "eligible_symbols": eligible,
        "eligible_tickers": eligible_tickers,
        "eligible_count": len(eligible),
        "universe_incomplete": bool(missing)
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"USD-M USDT perpetuals={len(symbols)}, ticker_received={len(ticker_map)}, eligible >=10M USDT={len(eligible)}")
    print(f"Symbol source: {symbol_source}")
    print(f"Ticker source: {ticker_source}; REST rows={rest_ticker_count}; missing={len(missing)}")
    return eligible

def ensure_history(symbol):
    HISTORY.mkdir(parents=True, exist_ok=True)
    dest = HISTORY / f"{symbol}_15m.csv"
    now = utc_now()
    marker = HISTORY / f".refresh-{symbol}.txt"
    if dest.exists():
        try:
            old = pd.read_csv(dest, usecols=["timestamp"])
            stamps = pd.to_datetime(old["timestamp"], utc=True, errors="coerce").dropna().sort_values()
            latest = stamps.max() if len(stamps) else pd.NaT
            previous_month_start = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
            current_month_start = pd.Timestamp(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
            historical = stamps[stamps < current_month_start]
            historical_gaps = historical.diff().dt.total_seconds().dropna()
            has_historical_gaps = bool((historical_gaps > 900).any())
            if (len(old) >= 500 and pd.notna(latest)
                    and latest >= pd.Timestamp(previous_month_start)
                    and not has_historical_gaps):
                return {"symbol":symbol, "status":"cache_hit", "bars":len(old)}
            if len(old) >= 500 and marker.exists() and marker.read_text().strip() == now.strftime("%Y-%m-%d"):
                return {"symbol":symbol, "status":"cached_waiting_for_monthly_archive", "bars":len(old)}
        except Exception:
            pass
    pieces = []
    errors = []
    for month in month_starts(MONTHS):
        try:
            df = read_archive(month_url(symbol, month), missing_ok=True)
            if df is not None and not df.empty:
                pieces.append(df)
        except Exception as exc:
            errors.append(f"{month:%Y-%m}: {type(exc).__name__}: {exc}")
    if not pieces:
        marker.write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")
        return {"symbol":symbol, "status":"no_monthly_archive", "bars":0, "errors":errors}
    data = pd.concat(pieces, ignore_index=True).drop_duplicates("timestamp").sort_values("timestamp")
    data.to_csv(dest, index=False)
    marker.write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")
    return {"symbol":symbol, "status":"downloaded", "bars":len(data), "errors":errors}

def fetch_recent_daily_archives(symbol):
    DAILY_ARCHIVES.mkdir(parents=True, exist_ok=True)
    now = utc_now()
    reports = []
    # The current month has no monthly archive yet. Backfill every completed UTC
    # day this month; retry missing/not-yet-published files on later runs.
    day = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < today:
        dest = DAILY_ARCHIVES / f"{symbol}_{day:%Y-%m-%d}.csv"
        if not dest.exists():
            try:
                df = read_archive(day_url(symbol, day), missing_ok=True)
                if df is None:
                    reports.append({"date":day.strftime("%Y-%m-%d"),"status":"not_published"})
                elif not df.empty:
                    df.to_csv(dest, index=False)
                    reports.append({"date":day.strftime("%Y-%m-%d"),"status":"downloaded","bars":len(df)})
            except Exception as exc:
                reports.append({"date":day.strftime("%Y-%m-%d"),"status":"error","error":str(exc)})
        day += timedelta(days=1)
    return reports
def listen_batch(batch_id, symbols, target_close_ms):
    expected_open = target_close_ms - 15 * 60 * 1000
    expected = {f"{s.lower()}@kline_15m": s for s in symbols}
    received = {}
    errors = []
    # A scheduled run must subscribe before the target candle closes.
    if int(time.time() * 1000) >= target_close_ms:
        return {"batch":batch_id,"received":received,"missing":list(expected.values()),
                "error":"Collector started after target candle close; refusing to use an unclosed bar."}
    for attempt in range(1, 3):
        if len(received) == len(expected):
            break
        ws = None
        try:
            ws = websocket.create_connection(BASE, timeout=12)
            ws.settimeout(2)
            remaining = sorted(set(expected) - set(received))
            ws.send(json.dumps({"method":"SUBSCRIBE","params":remaining,"id":batch_id*10+attempt}))
            deadline = target_close_ms / 1000 + 100
            while time.time() < deadline and len(received) < len(expected):
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(msg, dict) or msg.get("code") is not None:
                    if isinstance(msg, dict) and msg.get("code") is not None:
                        errors.append(str(msg))
                    continue
                stream = msg.get("stream")
                data = msg.get("data", {})
                k = data.get("k") if isinstance(data, dict) else None
                if stream not in expected or not isinstance(k, dict):
                    continue
                if data.get("e") != "kline" or k.get("i") != "15m":
                    continue
                if int(k.get("t", -1)) != expected_open or not k.get("x"):
                    continue
                received[stream] = {
                    "timestamp":pd.to_datetime(expected_open, unit="ms", utc=True).isoformat(),
                    "open":float(k["o"]),"high":float(k["h"]),"low":float(k["l"]),
                    "close":float(k["c"]),"volume":float(k["v"])
                }
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            if ws is not None:
                try: ws.close()
                except Exception: pass
        if len(received) < len(expected) and attempt < 2 and time.time() < target_close_ms/1000:
            time.sleep(1)
    missing = sorted(set(expected) - set(received))
    return {"batch":batch_id,"received":received,"missing":[expected[s] for s in missing],"errors":errors}

def fetch_rest_target_bar(symbol, target_close_ms):
    """Fetch exactly one already-closed 15m candle; never accept a neighboring bar."""
    target_open_ms = target_close_ms - 15 * 60 * 1000
    url = (
        "https://fapi.binance.com/fapi/v1/klines"
        f"?symbol={symbol}&interval=15m&startTime={target_open_ms}"
        f"&endTime={target_close_ms - 1}&limit=1"
    )
    errors = []
    for attempt in range(1, 4):
        try:
            rows = json.loads(get_bytes(url, timeout=8))
            if not isinstance(rows, list) or len(rows) != 1:
                raise ValueError(f"Expected exactly one target candle, received {len(rows) if isinstance(rows, list) else type(rows).__name__}")
            row = rows[0]
            if int(row[0]) != target_open_ms or int(row[6]) != target_close_ms - 1:
                raise ValueError("Binance REST returned a candle with a mismatched open/close timestamp")
            if int(time.time() * 1000) < target_close_ms + 300_000:
                raise ValueError("Target candle has not yet reached close + 5 minutes")
            return {
                "symbol": symbol,
                "status": "rest_fallback",
                "timestamp": pd.to_datetime(target_open_ms, unit="ms", utc=True).isoformat(),
                "open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
                "close": float(row[4]), "volume": float(row[5]),
                "source": "Binance USD-M REST /fapi/v1/klines"
            }
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            if attempt < 3:
                time.sleep(attempt)
    return {"symbol": symbol, "status": "missing", "errors": errors}



def fetch_rest_gap_bars(symbol, target_close_ms):
    """Recover missing closed 15m bars inside the LIVE window and up to the target bar."""
    interval = 15 * 60 * 1000
    target_open_ms = target_close_ms - interval
    last_gap_open_ms = target_open_ms - interval
    LIVE.mkdir(parents=True, exist_ok=True)
    dest = LIVE / f"{symbol}_15m.csv"
    errors = []
    try:
        existing = set()
        if dest.exists():
            old = pd.read_csv(dest)
            stamps = pd.to_datetime(old.get("timestamp", pd.Series(dtype=str)), utc=True, errors="coerce").dropna()
            existing = {int(x.timestamp() * 1000) for x in stamps}
        valid_existing = sorted(x for x in existing if x <= last_gap_open_ms)
        if valid_existing:
            start_ms = valid_existing[0]
        else:
            start_ms = int(utc_now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        if start_ms % interval:
            errors.append(f"LIVE watermark is not aligned to 15m: {start_ms}")
            start_ms = ((start_ms + interval - 1) // interval) * interval
        if start_ms > last_gap_open_ms:
            return {"symbol":symbol,"expected":0,"recovered":0,"missing":0,"errors":errors,"bars":[]}
        expected_opens = list(range(start_ms, last_gap_open_ms + 1, interval))
        missing_opens = [x for x in expected_opens if x not in existing]
        if not missing_opens:
            return {"symbol":symbol,"expected":0,"recovered":0,"missing":0,"errors":errors,"bars":[]}
        # Split missing timestamps into contiguous ranges, avoiding refetching bars
        # that are already present in the cache.
        ranges = []
        range_start = previous = missing_opens[0]
        for stamp in missing_opens[1:]:
            if stamp != previous + interval:
                ranges.append((range_start, previous))
                range_start = stamp
            previous = stamp
        ranges.append((range_start, previous))
        recovered = []
        for range_start, range_end in ranges:
            cursor = range_start
            while cursor <= range_end:
                page_end = min(range_end + interval - 1, cursor + 1000 * interval - 1)
                url = ("https://fapi.binance.com/fapi/v1/klines"
                       f"?symbol={symbol}&interval=15m&startTime={cursor}"
                       f"&endTime={page_end}&limit=1000")
                rows = None
                for attempt in range(1, 4):
                    try:
                        rows = json.loads(get_bytes(url, timeout=10))
                        break
                    except HTTPError as exc:
                        # Never bypass geographic/access restrictions. Retry only
                        # transient rate-limit and server errors, honoring Retry-After.
                        if exc.code in (403, 451):
                            errors.append(f"HTTP {exc.code}: access restricted; no bypass attempted")
                            break
                        if exc.code not in (418, 429, 500, 502, 503, 504) or attempt == 3:
                            errors.append(f"HTTP {exc.code}: {exc}")
                            break
                        retry_after = exc.headers.get("Retry-After") if exc.headers else None
                        try:
                            delay = min(60, max(1, int(retry_after))) if retry_after else attempt * 3
                        except (TypeError, ValueError):
                            delay = attempt * 3
                        time.sleep(delay)
                    except Exception as exc:
                        if attempt == 3:
                            errors.append(f"{type(exc).__name__}: {exc}")
                        else:
                            time.sleep(attempt * 2)
                if rows is None:
                    break
                try:
                    if not isinstance(rows, list):
                        raise ValueError("Kline response is not a list")
                    if not rows:
                        errors.append(f"empty response at {cursor}")
                        break
                    for row in rows:
                        open_ms, close_ms = int(row[0]), int(row[6])
                        if open_ms < range_start or open_ms > range_end:
                            continue
                        if open_ms % interval or close_ms != open_ms + interval - 1:
                            errors.append(f"timestamp validation failed at {open_ms}")
                            continue
                        recovered.append({
                            "timestamp":pd.to_datetime(open_ms,unit="ms",utc=True).isoformat(),
                            "open":float(row[1]),"high":float(row[2]),"low":float(row[3]),
                            "close":float(row[4]),"volume":float(row[5]),
                            "source":"Binance USD-M REST gap recovery"
                        })
                    last = int(rows[-1][0])
                    next_cursor = last + interval
                    if next_cursor <= cursor:
                        errors.append(f"pagination did not advance at {cursor}")
                        break
                    cursor = next_cursor
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")
                    break
        recovered_opens = {int(pd.Timestamp(x["timestamp"]).timestamp() * 1000) for x in recovered}
        still_missing = [x for x in missing_opens if x not in recovered_opens]
        return {"symbol":symbol,"expected":len(missing_opens),"recovered":len(recovered),
                "missing":len(still_missing),"missing_open_ms":still_missing[:100],
                "errors":errors,"bars":recovered}
    except Exception as exc:
        return {"symbol":symbol,"expected":0,"recovered":0,"missing":0,
                "errors":[f"{type(exc).__name__}: {exc}"],"bars":[]}

def collect(target_close_ms):
    started_at = utc_now().isoformat()
    universe = json.loads((DATA.parent / "universe.json").read_text(encoding="utf-8"))
    symbols = universe["eligible_symbols"]
    batches = list(chunks(symbols, MAX_STREAMS))
    # Start live listeners first so archive backfill cannot make us miss the candle close.
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1,len(batches)))) as ws_pool:
        ws_futures = [ws_pool.submit(listen_batch, i+1, b, target_close_ms) for i,b in enumerate(batches)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as hist_pool:
            hist_futures = [hist_pool.submit(ensure_history, s) for s in symbols]
            history_results = [f.result() for f in concurrent.futures.as_completed(hist_futures)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as daily_pool:
            daily_futures = [daily_pool.submit(fetch_recent_daily_archives, s) for s in symbols]
            daily_results = {s:f.result() for s,f in zip(symbols,daily_futures)}
        ws_results = [f.result() for f in concurrent.futures.as_completed(ws_futures)]
    # Do not query the fallback endpoint until the target bar has been closed
    # for five full minutes, matching the strategy evaluation rule.
    target_run_time = target_close_ms / 1000 + 300
    if time.time() < target_run_time:
        time.sleep(target_run_time - time.time())
    # If the scheduled run started late or a WebSocket batch missed a symbol,
    # recover only the exact closed target candle via Binance REST. A 451/403
    # or any timestamp mismatch is recorded as missing; no proxy/bypass is used.
    ws_received_symbols = {
        stream.split("@", 1)[0].upper()
        for result in ws_results
        for stream in result.get("received", {})
    }
    rest_missing_symbols = sorted(set(symbols) - ws_received_symbols)
    rest_fallback_results = []
    if rest_missing_symbols:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as rest_pool:
            futures = [rest_pool.submit(fetch_rest_target_bar, s, target_close_ms) for s in rest_missing_symbols]
            rest_fallback_results = [f.result() for f in concurrent.futures.as_completed(futures)]
    # Recover any quarter-hour bars missed since each symbol's LIVE watermark.
    # This runs after the target candle is closed; the target bar itself is still
    # obtained from the WebSocket/one-bar REST fallback below.
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as gap_pool:
        gap_futures = [gap_pool.submit(fetch_rest_gap_bars, symbol, target_close_ms) for symbol in symbols]
        gap_results = [future.result() for future in concurrent.futures.as_completed(gap_futures)]
    gap_rows = {}
    for result in gap_results:
        if result.get("bars"):
            gap_rows[result["symbol"]] = result["bars"]

    LIVE.mkdir(parents=True, exist_ok=True)
    DAILY_ARCHIVES.mkdir(parents=True, exist_ok=True)
    daily_cutoff = (utc_now() - timedelta(days=40)).date()
    for archive_path in DAILY_ARCHIVES.glob("*.csv"):
        try:
            archive_date = datetime.strptime(archive_path.stem.rsplit("_",1)[1], "%Y-%m-%d").date()
            if archive_date < daily_cutoff:
                archive_path.unlink()
        except Exception:
            pass
    live_rows = {}
    ws_missing = []
    for result in ws_results:
        ws_missing.extend(result.get("missing", []))
        for stream, row in result.get("received", {}).items():
            symbol = stream.split("@",1)[0].upper()
            row["source"] = "Binance USD-M WebSocket @kline_15m"
            live_rows.setdefault(symbol, []).append(row)
    for symbol, rows in gap_rows.items():
        live_rows.setdefault(symbol, []).extend(rows)
    for result in rest_fallback_results:
        if result.get("status") == "rest_fallback":
            symbol = result["symbol"]
            live_rows.setdefault(symbol, []).append({
                "timestamp": result["timestamp"], "open": result["open"],
                "high": result["high"], "low": result["low"],
                "close": result["close"], "volume": result["volume"],
                "source": result["source"]
            })
    for symbol, rows in live_rows.items():
        dest = LIVE / f"{symbol}_15m.csv"
        old = pd.read_csv(dest) if dest.exists() else pd.DataFrame()
        new = pd.DataFrame(rows)
        merged = pd.concat([old,new],ignore_index=True).drop_duplicates("timestamp").sort_values("timestamp")
        merged.to_csv(dest,index=False)
    # Keep only the most recent 3 days of live bars; historical monthly archives are separate.
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=3)
    for path in LIVE.glob("*_15m.csv"):
        try:
            d = pd.read_csv(path)
            d["timestamp"] = pd.to_datetime(d["timestamp"],utc=True)
            d = d[d.timestamp >= cutoff]
            d.to_csv(path,index=False)
        except Exception:
            pass
    DATA.mkdir(parents=True, exist_ok=True)
    eligible_set = set(symbols)
    for stale_path in DATA.glob("*_15m.csv"):
        stale_symbol = stale_path.stem[:-4].upper()
        if stale_symbol not in eligible_set:
            stale_path.unlink()
    symbol_coverage = {}
    for symbol in symbols:
        frames = []
        hp = HISTORY / f"{symbol}_15m.csv"
        if hp.exists():
            frames.append(pd.read_csv(hp))
        for ap in DAILY_ARCHIVES.glob(f"{symbol}_*.csv"):
            frames.append(pd.read_csv(ap))
        lp = LIVE / f"{symbol}_15m.csv"
        if lp.exists():
            frames.append(pd.read_csv(lp))
        if frames:
            d = pd.concat(frames,ignore_index=True)
            d["timestamp"] = pd.to_datetime(d["timestamp"],utc=True)
            d = d.dropna(subset=["timestamp","open","high","low","close","volume"])
            d = d.drop_duplicates("timestamp").sort_values("timestamp")
            d.to_csv(DATA / f"{symbol}_15m.csv",index=False)
            gaps = d.timestamp.diff().dt.total_seconds().dropna()
            gap_count = int((gaps > 900).sum())
            missing_bars = int(sum(max(0, round(v/900)-1) for v in gaps if v > 900))
            symbol_coverage[symbol] = {
                "bars":len(d),"first":d.timestamp.iloc[0].isoformat(),"last":d.timestamp.iloc[-1].isoformat(),
                "gap_count":gap_count,"missing_15m_bars_estimate":missing_bars,
                "target_bar_present":bool((d.timestamp == pd.to_datetime(target_close_ms-900000,unit="ms",utc=True)).any())
            }
        else:
            symbol_coverage[symbol] = {"bars":0,"target_bar_present":False}
    # Strategy evaluation starts only after the exact target candle has aged five minutes.
    missing_target = sorted(s for s,v in symbol_coverage.items() if not v.get("target_bar_present"))
    insufficient_history = sorted(s for s,v in symbol_coverage.items() if v.get("bars",0) < 500)
    symbols_with_gaps = sorted(s for s,v in symbol_coverage.items() if v.get("gap_count",0) > 0)
    report = {
        "started_at":started_at,"finished_at":utc_now().isoformat(),
        "universe_source":universe.get("symbol_source"),
        "volume_source":universe.get("volume_source"),
        "exchange_info_rest_error":universe.get("exchange_info_rest_error"),
        "ticker_rest_error":universe.get("ticker_rest_error"),
        "ticker_rest_received_count":universe.get("ticker_rest_received",0),
        "ticker_websocket_fallback_count":universe.get("ticker_websocket_fallback_count",0),
        "volume_threshold_usdt":THRESHOLD,"eligible_symbols":symbols,
        "eligible_ticker_details":universe.get("eligible_tickers",[]),
        "ticker_received_count":universe.get("ticker_received",0),
        "ticker_missing_symbols":universe.get("ticker_missing",[]),
        "target_close_utc":datetime.fromtimestamp(target_close_ms/1000,tz=timezone.utc).isoformat(),
        "target_bar_open_utc":datetime.fromtimestamp((target_close_ms-900000)/1000,tz=timezone.utc).isoformat(),
        "history_months_requested":MONTHS,"history_results":history_results,
        "daily_archive_results":daily_results,"websocket_batches":ws_results,
        "rest_fallback_results":rest_fallback_results,
        "rest_fallback_received_count":sum(x.get("status") == "rest_fallback" for x in rest_fallback_results),
        "rest_fallback_missing_count":sum(x.get("status") != "rest_fallback" for x in rest_fallback_results),
        "gap_recovery_expected_bars":sum(x.get("expected",0) for x in gap_results),
        "gap_recovery_received_bars":sum(x.get("recovered",0) for x in gap_results),
        "gap_recovery_missing_bars":sum(x.get("missing",0) for x in gap_results),
        "gap_recovery_symbols_with_errors":[x["symbol"] for x in gap_results if x.get("errors")],
        "gap_recovery_details":[{k:v for k,v in x.items() if k != "bars"} for x in gap_results if x.get("expected",0) or x.get("errors")],
        "symbol_coverage":symbol_coverage,"missing_target_symbols":missing_target,
        "insufficient_history_symbols":insufficient_history,
        "symbols_with_gaps":symbols_with_gaps,
        "ticker_universe_incomplete":bool(universe.get("universe_incomplete")),
        "universe_ticker_missing":universe.get("ticker_missing",[]),
        "complete":not missing_target and not insufficient_history and not symbols_with_gaps and not universe.get("universe_incomplete") and not any(x.get("missing",0) or x.get("errors") for x in gap_results),
        "limitations":[
            "Historical universe is selected using the current rolling-24h volume filter; historical survivorship bias is present.",
            "Only closed 15m bars are used. 1h/4h/1d bars are aggregated from closed 15m bars.",
            "Daily strategy sample is limited by the 6-month 15m history window; treat early results as exploratory."
        ]
    }
    OUT.mkdir(parents=True,exist_ok=True)
    (OUT/"collection_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"eligible":len(symbols),"symbols_with_history":sum(v["bars"]>=500 for v in symbol_coverage.values()),
                      "target_bars_missing":len(missing_target),"complete":report["complete"]},ensure_ascii=False))
    return report

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("command",choices=["discover","collect"])
    parser.add_argument("--target-close-ms",type=int)
    args=parser.parse_args()
    if args.command=="discover":
        discover()
        return
    if not args.target_close_ms:
        raise ValueError("--target-close-ms is required for collect")
    collect(args.target_close_ms)

if __name__=="__main__":
    main()
