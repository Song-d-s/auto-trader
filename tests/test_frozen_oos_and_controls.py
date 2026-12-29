import json
import math
import pickle
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from autotrader import hl_frozen_oos as foz, hl_status, storage
from autotrader import live_hl_testnet as lht
from autotrader.hl_htf_walkforward import FREEZE_OOS_START_MS, candidate_cells, grid_specs
from autotrader.hl_risk_guard import mandate_auto_disable_reason
from autotrader.hl_shadow_lab import all_shadow_sleeves, is_shadow_sleeve_enabled


def ms_utc(y, m, d, hh=0, mm=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp() * 1000)


class TestControlPure(unittest.TestCase):
    def test_shadow_disable_ids_overrides_config_enabled(self):
        hl_cfg = {
            "shadow_sleeves": [
                {"id": "trend_flip_1h", "label": "1h Trend Flip ALL6", "enabled": True},
                {"id": "degen_momentum", "label": "Degen 10x Breakouts", "enabled": True},
                {"id": "mirror_live", "label": "Live Mandates Mirror"},
            ]
        }
        sleeves = {s["id"]: s for s in all_shadow_sleeves(hl_cfg)}
        self.assertFalse(is_shadow_sleeve_enabled(sleeves["trend_flip_1h"]))
        self.assertFalse(is_shadow_sleeve_enabled(sleeves["degen_momentum"]))
        self.assertTrue(is_shadow_sleeve_enabled(sleeves["mirror_live"]))
        self.assertFalse(is_shadow_sleeve_enabled({"id": "degen_momentum", "enabled": True}))
        self.assertFalse(is_shadow_sleeve_enabled({"id": "trend_flip_1h"}))
        self.assertFalse(is_shadow_sleeve_enabled({"id": "mirror_live", "enabled": False}))

    def test_vol_breakout_15m_dropped_from_candidate_cells(self):
        cells = candidate_cells()
        self.assertEqual(len(cells), 8)
        self.assertNotIn(("vol_breakout", 15), cells)
        for c in (("donchian", 60), ("ema_state", 240), ("ema_state", 15)):
            self.assertIn(c, cells)

    def test_locked_specs_match_walkforward_grid_specs(self):
        self.assertEqual(len(foz.LOCKED_SPECS), 3)
        by_label = {s["label"]: s for s in foz.LOCKED_SPECS}
        d1h = by_label["donchian 1h"]
        e4h = by_label["ema_state 4h"]
        e15 = by_label["ema_state 15m"]
        for locked, tf_min, grid in (
            (d1h, 60, grid_specs("donchian")[0]),
            (e4h, 240, grid_specs("ema_state")[2]),
            (e15, 15, grid_specs("ema_state")[0]),
        ):
            self.assertEqual(locked["tf_min"], tf_min)
            for k in ("kind", "params", "stop", "tp_rr", "direction"):
                self.assertEqual(locked[k], grid[k])

    def test_mandate_auto_disable_rule(self):
        lbl = "NEAR Donchian Breakout"
        self.assertIsNone(mandate_auto_disable_reason(lbl, 14, -10.0))
        self.assertIsNone(mandate_auto_disable_reason(lbl, 15, 0.0))
        self.assertIsNone(mandate_auto_disable_reason(lbl, 15, 0.01))
        self.assertIsNotNone(mandate_auto_disable_reason(lbl, 15, -0.01))
        self.assertIsNotNone(mandate_auto_disable_reason(lbl, 22, -3.0))
        self.assertIsNone(mandate_auto_disable_reason("Other Label", 50, -100.0))

    def test_feed_row_label_for_auto_disable(self):
        r = hl_status._feed_row({"id": 1, "ts": "2026-12-30T14:00:00Z", "ref": "NEAR", "action": "HL_TN_AUTO_DISABLE", "reason": "auto", "detail": ""})
        self.assertEqual((r["label"], r["tone"]), ("AUTO OFF", "warn"))


class TestFrozenDatasetAndWriter(unittest.TestCase):
    def _write_synthetic_cache(self, d):
        t0 = ms_utc(2026, 11, 20, 0, 0)
        end_ms = ms_utc(2026, 11, 21, 12, 0)
        ts = list(range(t0, end_ms + 240 * 60_000, 60_000))
        for c in ("BTC", "ETH", "SOL"):
            n = len(ts)
            close = [100.0 * (1.0 + 0.0002 * math.sin(i / 7.0) * (1 if c == "BTC" else -1)) for i in range(n)]
            close = [p * (100.0 if c != "BTC" else 1.0) for p in close]
            arr = {
                "t": list(ts),
                "o": list(close),
                "h": [p * 1.0005 for p in close],
                "l": [p * 0.9995 for p in close],
                "c": list(close),
                "v": [10.0] * n,
            }
            with open(Path(d) / f"binance_perp_1m_{c}.pkl", "wb") as f:
                pickle.dump(arr, f)
        fmaps = {}
        for c in ("BTC", "ETH", "SOL"):
            fmaps[c] = {str(h): 0.0000125 for h in range(t0, end_ms + 24 * 3600_000, 3600_000)}
        with open(Path(d) / "hl_main_funding_all.pkl", "wb") as f:
            pickle.dump(fmaps, f)
        return end_ms

    def test_load_frozen_dataset_truncates_at_end_and_events_stay_in_window(self):
        with tempfile.TemporaryDirectory() as d:
            end_ms = self._write_synthetic_cache(d)
            cd, t_1m, tf_cache = foz.load_frozen_dataset(d, end_ms=end_ms)
            self.assertLess(max(t_1m), end_ms)
            for c in ("BTC", "ETH", "SOL"):
                self.assertLess(max(cd[c]["t"]), end_ms)
                self.assertTrue(all(h < end_ms for h in cd[c]["funding_map"]))
            from autotrader.hl_portfolio import compute_signal_series, tf_ms
            from autotrader.hl_htf_walkforward import build_signal_events_for_range
            for tf_min in (15, 60, 240):
                span = tf_ms(tf_min)
                tf = tf_cache[("BTC", span)]
                self.assertTrue(all(ct <= end_ms for ct in tf["close_t"]))
            tf = tf_cache[("BTC", tf_ms(15))]
            dirs, atr = compute_signal_series(tf, "ema_state", {"fast": 9, "slow": 21})
            evs = build_signal_events_for_range("BTC", tf, dirs, atr, {"mode": "fixed", "bps": 150}, t_1m, FREEZE_OOS_START_MS - 86_400_000, end_ms)
            for k, _ in evs:
                self.assertLess(t_1m[k], end_ms)
                self.assertGreaterEqual(t_1m[k], FREEZE_OOS_START_MS - 86_400_000)

    def test_write_report_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            rep = {"generated_at": "2026-12-30T01:00:00Z", "results": []}
            p = foz.write_frozen_oos_report(rep, out_dir=d)
            self.assertTrue(p.exists())
            with self.assertRaises(FileExistsError):
                foz.write_frozen_oos_report(rep, out_dir=d)
            loaded = json.loads(p.read_text())
            self.assertEqual(loaded["generated_at"], "2026-12-30T01:00:00Z")


