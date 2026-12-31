import ast
import json
import os
import tempfile
import time
import unittest
from pathlib import Path


SOURCE = Path("monitor.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def load_function(name, namespace):
    node = next(
        item for item in TREE.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(module, "monitor.py", "exec"), namespace)
    return namespace[name]


class MonitorStateRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.ns = {"json": json, "os": os, "time": time, "STATE": "bus_state.json"}
        load_function("load_state", self.ns)
        load_function("archive_history", self.ns)

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_missing_state_returns_defaults(self):
        state = self.ns["load_state"]()
        self.assertIsInstance(state, dict)
        self.assertIn("live", state)
        self.assertIn("results", state)

    def test_corrupt_state_fails_closed_and_preserves_bytes(self):
        original = "{not valid json"
        Path("bus_state.json").write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "STATE_READ_FAILED"):
            self.ns["load_state"]()
        self.assertEqual(Path("bus_state.json").read_text(encoding="utf-8"), original)

    def test_non_object_state_fails_closed(self):
        Path("bus_state.json").write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "STATE_INVALID"):
            self.ns["load_state"]()

    def test_corrupt_history_fails_closed_and_preserves_bytes(self):
        original = "{broken ledger"
        Path("history_ledger.json").write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "LEDGER_READ_FAILED"):
            self.ns["archive_history"]({"results": []})
        self.assertEqual(Path("history_ledger.json").read_text(encoding="utf-8"), original)

    def test_review_finish_trims_post_candles_after_exit(self):
        def review_id(signal, is_shadow):
            return "test-id"
        ns = {"review_id": review_id, "time": time}
        finish = load_function("review_finish", ns)
        state = {"kline_review": [{
            "id": "test-id",
            "post": [{"ts": 100}, {"ts": 200}, {"ts": 300}],
        }]}
        signal = {"sym": "BTC-USDT-SWAP", "tf": "1H", "dir": "LONG",
                  "type": "BREAKOUT", "sent_ts": 50}
        finish(state, signal, "TIMEOUT", exit_ts=200)
        self.assertEqual([x["ts"] for x in state["kline_review"][0]["post"]], [100, 200])
        self.assertEqual(state["kline_review"][0]["status"], "TIMEOUT")
        self.assertEqual(state["kline_review"][0]["closed_ts"], 200)


class MonitorTimeoutGuardTests(unittest.TestCase):
    def test_timeout_exit_is_clamped_before_mfe_and_mae(self):
        check_live = next(
            item for item in TREE.body
            if isinstance(item, ast.FunctionDef) and item.name == "check_live"
        )
        source = ast.get_source_segment(SOURCE, check_live)
        self.assertIn("timed_out", source)
        self.assertIn("exit_ts = int(f.ts.iloc[hold_bars - 1])", source)
        clamp_line = source.index("f = f[f.ts <= exit_ts]")
        mfe_line = source.index("mfe =")
        mae_line = source.index("_mae_p =")
        self.assertLess(clamp_line, mfe_line)
        self.assertLess(clamp_line, mae_line)
        self.assertIn('res_status = "TIMEOUT"', source)


class TrackingReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.ns = {
            "json": json, "os": os, "time": time,
            "TF": {"1H": ("1H", 300, 73, 6), "1D": ("1D", 300, 72, 4)},
            "MAX_HOLD": {"1H": 100, "1D": 30},
            "review_id": lambda s, is_shadow=False: "|".join([
                s["sym"], s["tf"], s["dir"], s["type"],
                str(int(s.get("sent_ts") or s.get("anchor") or 0)),
                "shadow" if is_shadow else "live"
            ]),
            "valid_trade_levels": lambda side, entry, sl, tp:
                (sl < entry < tp) if side == "LONG" else (tp < entry < sl),
            "log": lambda *args: None
        }
        load_function("restore_orphaned_tracking", self.ns)

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_old_tracking_lost_is_reconciled_from_ledger_before_age_guard(self):
        now_ms = int(time.time() * 1000)
        sig_ts = now_ms - 150 * 3600000
        review = {
            "id": f"BTC-USDT-SWAP|1H|LONG|BREAKOUT|{sig_ts}|live",
            "sym": "BTC-USDT-SWAP", "tf": "1H", "dir": "LONG",
            "type": "BREAKOUT", "category": "live", "signal_ts": sig_ts,
            "status": "TRACKING_LOST", "entry": 100, "sl": 95, "tp": 110
        }
        ledger = {"version": 1, "settled": {"k": {
            "sym": "BTC-USDT-SWAP", "tf": "1H", "dir": "LONG",
            "type": "BREAKOUT", "sig_ts": sig_ts, "shadow": False,
            "result": "WIN", "rec_ts": now_ms - 10_000
        }}}
        Path("history_ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
        state = {"live": [], "shadow": [], "sltp_compare": [],
                 "results": [], "kline_review": [review]}
        self.ns["restore_orphaned_tracking"](state)
        self.assertEqual(review["status"], "WIN")
        self.assertEqual(state["live"], [])
        self.assertIn("settlement_reconciled_at", review)

    def test_delisted_instrument_tracking_is_not_restored(self):
        now_ms = int(time.time() * 1000)
        sig_ts = now_ms - 10 * 3600000
        review = {
            "id": f"DELISTED-USDT-SWAP|1H|LONG|BREAKOUT|{sig_ts}|shadow",
            "sym": "DELISTED-USDT-SWAP", "tf": "1H", "dir": "LONG",
            "type": "BREAKOUT", "category": "shadow", "signal_ts": sig_ts,
            "status": "TRACKING_LOST",
            "tracking_lost_reason": "OKX_51001_INSTRUMENT_NOT_FOUND",
            "entry": 100, "sl": 95, "tp": 110
        }
        state = {"live": [], "shadow": [], "sltp_compare": [],
                 "results": [], "kline_review": [review]}
        self.ns["restore_orphaned_tracking"](state)
        self.assertEqual(review["status"], "TRACKING_LOST")
        self.assertEqual(state["shadow"], [])

    def test_same_signal_formal_and_shadow_are_not_cross_reconciled(self):
        now_ms = int(time.time() * 1000)
        sig_ts = now_ms - 10 * 3600000
        review = {
            "id": f"BTC-USDT-SWAP|1H|LONG|BREAKOUT|{sig_ts}|shadow",
            "sym": "BTC-USDT-SWAP", "tf": "1H", "dir": "LONG",
            "type": "BREAKOUT", "category": "shadow", "signal_ts": sig_ts,
            "status": "TRACKING_LOST", "entry": 100, "sl": 95, "tp": 110
        }
        ledger = {"version": 1, "settled": {"k": {
            "sym": "BTC-USDT-SWAP", "tf": "1H", "dir": "LONG",
            "type": "BREAKOUT", "sig_ts": sig_ts, "shadow": False,
            "result": "WIN", "rec_ts": now_ms - 10_000
        }}}
        Path("history_ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
        state = {"live": [], "shadow": [], "sltp_compare": [],
                 "results": [], "kline_review": [review]}
        self.ns["restore_orphaned_tracking"](state)
        self.assertEqual(review["status"], "ACTIVE")
        self.assertEqual(len(state["shadow"]), 1)


if __name__ == "__main__":
    unittest.main()
