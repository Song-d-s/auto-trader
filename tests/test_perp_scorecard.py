import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from autotrader import perp_scorecard as ps
from autotrader.venue_paper import trade_pnl


def ms_utc(y, m, d, hh=0, mm=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp() * 1000)


def iso_from_ms(t):
    return datetime.fromtimestamp(t / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")


def make_mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE hl_testnet_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT, coin TEXT, side TEXT, size REAL,
        entry_price REAL, sl_price REAL, tp_price REAL, entry_oid TEXT, open_ts_ms INTEGER,
        status TEXT, closed_at TEXT, exit_price REAL, pnl REAL, strategy TEXT
    );
    CREATE TABLE hl_shadow_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, sleeve TEXT, coin TEXT, status TEXT,
        size REAL, entry_price REAL, risk_usd REAL, open_ts_ms INTEGER, closed_at TEXT,
        upnl REAL, fees REAL, funding_paid REAL, pnl REAL
    );
    CREATE TABLE hl_shadow_pending (
        id INTEGER PRIMARY KEY AUTOINCREMENT, sleeve TEXT, status TEXT
    );
    CREATE TABLE venue_paper_closed (
        id INTEGER PRIMARY KEY AUTOINCREMENT, venue TEXT, coin TEXT, side TEXT, size REAL,
        entry_price REAL, exit_price REAL, pnl REAL, reason TEXT, open_ts_ms INTEGER, close_ts_ms INTEGER
    );
    CREATE TABLE venue_paper_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, venue TEXT, coin TEXT
    );
    """)
    return conn


class TestScorecardPureMath(unittest.TestCase):
    def test_exec_price_slip_and_fee_schedule(self):
        self.assertAlmostEqual(ps.restated_exec_price(100.0, True, False), 100.0 * 1.00015)
        self.assertAlmostEqual(ps.restated_exec_price(100.0, False, False), 100.0 * 0.99985)
        self.assertAlmostEqual(ps.restated_exec_price(100.0, True, True), 100.0)
        self.assertAlmostEqual(ps.restated_exec_price(100.0, False, True), 100.0)
        self.assertAlmostEqual(ps.restated_fee_bps(False), 4.5)
        self.assertAlmostEqual(ps.restated_fee_bps(True), 1.5)

    def test_segment_coin_fills_roundtrips_and_pyramid_adds(self):
        fills = [
            {"t_ms": 1000, "is_buy": True, "sz": 10.0, "px": 1.0},
            {"t_ms": 2000, "is_buy": True, "sz": 5.0, "px": 1.1},
            {"t_ms": 3000, "is_buy": False, "sz": 5.0, "px": 1.2},
            {"t_ms": 4000, "is_buy": False, "sz": 10.0, "px": 1.15},  # net qty 0 here
            {"t_ms": 5000, "is_buy": False, "sz": 2.0, "px": 2.0},
        ]
        res = ps.segment_coin_fills(fills)
        self.assertEqual(len(res["closed"]), 1)
        self.assertEqual(len(res["closed"][0]), 4)
        self.assertEqual(len(res["open_fills"]), 1)
        self.assertAlmostEqual(res["open_net_q"], -2.0)

    def test_restated_fill_set_long_taker_and_funding(self):
        t0 = ms_utc(2026, 12, 20, 0, 30)
        ft = ms_utc(2026, 12, 20, 1, 0)
        fills = [
            {"t_ms": t0, "side": "B", "sz": "1.0", "px": "100.0", "crossed": True, "fee": "0.05", "closedPnl": "0"},
            {"t_ms": t0 + 3_600_000, "side": "A", "sz": "1.0", "px": "110.0", "crossed": True, "fee": "0.05", "closedPnl": "10.0"},
        ]
        ref_map = {t0: 100.0, t0 + 3_600_000: 110.0}
        res = ps.restated_fill_set(
            fills, lambda ts: ref_map.get(ts), [(ft, 0.0001)], t0, t0 + 3_600_000
        )
        buy_px = 100.0 * 1.00015
        sell_px = 110.0 * (1 - 0.00015)
        exp_gross = sell_px - buy_px
        exp_fees = buy_px * 0.00045 + sell_px * 0.00045
        exp_fund = 1.0 * buy_px * 0.0001  # positive = long pays
        self.assertAlmostEqual(res["gross_pnl"], exp_gross, places=8)
        self.assertAlmostEqual(res["fees_paid"], exp_fees, places=8)
        self.assertAlmostEqual(res["funding_paid"], exp_fund, places=8)
        self.assertAlmostEqual(res["net_pnl"], exp_gross - exp_fees - exp_fund, places=8)
        self.assertAlmostEqual(res["init_entry_notional"], buy_px, places=6)
        self.assertEqual(res["fallback_refs"], 0)

    def test_restated_fill_set_short_receives_funding_and_fallback_ref(self):
        t0 = ms_utc(2026, 12, 20, 0, 30)
        ft = ms_utc(2026, 12, 20, 1, 0)
        fills = [
            {"t_ms": t0, "side": "A", "sz": "2.0", "px": "50.0", "crossed": False, "fee": "0.01", "closedPnl": "0"},
            {"t_ms": t0 + 1800_000, "side": "B", "sz": "2.0", "px": "45.0", "crossed": True, "fee": "0.02", "closedPnl": "10"},
        ]
        res = ps.restated_fill_set(fills, lambda ts: None, [(ft, 0.0002)], t0, t0 + 1800_000)
        self.assertEqual(res["fallback_refs"], 2)
        self.assertAlmostEqual(res["init_entry_px"], 50.0, places=8)  # maker no slip on fallback 50
        self.assertLess(res["funding_paid"], 0.0)  # short receives positive funding rate
        self.assertAlmostEqual(res["funding_paid"], -2.0 * 50.0 * 0.0002, places=8)

    def test_metrics_flag_drawdown_and_hold(self):
        base = ms_utc(2026, 12, 20, 0, 0)
        mk = lambda pnl, r, h=2.0, i=0: {
            "net_pnl": pnl, "gross_pnl": pnl + 1.0, "fees_paid": 1.0, "funding_paid": 0.0,
            "r_multiple": r, "hold_hours": h, "close_ts_ms": base + i * 3600_000,
        }
        m0 = ps.compute_sleeve_metrics([], equity_ref=100.0)
        self.assertEqual(m0["flag"], "insufficient sample")
        self.assertIsNone(m0["win_rate"])
        rows = [mk(2.0, 1.0, i=i) for i in range(20)] + [mk(-1.0, -0.5, i=i + 20) for i in range(9)]
        m29 = ps.compute_sleeve_metrics(rows, equity_ref=100.0)
        self.assertTrue(m29["insufficient_sample"])
        rows.append(mk(-1.0, -0.5, i=29))
        m30 = ps.compute_sleeve_metrics(rows, equity_ref=100.0)
        self.assertFalse(m30["insufficient_sample"])
        self.assertEqual(m30["flag"], "ok")
        self.assertAlmostEqual(m30["win_rate"], 20 / 30, places=4)
        exp_net = 20 * 2.0 - 10 * 1.0
        self.assertAlmostEqual(m30["net_pnl"], exp_net, places=4)
        self.assertAlmostEqual(m30["expectancy_usd"], exp_net / 30, places=4)
        self.assertAlmostEqual(m30["expectancy_r"], (20 * 1.0 - 10 * 0.5) / 30, places=4)
        # Cumulative peaks at +40 then falls 10 to +30 -> max DD = 10
        self.assertAlmostEqual(m30["max_drawdown_usd"], 10.0, places=6)
        self.assertEqual(m30["avg_hold_hours"], 2.0)

    def test_daily_sharpe_and_drawdown_helpers(self):
        self.assertAlmostEqual(ps.max_drawdown_usd([5, 5, -12, 3, -2]), 12.0)
        self.assertIsNone(ps.daily_sharpe([1.0], 100.0))
        self.assertIsNone(ps.daily_sharpe([1.0, 1.0], 100.0))  # zero variance

    def test_initial_risk_rejects_ratcheted_sl(self):
        # BUY entry 100, SL ratcheted to 102 -> use fallback 1.2% of 1000 = 12
        self.assertAlmostEqual(ps.initial_risk_usd(100.0, 102.0, "BUY", 1000.0, 0.012), 12.0)
        self.assertAlmostEqual(ps.initial_risk_usd(100.0, 98.0, "BUY", 1000.0, 0.012), 20.0)


class TestMarketDataFetchAndCache(unittest.TestCase):
    def test_hl_1m_and_binance_fallback_and_offline_cache(self):
        with tempfile.TemporaryDirectory() as td:
            base = ms_utc(2026, 12, 20, 0, 0)
            calls = {"post": 0, "get": 0}

            def fake_post(url, payload, timeout=15):
                calls["post"] += 1
                self.assertEqual(url, ps.MAINNET_INFO_URL)
                self.assertEqual(payload["type"], "candleSnapshot")
                st = payload["req"]["startTime"]
                # HL only retains last 2 minutes of requested window (simulate retention cutoff)
                cut = base + 24 * 3600_000 - 2 * 60_000
                rows = []
                t = max(st, cut)
                end = payload["req"]["endTime"]
                while t <= end:
                    rows.append({"t": t, "o": "50000.5"})
                    t += 60_000
                return rows

            def fake_get(url, timeout=15):
                calls["get"] += 1
                self.assertIn("fapi.binance.com", url)
                qs = dict(x.split("=") for x in url.split("?")[1].split("&"))
                st, end = int(qs["startTime"]), int(qs["endTime"])
                rows = []
                t = st
                while t <= end and len(rows) < 1500:
                    rows.append([t, "49999.25"])
                    t += 60_000
                return rows

            md = ps.MainnetMarketData(cache_dir=td, post_json=fake_post, get_json=fake_get, sleep_s=0)
            md.price_map_for_range(["BTC"], base, base + 2 * 60_000)
            self.assertAlmostEqual(md.ref_price("BTC", base + 30_000), 49999.25)  # Binance fallback
            end_hl = base + 24 * 3600_000 - 60_000
            md.price_map_for_range(["BTC"], end_hl, end_hl)
            self.assertAlmostEqual(md.ref_price("BTC", end_hl), 50000.5)  # HL native 1m

            # Second client offline must serve both from disk cache with zero HTTP calls
            md2 = ps.MainnetMarketData(cache_dir=td, offline=True)
            md2.price_map_for_range(["BTC"], base, end_hl)
            self.assertAlmostEqual(md2.ref_price("BTC", base + 30_000), 49999.25)
            self.assertAlmostEqual(md2.ref_price("BTC", end_hl), 50000.5)

    def test_funding_pagination_at_500_rows(self):
        with tempfile.TemporaryDirectory() as td:
            t0 = ms_utc(2026, 11, 1, 0, 0)
            seen_starts = []

            def fake_post(url, payload, timeout=15):
                st = payload["startTime"]
                seen_starts.append(st)
                end = payload["endTime"]
                out = []
                t = (st // 3600_000) * 3600_000
                while t <= end and len(out) < 500:
                    if t >= st:
                        out.append({"time": t + 4, "fundingRate": "0.00001"})
                    t += 3600_000
                return out

            md = ps.MainnetMarketData(cache_dir=td, post_json=fake_post, sleep_s=0)
            evs = md.funding_events("BTC", t0, t0 + 520 * 3600_000)
            self.assertGreater(len(evs), 500)
            self.assertEqual(len({t for t, _ in evs}), len(evs))
            self.assertTrue(len(seen_starts) >= 2)


class TestSleeveBuildersAndReport(unittest.TestCase):
    def setUp(self):
        self.conn = make_mem_conn()
        self.t0 = ms_utc(2026, 12, 26, 0, 0)

    def tearDown(self):
        self.conn.close()

    def test_testnet_sleeves_raw_vs_restated_and_zero_trade_mandates(self):
        conn = self.conn
        close_ms = self.t0 + 2 * 3600_000
        conn.execute(
            "INSERT INTO hl_testnet_trades (coin, side, size, entry_price, sl_price, open_ts_ms, status, closed_at, exit_price, pnl, strategy) "
            "VALUES (?,?,?,?,?,?, 'CLOSED', ?,?,?,?)",
            ("BTC", "BUY", 0.01, 50000.0, 49500.0, self.t0, iso_from_ms(close_ms), 50500.0, 4.5, "BTC Mandate A"),
        )
        conn.commit()
        hl_cfg = {
            "virtual_capital_usd": 80.0,
            "mandates": {
                "BTC": {"label": "BTC Mandate A", "kind": "donchian", "stop": {"mode": "fixed", "bps": 100}},
                "ETH": {"label": "ETH Mandate B", "kind": "ema_cross", "stop": {"mode": "fixed", "bps": 120}},
            },
        }
        raw_fills = [
            {"coin": "BTC", "time": self.t0 + 100, "side": "B", "sz": "0.01", "px": "50000", "fee": "0.225", "closedPnl": "0", "crossed": False, "tid": 1},
            {"coin": "BTC", "time": close_ms - 100, "side": "A", "sz": "0.01", "px": "50500", "fee": "0.22725", "closedPnl": "5.0", "crossed": True, "tid": 2},
        ]
        hl_1m = {
            "BTC": {self.t0 // 60_000 * 60_000: 49900.0, (close_ms - 100) // 60_000 * 60_000: 50400.0}
        }

        class FakeMD:
            def price_map_for_range(self, coins, s, e):
                return None

            def ref_price(self, c, ts):
                return hl_1m[c].get(ts // 60_000 * 60_000)

            def funding_events(self, c, s, e):
                return [(close_ms - 3600_000, 0.0001)]

        out = ps.build_testnet_sleeves(conn, conn.execute("SELECT * FROM hl_testnet_trades WHERE status='CLOSED'").fetchall(),
                                       [], raw_fills, FakeMD(), hl_cfg)
        self.assertEqual(len(out), 2)
        btc = next(s for s in out if s["coin"] == "BTC")
        eth = next(s for s in out if s["coin"] == "ETH")
        self.assertEqual(eth["trade_count"], 0)
        self.assertEqual(eth["flag"], "insufficient sample")
        self.assertAlmostEqual(btc["raw_testnet_net_pnl"], 4.5, places=4)
        self.assertEqual(btc["fill_matched_trades"], 1)
        # Restated entry ref 49900 maker, exit ref 50400 taker; not raw 50000 -> 50500
        buy_px = 49900.0
        sell_px = 50400.0 * (1 - 0.00015)
        exp_gross = (sell_px - buy_px) * 0.01
        exp_fees = buy_px * 0.01 * 0.00015 + sell_px * 0.01 * 0.00045
        self.assertAlmostEqual(btc["gross_pnl"], round(exp_gross, 4), places=3)
        self.assertAlmostEqual(btc["fees_paid"], round(exp_fees, 4), places=3)
        self.assertAlmostEqual(btc["funding_paid"], 0.01 * buy_px * 0.0001, places=3)

    def test_shadow_and_paper_sleeves(self):
        conn = self.conn
        close_ms = self.t0 + 3600_000
        conn.execute(
            "INSERT INTO hl_shadow_positions (sleeve, coin, status, size, entry_price, risk_usd, open_ts_ms, closed_at, upnl, fees, funding_paid, pnl) "
            "VALUES ('retired_s', 'BTC', 'CLOSED', 0.01, 50000, 1.0, ?, ?, 2.0, 0.4, 0.1, 1.5)",
            (self.t0, iso_from_ms(close_ms)),
        )
        conn.execute("INSERT INTO hl_shadow_pending (sleeve, status) VALUES ('retired_s', 'FILLED'), ('retired_s', 'CANCELLED')")
        conn.execute(
            "INSERT INTO venue_paper_closed (venue, coin, side, size, entry_price, exit_price, pnl, reason, open_ts_ms, close_ts_ms) "
            "VALUES ('dydx', 'ETH', 'BUY', 0.1, 3000.0, 3060.0, 5.4, 'take_profit', ?, ?)",
            (self.t0, close_ms),
        )
        conn.commit()
        sh = ps.build_shadow_sleeves(conn, {"shadow_sleeves": [{"id": "new_zero", "kind": "ema_cross", "virtual_capital_usd": 120.0}]})
        ids = {s["sleeve_id"]: s for s in sh}
        self.assertIn("retired_s", ids)
        self.assertIn("new_zero", ids)
        self.assertEqual(ids["retired_s"]["net_pnl"], 1.5)
        self.assertAlmostEqual(ids["retired_s"]["fees_paid"], 0.4)
        self.assertAlmostEqual(ids["retired_s"]["funding_paid"], 0.1)
        self.assertAlmostEqual(ids["retired_s"]["maker_fill_rate"], 0.5)

        full_cfg = {"perp_venues": {"dydx": {"taker_fee_bps": 5.0, "maker_fee_bps": 2.0, "risk_usd": 1.5}}}
        vp = ps.build_paper_sleeves(conn, full_cfg)
        self.assertEqual(len(vp), 1)
        _, exp_fee = trade_pnl("BUY", 0.1, 3000.0, 3060.0, 2.0)  # TP uses maker fee
        self.assertAlmostEqual(vp[0]["fees_paid"], round(exp_fee, 4), places=3)
        self.assertEqual(vp[0]["flag"], "insufficient sample")

    def test_full_report_and_files(self):
        with tempfile.TemporaryDirectory() as td:
            rep = ps.build_scorecard(conn=self.conn, offline=True, fills_raw=[], md=ps.MainnetMarketData(cache_dir=td, offline=True),
                                     full_cfg={"hyperliquid_testnet": {"mandates": {}, "shadow_sleeves": []}, "perp_venues": {}})
            jp, mp = ps.write_scorecard_reports(rep, reports_dir=td)
            loaded = json.loads(Path(jp).read_text())
            self.assertIn("sleeves", loaded)
            md_text = Path(mp).read_text()
            self.assertIn("insufficient sample", md_text)
            self.assertIn("Restated net $", md_text)
            self.assertIn("Paper DEX", md_text)


if __name__ == "__main__":
    unittest.main()
