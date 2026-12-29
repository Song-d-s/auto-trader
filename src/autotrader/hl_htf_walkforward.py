"""Walk-forward OOS backtests of ema_state, donchian, vol_breakout on 15m/1h/4h (BTC, ETH, SOL).

Discipline:
- STRICTLY pre-freeze: every bar and funding event with timestamp >= 2026-11-25 00:00 UTC is
  dropped on load before resampling or signal computation, so the frozen OOS window
  (Nov 25 00:00 UTC -> Dec 25 ~05:30 UTC 2026) is never simulated or inspected here.
- 30d train -> 7d non-overlapping OOS folds stepping 7d (final fold clamped at Nov 25 00:00 UTC
  if >= 3 days remain). For each (kind, timeframe) cell, one spec from a small fixed a-priori
  grid is chosen per fold on TRAIN only; only OOS results are reported.
- Same cost parameters as the daily perp scorecard: taker 4.5 bps, maker 1.5 bps (unused here
  because entries use uniform taker fills and TP uses taker exits for uniform comparison),
  1.5 bps slippage on taker entries, stop exits and TP exits, and real HL mainnet hourly funding.
  Metrics are computed by perp_scorecard.compute_sleeve_metrics (identical formulas/flags).
"""
import bisect
import json
import pickle
import time
from datetime import datetime, timezone
from pathlib import Path

from .backtest_hl import default_port_cfg, resample_1m_to_tf, run_portfolio_backtest, summarize_trades
from .config import DATA_DIR
from .hl_portfolio import compute_signal_series, interval_for, stop_frac_at, tf_ms
from .perp_scorecard import COST_MODEL, REPORTS_DIR, compute_sleeve_metrics
from .util import utc_iso

