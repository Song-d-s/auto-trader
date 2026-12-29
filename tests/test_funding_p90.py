import json
import sqlite3
import time
import unittest

from autotrader import hl_shadow_lab as lab
from autotrader import storage
from autotrader.hl_funding_p90 import (
    FUNDING_P90_COINS,
    FUNDING_P90_SLEEVE,
    FUNDING_P90_SLEEVE_ID,
    HOUR_MS,
    fetch_hourly_funding_map,
    funding_p90_decision,
    funding_p90_sizing,
    hourly_buckets,
    percentile,
    rolling_8h_windows,
)


def make_map(base_ms, n_hours, rate_fn):
    return {base_ms + i * HOUR_MS: rate_fn(i) for i in range(n_hours)}


class TestFundingP90Pure(unittest.TestCase):
    def test_hourly_buckets_floor_and_sum(self):
        recs = [
            {"time": 3_600_004, "fundingRate": "0.0001"},
            {"time": 3_600_010, "fundingRate": "0.0002"},
            {"t_ms": 7_200_000, "rate": -0.0001},
            {"time": None, "fundingRate": "0.1"},
        ]
        m = hourly_buckets(recs)
        self.assertEqual(m, {3_600_000: 0.00030000000000000003, 7_200_000: -0.0001})

    def test_rolling_8h_windows_requires_all_8_hours(self):
        base = 1_700_000_000_000 // HOUR_MS * HOUR_MS
        m = {base + i * HOUR_MS: 0.001 for i in range(8)}
        wins = rolling_8h_windows(m)
        self.assertEqual(len(wins), 1)
        self.assertAlmostEqual(wins[0][1], 0.008)
        # Remove one interior hour -> window breaks
        del m[base + 3 * HOUR_MS]
        self.assertEqual(rolling_8h_windows(m), [])

    def test_percentile_linear_interpolation(self):
        self.assertAlmostEqual(percentile(list(range(1, 101)), 90), 90.1)
        self.assertAlmostEqual(percentile([5], 90), 5)
        self.assertIsNone(percentile([], 50))

    def test_decision_enters_strictly_above_p90_and_exits_below_median_or_negative(self):
        base = 1_700_000_000_000 // HOUR_MS * HOUR_MS
        # 720 hours of constant 0.0001/h -> all rolling 8h = 0.0008; last hour pushes current above P90
        m = make_map(base, 720, lambda i: 0.0001)
        d_base = funding_p90_decision(m, pct=90, lookback_days=30)
        self.assertTrue(d_base["ok"])
        self.assertFalse(d_base["enter_short"])
        self.assertAlmostEqual(d_base["current_8h"], d_base["p90"])

        m_hot = dict(m)
        # 7 hot hours + 1 normal hour so rolling 8h sum clearly exceeds 0.0008
        for h in range(base + 713 * HOUR_MS, base + 720 * HOUR_MS, HOUR_MS):
            m_hot[h] = 0.01
        d_hot = funding_p90_decision(m_hot, pct=90, lookback_days=30)
        self.assertGreater(d_hot["current_8h"], d_hot["p90"])
        self.assertTrue(d_hot["enter_short"])
        self.assertFalse(d_hot["exit_short"])

        # Below median: negative-ish or very low current relative to median
        m_low = make_map(base, 720, lambda i: 0.0005)
        for h in range(base + 712 * HOUR_MS, base + 720 * HOUR_MS, HOUR_MS):
            m_low[h] = -0.0002  # 8h sum negative -> negative exit takes priority
        d_neg = funding_p90_decision(m_low, pct=90, lookback_days=30)
        self.assertTrue(d_neg["exit_short"])
        self.assertEqual(d_neg["exit_reason"], "funding_negative")
        self.assertFalse(d_neg["enter_short"])

        # Positive but below median
        m_med = make_map(base, 720, lambda i: 0.001)
        for h in range(base + 712 * HOUR_MS, base + 720 * HOUR_MS, HOUR_MS):
            m_med[h] = 0.00001
        d_bm = funding_p90_decision(m_med, pct=90, lookback_days=30)
        self.assertTrue(d_bm["exit_short"])
        self.assertEqual(d_bm["exit_reason"], "funding_below_median")

    def test_decision_insufficient_history(self):
        base = 1_700_000_000_000 // HOUR_MS * HOUR_MS
        m = make_map(base, 24 * 5, lambda i: 0.001)  # only 5 days
        d = funding_p90_decision(m)
        self.assertFalse(d["ok"])
        self.assertFalse(d["enter_short"])
        self.assertFalse(d["exit_short"])

    def test_sizing_risks_0_25pct_equity_and_caps_leverage_3x(self):
        # risk_usd = $0.30 on $120 equity, stop 2.5% -> notional $12, leverage 3 -> margin $4
        s = funding_p90_sizing(120.0, 3000.0, 0.025, risk_frac=0.0025, leverage=10.0, max_leverage=3.0)
        self.assertTrue(s["ok"])
        self.assertAlmostEqual(s["risk_usd"], 0.30)
        self.assertEqual(s["leverage"], 3.0)
        self.assertAlmostEqual(s["notional"], 12.0)
        self.assertAlmostEqual(s["margin"], 4.0)
        # Tight stop requests $300 notional, capped by equity * 3 = $360 (not hit) vs stop 0.1% -> $300 -> cap check
        s_tight = funding_p90_sizing(120.0, 3000.0, 0.0005, leverage=3.0, max_leverage=3.0)
        self.assertAlmostEqual(s_tight["notional"], 120.0 * 3.0)  # notional cap binds
        # Min notional gate: tiny equity risks $0.01 -> $0.4 notional < $10.5
        s_small = funding_p90_sizing(4.0, 3000.0, 0.025)
        self.assertFalse(s_small["ok"])

    def test_fetch_hourly_funding_map_paginates_500_row_pages(self):
        base = 1_700_000_000_000 // HOUR_MS * HOUR_MS
        calls = []

        class FakeInfo:
            def funding_history(self, coin, st, en):
                calls.append((st, en))
                out = []
                t = (st // HOUR_MS) * HOUR_MS
                while t <= en and len(out) < 500:
                    if t >= st:
                        out.append({"time": t + 7, "fundingRate": "0.0001"})
                    t += HOUR_MS
                return out

        mp = fetch_hourly_funding_map(FakeInfo(), "BTC", base + 600 * HOUR_MS, lookback_days=30, sleep_s=0)
        self.assertGreater(len(mp), 500)
        self.assertTrue(all(k % HOUR_MS == 0 for k in mp))
        self.assertGreaterEqual(len(calls), 2)


class FakeManageInfo:
    def __init__(self, candles=None):
        self.candles = candles or []

    def funding_history(self, coin, st, en):
        return []

    def candles_snapshot(self, coin, interval, st, en):
        return self.candles


class TestFundingP90ShadowIntegration(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(storage.SCHEMA)
        lab.ensure_shadow_tables(self.conn)
        lab._SH["p90_fund_cache"].clear()
        self.t0 = int(time.time() * 1000) // 60_000 * 60_000 - 10 * 60_000
        # Build a 20d hourly map where last 8h sum is very high (enter) by default
        self.hot_map = make_map((self.t0 // HOUR_MS - 20 * 24) * HOUR_MS, 20 * 24, lambda i: 0.0001)
        for h in range(max(self.hot_map) - 6 * HOUR_MS, max(self.hot_map) + HOUR_MS, HOUR_MS):
            self.hot_map[h] = 0.01
        self.calm_map = make_map((self.t0 // HOUR_MS - 20 * 24) * HOUR_MS, 20 * 24, lambda i: 0.0001)
        for h in range(max(self.calm_map) - 6 * HOUR_MS, max(self.calm_map) + HOUR_MS, HOUR_MS):
            self.calm_map[h] = 0.000001

    def tearDown(self):
        lab._SH["p90_fund_cache"].clear()
        self.conn.close()

    def test_all_shadow_sleeves_merges_programmatic_and_respects_override(self):
        hl_cfg = {"shadow_sleeves": [{"id": "custom_a", "kind": "directional"}]}
        out = lab.all_shadow_sleeves(hl_cfg)
        ids = [s["id"] for s in out]
        self.assertIn("custom_a", ids)
        self.assertIn(FUNDING_P90_SLEEVE_ID, ids)
        self.assertEqual(len(ids), len(set(ids)))
        # Config with same id overrides programmatic entry (no duplicate)
        hl_cfg2 = {"shadow_sleeves": [{"id": FUNDING_P90_SLEEVE_ID, "kind": "funding_p90_short", "coins": ["BTC"]}]}
        out2 = lab.all_shadow_sleeves(hl_cfg2)
        self.assertEqual(sum(1 for s in out2 if s["id"] == FUNDING_P90_SLEEVE_ID), 1)
        self.assertEqual(FUNDING_P90_COINS, ("BTC", "ETH", "SOL"))
        self.assertLessEqual(FUNDING_P90_SLEEVE["leverage"], 3.0)
        self.assertEqual(FUNDING_P90_SLEEVE["risk_frac_equity"], 0.0025)

    def test_sl_only_manage_dir_row_closes_short_and_long_on_sl_not_missing_tp(self):
        # SHORT with tp=None: bar hi touches SL -> closes stop_loss; bar below SL holds without TP crash
        sl_px = 110.0
        now_ms = self.t0 + 10 * 60_000
        pid_s = lab._insert_dir_position(self.conn, FUNDING_P90_SLEEVE_ID, "BTC", "BTC", "SELL", 0.01, 100.0,
                                         sl_px, None, 3.0, 1.0, 0.30, "p90 test", False, False, self.t0)
        row_s = self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid_s,)).fetchone()
        info_safe = FakeManageInfo(candles=[{"t": self.t0 + 60_000, "h": 105.0, "l": 99.0}])
        self.assertTrue(lab._manage_dir_row(self.conn, info_safe, dict(row_s), now_ms, {"BTC": 104.0}, {}, {}))  # still open -> True
        # Re-fetch row and hit SL via live mid
        row_s2 = self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid_s,)).fetchone()
        self.assertFalse(lab._manage_dir_row(self.conn, FakeManageInfo([]), dict(row_s2), now_ms + 60_000, {"BTC": 111.0}, {}, {}))  # closed -> False
        closed_s = self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid_s,)).fetchone()
        self.assertEqual(closed_s["status"], "CLOSED")
        self.assertEqual(closed_s["close_reason"], "stop_loss")

        # LONG with tp=None and non-touching SL survives
        pid_l = lab._insert_dir_position(self.conn, "other_sleeve", "ETH", "ETH", "BUY", 0.1, 100.0,
                                         90.0, None, 2.0, 5.0, 1.0, "sl only long", True, True, self.t0)
        row_l = self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid_l,)).fetchone()
        info_l = FakeManageInfo(candles=[{"t": self.t0 + 60_000, "h": 105.0, "l": 95.0}])
        self.assertTrue(lab._manage_dir_row(self.conn, info_l, dict(row_l), now_ms, {"ETH": 103.0}, {}, {}))
        self.assertEqual(self.conn.execute("SELECT status FROM hl_shadow_positions WHERE id=?", (pid_l,)).fetchone()[0], "OPEN")

    def test_maybe_funding_p90_exit_closes_when_below_median_and_holds_when_hot(self):
        pid = lab._insert_dir_position(self.conn, FUNDING_P90_SLEEVE_ID, "BTC", "BTC", "SELL", 0.01, 100.0,
                                       105.0, None, 3.0, 1.0, 0.30, "p90", False, False, self.t0,
                                       extra_cfg={"funding_rule": "p90_short"})
        row = dict(self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid,)).fetchone())
        # Inject cached calm funding map so no network fetch happens
        lab._SH["p90_fund_cache"]["BTC"] = {"ts": int(time.time() * 1000), "map": self.calm_map}
        now_ms = int(time.time() * 1000)
        closed = lab._maybe_funding_p90_exit(self.conn, FakeManageInfo(), row, now_ms, {"BTC": 98.0})
        self.assertTrue(closed)
        r2 = self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual(r2["status"], "CLOSED")
        self.assertIn(r2["close_reason"], ("funding_below_median", "funding_negative"))
        self.assertIsNotNone(storage.kv_get(self.conn, f"hl_sh_cd_{FUNDING_P90_SLEEVE_ID}_BTC"))

        # Hot map keeps a fresh short open
        pid2 = lab._insert_dir_position(self.conn, FUNDING_P90_SLEEVE_ID, "ETH", "ETH", "SELL", 0.01, 3000.0,
                                        3150.0, None, 3.0, 10.0, 0.3, "p90", False, False, now_ms,
                                        extra_cfg={"funding_rule": "p90_short"})
        row2 = dict(self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid2,)).fetchone())
        lab._SH["p90_fund_cache"]["ETH"] = {"ts": now_ms, "map": self.hot_map}
        self.assertFalse(lab._maybe_funding_p90_exit(self.conn, FakeManageInfo(), row2, now_ms, {"ETH": 2990.0}))

        # Non-p90 row is never touched by funding rule
        pid_other = lab._insert_dir_position(self.conn, "trend_sleeve", "ETH", "ETH", "BUY", 1.0, 100.0,
                                             90.0, 120.0, 2.0, 50.0, 10.0, "trend", True, True, self.t0)
        row_other = dict(self.conn.execute("SELECT * FROM hl_shadow_positions WHERE id=?", (pid_other,)).fetchone())
        self.assertFalse(lab._maybe_funding_p90_exit(self.conn, FakeManageInfo(), row_other, now_ms, {"ETH": 100.0}))

    def test_p90_sleeve_equity_sums_closed_and_open_pnl(self):
        pid1 = lab._insert_dir_position(self.conn, FUNDING_P90_SLEEVE_ID, "BTC", "BTC", "SELL", 1.0, 100.0,
                                        105.0, None, 3.0, 33.3, 5.0, "p90", False, False, self.t0)
        self.conn.execute("UPDATE hl_shadow_positions SET status='CLOSED', pnl=4.0 WHERE id=?", (pid1,))
        self.conn.commit()
        lab._insert_dir_position(self.conn, FUNDING_P90_SLEEVE_ID, "ETH", "ETH", "SELL", 0.1, 3000.0,
                                 3150.0, None, 3.0, 100.0, 7.5, "p90", False, False, self.t0)
        self.conn.execute("UPDATE hl_shadow_positions SET upnl=-2.5 WHERE sleeve=? AND status='OPEN'", (FUNDING_P90_SLEEVE_ID,))
        self.conn.commit()
        self.assertAlmostEqual(lab._p90_sleeve_equity(self.conn, FUNDING_P90_SLEEVE), 120.0 + 4.0 - 2.5)


if __name__ == "__main__":
    unittest.main()