class TestNearAutoDisableTick(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(storage.SCHEMA)
        lht.ensure_tables(self.conn)
        self.hl = {
            "api_url": lht.TESTNET_URL, "virtual_capital_usd": 80.0,
            "max_open_positions": 3, "daily_loss_limit_usd": 0.0, "max_drawdown_usd": 60.0,
            "leverage": 5, "max_leverage": 10, "risk_per_trade_usd": 1.0,
            "max_risk_per_trade_usd": 2.0, "max_margin_per_position_usd": 30.0,
            "min_order_notional_usd": 10.0, "min_stop_bps": 30.0,
            "mandates": {"NEAR": {"label": "NEAR Donchian Breakout", "kind": "donchian", "tf_min": 15,
                                  "params": {"lookback": 20}, "stop": {"mode": "fixed", "bps": 150}}},
            "watch_coins": ["NEAR"],
        }

    def tearDown(self):
        self.conn.close()

    def _seed_closed_near(self, n, total_pnl):
        for i in range(n):
            pnl = total_pnl / n
            self.conn.execute(
                "INSERT INTO hl_testnet_trades (coin, side, size, entry_price, sl_price, tp_price, leverage, margin, opened_at, open_ts_ms, status, closed_at, exit_price, pnl, strategy) "
                "VALUES ('NEAR','BUY',1,10,9.85,10.3,5,2,?,?, 'CLOSED', ?, 9.9, ?, 'NEAR Donchian Breakout')",
                (f"2026-12-29T00:{i:02d}:00Z", 1799000000000 + i * 60000, f"2026-12-29T01:{i:02d}:00Z", pnl),
            )
        self.conn.commit()

    def _run_tick(self):
        info = MagicMock()
        info.spot_user_state.return_value = {"balances": [{"coin": "USDC", "total": "980.0"}]}
        info.frontend_open_orders.return_value = []
        aex = MagicMock()
        with patch.object(lht, "load_config", return_value={"hyperliquid_testnet": self.hl}), \
             patch.object(lht, "get_testnet_clients", return_value=(aex, info, "0xmaster")), \
             patch.object(lht, "_sz_decimals", return_value={"NEAR": 0}), \
             patch.object(lht, "_reconcile"), \
             patch.object(lht, "_exchange_positions", return_value={}), \
             patch.object(lht, "_ensure_protective", return_value=True), \
             patch.object(lht, "_process_pending_entries", side_effect=lambda c, a, i, m, h, s, pm: pm), \
             patch.object(lht, "_process_pyramid", side_effect=lambda c, a, i, m, h, s, pm, md, db: pm), \
             patch.object(lht, "_max_leverages", return_value={"NEAR": 10}), \
             patch.object(lht, "_tf_bundle", return_value=None) as m_tf, \
             patch.object(lht, "_panic_flatten"):
            out = lht.tick_hl_testnet(self.conn)
        return out, m_tf

    def test_15_negative_trades_disables_and_skips_signal_fetch(self):
        self._seed_closed_near(15, -7.5)
        out, m_tf = self._run_tick()
        self.assertNotIn("risk_paused", out)
        self.assertFalse(m_tf.called)
        self.assertTrue(storage.kv_get(self.conn, "hl_tn_mandate_auto_disabled_NEAR Donchian Breakout", ""))
        rows = self.conn.execute("SELECT action, ref FROM signal_log WHERE action='HL_TN_AUTO_DISABLE'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ref"], "NEAR")

        # Subsequent ticks stay disabled via kv without duplicate signal rows
        self._run_tick()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM signal_log WHERE action='HL_TN_AUTO_DISABLE'").fetchone()[0], 1)

    def test_15_positive_trades_not_disabled(self):
        self._seed_closed_near(15, 4.0)
        out, m_tf = self._run_tick()
        self.assertEqual(storage.kv_get(self.conn, "hl_tn_mandate_auto_disabled_NEAR Donchian Breakout", ""), "")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM signal_log WHERE action='HL_TN_AUTO_DISABLE'").fetchone()[0], 0)

    def test_14_negative_trades_not_disabled(self):
        self._seed_closed_near(14, -7.5)
        self._run_tick()
        self.assertEqual(storage.kv_get(self.conn, "hl_tn_mandate_auto_disabled_NEAR Donchian Breakout", ""), "")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM signal_log WHERE action='HL_TN_AUTO_DISABLE'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
