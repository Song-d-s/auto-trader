import pickle
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from autotrader.hl_htf_walkforward import (
    BACKTEST_COST_MODEL,
    BRACKET_GRID,
    FREEZE_OOS_START_MS,
    PARAM_GRID,
    build_signal_events_for_range,
    engine_trades_to_scorecard,
    grid_specs,
    make_walkforward_folds,
    merge_event_lists,
    oos_metrics_from_trades,
    rank_train_runs,
    run_htf_walkforward,
)
from autotrader.hl_portfolio import compute_signal_series
from autotrader.perp_scorecard import COST_MODEL


def utc_ms(y, m, d, hh=0, mm=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp() * 1000)


def make_tf(n_bars=300, tf_min=15, start_ms=utc_ms(2026, 9, 1)):
    span = tf_min * 60_000
    t, o, h, l, c, v, close_t = [], [], [], [], [], [], []
    px = 100.0
    for i in range(n_bars):
        # Steady grind with sharp high-volume range breakouts every 45 bars
        if i % 45 in (41, 42, 43):
            step = 4.0 if (i // 45) % 2 == 0 else -4.0
            vol = 12000.0
        else:
            step = 0.12 if (i // 45) % 2 == 0 else -0.12
            vol = 500.0
        nxt = max(10.0, px + step)
        t.append(start_ms + i * span)
        o.append(px)
        h.append(max(px, nxt) + 0.2)
        l.append(min(px, nxt) - 0.2)
        c.append(nxt)
        v.append(vol)
        close_t.append(start_ms + (i + 1) * span)
        px = nxt
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "close_t": close_t, "tf_ms": span}


class TestHTFWalkForwardPure(unittest.TestCase):
    def test_freeze_cutoff_constant_is_nov25_utc_midnight(self):
        self.assertEqual(FREEZE_OOS_START_MS, utc_ms(2026, 11, 25, 0, 0))

    def test_grid_specs_and_signal_series_all_three_kinds(self):
        for kind in ("ema_state", "donchian", "vol_breakout"):
            specs = grid_specs(kind)
            self.assertEqual(len(specs), 6)
            self.assertEqual(len(specs), len(PARAM_GRID[kind]) * len(BRACKET_GRID))
            for tf_min in (15, 60, 240):
                tf = make_tf(260, tf_min)
                for params in PARAM_GRID[kind]:
                    dirs, atr = compute_signal_series(tf, kind, params)
                    self.assertEqual(len(dirs), len(tf["c"]))
                    self.assertTrue(all(d in (-1, 0, 1) for d in dirs))
                    self.assertTrue(any(d != 0 for d in dirs[80:]), f"{kind} {tf_min} produced no signals")

    def test_walkforward_fold_boundaries_non_overlap_and_cutoff(self):
        oos_start = utc_ms(2026, 10, 15)
        folds = make_walkforward_folds(oos_start, FREEZE_OOS_START_MS, train_days=30, test_days=7, min_last_test_days=3)
        self.assertEqual(len(folds), 6)
        for i, f in enumerate(folds):
            self.assertEqual(f["train_end_ms"] - f["train_start_ms"], 30 * 86_400_000)
            self.assertLessEqual(f["train_end_ms"], f["test_start_ms"])
            self.assertLessEqual(f["test_end_ms"], FREEZE_OOS_START_MS)
            if i > 0:
                self.assertEqual(f["test_start_ms"], folds[i - 1]["test_end_ms"])  # non-overlapping OOS
        self.assertEqual(folds[-1]["test_end_ms"], FREEZE_OOS_START_MS)
        # Short trailing tail (< min_last_test_days) is excluded
        cut_short = oos_start + 2 * 7 * 86_400_000 + 1 * 86_400_000
        f2 = make_walkforward_folds(oos_start, cut_short, min_last_test_days=3)
        self.assertEqual(len(f2), 2)

    def test_signal_events_no_lookahead_and_window_filter(self):
        base = utc_ms(2026, 10, 1)
        n1 = 2000
        t_1m = [base + i * 60_000 for i in range(n1)]
        tf = make_tf(100, tf_min=15, start_ms=base)
        dirs = [0] * len(tf["c"])
        dirs[10] = 1
        dirs[11] = -1
        atr = [1.0] * len(tf["c"])
        stop_spec = {"mode": "fixed", "bps": 150}
        a_ms, b_ms = base + 2 * 3600_000, base + 5 * 3600_000
        evs = build_signal_events_for_range("BTC", tf, dirs, atr, stop_spec, t_1m, a_ms, b_ms)
        # bar 10 closes at 2h45m, bar 11 closes at 3h00m -> both inside [2h, 5h)
        self.assertEqual(len(evs), 2)
        for k, ev in evs:
            self.assertEqual(t_1m[k], ev[4])  # entry minute open >= signal close sct (exact here)
            self.assertTrue(a_ms <= t_1m[k] < b_ms)
            self.assertAlmostEqual(ev[2], 0.015)
        # Filter window excluding bar 11's close (3h)
        evs2 = build_signal_events_for_range("BTC", tf, dirs, atr, stop_spec, t_1m, a_ms, base + 3 * 3600_000)
        self.assertEqual(len(evs2), 1)
        merged = merge_event_lists([evs], 0, n1)
        self.assertEqual(len(merged), n1)
        non_none = [k for k, v in enumerate(merged) if v is not None]
        self.assertEqual(non_none, [e[0] for e in evs])

    def test_rank_train_runs_prefers_min_sample_then_t_stat(self):
        runs = [
            {"spec_index": 0, "n": 2, "t_stat": 9.9, "exp_per_trade": 10.0},
            {"spec_index": 1, "n": 12, "t_stat": 1.2, "exp_per_trade": 0.3},
            {"spec_index": 2, "n": 20, "t_stat": 2.1, "exp_per_trade": 0.5},
        ]
        self.assertEqual(rank_train_runs(runs), 2)
        self.assertEqual(rank_train_runs(runs[:2]), 1)

    def test_cost_model_matches_scorecard_and_oos_metrics(self):
        self.assertEqual(BACKTEST_COST_MODEL["taker_fee_bps"], COST_MODEL["taker_fee_bps"])
        self.assertEqual(BACKTEST_COST_MODEL["maker_fee_bps"], COST_MODEL["maker_fee_bps"])
        for c in ("BTC", "ETH", "SOL"):
            self.assertEqual(BACKTEST_COST_MODEL["slip_bps"][c], COST_MODEL["slippage_bps"])
        self.assertEqual(BACKTEST_COST_MODEL["stop_slip_bps"], COST_MODEL["slippage_bps"])
        self.assertEqual(BACKTEST_COST_MODEL["tp_slip_bps"], COST_MODEL["slippage_bps"])

        tr = [{"coin": "BTC", "side": "BUY", "size": 1.0, "entry_px": 100.0, "sl_price": 98.0, "tp_price": 104.0,
               "open_t": 1000, "close_t": 3600_000, "hold_min": 60.0, "pnl": 3.0, "gross_pnl": 4.0,
               "fees": 0.9, "funding": 0.1, "reason": "take_profit"}]
        m = oos_metrics_from_trades(tr)
        self.assertEqual(m["trade_count"], 1)
        self.assertAlmostEqual(m["net_pnl"], 3.0)
        self.assertAlmostEqual(m["fees_paid"], 0.9)
        self.assertAlmostEqual(m["funding_paid"], 0.1)
        self.assertAlmostEqual(m["expectancy_r"], 3.0 / 2.0)  # initial risk = 1 * (100 - 98) = 2
        self.assertEqual(m["flag"], "insufficient sample")
        self.assertEqual(m["exit_reasons"], {"take_profit": 1})


class TestPreFreezeLoaderTruncation(unittest.TestCase):
    def test_loader_drops_post_cutoff_bars_and_funding_and_partial_bars(self):
        with tempfile.TemporaryDirectory() as td:
            start = utc_ms(2026, 9, 1, 0, 0)
            cutoff = start + 3 * 86_400_000  # exact 4h-aligned cutoff (3 days)
            n = 3 * 1440 + 600  # deliberately extend 10 hours past cutoff
            for c in ("BTC", "ETH", "SOL"):
                t = [start + i * 60_000 for i in range(n)]
                o = [100.0 + i * 0.01 for i in range(n)]
                d = {"t": t, "o": o, "h": [x + 0.5 for x in o], "l": [x - 0.5 for x in o],
                     "c": [x + 0.2 for x in o], "v": [10.0] * n}
                with open(Path(td) / f"binance_perp_1m_{c}.pkl", "wb") as f:
                    pickle.dump(d, f)
            fmap = {}
            for h in range(start, start + 4 * 86_400_000, 3600_000):
                fmap[h + 4] = 0.0001
            # Leave hour at start + 25h missing to exercise median fallback
            del fmap[start + 25 * 3600_000 + 4]
            with open(Path(td) / "hl_main_funding_all.pkl", "wb") as f:
                pickle.dump({"BTC": fmap, "ETH": fmap, "SOL": fmap}, f)

            from autotrader.hl_htf_walkforward import load_pre_freeze_dataset
            cd, t_1m, tf_cache = load_pre_freeze_dataset(td, cutoff_ms=cutoff)
            self.assertEqual(len(t_1m), 3 * 1440)
            self.assertLess(t_1m[-1], cutoff)
            for c in ("BTC", "ETH", "SOL"):
                self.assertTrue(all(h < cutoff for h in cd[c]["funding_map"]))
                self.assertAlmostEqual(cd[c]["funding_map"][start + 25 * 3600_000], 0.0001)
                for tf_min in (15, 60, 240):
                    tf = tf_cache[(c, tf_min * 60_000)]
                    self.assertLessEqual(max(tf["close_t"]), cutoff)


if __name__ == "__main__":
    unittest.main()
