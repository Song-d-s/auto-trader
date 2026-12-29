"""One-shot locked-spec evaluation on the previously frozen Nov 25 – Dec 25 window.

Authorized explicitly by the user on 2026-12-30: fix donchian 1h, ema_state 4h and
ema_state 15m at their pre-freeze walk-forward settings and run ONCE, then never retune.

Locked spec selection rule (derived only from pre-freeze fold selections, before seeing
frozen-window prices): most frequent fold-selected spec in htf_walkforward_2026-12-29.json,
ties broken by earliest fold -> donchian 1h spec 0 (5/6 folds), ema_state 4h spec 2 (tied
2 folds with spec 4, selected in folds 0-1 vs 3,5), ema_state 15m spec 0 (4/6 folds).

Bars before Nov 25 00:00 UTC are loaded ONLY as indicator warm-up; no signal event is
emitted with an entry minute outside [Nov 25 00:00 UTC, Dec 25 05:29 UTC).
"""
import bisect
import json
import pickle
from datetime import datetime, timezone
from pathlib import Path

from .backtest_hl import resample_1m_to_tf, run_portfolio_backtest
from .config import DATA_DIR
from .hl_htf_walkforward import (
    BACKTEST_COST_MODEL,
    COINS,
    DAY_MS,
    FREEZE_OOS_START_MS,
    HOUR_MS,
    VIRTUAL_CAPITAL_USD,
    build_signal_events_for_range,
    iso_ms,
    make_exit_cfg,
    make_port_cfg,
    merge_event_lists,
    oos_metrics_from_trades,
)
from .hl_portfolio import compute_signal_series, interval_for, tf_ms
from .perp_scorecard import REPORTS_DIR
from .util import utc_iso

FROZEN_OOS_END_MS = int(datetime(2026, 12, 25, 5, 29, tzinfo=timezone.utc).timestamp() * 1000)

LOCKED_SPECS = (
    {
        "label": "donchian 1h", "kind": "donchian", "tf_min": 60, "spec_index": 0,
        "params": {"lookback": 20}, "stop": {"mode": "fixed", "bps": 150}, "tp_rr": 2.0, "direction": "both",
    },
    {
        "label": "ema_state 4h", "kind": "ema_state", "tf_min": 240, "spec_index": 2,
        "params": {"fast": 12, "slow": 48}, "stop": {"mode": "fixed", "bps": 150}, "tp_rr": 2.0, "direction": "both",
    },
    {
        "label": "ema_state 15m", "kind": "ema_state", "tf_min": 15, "spec_index": 0,
        "params": {"fast": 9, "slow": 21}, "stop": {"mode": "fixed", "bps": 150}, "tp_rr": 2.0, "direction": "both",
    },
)


