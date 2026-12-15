#!/usr/bin/env python3
"""Hourly, read-only coverage check for Binance USD-M USDT perpetual klines.

Discovers the current UM universe from the all-market mark-price WebSocket stream,
then subscribes to 15m/1h/4h/1d klines in batches. No REST API, credentials,
repository writes, trading actions, or Feishu notifications are used.
"""
import concurrent.futures
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

import websocket

BASE = "wss://fstream.binance.com/market/stream"
INTERVALS = ("15m", "1h", "4h", "1d")
MAX_STREAMS_PER_CONNECTION = 1000  # below Binance's documented 1024 limit
DISCOVERY_SECONDS = 8
KLINE_WAIT_SECONDS = 45
CONNECT_ATTEMPTS = 3
REPORT_PATH = "binance_ws_hourly_report.json"
lock = threading.Lock()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def unwrap(msg):
    if isinstance(msg, dict) and "data" in msg:
        return msg["data"]
    return msg


def discover_symbols():
    url = BASE + "?streams=!markPrice@arr@1s"
    print("Discovering USD-M universe from Binance all-market mark-price stream...")
    ws = websocket.create_connection(url, timeout=10, enable_multithread=True)
    ws.settimeout(2)
    symbols = set()
    raw_items = 0
    deadline = time.time() + DISCOVERY_SECONDS
    try:
        while time.time() < deadline:
            try:
                payload = unwrap(json.loads(ws.recv()))
            except websocket.WebSocketTimeoutException:
                continue
            if isinstance(payload, dict):
                payload = [payload]
            if not isinstance(payload, list):
                continue
            raw_items += len(payload)
            for item in payload:
                if not isinstance(item, dict):
                    continue
                symbol = item.get("s")
                # st=1 identifies USDⓈ-M after the UM/CM stream-universe merge.
                # Dated delivery contracts contain an underscore; exclude them.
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
        raise RuntimeError(
            "No USD-M USDT symbols discovered. The all-market stream may be "
            "blocked, empty, or missing the required st=1 contract-type field."
        )
    return sorted(symbols), raw_items


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def test_batch(batch_id, streams):
    expected = set(streams)
    received = {}
    errors = []
    connect_count = 0
    last_error = None

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        remaining = expected - set(received)
        if not remaining:
            break
        ws = None
        try:
            connect_count += 1
            ws = websocket.create_connection(BASE, timeout=10, enable_multithread=True)
            ws.settimeout(2)
            request_id = batch_id * 10 + attempt
            ws.send(json.dumps({
                "method": "SUBSCRIBE",
                "params": sorted(remaining),
                "id": request_id,
            }))
            print(
                f"Batch {batch_id}: connected; subscribed to {len(remaining)} "
                f"remaining streams (attempt {attempt})."
            )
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
                kline = data.get("k")
                if data.get("e") != "kline" or not isinstance(kline, dict):
                    continue
                symbol = data.get("s") or kline.get("s")
                interval = kline.get("i")
                if not symbol or interval not in INTERVALS:
                    continue
                if stream != f"{symbol.lower()}@kline_{interval}":
                    continue
                received[stream] = {
                    "symbol": symbol.upper(),
                    "interval": interval,
                    "event_time": data.get("E"),
                    "kline_start": kline.get("t"),
                    "is_closed": kline.get("x"),
                }
            if expected - set(received):
                last_error = f"Timed out waiting for {len(expected - set(received))} streams"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            errors.append(last_error)
            print(f"Batch {batch_id}: {last_error}")
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if expected - set(received) and attempt < CONNECT_ATTEMPTS:
            time.sleep(2 * attempt)

    missing = sorted(expected - set(received))
    return {
        "batch": batch_id,
        "expected": len(expected),
        "received": len(received),
        "missing": missing,
        "connect_attempts": connect_count,
        "errors": errors,
        "last_error": last_error,
        "received_streams": received,
    }


def main():
    started = utc_now()
    print(f"Hourly Binance USD-M WebSocket coverage test started: {started}")
    symbols, raw_items = discover_symbols()
    streams = [
        f"{symbol.lower()}@kline_{interval}"
        for symbol in symbols
        for interval in INTERVALS
    ]
    batches = list(chunks(streams, MAX_STREAMS_PER_CONNECTION))
    print(
        f"Discovered {len(symbols)} USD-M USDT perpetual candidates; "
        f"{len(streams)} kline streams across {len(batches)} connection batches."
    )

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(batches))) as pool:
        futures = [
            pool.submit(test_batch, index + 1, batch)
            for index, batch in enumerate(batches)
        ]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda item: item["batch"])

    received_total = sum(item["received"] for item in results)
    expected_total = len(streams)
    missing_streams = [
        stream for item in results for stream in item["missing"]
    ]
    by_interval = {}
    for interval in INTERVALS:
        expected = len(symbols)
        received = sum(
            1
            for item in results
            for value in item["received_streams"].values()
            if value["interval"] == interval
        )
        by_interval[interval] = {
            "expected_symbols": expected,
            "received_symbols": received,
            "missing_symbols": sorted(
                stream.split("@", 1)[0].upper()
                for stream in missing_streams
                if stream.endswith("@kline_" + interval)
            ),
        }

    report = {
        "started_at": started,
        "finished_at": utc_now(),
        "endpoint": BASE,
        "universe_source": "!markPrice@arr@1s (st=1, USDT quote, no dated suffix)",
        "discovery_raw_items_seen": raw_items,
        "symbol_count": len(symbols),
        "symbols": symbols,
        "intervals": list(INTERVALS),
        "expected_stream_count": expected_total,
        "received_stream_count": received_total,
        "coverage_percent": round(100 * received_total / expected_total, 2)
            if expected_total else 0,
        "batch_count": len(batches),
        "interval_coverage": by_interval,
        "missing_streams": missing_streams,
        "batch_results": results,
        "note": (
            "A stream without an update during the observation window is marked "
            "missing; this can mean no trade-driven kline update during that "
            "window, not necessarily a subscription rejection. The universe is "
            "derived from the live all-market mark-price stream, not REST exchangeInfo."
        ),
    }

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n===== COVERAGE SUMMARY =====")
    print(f"USD-M USDT symbols: {len(symbols)}")
    print(f"Kline streams received: {received_total}/{expected_total}")
    print(f"Coverage: {report['coverage_percent']}%")
    for interval, stats in by_interval.items():
        print(
            f"{interval}: {stats['received_symbols']}/"
            f"{stats['expected_symbols']} symbols"
        )
    if missing_streams:
        print("Missing stream examples:", ", ".join(missing_streams[:30]))
        print(f"Full missing list saved in {REPORT_PATH}")
    print(f"Report saved: {REPORT_PATH}")

    if received_total != expected_total:
        print("RESULT: INCOMPLETE - at least one expected kline stream was not observed.")
        return 1
    print("RESULT: SUCCESS - every discovered symbol/interval stream produced a kline update.")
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