COINS = ("BTC", "ETH", "SOL")
KINDS = ("ema_state", "donchian", "vol_breakout")
TF_MINUTES = (15, 60, 240)
# Dropped by user on 2026-12-30: vol_breakout 15m lost in walk-forward OOS and is off the candidate list.
DROPPED_CANDIDATE_CELLS = frozenset({("vol_breakout", 15)})
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
TRAIN_DAYS = 30
TEST_DAYS = 7
MIN_LAST_TEST_DAYS = 3
FREEZE_OOS_START_MS = int(datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
DEFAULT_FIRST_TRAIN_START_MS = int(datetime(2026, 9, 15, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
VIRTUAL_CAPITAL_USD = 120.0

BACKTEST_COST_MODEL = {
    "taker_fee_bps": float(COST_MODEL["taker_fee_bps"]),
    "maker_fee_bps": float(COST_MODEL["maker_fee_bps"]),
    "slip_bps": {c: float(COST_MODEL["slippage_bps"]) for c in COINS},
    "stop_slip_bps": float(COST_MODEL["slippage_bps"]),
    "tp_slip_bps": float(COST_MODEL["slippage_bps"]),
    "ioc_cap_bps": 40.0,
}

PARAM_GRID = {
    "ema_state": [
        {"fast": 9, "slow": 21},
        {"fast": 12, "slow": 48},
        {"fast": 12, "slow": 48, "min_adx": 20},
    ],
    "donchian": [
        {"lookback": 20},
        {"lookback": 40},
        {"lookback": 55},
    ],
    "vol_breakout": [
        {"lookback": 20, "vol_lookback": 20, "vol_mult": 2.0},
        {"lookback": 20, "vol_lookback": 20, "vol_mult": 2.5},
        {"lookback": 40, "vol_lookback": 20, "vol_mult": 2.0},
    ],
}
BRACKET_GRID = (
    ({"mode": "fixed", "bps": 150}, 2.0),
    ({"mode": "atr", "mult": 2.0, "min_bps": 60, "max_bps": 350}, 3.0),
)


def candidate_cells():
    return [(kind, tf_min) for kind in KINDS for tf_min in TF_MINUTES if (kind, tf_min) not in DROPPED_CANDIDATE_CELLS]


def grid_specs(kind):
    """Fixed a-priori 6-spec candidate grid (3 signal param sets x 2 bracket specs)."""
    out = []
    for p in PARAM_GRID[kind]:
        for stop_spec, tp_rr in BRACKET_GRID:
            out.append({"kind": kind, "params": dict(p), "stop": dict(stop_spec), "tp_rr": float(tp_rr), "direction": "both"})
    return out


def make_walkforward_folds(oos_start_ms, cutoff_ms, train_days=TRAIN_DAYS, test_days=TEST_DAYS,
                           min_last_test_days=MIN_LAST_TEST_DAYS):
    """Non-overlapping walk-forward folds with train strictly before OOS test and test <= cutoff_ms."""
    folds = []
    step_ms = int(test_days) * DAY_MS
    train_span_ms = int(train_days) * DAY_MS
    t_s = int(oos_start_ms)
    idx = 0
    while t_s < int(cutoff_ms):
        t_e = min(int(cutoff_ms), t_s + step_ms)
        if t_e - t_s < int(min_last_test_days) * DAY_MS:
            break
        tr_s = t_s - train_span_ms
        tr_e = t_s
        if tr_e > tr_s and tr_e <= t_s and t_e <= int(cutoff_ms):
            folds.append({
                "fold": idx,
                "train_start_ms": tr_s, "train_end_ms": tr_e,
                "test_start_ms": t_s, "test_end_ms": t_e,
            })
            idx += 1
        t_s += step_ms
    return folds


def build_signal_events_for_range(coin, tf, dirs, atr_tf, stop_spec, t_1m, start_ms, end_ms):
    """Return sorted list of (k_1m, ev_tuple) actionable at 1m bar open k (t_1m[k] >= signal close sct)."""
    out = []
    close_t = tf["close_t"]
    lo = bisect.bisect_left(close_t, start_ms)
    hi = bisect.bisect_left(close_t, end_ms)
    for j in range(lo, hi):
        d = int(dirs[j])
        if d == 0:
            continue
        sct = int(close_t[j])
        k = bisect.bisect_left(t_1m, sct)
        if k >= len(t_1m):
            continue
        t_k = int(t_1m[k])
        if t_k < sct or t_k < start_ms or t_k >= end_ms:
            continue
        sf = stop_frac_at(stop_spec, j, atr_tf, tf["c"], gate_min_stop=30.0)
        out.append((k, (coin, d, float(sf), float(tf["c"][j]), sct)))
    return out


def merge_event_lists(event_lists, a, b):
    """Merge sorted (k, ev) lists into run_portfolio_backtest events_override list of length b."""
    events = [None] * b
    for lst in event_lists:
        for k, ev in lst:
            if a <= k < b:
                if events[k] is None:
                    events[k] = [ev]
                else:
                    events[k].append(ev)
    return events


def rank_train_runs(runs):
    """Pick best spec index on TRAIN: prefer n >= 10, rank by t_stat then exp_per_trade then n."""
    if not runs:
        raise ValueError("no train runs")
    eligible = [r for r in runs if r["n"] >= 10]
    pool = eligible if eligible else list(runs)
    pool.sort(key=lambda r: (float(r.get("t_stat") or 0.0), float(r.get("exp_per_trade") or 0.0), int(r.get("n") or 0)), reverse=True)
    return pool[0]["spec_index"]


def engine_trades_to_scorecard(trades):
    rows = []
    for t in trades:
        size = float(t["size"])
        init_risk = size * abs(float(t["entry_px"]) - float(t["sl_price"]))
        net = float(t["pnl"])
        rows.append({
            "net_pnl": net,
            "gross_pnl": float(t["gross_pnl"]),
            "fees_paid": float(t["fees"]),
            "funding_paid": float(t.get("funding") or 0.0),
            "r_multiple": (net / init_risk) if init_risk > 0 else None,
            "hold_hours": float(t["hold_min"]) / 60.0,
            "close_ts_ms": int(t["close_t"]),
        })
    return rows


def oos_metrics_from_trades(trades, equity_ref=VIRTUAL_CAPITAL_USD):
    rows = engine_trades_to_scorecard(trades)
    m = compute_sleeve_metrics(rows, equity_ref=equity_ref)
    m["exit_reasons"] = {}
    for t in trades:
        r = t["reason"]
        m["exit_reasons"][r] = m["exit_reasons"].get(r, 0) + 1
    return m


def make_port_cfg(coins, max_open):
    p = default_port_cfg()
    p.update({
        "virtual_capital_usd": VIRTUAL_CAPITAL_USD,
        "paper_capital_usd": VIRTUAL_CAPITAL_USD,
        "watch_coins": list(coins),
        "max_open_positions": int(max_open),
        "correlation_clusters": {},
        "cluster_max_positions": 99,
        "daily_loss_limit_usd": 0.0,
        "max_drawdown_usd": 0.0,
        "leverage": 5.0,
        "max_leverage": 10.0,
        "risk_per_trade_usd": 1.2,
        "max_risk_per_trade_usd": 2.0,
        "max_margin_per_position_usd": 30.0,
        "cooldown_minutes": 10.0,
    })
    return p


def make_exit_cfg(spec):
    return {
        "tp_rr": float(spec["tp_rr"]),
        "exit_on_signal_flip": False,
        "time_stop_1m_bars": 0,
        "trailing_atr_mult": 0.0,
        "direction": spec.get("direction", "both"),
        "maker_tp": False,
    }


def load_pre_freeze_dataset(cache_dir, coins=COINS, cutoff_ms=FREEZE_OOS_START_MS):
    """Load cached Binance 1m perp klines + HL mainnet hourly funding, strictly < cutoff_ms.

    Returns (cd, t_1m, tf_cache) with tf_cache[(coin, tf_ms)] resampled on pre-cutoff bars only.
    """
    cache_dir = Path(cache_dir)
    raw = {}
    for c in coins:
        with (cache_dir / f"binance_perp_1m_{c}.pkl").open("rb") as f:
            d = pickle.load(f)
        # Truncate immediately to strictly pre-cutoff timestamps
        idx = [i for i, t in enumerate(d["t"]) if int(t) < int(cutoff_ms)]
        raw[c] = {k: [d[k][i] for i in idx] for k in ("t", "o", "h", "l", "c", "v")}

    common_t = sorted(set.intersection(*(set(raw[c]["t"]) for c in coins)))
    if not common_t:
        raise RuntimeError("No overlapping pre-cutoff 1m bars")
    if any(common_t[i + 1] - common_t[i] != 60_000 for i in range(len(common_t) - 1)):
        raise RuntimeError("Common 1m timeline is not contiguous (gaps would misalign event indices)")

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
            if hk < int(cutoff_ms):
                src[hk] = float(v)
        vals = list(src.values())
        med = float(sorted(vals)[len(vals) // 2]) if vals else 0.0000125
        # Exact median like statistics.median
        svals = sorted(vals)
        if svals:
            n = len(svals)
            med = svals[n // 2] if n % 2 else 0.5 * (svals[n // 2 - 1] + svals[n // 2])
        fmap = {}
        h = (t0 // HOUR_MS + 1) * HOUR_MS
        while h <= t1 and h < int(cutoff_ms):
            fmap[h] = src.get(h, med)
            h += HOUR_MS
        d = {k: [raw[c][k][i] for i in ix] for k in ("t", "o", "h", "l", "c", "v")}
        d["funding_map"] = fmap
        cd[c] = d

    tf_cache = {}
    for c in coins:
        for tf_min in TF_MINUTES:
            span = tf_ms(tf_min)
            tf = resample_1m_to_tf(cd[c]["t"], cd[c]["o"], cd[c]["h"], cd[c]["l"], cd[c]["c"], cd[c]["v"], span)
            # Keep ONLY fully closed bars (close_t <= cutoff and <= end of loaded 1m array)
            keep = [i for i, ct in enumerate(tf["close_t"]) if ct <= int(cutoff_ms) and ct <= common_t[-1] + 60_000]
            tf_clean = {k: [tf[k][i] for i in keep] for k in ("t", "o", "h", "l", "c", "v", "close_t")}
            tf_clean["tf_ms"] = span
            tf_cache[(c, span)] = tf_clean
    return cd, common_t, tf_cache


def run_htf_walkforward(cache_dir=None, first_train_start_ms=DEFAULT_FIRST_TRAIN_START_MS, progress=True):
    cache_dir = Path(cache_dir) if cache_dir else (DATA_DIR / "backtest_cache")
    cd, t_1m, tf_cache = load_pre_freeze_dataset(cache_dir)
    oos_start_ms = int(first_train_start_ms) + TRAIN_DAYS * DAY_MS
    folds = make_walkforward_folds(oos_start_ms, FREEZE_OOS_START_MS)
    if not folds:
        raise RuntimeError("No walk-forward folds fit before freeze cutoff")

    # Precompute signal series per (coin, tf_ms, kind, param_idx) on pre-freeze bars only
    sig_cache = {}
    for kind in KINDS:
        for pidx, params in enumerate(PARAM_GRID[kind]):
            for tf_min in TF_MINUTES:
                span = tf_ms(tf_min)
                for c in COINS:
                    dirs, atr_tf = compute_signal_series(tf_cache[(c, span)], kind, params)
                    sig_cache[(kind, pidx, span, c)] = (dirs, atr_tf)

    # Precompute (k, event) lists per (kind, spec_idx, tf_min, coin) once
    ev_cache = {}
    for kind in KINDS:
        specs = grid_specs(kind)
        for sidx, spec in enumerate(specs):
            for tf_min in TF_MINUTES:
                span = tf_ms(tf_min)
                for c in COINS:
                    dirs, atr_tf = sig_cache[(kind, sidx // len(BRACKET_GRID), span, c)]
                    tf = tf_cache[(c, span)]
                    ev_cache[(kind, sidx, tf_min, c)] = build_signal_events_for_range(
                        c, tf, dirs, atr_tf, spec["stop"], t_1m, folds[0]["train_start_ms"], FREEZE_OOS_START_MS
                    )

    port_pool = make_port_cfg(COINS, len(COINS))
    cells = []
    t_start = time.time()
    for kind, tf_min in candidate_cells():
        specs = grid_specs(kind)
        fold_out = []
        pooled_oos_trades = []
        per_coin_oos_trades = {c: [] for c in COINS}
        for f in folds:
            a_tr, b_tr = bisect.bisect_left(t_1m, f["train_start_ms"]), bisect.bisect_left(t_1m, f["train_end_ms"])
            a_te, b_te = bisect.bisect_left(t_1m, f["test_start_ms"]), bisect.bisect_left(t_1m, f["test_end_ms"])
            train_summaries = []
            for sidx, spec in enumerate(specs):
                evs = merge_event_lists([ev_cache[(kind, sidx, tf_min, c)] for c in COINS], a_tr, b_tr)
                tr, _ = run_portfolio_backtest(
                    cd, {}, {}, {}, {}, BACKTEST_COST_MODEL, port_pool,
                    exit_cfg=make_exit_cfg(spec), start_idx=a_tr, end_idx=b_tr,
                    entry_mode="taker", events_override=evs, max_entries_per_bar=len(COINS),
                )
                s = summarize_trades(tr, port_cap=VIRTUAL_CAPITAL_USD)
                s["spec_index"] = sidx
                train_summaries.append(s)
            best_idx = rank_train_runs(train_summaries)
            sel_spec = specs[best_idx]

            # OOS pooled portfolio
            evs_te = merge_event_lists([ev_cache[(kind, best_idx, tf_min, c)] for c in COINS], a_te, b_te)
            tr_pool, _ = run_portfolio_backtest(
                cd, {}, {}, {}, {}, BACKTEST_COST_MODEL, port_pool,
                exit_cfg=make_exit_cfg(sel_spec), start_idx=a_te, end_idx=b_te,
                entry_mode="taker", events_override=evs_te, max_entries_per_bar=len(COINS),
            )
            pooled_oos_trades.extend(tr_pool)
            fold_m = oos_metrics_from_trades(tr_pool)

            # OOS per-coin standalone (no cross-coin slot competition)
            fold_coin_m = {}
            for c in COINS:
                evs_c = merge_event_lists([ev_cache[(kind, best_idx, tf_min, c)]], a_te, b_te)
                tr_c, _ = run_portfolio_backtest(
                    cd, {}, {}, {}, {}, BACKTEST_COST_MODEL, make_port_cfg([c], 1),
                    exit_cfg=make_exit_cfg(sel_spec), start_idx=a_te, end_idx=b_te,
                    entry_mode="taker", events_override=evs_c, max_entries_per_bar=1,
                )
                per_coin_oos_trades[c].extend(tr_c)
                cm = oos_metrics_from_trades(tr_c)
                fold_coin_m[c] = {"trade_count": cm["trade_count"], "net_pnl": cm["net_pnl"], "expectancy_usd": cm["expectancy_usd"]}

            fold_out.append({
                "fold": f["fold"],
                "train_start_iso": iso_ms(f["train_start_ms"]), "train_end_iso": iso_ms(f["train_end_ms"]),
                "test_start_iso": iso_ms(f["test_start_ms"]), "test_end_iso": iso_ms(f["test_end_ms"]),
                "test_days": round((f["test_end_ms"] - f["test_start_ms"]) / DAY_MS, 2),
                "selected_spec": sel_spec,
                "selected_spec_index": best_idx,
                "oos": fold_m,
                "oos_by_coin": fold_coin_m,
            })

        pooled_metrics = oos_metrics_from_trades(pooled_oos_trades)
        by_coin_metrics = {c: oos_metrics_from_trades(per_coin_oos_trades[c]) for c in COINS}
        cells.append({
            "kind": kind,
            "tf_min": tf_min,
            "interval": interval_for(tf_min),
            "label": f"{kind} {interval_for(tf_min)} BTC/ETH/SOL",
            "pooled_oos": pooled_metrics,
            "by_coin_oos": by_coin_metrics,
            "folds": fold_out,
        })
        if progress:
            print(f"[htf-wf] {kind} {interval_for(tf_min)}: pooled OOS N={pooled_metrics['trade_count']} net=${pooled_metrics['net_pnl']:+.2f} exp=${pooled_metrics['expectancy_usd'] if pooled_metrics['expectancy_usd'] is not None else float('nan'):+.4f}/tr ({pooled_metrics['flag']})", flush=True)

    report = {
        "report": "htf_walkforward_oos",
        "generated_at": utc_iso(),
        "elapsed_sec": round(time.time() - t_start, 2),
        "coins": list(COINS),
        "kinds": list(KINDS),
        "timeframes": [interval_for(t) for t in TF_MINUTES],
        "dropped_candidate_cells": [list(x) for x in sorted(DROPPED_CANDIDATE_CELLS)],
        "cells_note": "Cells exclude DROPPED_CANDIDATE_CELLS (vol_breakout 15m dropped by user 2026-12-30).",
        "frozen_oos_window_excluded": {
            "start_iso": iso_ms(FREEZE_OOS_START_MS),
            "rule": "All 1m bars and funding hours >= 2026-11-25T00:00:00Z dropped before resampling/signals; frozen OOS window never simulated.",
        },
        "oos_window": {
            "start_iso": iso_ms(folds[0]["test_start_ms"]),
            "end_iso": iso_ms(folds[-1]["test_end_ms"]),
            "fold_count": len(folds),
            "train_days": TRAIN_DAYS,
            "test_days": TEST_DAYS,
            "last_fold_clamped_to_cutoff": True,
        },
        "cost_model": {
            **BACKTEST_COST_MODEL,
            "entry_mode": "taker",
            "maker_tp": False,
            "tp_fee": "taker_fee_bps",
            "funding": "HL mainnet hourly fundingHistory applied hourly to open positions",
        },
        "scorecard_cost_model": dict(COST_MODEL),
        "data_source": "Binance USD-M perp 1m closes resampled to 15m/1h/4h UTC bars (data/backtest_cache/binance_perp_1m_*.pkl); 1m execution; HL mainnet funding (hl_main_funding_all.pkl, hourly median fallback on missing hours).",
        "methodology": {
            "selection": "Per (kind, timeframe) and fold, rank the fixed 6-spec grid on TRAIN only (prefer n>=10 closed trades; sort by t_stat desc, exp_per_trade desc, n desc). No train metrics are reported.",
            "exits": "Fixed bracket SL from spec stop (fixed bps or ATR) and TP = tp_rr * stop; SL-first on tie; positions force-closed at each fold end; 10 min cooldown per coin; max 3 concurrent positions (no correlation-cluster throttle).",
            "metrics": "All metrics use perp_scorecard.compute_sleeve_metrics on OOS closed trades (net of fees, slip, funding); flag 'insufficient sample' when N < 30. pooled_oos = shared 3-coin portfolio; by_coin_oos = single-coin OOS runs with selected fold spec.",
        },
        "cells": cells,
    }
    return report


def iso_ms(ms):
    return datetime.fromtimestamp(int(ms) / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")


def write_walkforward_report(report, out_dir=None):
    d = Path(out_dir) if out_dir else REPORTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"htf_walkforward_{report['generated_at'][:10]}.json"
    p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return p