def load_frozen_dataset(cache_dir, end_ms=FROZEN_OOS_END_MS, coins=COINS):
    """Load 1m bars strictly < end_ms (pre-Nov-25 bars serve only as signal warm-up) and hourly funding."""
    cache_dir = Path(cache_dir)
    raw = {}
    for c in coins:
        with (cache_dir / f"binance_perp_1m_{c}.pkl").open("rb") as f:
            d = pickle.load(f)
        idx = [i for i, t in enumerate(d["t"]) if int(t) < int(end_ms)]
        raw[c] = {k: [d[k][i] for i in idx] for k in ("t", "o", "h", "l", "c", "v")}

    common_t = sorted(set.intersection(*(set(raw[c]["t"]) for c in coins)))
    if not common_t:
        raise RuntimeError("No overlapping 1m bars before frozen window end")
    if any(common_t[i + 1] - common_t[i] != 60_000 for i in range(len(common_t) - 1)):
        raise RuntimeError("1m timeline is not contiguous")

    with (cache_dir / "hl_main_funding_all.pkl").open("rb") as f:
        fmaps_raw = pickle.load(f)

    t0, t1 = common_t[0], common_t[-1]
    cd = {}
    for c in coins:
        imap = {t: i for i, t in enumerate(raw[c]["t"])}
        ix = [imap[t] for t in common_t]
        src = {}
        for k, v in fmaps_raw.get(c, {}).items():
            hk = (int(k) // HOUR_MS) * HOUR_MS
            if hk < int(end_ms):
                src[hk] = float(v)
        svals = sorted(src.values())
        if svals:
            n = len(svals)
            med = svals[n // 2] if n % 2 else 0.5 * (svals[n // 2 - 1] + svals[n // 2])
        else:
            med = 0.0000125
        fmap = {}
        h = (t0 // HOUR_MS + 1) * HOUR_MS
        while h <= t1 and h < int(end_ms):
            fmap[h] = src.get(h, med)
            h += HOUR_MS
        d = {k: [raw[c][k][i] for i in ix] for k in ("t", "o", "h", "l", "c", "v")}
        d["funding_map"] = fmap
        cd[c] = d

    tf_cache = {}
    for c in coins:
        for tf_min in (15, 60, 240):
            span = tf_ms(tf_min)
            tf = resample_1m_to_tf(cd[c]["t"], cd[c]["o"], cd[c]["h"], cd[c]["l"], cd[c]["c"], cd[c]["v"], span)
            keep = [i for i, ct in enumerate(tf["close_t"]) if ct <= int(end_ms) and ct <= common_t[-1] + 60_000]
            tf_clean = {k: [tf[k][i] for i in keep] for k in ("t", "o", "h", "l", "c", "v", "close_t")}
            tf_clean["tf_ms"] = span
            tf_cache[(c, span)] = tf_clean
    return cd, common_t, tf_cache


def run_frozen_oos(cache_dir=None, start_ms=FREEZE_OOS_START_MS, end_ms=FROZEN_OOS_END_MS, progress=True):
    cache_dir = Path(cache_dir) if cache_dir else (DATA_DIR / "backtest_cache")
    cd, t_1m, tf_cache = load_frozen_dataset(cache_dir, end_ms=end_ms)
    a_win = bisect.bisect_left(t_1m, int(start_ms))
    b_win = bisect.bisect_left(t_1m, int(end_ms))
    if a_win >= b_win:
        raise RuntimeError("Empty frozen OOS window")

    t_start = datetime.now(timezone.utc)
    results = []
    for locked in LOCKED_SPECS:
        spec = {k: locked[k] for k in ("kind", "params", "stop", "tp_rr", "direction")}
        span = tf_ms(int(locked["tf_min"]))
        ev_by_coin = {}
        for c in COINS:
            tf = tf_cache[(c, span)]
            dirs, atr_tf = compute_signal_series(tf, spec["kind"], spec["params"])
            ev_by_coin[c] = build_signal_events_for_range(
                c, tf, dirs, atr_tf, spec["stop"], t_1m, start_ms, end_ms
            )
            for k, ev in ev_by_coin[c]:
                assert start_ms <= t_1m[k] < end_ms, "Signal event outside frozen window"

        by_coin = {}
        for c in COINS:
            evs_c = merge_event_lists([ev_by_coin[c]], a_win, b_win)
            tr_c, summ_c = run_portfolio_backtest(
                cd, {}, {}, {}, {}, BACKTEST_COST_MODEL, make_port_cfg([c], 1),
                exit_cfg=make_exit_cfg(spec), start_idx=a_win, end_idx=b_win,
                entry_mode="taker", events_override=evs_c, max_entries_per_bar=1,
            )
            m = oos_metrics_from_trades(tr_c)
            by_coin[c] = {
                "trade_count": m["trade_count"],
                "net_pnl": m["net_pnl"],
                "expectancy_usd": m["expectancy_usd"],
                "expectancy_r": m["expectancy_r"],
                "sharpe_daily": m["sharpe_daily"],
                "win_rate": m["win_rate"],
                "fees_paid": m["fees_paid"],
                "funding_paid": m["funding_paid"],
                "flag": m["flag"],
                "exit_reasons": m["exit_reasons"],
                "funnel": (summ_c or {}).get("funnel"),
            }

        evs_pool = merge_event_lists(list(ev_by_coin.values()), a_win, b_win)
        tr_p, _ = run_portfolio_backtest(
            cd, {}, {}, {}, {}, BACKTEST_COST_MODEL, make_port_cfg(COINS, len(COINS)),
            exit_cfg=make_exit_cfg(spec), start_idx=a_win, end_idx=b_win,
            entry_mode="taker", events_override=evs_pool, max_entries_per_bar=len(COINS),
        )
        pm = oos_metrics_from_trades(tr_p)
        results.append({
            "label": f"{locked['label']} BTC/ETH/SOL",
            "kind": spec["kind"], "tf_min": locked["tf_min"], "interval": interval_for(locked["tf_min"]),
            "locked_spec_index": locked["spec_index"], "spec": spec,
            "by_coin": by_coin,
            "pooled_portfolio": {
                "trade_count": pm["trade_count"], "net_pnl": pm["net_pnl"],
                "expectancy_usd": pm["expectancy_usd"], "sharpe_daily": pm["sharpe_daily"], "flag": pm["flag"],
            },
        })
        if progress:
            print(f"[frozen-oos] {locked['label']} done: " + ", ".join(
                f"{c} N={by_coin[c]['trade_count']} net=${by_coin[c]['net_pnl']:+.2f}" for c in COINS
            ), flush=True)

    return {
        "report": "htf_locked_frozen_oos_once",
        "generated_at": utc_iso(),
        "window": {
            "start_iso": iso_ms(start_ms), "end_iso": iso_ms(end_ms),
            "days": round((end_ms - start_ms) / DAY_MS, 3),
            "warmup_note": "Pre-Nov-25 bars used only to warm up indicators; all entries and exits simulated strictly inside [start_ms, end_ms).",
        },
        "cost_model": {**BACKTEST_COST_MODEL, "entry_mode": "taker", "maker_tp": False, "tp_fee": "taker_fee_bps"},
        "methodology": {
            "per_coin": "Standalone single-coin runs (max_open=1, cooldown 10m, risk $1.2/trade, max margin $30, leverage 5x), no cross-coin slot competition; end-of-window positions force-closed; Sharpe = compute_sleeve_metrics daily Sharpe.",
            "pooled_portfolio": "All 3 coins sharing max 3 open positions (max_entries_per_bar=3), for context alongside standalone per-coin numbers.",
            "no_retune": "Locked specs fixed before running; no parameter was changed after seeing frozen results.",
        },
        "results": results,
    }


def write_frozen_oos_report(report, out_dir=None):
    d = Path(out_dir) if out_dir else REPORTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"htf_frozen_oos_once_{report['generated_at'][:10]}.json"
    with p.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return p
