#!/usr/bin/env python3
"""Read-only Binance USD-M USDT perpetual volume-filter + kline check."""
import concurrent.futures
import json
import os
import sys
import time
from datetime import datetime, timezone

import websocket

BASE = "wss://fstream.binance.com/market/stream"
HOURLY_INTERVALS = ("1h",)
DAILY_INTERVAL = "1d"
VOLUME_THRESHOLD_USDT = 10_000_000
DISCOVERY_SECONDS = 8
TICKER_WAIT_SECONDS = 12
KLINE_WAIT_SECONDS = 45
CONNECT_ATTEMPTS = 3
MAX_STREAMS_PER_CONNECTION = 800
REPORT_PATH = "binance_ws_hourly_report.json"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def discover_symbols():
    # This all-market mark-price stream identifies the merged universe;
    # st=1 means USD-M (UM), and dated contracts are excluded.
    url = BASE + "?streams=!markPrice@arr@1s"
    print("Discovering USD-M symbols from Binance all-market mark-price stream...")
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
                if (
                    item.get("st") == 1
                    and isinstance(symbol, str)
                    and symbol.endswith("USDT")
                    and "_" not in symbol
                ):
                    symbols.add(symbol.upper())
    finally:
        ws.close()
    if not symbols:
        raise RuntimeError("No USD-M USDT symbols discovered from mark-price stream.")
    return sorted(symbols), raw_items


def fetch_ticker_batch(batch_id, symbols):
    expected = {f"{s.lower()}@ticker": s for s in symbols}
    latest = {}
    errors = []
    attempts = 0
    last_error = None

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        remaining = set(expected) - set(latest)
        if not remaining:
            break
        ws = None
        try:
            attempts += 1
            ws = websocket.create_connection(BASE, timeout=10)
            ws.settimeout(2)
            ws.send(json.dumps({
                "method": "SUBSCRIBE",
                "params": sorted(remaining),
                "id": batch_id * 10 + attempt,
            }))
            deadline = time.time() + TICKER_WAIT_SECONDS
            while time.time() < deadline and set(expected) - set(latest):
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("code") is not None:
                    errors.append(str(msg))
                    continue
                stream = msg.get("stream")
                data = msg.get("data", {})
                if stream not in expected or not isinstance(data, dict):
                    continue
                if data.get("e") != "24hrTicker":
                    continue
                try:
                    quote_volume = float(data.get("q", "nan"))
                except (TypeError, ValueError):
                    continue
                latest[stream] = {
                    "symbol": expected[stream],
                    "quote_volume_24h_usdt": quote_volume,
                    "event_time": data.get("E"),
                }
            if set(expected) - set(latest):
                last_error = f"Ticker timeout: {len(set(expected) - set(latest))} symbols not observed"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            errors.append(last_error)
            print(f"Ticker batch {batch_id}: {last_error}")
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if set(expected) - set(latest) and attempt < CONNECT_ATTEMPTS:
            time.sleep(attempt * 2)

    missing = sorted(expected[s] for s in set(expected) - set(latest))
    return {
        "batch": batch_id,
        "expected": len(expected),
        "received": len(latest),
        "missing_symbols": missing,
        "connect_attempts": attempts,
        "errors": errors,
        "last_error": last_error,
        "tickers": latest,
    }


def test_kline_batch(batch_id, streams, active_intervals):
    expected = set(streams)
    received = {}
    errors = []
    attempts = 0
    last_error = None

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        remaining = expected - set(received)
        if not remaining:
            break
        ws = None
        try:
            attempts += 1
            ws = websocket.create_connection(BASE, timeout=10)
            ws.settimeout(2)
            ws.send(json.dumps({
                "method": "SUBSCRIBE",
                "params": sorted(remaining),
                "id": batch_id * 10 + attempt,
            }))
            deadline = time.time() + KLINE_WAIT_SECONDS
            while time.time() < deadline and expected - set(received):
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("code") is not None:
                    errors.append(str(msg))
                    continue
                stream = msg.get("stream")
                data = msg.get("data", {})
                if stream not in expected or not isinstance(data, dict):
                    continue
                k = data.get("k")
                if data.get("e") != "kline" or not isinstance(k, dict):
                    continue
                symbol = data.get("s") or k.get("s")
                interval = k.get("i")
                if not symbol or interval not in active_intervals:
                    continue
                if stream != f"{symbol.lower()}@kline_{interval}":
                    continue
                received[stream] = {
                    "symbol": symbol.upper(),
                    "interval": interval,
                    "event_time": data.get("E"),
                    "kline_start": k.get("t"),
                    "is_closed": k.get("x"),
                }
            if expected - set(received):
                last_error = f"Kline timeout: {len(expected - set(received))} streams not observed"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            errors.append(last_error)
            print(f"Kline batch {batch_id}: {last_error}")
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if expected - set(received) and attempt < CONNECT_ATTEMPTS:
            time.sleep(attempt * 2)

    missing = sorted(expected - set(received))
    return {
        "batch": batch_id,
        "expected": len(expected),
        "received": len(received),
        "missing_streams": missing,
        "connect_attempts": attempts,
        "errors": errors,
        "last_error": last_error,
        "received_streams": received,
    }


