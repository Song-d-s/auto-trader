import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from autotrader import hl_funding_p90 as p90
from autotrader import hl_shadow_lab as lab
from autotrader import perp_scorecard as ps
from autotrader import storage, venue_paper as vp
from autotrader.hl_frozen_oos import LOCKED_SPECS
from autotrader.venues.dydx import DydxAdapter

NOW_MS = 1_800_000_000_000
HOUR = 3_600_000


def _mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
    CREATE TABLE signal_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL, module TEXT NOT NULL, ref TEXT, action TEXT, reason TEXT, detail TEXT
    );
    """)
    vp.ensure_tables(conn)
    return conn


def _flat_candles(n=140, base=100.0, close_t_last=NOW_MS):
    span = 15 * 60_000
    start = close_t_last - n * span
    t = [start + i * span for i in range(n)]
    return {
        "t": t,
        "o": [base] * n,
        "h": [base + 1.0] * n,
        "l": [base - 1.0] * n,
        "c": [base] * n,
        "v": [10.0] * n,
        "close_t": [x + span for x in t],
    }


class FakeAdapter:
    venue_id = "fake"
    display_name = "Fake"

    def __init__(self, mids=None, tf=None):
        self._mids = mids or {"BTC": 100.0}
        self._tf = tf or _flat_candles()

    def default_coins(self):
        return ["BTC"]

    def mids(self):
        return dict(self._mids)

    def candles(self, coin, tf_min, limit=300):
        return self._tf


def _cfg(taker=5.0, maker=2.0, slip=0.0):
    return {
        "perp_venues": {
            "fake": {
                "enabled": True,
                "coins": ["BTC"],
                "direction": "long",
                "signal": {"kind": "ema_state", "tf_min": 15, "params": {}},
                "taker_fee_bps": taker,
                "maker_fee_bps": maker,
                "slip_bps": slip,
                "leverage": 3.0,
                "risk_usd": 1.5,
                "max_positions": 2,
                "cooldown_min": 0,
                "virtual_capital_usd": 1000.0,
            }
        }
    }


def _sig_up():
    return ([1] * 140, [1.0] * 140)


class TestPaperFeeFundingAndEntry(unittest.TestCase):
    def setUp(self):
        vp._FUND_FETCH_TS.clear()

    def test_tp_fee_taker_entry_maker_exit_no_double_maker(self):
        # entry 100, exit 102, size 2: taker 5 bps on entry (0.10) + maker 2 bps on exit (0.0408)
        pnl, fees = vp.trade_pnl("BUY", 2.0, 100.0, 102.0, 5.0, 2.0)
        expected_fees = 100.0 * 2.0 * 0.0005 + 102.0 * 2.0 * 0.0002
        self.assertAlmostEqual(fees, expected_fees, places=6)
        self.assertAlmostEqual(pnl, 4.0 - expected_fees, places=6)
        # SL: taker on both legs
        pnl_sl, fees_sl = vp.trade_pnl("BUY", 2.0, 100.0, 98.0, 5.0, 5.0)
        self.assertAlmostEqual(fees_sl, (100.0 * 5.0 + 98.0 * 5.0) * 2.0 / 10000.0, places=6)
        # Legacy single-rate path unchanged
        _, fees_leg = vp.trade_pnl("BUY", 2.0, 100.0, 102.0, 2.0)
        self.assertAlmostEqual(fees_leg, (100.0 + 102.0) * 2.0 * 0.0002 * 0.5, places=6)

    def test_tp_close_stores_exact_fees_and_funding_in_closed_pnl(self):
        conn = _mem_conn()
        adapter = FakeAdapter(mids={"BTC": 130.0})
        cfg = _cfg(taker=5.0, maker=2.0, slip=0.0)
        # Manual open: entry 100, size 2, SL 95, TP 102
        conn.execute(
            "INSERT INTO venue_paper_positions(venue, coin, side, size, entry_price, sl_price, tp_price, leverage, margin_usd, risk_usd, open_ts_ms, mandate, funding_paid, last_funding_ts_ms) "
            "VALUES('fake','BTC','BUY',2.0,100.0,95.0,102.0,3.0,66.67,10.0,?, 't', 1.25, ?)",
            (NOW_MS - HOUR, NOW_MS - HOUR),
        )
        conn.commit()
        # Price at TP 102, funding event +0.0001 at NOW_MS-30m: BUY pays +1e-4 * 2 * 100 = 0.02 more (total 1.27)
        fund_fetcher = lambda coin, s, e: [(NOW_MS - 1_800_000, 0.0001)]
        with mock.patch.object(vp, "compute_signal_series", return_value=_sig_up()):
            res = vp.tick_venue_paper(conn, "fake", full_cfg=cfg, adapter=adapter, now_ms=NOW_MS, funding_fetcher=fund_fetcher)
        self.assertEqual(res["closed"], 1)
        row = conn.execute("SELECT * FROM venue_paper_closed").fetchone()
        self.assertEqual(row["reason"], "take_profit")
        exp_fees = 100.0 * 2.0 * 0.0005 + 102.0 * 2.0 * 0.0002
        self.assertAlmostEqual(row["fees_paid"], exp_fees, places=6)
        self.assertAlmostEqual(row["funding_paid"], 1.25 + 0.02, places=6)
        # gross = (102-100)*2 = 4; net = 4 - fees - funding
        self.assertAlmostEqual(row["pnl"], 4.0 - exp_fees - 1.27, places=5)

    def test_funding_long_pays_short_receives_idempotent_and_pause_safe(self):
        for side, exp_sign in (("BUY", 1.0), ("SELL", -1.0)):
            vp._FUND_FETCH_TS.clear()
            conn = _mem_conn()
            adapter = FakeAdapter(mids={"BTC": 100.0})
            cfg = _cfg()
            cfg["perp_venues"]["fake"]["direction"] = "both"
            # pause venue so no entries happen; open positions still accrue funding
            conn.execute("INSERT INTO kv(k, v) VALUES('vp_running_fake', '0')")
            conn.execute(
                "INSERT INTO venue_paper_positions(venue, coin, side, size, entry_price, sl_price, tp_price, leverage, margin_usd, risk_usd, open_ts_ms, mandate, funding_paid, last_funding_ts_ms) "
                "VALUES('fake','BTC',?,1.0,100.0,?, ?,3.0,33.33,3.0,?, 't', 0, ?)",
                (side, 90.0 if side == "BUY" else 110.0, 110.0 if side == "BUY" else 90.0, NOW_MS - 2 * HOUR, NOW_MS - 2 * HOUR),
            )
            conn.commit()
            evs = [(NOW_MS - HOUR, 0.001)]  # +0.1% -> $0.10 on $100 notional
            calls = []

            def fetcher(coin, s, e):
                calls.append((s, e))
                return evs

            with mock.patch.object(vp, "compute_signal_series", return_value=_sig_up()):
                vp.tick_venue_paper(conn, "fake", full_cfg=cfg, adapter=adapter, now_ms=NOW_MS, funding_fetcher=fetcher)
                vp.tick_venue_paper(conn, "fake", full_cfg=cfg, adapter=adapter, now_ms=NOW_MS, funding_fetcher=fetcher)
            r = conn.execute("SELECT funding_paid, last_funding_ts_ms FROM venue_paper_positions").fetchone()
            self.assertAlmostEqual(r["funding_paid"], exp_sign * 0.1, places=6)
            self.assertEqual(r["last_funding_ts_ms"], NOW_MS)
            self.assertEqual(len(calls), 1)  # idempotent second tick, no re-fetch within throttle

    def test_funding_fetch_failure_does_not_advance_cursor(self):
        vp._FUND_FETCH_TS.clear()
        conn = _mem_conn()
        adapter = FakeAdapter(mids={"BTC": 100.0})
        conn.execute("INSERT INTO kv(k, v) VALUES('vp_running_fake', '0')")
        conn.execute(
            "INSERT INTO venue_paper_positions(venue, coin, side, size, entry_price, sl_price, tp_price, leverage, margin_usd, risk_usd, open_ts_ms, mandate, funding_paid, last_funding_ts_ms) "
            "VALUES('fake','BTC','BUY',1.0,100.0,90.0,110.0,3.0,33.33,3.0,?, 't', 0, ?)",
            (NOW_MS - 2 * HOUR, NOW_MS - 2 * HOUR),
        )
        conn.commit()

        def boom(coin, s, e):
            raise RuntimeError("network down")

        with mock.patch.object(vp, "compute_signal_series", return_value=_sig_up()):
            vp.tick_venue_paper(conn, "fake", full_cfg=_cfg(), adapter=adapter, now_ms=NOW_MS, funding_fetcher=boom)
        r = conn.execute("SELECT funding_paid, last_funding_ts_ms FROM venue_paper_positions").fetchone()
        self.assertEqual(r["funding_paid"], 0.0)
        self.assertEqual(r["last_funding_ts_ms"], NOW_MS - 2 * HOUR)

    def test_entry_freshness_window_and_per_bar_dedup(self):
        vp._FUND_FETCH_TS.clear()
        adapter = FakeAdapter(mids={"BTC": 100.0}, tf=_flat_candles(close_t_last=NOW_MS))
        with mock.patch.object(vp, "compute_signal_series", return_value=_sig_up()):
            # Mid-bar (5 min after close): no entry
            c1 = _mem_conn()
            vp.tick_venue_paper(c1, "fake", full_cfg=_cfg(), adapter=adapter, now_ms=NOW_MS + 5 * 60_000, funding_fetcher=lambda *a: [])
            self.assertEqual(c1.execute("SELECT COUNT(*) FROM venue_paper_positions").fetchone()[0], 0)

            # 30s after close: entry allowed
            c2 = _mem_conn()
            vp.tick_venue_paper(c2, "fake", full_cfg=_cfg(), adapter=adapter, now_ms=NOW_MS + 30_000, funding_fetcher=lambda *a: [])
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM venue_paper_positions").fetchone()[0], 1)
            # Force close externally, same bar signal must NOT re-enter (vp_lastsig dedup)
            c2.execute("DELETE FROM venue_paper_positions")
            c2.commit()
            vp.tick_venue_paper(c2, "fake", full_cfg=_cfg(), adapter=adapter, now_ms=NOW_MS + 45_000, funding_fetcher=lambda *a: [])
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM venue_paper_positions").fetchone()[0], 0)

    def test_dydx_book_mids_uses_orderbook_not_oracle_price(self):
        a = DydxAdapter()
        a._markets_cache = {"BTC": "BTC-USD"}
        a._markets_ts = 10**12
        payload = {"bids": [{"price": "49900"}], "asks": [{"price": "50100"}]}
        with mock.patch.object(a, "_get_json", return_value=payload) as g, \
             mock.patch("autotrader.venues.base.time.time", return_value=10**12):
            bm = a.book_mids(["BTC"])
            self.assertAlmostEqual(bm["BTC"], 50000.0)
            self.assertIn("orderbooks/perpetualMarket/BTC-USD", g.call_args[0][0])
            marks, err = vp._marks_safe(a, [], extra_coins=["BTC"])
            self.assertIsNone(err)
            self.assertAlmostEqual(marks["BTC"], 50000.0)

    def test_strategy_configs_untouched_in_config_json(self):
        root = Path(__file__).resolve().parent.parent
        cfg_path = root / "config.json"
        if not cfg_path.exists():
            cfg_path = root / "config.example.json"
        raw = json.loads(cfg_path.read_text())
        # Signal configs of paper venues still original (we only changed execution model code)
        for vid, vc in (raw.get("perp_venues") or {}).items():
            self.assertNotIn("entry_window_ms", vc)


class TestLockedShadowAndFundingP90(unittest.TestCase):
    def test_locked_btc_ema4h_in_shadow_only_matches_frozen_spec(self):
        cfg = {"mandates": {"BTC": {"label": "m"}}}
        sleeves = {s["id"]: s for s in lab.all_shadow_sleeves(cfg)}
        self.assertIn("locked_btc_ema_4h", sleeves)
        s = sleeves["locked_btc_ema_4h"]
        frozen = next(x for x in LOCKED_SPECS if x["label"] == "ema_state 4h")
        self.assertEqual(s["params"], frozen["params"])
        self.assertEqual(s["stop"], frozen["stop"])
        self.assertEqual(s["tp_rr"], frozen["tp_rr"])
        self.assertEqual(s["direction"], frozen["direction"])
        self.assertEqual(s["coins"], ["BTC"])
        self.assertEqual(s["tf_min"], 240)
        self.assertEqual(s["entry_mode"], "taker")
        self.assertFalse(s["maker_tp"])
        self.assertFalse(s["exit_flip"])
        self.assertTrue(s["enabled"])
        self.assertNotIn("locked_btc_ema_4h", lab.DISABLED_SHADOW_SLEEVE_IDS)
        self.assertNotIn("locked_btc_ema_4h", cfg["mandates"])

    def test_funding_p90_tracking_window_and_summary(self):
        conn = _mem_conn()
        conn.execute(
            "CREATE TABLE hl_shadow_positions ("
            "id INTEGER PRIMARY KEY, sleeve TEXT, coin TEXT, side TEXT, size REAL, entry_price REAL, "
            "risk_usd REAL, fees REAL, funding_paid REAL, upnl REAL, pnl REAL, status TEXT, open_ts_ms INTEGER, close_ts_ms INTEGER, closed_at TEXT)"
        )
        start, end = p90.ensure_funding_p90_tracking_window(conn)
        self.assertEqual(end - start, 14 * 86_400_000)
        start2, end2 = p90.ensure_funding_p90_tracking_window(conn)
        self.assertEqual((start2, end2), (start, end))

        def iso(ms):
            return datetime.fromtimestamp(ms / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")

        # Closed 1: short BTC, size 0.01, entry 50000 -> notional 500, open start-1h, close start+1h
        # funding event at open+30m: rate +0.001 -> short receives 0.5 (collected 0.5, paid 0)
        # Closed 2: short ETH, size 1.0, entry 3000 -> notional 3000, open start+1h, close start+2h
        # funding event at open+30m: rate +0.001 -> short receives 3.0
        # funding event at open+45m: rate -0.0005 -> short pays 1.5
        rows = [
            {"sleeve": "funding_p90_short", "coin": "BTC", "side": "SELL", "size": 0.01, "entry_price": 50000.0,
             "risk_usd": 10.0, "fees": 0.2, "funding_paid": -0.5, "upnl": 0.0, "pnl": 9.8, "status": "CLOSED",
             "open_ts_ms": start - 3_600_000, "close_ts_ms": start + 3_600_000, "closed_at": iso(start + 3_600_000)},
            {"sleeve": "funding_p90_short", "coin": "ETH", "side": "SELL", "size": 1.0, "entry_price": 3000.0,
             "risk_usd": 10.0, "fees": 0.4, "funding_paid": -1.5, "upnl": 0.0, "pnl": -2.0, "status": "CLOSED",
             "open_ts_ms": start + 3_600_000, "close_ts_ms": start + 2 * 3_600_000, "closed_at": iso(start + 2 * 3_600_000)},
            # outside window -> excluded
            {"sleeve": "funding_p90_short", "coin": "SOL", "side": "SELL", "size": 1.0, "entry_price": 100.0,
             "risk_usd": 10.0, "fees": 0.1, "funding_paid": 0.0, "upnl": 0.0, "pnl": 50.0, "status": "CLOSED",
             "open_ts_ms": start - 5 * 3_600_000, "close_ts_ms": start - 3_600_000, "closed_at": iso(start - 3_600_000)},
        ]
        for r in rows:
            conn.execute(
                "INSERT INTO hl_shadow_positions(sleeve,coin,side,size,entry_price,risk_usd,fees,funding_paid,upnl,pnl,status,open_ts_ms,close_ts_ms,closed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                tuple(r[k] for k in ("sleeve", "coin", "side", "size", "entry_price", "risk_usd", "fees", "funding_paid", "upnl", "pnl", "status", "open_ts_ms", "close_ts_ms", "closed_at")),
            )
        conn.execute(
            "INSERT INTO hl_shadow_positions(sleeve,coin,side,size,entry_price,risk_usd,fees,funding_paid,upnl,pnl,status,open_ts_ms,close_ts_ms,closed_at) "
            "VALUES('funding_p90_short','BTC','SELL',0.01,50000,10,0,0.3,2.0,0,'OPEN',?,NULL,NULL)",
            (start + 2 * 3_600_000,),
        )
        conn.commit()

        ev_map = {
            "BTC": [(start - 1_800_000, 0.001)],
            "ETH": [(start + 5_400_000, 0.001), (start + 4_500_000, -0.0005)],
        }
        rep = p90.funding_p90_report(conn, start_ms=start, end_ms=end, now_ms=start + 5 * 86_400_000,
                                     funding_fetcher=lambda coin, s, e: ev_map.get(coin, []))
        self.assertFalse(rep["is_complete"])
        self.assertEqual(rep["trade_count"], 2)
        self.assertAlmostEqual(rep["net_usd"], 7.8, places=4)
        self.assertAlmostEqual(rep["expectancy_usd"], 3.9, places=4)
        self.assertAlmostEqual(rep["fees_paid_usd"], 0.6, places=4)
        self.assertAlmostEqual(rep["funding_collected_usd"], 3.5, places=4)
        self.assertAlmostEqual(rep["funding_paid_usd"], 1.5, places=4)
        self.assertAlmostEqual(rep["funding_net_paid_usd"], -2.0, places=4)
        self.assertEqual(rep["open_count_in_window"], 1)
        self.assertAlmostEqual(rep["open_funding_net_paid_usd"], 0.3, places=4)


class TestWeeklySystemLine(unittest.TestCase):
    def test_weekly_summary_pure_and_scorecard_md_line(self):
        tn = [{"id": "m1", "net_7d_usd": -2.5, "trades_7d": 4}, {"id": "m2", "net_7d_usd": 1.0, "trades_7d": 2}]
        sh = [{"id": "s1", "net_7d_usd": 3.25, "trades_7d": 10}, {"id": "s2", "net_7d_usd": 0.0, "trades_7d": 0}]
        ws = ps.weekly_system_summary(tn, sh, now_ms=NOW_MS)
        self.assertAlmostEqual(ws["total_net_usd"], 1.75, places=4)
        self.assertAlmostEqual(ws["live_testnet_net_usd"], -1.5, places=4)
        self.assertAlmostEqual(ws["shadow_net_usd"], 3.25, places=4)
        self.assertEqual(ws["total_trades"], 16)
        self.assertEqual(ws["sleeves_with_trades"], 3)

        report = {
            "date": "2026-12-30",
            "generated_at": "2026-12-30T00:00:00Z",
            "min_sample_trades": 30,
            "weekly_system": ws,
            "ab_comparisons": [],
            "sleeves": [],
            "by_group": {ps.TESTNET_GROUP: [], ps.SHADOW_GROUP: [], ps.PAPER_GROUP: []},
        }
        md = ps.render_scorecard_md(report)
        self.assertEqual(md.count("**Weekly system (last 7d):**"), 1)
        self.assertIn("total net **+$1.75**", md)

    def test_build_paper_sleeves_handles_stored_and_legacy_rows(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        venue_paper_ensure = vp.ensure_tables
        venue_paper_ensure(conn)
        # New row: exact fees 0.5, funding 0.25, net pnl 1.25 (gross 2.0)
        conn.execute(
            "INSERT INTO venue_paper_closed(venue,coin,side,size,entry_price,exit_price,pnl,reason,open_ts_ms,close_ts_ms,fees_paid,funding_paid) "
            "VALUES('dydx','BTC','BUY',1,100,102,1.25,'take_profit',?,? ,0.5,0.25)",
            (NOW_MS - 7200_000, NOW_MS - 3600_000),
        )
        # Legacy row: fees_paid NULL
        conn.execute(
            "INSERT INTO venue_paper_closed(venue,coin,side,size,entry_price,exit_price,pnl,reason,open_ts_ms,close_ts_ms) "
            "VALUES('dydx','ETH','BUY',1,100,103,2.5,'take_profit',?,?)",
            (NOW_MS - 7200_000, NOW_MS - 1800_000),
        )
        conn.commit()
        cfg = {"perp_venues": {"dydx": {"risk_usd": 1.5, "virtual_capital_usd": 1000.0, "taker_fee_bps": 5.0, "maker_fee_bps": 2.0}}}
        out = ps.build_paper_sleeves(conn, cfg, now_ms=NOW_MS)
        self.assertEqual(len(out), 1)
        s = out[0]
        self.assertEqual(s["trade_count"], 2)
        self.assertAlmostEqual(s["net_pnl"], 3.75, places=4)
        self.assertAlmostEqual(s["fees_paid"], 0.5 + (100 + 103) * 0.0002 * 0.5, places=4)
        self.assertAlmostEqual(s["funding_paid"], 0.25, places=4)
        self.assertEqual(s["trades_7d"], 2)


class TestDisabledPaperVenuesAndCli(unittest.TestCase):
    def test_disabled_flat_venue_skips_all_market_and_funding_fetches(self):
        conn = _mem_conn()
        adapter = mock.Mock()
        adapter.default_coins.return_value = ["BTC"]
        adapter.mids.side_effect = AssertionError("mids() must not be fetched when disabled and flat")
        cfg = _cfg()
        cfg["perp_venues"]["fake"]["enabled"] = False
        res = vp.tick_venue_paper(conn, "fake", full_cfg=cfg, adapter=adapter, now_ms=NOW_MS,
                                  funding_fetcher=lambda *a: (_ for _ in ()).throw(AssertionError("funding fetched")))
        self.assertFalse(res["enabled"])
        self.assertFalse(res["running"])
        adapter.mids.assert_not_called()

    def test_disabled_venue_with_open_positions_still_protects_them(self):
        conn = _mem_conn()
        adapter = FakeAdapter(mids={"BTC": 80.0})
        conn.execute(
            "INSERT INTO venue_paper_positions(venue, coin, side, size, entry_price, sl_price, tp_price, leverage, margin_usd, risk_usd, open_ts_ms, mandate, funding_paid, last_funding_ts_ms) "
            "VALUES('fake','BTC','BUY',1.0,100.0,90.0,110.0,3.0,33.33,3.0,?, 't', 0, ?)",
            (NOW_MS - HOUR, NOW_MS - HOUR),
        )
        conn.commit()
        cfg = _cfg()
        cfg["perp_venues"]["fake"]["enabled"] = False
        with mock.patch.object(vp, "compute_signal_series", return_value=_sig_up()):
            res = vp.tick_venue_paper(conn, "fake", full_cfg=cfg, adapter=adapter, now_ms=NOW_MS,
                                      funding_fetcher=lambda *a: [])
        self.assertEqual(res["closed"], 1)  # SL still closes open risk even when disabled

    def test_cli_main_no_local_import_shadowing(self):
        from autotrader import __main__ as cli
        fake_conn = mock.Mock()
        with mock.patch.object(cli.storage, "connect", return_value=fake_conn), \
             mock.patch("autotrader.hl_funding_p90.funding_p90_report", return_value={
                 "window_start_iso": "s", "window_end_iso": "e", "is_complete": False,
                 "trade_count": 0, "net_usd": 0.0, "expectancy_usd": None, "expectancy_r": None,
                 "fees_paid_usd": 0.0, "funding_collected_usd": 0.0, "funding_paid_usd": 0.0,
                 "funding_net_paid_usd": 0.0, "open_count_in_window": 0, "open_upnl_usd": 0.0,
             }), \
             mock.patch("autotrader.hl_funding_p90.default_public_funding_fetcher"), \
             mock.patch("autotrader.venue_paper.perform_venue_action", return_value={"ok": True}) as pa:
            import contextlib, io
            with mock.patch.object(Path, "write_text", return_value=10), \
                 mock.patch.object(Path, "mkdir", return_value=None), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc1 = cli.main(["funding-p90-report"])
                rc2 = cli.main(["venue-paper-action", "dydx", "toggle-off"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        pa.assert_called_once()
        fake_conn.close.assert_called()


if __name__ == "__main__":
    unittest.main()
