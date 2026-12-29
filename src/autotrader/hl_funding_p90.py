"""Directional funding-percentile short rule (BTC/ETH/SOL, shadow-only).

Rule:
- Use mainnet HL hourly funding from the read-only public fundingHistory endpoint.
- 8h-equivalent rate at hour h = sum of the 8 hourly rates for [h-7, h].
- Entry (short): current 8h-equivalent rate > 90th percentile of trailing 30 days (720 hours
  -> up to 720 rolling 8h-equivalent windows).
- Exit: current 8h-equivalent rate drops below the 30d median or turns negative.
- Risk 0.25% of sleeve equity per position, leverage capped at 3x, existing SL logic.
"""
import math

FUNDING_P90_COINS = ("BTC", "ETH", "SOL")
FUNDING_P90_SLEEVE_ID = "funding_p90_short"
HOUR_MS = 3_600_000
FUNDING_P90_SLEEVE = {
    "id": FUNDING_P90_SLEEVE_ID,
    "label": "Funding P90 Short (BTC/ETH/SOL)",
    "kind": "funding_p90_short",
    "style": "carry",
    "coins": list(FUNDING_P90_COINS),
    "virtual_capital_usd": 120.0,
    "max_positions": 3,
    "risk_frac_equity": 0.0025,
    "leverage": 3.0,
    "max_leverage": 3.0,
    "stop": {"mode": "fixed", "bps": 250},
    "cooldown_min": 60,
    "pct": 90.0,
    "lookback_days": 30,
}


def hourly_buckets(records):
    """Map hour-start epoch ms -> summed funding rate for that hour (handles ms offsets)."""
    out = {}
    for r in records or []:
        t = r.get("time", r.get("t_ms"))
        rate = r.get("fundingRate", r.get("rate"))
        if t is None or rate is None:
            continue
        h = (int(t) // HOUR_MS) * HOUR_MS
        out[h] = out.get(h, 0.0) + float(rate)
    return out


def rolling_8h_windows(hourly_map):
    """Sorted list of (end_hour_ms, sum_of_rates_h_minus_7_through_h) with all 8 hours present."""
    hours = sorted(hourly_map.keys())
    if len(hours) < 8:
        return []
    hset = set(hours)
    out = []
    for h in hours:
        win = [h - k * HOUR_MS for k in range(8)]
        if all(w in hset for w in win):
            out.append((h, sum(hourly_map[w] for w in win)))
    return out


def percentile(vals, p):
    vals = sorted(float(v) for v in vals)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (float(p) / 100.0)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] * (1.0 - (k - lo)) + vals[hi] * (k - lo)


def funding_p90_decision(hourly_map, pct=90.0, lookback_days=30, min_history_days=14):
    """Pure decision from an hour->rate map. Entry current > P90; exit current < median or < 0."""
    wins = rolling_8h_windows(hourly_map)
    window_n = max(1, int(lookback_days) * 24)
    min_n = max(24, int(min_history_days) * 24)
    vals_all = [v for _, v in wins]
    vals = vals_all[-window_n:]
    cur = vals_all[-1] if vals_all else None
    if cur is None or len(vals) < min_n:
        return {
            "ok": False, "reason": "insufficient_funding_history", "samples": len(vals),
            "current_8h": cur, "p90": None, "median": None,
            "enter_short": False, "exit_short": False, "exit_reason": None,
        }
    p90 = percentile(vals, pct)
    med = percentile(vals, 50.0)
    enter = cur > p90
    neg = cur < 0.0
    below_med = cur < med
    exit_short = neg or below_med
    reason = "funding_negative" if neg else ("funding_below_median" if below_med else None)
    return {
        "ok": True,
        "reason": "ok",
        "samples": len(vals),
        "current_8h": cur,
        "p90": p90,
        "median": med,
        "enter_short": bool(enter and not exit_short),
        "exit_short": bool(exit_short),
        "exit_reason": reason,
    }


def funding_p90_sizing(equity, ref_px, stop_frac, risk_frac=0.0025, leverage=3.0, max_leverage=3.0, min_notional=10.5):
    """Compute risk USD (0.25% equity default), leverage (<=3x cap), qty and margin.

    Pure function; qty rounded down by caller if desired via sz_dec (pass sz_dec for lot floor).
    """
    eq = max(0.0, float(equity))
    risk_usd = eq * float(risk_frac)
    lev = min(float(max_leverage), min(3.0, max(1.0, float(leverage))))
    sf = max(float(stop_frac), 1e-4)
    notional_by_risk = risk_usd / sf
    notional_cap = eq * lev
    notional = min(notional_by_risk, notional_cap)
    if ref_px <= 0 or notional < float(min_notional):
        return {"ok": False, "risk_usd": risk_usd, "leverage": lev, "size": 0.0, "notional": 0.0, "margin": 0.0}
    return {
        "ok": True,
        "risk_usd": risk_usd,
        "leverage": lev,
        "size": notional / float(ref_px),
        "notional": notional,
        "margin": notional / lev,
    }


def fetch_hourly_funding_map(info, coin, now_ms, lookback_days=31, chunk_ms=15 * 86400_000, sleep_s=0.12):
    """Read-only paginated fundingHistory fetch for ~30d hourly map."""
    import time
    start_ms = int(now_ms) - int(lookback_days) * 86400_000
    end_ms = int(now_ms)
    out = {}
    cur = start_ms
    while cur < end_ms:
        cend = min(end_ms, cur + chunk_ms - 1)
        p = cur
        while p <= cend:
            rows = info.funding_history(coin, p, cend) or []
            if not rows:
                break
            last_t = None
            for r in rows:
                t = int(r["time"])
                h = (t // HOUR_MS) * HOUR_MS
                out[h] = out.get(h, 0.0) + float(r["fundingRate"])
                last_t = t if last_t is None else max(last_t, t)
            if len(rows) < 500 or last_t is None:
                break
            nxt = last_t + 1
            if nxt <= p:
                break
            p = nxt
            if sleep_s:
                time.sleep(sleep_s)
        if sleep_s:
            time.sleep(sleep_s)
        cur = cend + 1
    return out