def main():
    started_dt = datetime.now(timezone.utc)
    started = started_dt.isoformat()
    # Each independent workflow selects its own interval(s) via environment.
    # Default to hourly so manual runs cannot accidentally trigger daily checks.
    configured = os.getenv("BINANCE_KLINE_INTERVALS", "1h")
    active_intervals = tuple(x.strip() for x in configured.split(",") if x.strip())
    allowed_intervals = set(HOURLY_INTERVALS) | {DAILY_INTERVAL}
    if not active_intervals or any(x not in allowed_intervals for x in active_intervals):
        raise ValueError(f"Invalid BINANCE_KLINE_INTERVALS: {configured}")
    print(f"Binance volume-filtered kline test started: {started}; intervals={active_intervals}")

    symbols, raw_items = discover_symbols()
    print(f"Discovered {len(symbols)} USD-M USDT perpetual symbols.")

    ticker_batches = list(chunks(symbols, MAX_STREAMS_PER_CONNECTION))
    ticker_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ticker_batches))) as pool:
        futures = [
            pool.submit(fetch_ticker_batch, i + 1, batch)
            for i, batch in enumerate(ticker_batches)
        ]
        for future in concurrent.futures.as_completed(futures):
            ticker_results.append(future.result())
    ticker_results.sort(key=lambda x: x["batch"])

    ticker_map = {}
    for result in ticker_results:
        ticker_map.update(result["tickers"])

    eligible = sorted(
        value["symbol"]
        for value in ticker_map.values()
        if value["quote_volume_24h_usdt"] >= VOLUME_THRESHOLD_USDT
    )
    ticker_missing = sorted(
        symbol
        for result in ticker_results
        for symbol in result["missing_symbols"]
    )

    print(
        f"24h ticker received: {len(ticker_map)}/{len(symbols)}; "
        f"volume >= {VOLUME_THRESHOLD_USDT:,} USDT: {len(eligible)} symbols."
    )
    if ticker_missing:
        print("Ticker data missing for:", ", ".join(ticker_missing[:30]))

    kline_streams = [
        f"{symbol.lower()}@kline_{interval}"
        for symbol in eligible
        for interval in active_intervals
    ]
    kline_batches = list(chunks(kline_streams, MAX_STREAMS_PER_CONNECTION))
    kline_results = []
    if kline_batches:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(kline_batches))) as pool:
            futures = [
                pool.submit(test_kline_batch, i + 1, batch, active_intervals)
                for i, batch in enumerate(kline_batches)
            ]
            for future in concurrent.futures.as_completed(futures):
                kline_results.append(future.result())
        kline_results.sort(key=lambda x: x["batch"])

    received_streams = {}
    for result in kline_results:
        received_streams.update(result["received_streams"])

    interval_coverage = {}
    for interval in active_intervals:
        received_symbols = sorted(
            value["symbol"]
            for value in received_streams.values()
            if value["interval"] == interval
        )
        expected = len(eligible)
        interval_coverage[interval] = {
            "expected_symbols": expected,
            "received_symbols": len(received_symbols),
            "missing_symbols": sorted(set(eligible) - set(received_symbols)),
        }

    expected_klines = len(kline_streams)
    received_klines = len(received_streams)
    report = {
        "started_at": started,
        "finished_at": utc_now(),
        "endpoint": BASE,
        "universe_source": "!markPrice@arr@1s; st=1 USD-M; USDT quote; no dated suffix",
        "volume_source": "per-symbol @ticker WebSocket 24hrTicker field q",
        "volume_window": "rolling 24 hours, not UTC calendar day",
        "volume_threshold_usdt": VOLUME_THRESHOLD_USDT,
        "discovery_raw_items_seen": raw_items,
        "discovered_symbol_count": len(symbols),
        "discovered_symbols": symbols,
        "ticker_received_count": len(ticker_map),
        "ticker_missing_symbols": ticker_missing,
        "eligible_symbol_count": len(eligible),
        "eligible_symbols": eligible,
        "intervals": list(active_intervals),
        "expected_kline_stream_count": expected_klines,
        "received_kline_stream_count": received_klines,
        "kline_coverage_percent": round(100 * received_klines / expected_klines, 2)
            if expected_klines else 100.0,
        "interval_coverage": interval_coverage,
        "ticker_batches": [
            {k: v for k, v in result.items() if k != "tickers"}
            for result in ticker_results
        ],
        "kline_batches": [
            {k: v for k, v in result.items() if k != "received_streams"}
            for result in kline_results
        ],
        "note": (
            "The 24h volume q is quote-asset turnover in the rolling 24-hour "
            "window. Missing ticker responses are reported separately; do not "
            "treat a partial ticker universe as a complete market scan. Kline "
            "coverage is checked only for symbols whose ticker q was observed "
            "and met the threshold. The 1h stream is checked hourly; the native 1d stream "
            "is checked by its separate daily workflow once per day at 00:00 UTC."
        ),
    }

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n===== BINANCE KLINE COVERAGE SUMMARY =====")
    print(f"USD-M USDT perpetual universe: {len(symbols)}")
    print(f"24h ticker coverage: {len(ticker_map)}/{len(symbols)}")
    print(f"Eligible >= 10,000,000 USDT: {len(eligible)}")
    for interval, stats in interval_coverage.items():
        print(
            f"{interval}: {stats['received_symbols']}/"
            f"{stats['expected_symbols']} eligible symbols"
        )
    print(f"Kline streams: {received_klines}/{expected_klines}")
    print(f"Report saved: {REPORT_PATH}")

    # A partial ticker universe is not allowed to be reported as full success.
    if ticker_missing or received_klines != expected_klines:
        print("RESULT: INCOMPLETE - missing ticker or eligible kline data.")
        return 1
    print("RESULT: SUCCESS - all observed eligible symbols returned 1h and 1d klines.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        report = {
            "started_at": utc_now(),
            "finished_at": utc_now(),
            "result": "ERROR",
            "error": f"{type(exc).__name__}: {exc}",
        }
        with open(REPORT_PATH, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"FATAL: {report['error']}")
        raise
