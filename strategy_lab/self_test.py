#!/usr/bin/env python3
"""Deterministic unit checks for candle aggregation and no-lookahead alignment."""
import numpy as np
import pandas as pd

from run_tests import aggregate, enrich
from binance_data import is_crypto_usdt_perpetual


def test_crypto_only_universe_filter():
    base = {"symbol": "BTCUSDT", "status": "TRADING", "quoteAsset": "USDT", "contractType": "PERPETUAL"}
    assert is_crypto_usdt_perpetual(base)
    assert not is_crypto_usdt_perpetual({**base, "symbol": "AAPLUSDT", "contractType": "TRADIFI_PERPETUAL"})
    assert not is_crypto_usdt_perpetual({**base, "quoteAsset": "USDC"})
    assert not is_crypto_usdt_perpetual({**base, "status": "BREAK"})
    assert not is_crypto_usdt_perpetual(None)


def main():
    test_crypto_only_universe_filter()
    ts = pd.date_range("2026-01-01T00:00:00Z", periods=9, freq="15min")
    close = np.arange(100.0, 109.0)
    base = pd.DataFrame({
        "timestamp": ts,
        "open": close - 0.25,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": np.ones(9),
    })

    hourly = aggregate(base, "1h")
    assert len(hourly) == 2, f"expected two complete hourly groups, got {len(hourly)}"
    assert hourly.timestamp.iloc[0] == ts[0]
    assert hourly.timestamp.iloc[1] == ts[4]
    assert hourly.close.iloc[0] == close[3]
    assert hourly.close.iloc[1] == close[7]

    fifteen = aggregate(base, "15min")
    aligned = enrich(fifteen, {"1h": hourly}, "15m")
    by_open = aligned.set_index("timestamp")

    # 00:00-00:15 closes before the first 1h candle is complete.
    assert pd.isna(by_open.loc[ts[0], "1h_ema20"]), "unfinished 1h candle leaked into 15m signal"
    # The 00:45 candle closes at 01:00 and may use the completed 00:00-01:00 candle.
    assert by_open.loc[ts[3], "1h_ema20"] == close[3]
    # The 01:00 candle closes at 01:15 and must not see the 01:00-02:00 candle yet.
    assert by_open.loc[ts[4], "1h_ema20"] == close[3]
    # The 01:45 candle closes at 02:00 and can use the second completed 1h candle.
    expected_second_ema = close[7] * (2 / 21) + close[3] * (19 / 21)
    assert abs(by_open.loc[ts[7], "1h_ema20"] - expected_second_ema) < 1e-10
    # A ninth 15m bar is only a partial third hour and must not create a 1h candle.
    assert len(hourly) == 2
    assert abs(by_open.loc[ts[8], "1h_ema20"] - expected_second_ema) < 1e-10

    print("SELF-TEST PASS: 15m/1h candle boundaries and completed-higher-timeframe alignment.")


if __name__ == "__main__":
    main()
