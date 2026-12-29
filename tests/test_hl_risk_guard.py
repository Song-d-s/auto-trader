import sqlite3
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from autotrader import hl_status, storage
from autotrader import live_hl_testnet as lht
from autotrader.hl_risk_guard import (
    DAY_MS,
    RISK_PAUSE_KV,
    daily_loss_usd,
    effective_max_open_positions,
    entry_slot_block_reason,
    evaluate_daily_risk_guard,
    next_utc_midnight_ms,
    testnet_equity_and_upnl,
)
from autotrader.risk.hyperliquid import evaluate_perp_order


def ms_utc(y, m, d, hh=0, mm=0, ss=0):
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp() * 1000)


class TestRiskGuardPure(unittest.TestCase):
    def test_next_utc_midnight_boundaries(self):
        base = ms_utc(2026, 12, 30, 0, 0)
        self.assertEqual(next_utc_midnight_ms(base + 1), base + DAY_MS)  # 00:00:00.001 -> next day
        self.assertEqual(next_utc_midnight_ms(base), base + DAY_MS)  # exact midnight rolls forward
        self.assertEqual(next_utc_midnight_ms(base + DAY_MS - 1), base + DAY_MS)
        self.assertEqual(next_utc_midnight_ms(ms_utc(2026, 12, 30, 13, 45)), ms_utc(2026, 12, 31))

    def test_testnet_equity_unified_spot_plus_upnl_and_fallback(self):
        pos_map = {"BTC": {"unrealizedPnl": "4.75"}, "ETH": {"unrealizedPnl": "-1.0"}}
        spot = {"balances": [{"coin": "USDC", "total": "996.25"}, {"coin": "USDT0", "total": "50"}]}
        eq, upnl = testnet_equity_and_upnl(spot, pos_map, 80.0)
        self.assertAlmostEqual(eq, 1000.0, places=6)
        self.assertAlmostEqual(upnl, 3.75, places=6)
        # Missing/zero spot USDC -> fallback equity
        eq_fb, _ = testnet_equity_and_upnl({"balances": []}, pos_map, 80.0)
        self.assertAlmostEqual(eq_fb, 80.0)

    def test_daily_loss_net_of_realized_and_upnl(self):
        self.assertAlmostEqual(daily_loss_usd(-20.0, 0.0), 20.0)
        self.assertAlmostEqual(daily_loss_usd(-25.0, 3.0), 22.0)
        self.assertEqual(daily_loss_usd(5.0, -3.0), 0.0)  # net positive day is zero loss
        self.assertAlmostEqual(daily_loss_usd(0.0, -20.0), 20.0)

    def test_exact_2pct_threshold_and_non_sticky_expiry_at_midnight(self):
        now_ms = ms_utc(2026, 12, 30, 14, 0)
        midnight = ms_utc(2026, 12, 31, 0, 0)
        # Just below 2% -> no pause
        g_below = evaluate_daily_risk_guard(1000.0, -19.99, 0.0, now_ms, 0)
        self.assertFalse(g_below["breach"])
        self.assertFalse(g_below["paused"])
        # Exactly 2% (-15 realized, -5 uPnL) -> breach & pause until next 00:00 UTC
        g = evaluate_daily_risk_guard(1000.0, -15.0, -5.0, now_ms, 0)
        self.assertTrue(g["breach"])
        self.assertTrue(g["paused"])
        self.assertAlmostEqual(g["threshold_usd"], 20.0)
        self.assertEqual(g["pause_until_ms"], midnight)
        # Stored pause remains paused at 23:59:59.999 even if equity recovers
        g_later = evaluate_daily_risk_guard(1000.0, 5.0, 0.0, midnight - 1, midnight)
        self.assertFalse(g_later["breach"])
        self.assertTrue(g_later["paused"])
        # After 00:00 UTC -> pause expires (non-sticky, no halt flag involved)
        g_next = evaluate_daily_risk_guard(1000.0, 0.0, 0.0, midnight, midnight)
        self.assertFalse(g_next["paused"])
        self.assertEqual(g_next["pause_until_ms"], 0)
        # Zero/negative equity never divides into breach
        self.assertFalse(evaluate_daily_risk_guard(0.0, -100.0, 0.0, now_ms, 0)["breach"])

    def test_max_3_positions_including_pending_slots(self):
        self.assertEqual(effective_max_open_positions({"max_open_positions": 8}), 3)
        self.assertEqual(effective_max_open_positions({"max_open_positions": 2}), 2)
        self.assertEqual(effective_max_open_positions({}), 3)
        self.assertIsNone(entry_slot_block_reason({"BTC", "ETH"}, 3))
        self.assertIsNone(entry_slot_block_reason(["BTC", "BTC"], 3))  # duplicates collapse
        self.assertEqual(entry_slot_block_reason({"BTC", "ETH", "SOL"}, 3), "max_open_positions_reached")
        self.assertEqual(entry_slot_block_reason({"BTC", "ETH", "PENDING_SOL"}, 3), "max_open_positions_reached")

        # Existing risk engine and cluster gate honor the 3-position cap
        hl_cfg = {"max_open_positions": 3, "risk_per_trade_usd": 1.0, "max_risk_per_trade_usd": 2.0,
                  "paper_capital_usd": 80.0, "min_stop_bps": 30.0, "min_order_notional_usd": 10.0,
                  "max_leverage": 10, "leverage": 5, "margin_mode": "isolated", "max_margin_per_position_usd": 30.0}
        order = {"side": "BUY", "price": 100.0, "margin": 10.0, "size": 0.1, "leverage": 5, "sl_price": 95.0, "margin_mode": "isolated"}
        state = {"equity": 80.0, "peak_equity": 80.0, "open_positions": 3, "daily_realized_pnl": 0.0}
        self.assertFalse(evaluate_perp_order(order, state, hl_cfg).ok)
        self.assertTrue(evaluate_perp_order(order, dict(state, open_positions=2), hl_cfg).ok)  # 2 open -> 3rd allowed
        self.assertFalse(lht.cluster_allows_new_position("SOL", ["BTC", "ETH", "XMR"], {"max_open_positions": 3}))

    def test_feed_row_labels_for_guard_events(self):
        r1 = hl_status._feed_row({"id": 1, "ts": "2026-12-30T14:00:00Z", "ref": None, "action": "HL_TN_RISK_PAUSE", "reason": "flat", "detail": ""})
        r2 = hl_status._feed_row({"id": 2, "ts": "2026-12-30T14:00:00Z", "ref": None, "action": "HL_TN_MAX_POS", "reason": "cap", "detail": ""})
        self.assertEqual((r1["label"], r1["tone"]), ("RISK PAUSE", "bad"))
        self.assertEqual((r2["label"], r2["tone"]), ("MAX POS", "warn"))


