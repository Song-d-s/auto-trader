import tempfile
import unittest
from pathlib import Path

from autotrader import hl_shadow_lab as lab
from autotrader import perp_scorecard as ps
from tests.test_perp_scorecard import iso_from_ms, make_mem_conn, ms_utc


HL_CFG_TS = {
    "virtual_capital_usd": 80.0,
    "mandates": {
        "BTC": {"label": "BTC Plain", "kind": "donchian", "tf_min": 15, "params": {"lookback": 20},
                "stop": {"mode": "fixed", "bps": 200}, "tp_rr": 2.0},
        "AVAX": {
            "label": "AVAX Taste & Scale", "kind": "donchian", "tf_min": 15, "params": {"lookback": 20},
            "stop": {"mode": "fixed", "bps": 250}, "tp_rr": 2.0, "exit_flip": False, "direction": "both",
            "leverage": 5, "risk_usd": 1.4, "max_margin_usd": 24.0, "entry_mode": "taker", "maker_tp": True,
            "cooldown_min": 150,
            "pyramid": {"starter_frac": 0.5, "add_r": [0.6, 1.4], "add_mult": [1.0, 0.7], "max_adds": 2},
        },
        "ETH": {
            "label": "ETH Pyramid Off", "kind": "ema_cross", "tf_min": 15, "params": {"fast": 9, "slow": 21},
            "stop": {"mode": "fixed", "bps": 120}, "pyramid": {"enabled": False, "add_r": [0.5]},
        },
    },
}


class TestPyramidABSleeves(unittest.TestCase):
    def test_no_add_sleeves_only_for_enabled_taste_and_scale(self):
        out = lab.no_add_ab_sleeves(HL_CFG_TS)
        self.assertEqual(len(out), 1)
        sl = out[0]
        self.assertEqual(sl["id"], "ab_noadd_AVAX")
        self.assertEqual(sl["coins"], ["AVAX"])
        self.assertNotIn("pyramid", sl)
        self.assertEqual(sl["kind"], "donchian")
        self.assertEqual(sl["params"], {"lookback": 20})
        self.assertEqual(sl["stop"], {"mode": "fixed", "bps": 250})
        self.assertEqual(sl["entry_mode"], "taker")
        self.assertEqual(sl["risk_usd"], 1.4)
        self.assertEqual(sl["max_positions"], 1)
        # _sleeve_coin_specs returns directional (coin, sl) specs, not mirror's all-mandate loop
        specs = lab._sleeve_coin_specs(HL_CFG_TS, sl)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0][0], "AVAX")
        self.assertEqual(specs[0][1]["kind"], "donchian")

    def test_all_shadow_sleeves_includes_no_add_and_dedups(self):
        ids = [s["id"] for s in lab.all_shadow_sleeves(HL_CFG_TS)]
        self.assertIn("ab_noadd_AVAX", ids)
        self.assertIn("funding_p90_short", ids)
        self.assertEqual(len(ids), len(set(ids)))
        overridden = lab.all_shadow_sleeves({"shadow_sleeves": [{"id": "ab_noadd_AVAX", "label": "custom override", "coins": ["AVAX"]}], "mandates": HL_CFG_TS["mandates"]})
        match = [s for s in overridden if s["id"] == "ab_noadd_AVAX"]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["label"], "custom override")


class TestPyramidABScorecard(unittest.TestCase):
    def test_build_ab_comparisons_diff_and_flags(self):
        tn = [
            {"id": "tn:AVAX Taste & Scale", "label": "AVAX Taste & Scale", "trade_count": 5,
             "expectancy_usd": 0.25, "insufficient_sample": True, "net_pnl": 1.25, "raw_testnet_net_pnl": 1.0,
             "raw_testnet": {"expectancy_usd": 0.2}},
        ]
        sh = [
            {"id": "sh:ab_noadd_AVAX", "sleeve_id": "ab_noadd_AVAX", "trade_count": 40,
             "expectancy_usd": 0.10, "insufficient_sample": False, "net_pnl": 4.0},
        ]
        ab = ps.build_ab_comparisons(tn, sh, HL_CFG_TS)
        self.assertEqual(len(ab), 1)
        row = ab[0]
        self.assertAlmostEqual(row["diff_usd"], 0.15)
        self.assertAlmostEqual(row["diff_raw_usd"], 0.10)
        self.assertEqual(row["flag"], "insufficient sample")
        # Both >= 30 -> ok
        tn2 = [dict(tn[0], trade_count=35, insufficient_sample=False)]
        ab2 = ps.build_ab_comparisons(tn2, sh, HL_CFG_TS)
        self.assertEqual(ab2[0]["flag"], "ok")
        self.assertFalse(ab2[0]["insufficient_sample"])

    def test_full_scorecard_includes_no_add_sleeve_and_ab_markdown(self):
        conn = make_mem_conn()
        try:
            # Seed one closed no-add shadow trade
            t0 = ms_utc(2026, 12, 28, 0, 0)
            conn.execute(
                "INSERT INTO hl_shadow_positions (sleeve, coin, status, size, entry_price, risk_usd, open_ts_ms, closed_at, upnl, fees, funding_paid, pnl) "
                "VALUES ('ab_noadd_AVAX', 'AVAX', 'CLOSED', 1.0, 30.0, 1.4, ?, ?, 2.0, 0.05, 0.01, 1.94)",
                (t0, iso_from_ms(t0 + 3600_000)),
            )
            conn.commit()
            with tempfile.TemporaryDirectory() as td:
                rep = ps.build_scorecard(
                    conn=conn, offline=True, fills_raw=[],
                    md=ps.MainnetMarketData(cache_dir=td, offline=True),
                    full_cfg={"hyperliquid_testnet": HL_CFG_TS, "perp_venues": {}},
                )
                self.assertIn("sh:ab_noadd_AVAX", {s["id"] for s in rep["sleeves"]})
                self.assertEqual(len(rep["ab_comparisons"]), 1)
                pair = rep["ab_comparisons"][0]
                self.assertAlmostEqual(pair["noadd_net_pnl"], 1.94, places=3)
                self.assertEqual(pair["noadd_trade_count"], 1)
                self.assertEqual(pair["flag"], "insufficient sample")
                md = ps.render_scorecard_md(rep)
                self.assertIn("Pyramiding A/B", md)
                self.assertIn("AVAX Taste & Scale vs no-add shadow", md)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