class TestRiskGuardTickIntegration(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(storage.SCHEMA)
        lht.ensure_tables(self.conn)
        self.today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.hl = {
            "api_url": lht.TESTNET_URL, "virtual_capital_usd": 80.0,
            "max_open_positions": 8, "daily_loss_limit_usd": 0.0, "max_drawdown_usd": 60.0,
            "mandates": {}, "watch_coins": [],
        }

    def tearDown(self):
        self.conn.close()

    def _clients(self, pos_map):
        info = MagicMock()
        info.spot_user_state.return_value = {"balances": [{"coin": "USDC", "total": "980.0"}]}
        info.open_orders.return_value = []
        aex = MagicMock()
        return aex, info, "0xmaster"

    def test_tick_breaches_2pct_flattens_cancels_pending_and_does_not_sticky_halt(self):
        now_s = storage.kv_get(self.conn, "x", "")
        self.assertIsNotNone(now_s)
        # Insert 1 closed losing trade today (-$20) + open DB position; uPnL +$4 -> net day loss $16 on equity $1000? Use clean -$20 realized & 0 uPnL
        self.conn.execute(
            "INSERT INTO hl_testnet_trades (coin, side, size, entry_price, sl_price, tp_price, leverage, margin, opened_at, open_ts_ms, status, closed_at, exit_price, pnl, strategy) "
            "VALUES ('BTC','BUY',0.01,90000,89000,91000,5,180,?, ?, 'CLOSED', ?, 89500, -20.0, 'test')",
            (f"{self.today}T00:00:01Z", int(datetime.now(timezone.utc).timestamp() * 1000) - 3600_000, f"{self.today}T02:00:00Z"),
        )
        self.conn.execute(
            "INSERT INTO hl_testnet_pending (coin, side, size, limit_px, stop_frac, tp_rr, leverage, placed_ts_ms, ttl_ms, status, created_at) "
            "VALUES ('ETH','BUY',0.1,3000,0.01,2,5,100,1000,'PENDING','2026-12-30')"
        )
        self.conn.commit()

        pos_map = {"BTC": {"szi": "0.01", "entryPx": "90000", "unrealizedPnl": "0.0"}}
        aex, info, master = self._clients(pos_map)
        with patch.object(lht, "load_config", return_value={"hyperliquid_testnet": self.hl}), \
             patch.object(lht, "get_testnet_clients", return_value=(aex, info, master)), \
             patch.object(lht, "_sz_decimals", return_value={"BTC": 4, "ETH": 2}), \
             patch.object(lht, "_reconcile"), \
             patch.object(lht, "_exchange_positions", return_value=pos_map), \
             patch.object(lht, "_panic_flatten") as m_flat:
            # Force deterministic midday so threshold math is unambiguous: equity = 980 + 0 = 980 -> threshold 19.6 < 20 loss -> breach
            out = lht.tick_hl_testnet(self.conn)
        self.assertTrue(out.startswith("risk_paused_until_"))
        m_flat.assert_called_once()
        self.assertFalse(storage.is_halted(self.conn, lht.HALT_MODULE))  # non-sticky pause, not sticky halt
        pu = int(storage.kv_get(self.conn, RISK_PAUSE_KV, "0"))
        self.assertGreater(pu, int(datetime.now(timezone.utc).timestamp() * 1000))
        self.assertEqual(pu % DAY_MS, 0)  # exact 00:00 UTC boundary
        st = self.conn.execute("SELECT status FROM hl_testnet_pending WHERE coin='ETH'").fetchone()[0]
        self.assertEqual(st, "CANCELLED")
        acts = [r[0] for r in self.conn.execute("SELECT action FROM signal_log WHERE action='HL_TN_RISK_PAUSE'").fetchall()]
        self.assertEqual(acts, ["HL_TN_RISK_PAUSE"])

        # Second tick while paused does not duplicate the signal log event
        with patch.object(lht, "load_config", return_value={"hyperliquid_testnet": self.hl}), \
             patch.object(lht, "get_testnet_clients", return_value=(aex, info, master)), \
             patch.object(lht, "_sz_decimals", return_value={"BTC": 4, "ETH": 2}), \
             patch.object(lht, "_reconcile"), \
             patch.object(lht, "_exchange_positions", return_value={}), \
             patch.object(lht, "_panic_flatten"):
            out2 = lht.tick_hl_testnet(self.conn)
        self.assertTrue(out2.startswith("risk_paused_until_"))
        cnt = self.conn.execute("SELECT COUNT(*) FROM signal_log WHERE action='HL_TN_RISK_PAUSE'").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_tick_below_threshold_continues_normal_flow_and_max_pos_blocks_4th(self):
        # Seed 3 open coins in pos_map, verify entry loop does not evaluate signals for a 4th coin
        hl = dict(self.hl, mandates={"SOL": {"label": "SOL M", "kind": "donchian", "tf_min": 15, "params": {"lookback": 20},
                                            "stop": {"mode": "fixed", "bps": 100}}}, watch_coins=["SOL"])
        pos_map = {c: {"szi": "1", "entryPx": "100", "unrealizedPnl": "0"} for c in ("BTC", "ETH", "XMR")}
        aex, info, master = self._clients(pos_map)
        with patch.object(lht, "load_config", return_value={"hyperliquid_testnet": hl}), \
             patch.object(lht, "get_testnet_clients", return_value=(aex, info, master)), \
             patch.object(lht, "_sz_decimals", return_value={"BTC": 4, "ETH": 2, "XMR": 2, "SOL": 2}), \
             patch.object(lht, "_reconcile"), \
             patch.object(lht, "_exchange_positions", return_value=pos_map), \
             patch.object(lht, "_ensure_protective", return_value=True), \
             patch.object(lht, "_process_pending_entries", side_effect=lambda c, a, i, m, h, s, pm: pm), \
             patch.object(lht, "_process_pyramid", side_effect=lambda c, a, i, m, h, s, pm, md, db: pm), \
             patch.object(lht, "_max_leverages", return_value={"SOL": 10}), \
             patch.object(lht, "_tf_bundle") as m_tf, \
             patch.object(lht, "_panic_flatten") as m_flat:
            info.frontend_open_orders.return_value = []
            out = lht.tick_hl_testnet(self.conn)
        self.assertNotIn("risk_paused", out)
        m_flat.assert_not_called()
        m_tf.assert_not_called()  # 4th candidate never even fetches signal bundle due to max-3 cap
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM signal_log WHERE action='HL_TN_MAX_POS'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
