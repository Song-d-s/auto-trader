"""Directional funding-percentile short rule (BTC/ETH/SOL, shadow-only).

Rule:
- Use mainnet HL hourly funding from the read-only public fundingHistory endpoint.
- 8h-equivalent rate at hour h = sum of the 8 hourly rates for [h-7, h].
- Entry (short): current 8h-equivalent rate > 90th percentile of trailing 30 days (720 hours
  -> up to 720 rolling 8h-equivalent windows).
- Exit: current 8h-equivalent rate drops below the 30d median or turns negative.
- Risk 0.25% of sleeve equity per position, leverage capped at 3x, existing SL logic.
"""
import json
import math
import time
import urllib.request
from datetime import datetime, timezone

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


DAY_MS = 86_400_000
FUNDING_P90_TRACK_DAYS = 14
FUNDING_P90_TRACK_START_KV = "hl_sh_p90_tracking_start_ms"
# First shadow tick of Funding P90 in the restarted live daemon: 2026-12-29T18:55:55Z (log [01:55:55] local UTC+7).
FUNDING_P90_LIVE_START_MS = int(datetime(2026, 12, 29, 18, 55, 55, tzinfo=timezone.utc).timestamp() * 1000)


def _ms_iso(ms):
    return datetime.fromtimestamp(int(ms) / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_ms(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def ensure_funding_p90_tracking_window(conn):
    """Persist once and return (start_ms, end_ms) of the 14-day Funding P90 observation window."""
    from . import storage
    raw = storage.kv_get(conn, FUNDING_P90_TRACK_START_KV, "")
    if raw:
        start_ms = int(float(raw))
    else:
        start_ms = FUNDING_P90_LIVE_START_MS
        storage.kv_set(conn, FUNDING_P90_TRACK_START_KV, str(start_ms))
        conn.commit()
    end_ms = start_ms + FUNDING_P90_TRACK_DAYS * DAY_MS
    return start_ms, end_ms


def funding_p90_summarize(closed_rows, open_rows, start_ms, end_ms, now_ms=None, funding_events_by_coin=None):
    """Pure summary for closed trades closed within [start_ms, end_ms) plus open exposure at end.

    net_usd / expectancy use hl_shadow_positions.pnl (already net of fees and funding).
    funding_paid > 0 is funding cost paid by the sleeve; < 0 is net received.
    Gross collected vs paid: from hourly events when funding_events_by_coin is supplied,
    else per-position cumulative net sign fallback (labeled in funding_split_basis).
    """
    now_ms = int(now_ms if now_ms is not None else end_ms)
    sel = []
    for r in closed_rows:
        cm = _iso_ms(r["closed_at"]) if r["closed_at"] else None
        if cm is None:
            try:
                cm = int(r["close_ts_ms"]) if r["close_ts_ms"] is not None else None
            except (KeyError, IndexError):
                cm = None
        if cm is None or not (int(start_ms) <= cm < int(end_ms)):
            continue
        sel.append((cm, r))
    sel.sort(key=lambda x: x[0])
    rows = [r for _, r in sel]
    n = len(rows)
    nets = [float(r["pnl"] or 0.0) for r in rows]
    net_usd = sum(nets)
    exp_usd = net_usd / n if n else None
    rs = [float(r["pnl"] or 0.0) / float(r["risk_usd"]) for r in rows if float(r["risk_usd"] or 0.0) > 0]
    exp_r = sum(rs) / len(rs) if rs else None
    fees = sum(float(r["fees"] or 0.0) for r in rows)

    collected = 0.0
    paid = 0.0
    if funding_events_by_coin is not None:
        split_basis = "hourly_event_gross (HL fundingHistory over (open_ts_ms, close_ts_ms])"
        for r in rows:
            evs = (funding_events_by_coin.get(r["coin"]) or [])
            cm = _iso_ms(r["closed_at"]) or int(r.get("close_ts_ms") or 0)
            sgn = 1.0 if r["side"] == "BUY" else -1.0
            notional = float(r["size"]) * float(r["entry_price"])
            for ft, rate in evs:
                if int(r["open_ts_ms"]) < int(ft) <= cm:
                    amt_paid = sgn * float(rate) * notional
                    if amt_paid > 0:
                        paid += amt_paid
                    else:
                        collected += -amt_paid
    else:
        split_basis = "per_position_net_sign_fallback (gross hourly split needs funding_events_by_coin)"
        for r in rows:
            fp = float(r["funding_paid"] or 0.0)
            if fp > 0:
                paid += fp
            else:
                collected += -fp

    return {
        "sleeve_id": FUNDING_P90_SLEEVE_ID,
        "window_start_ms": int(start_ms), "window_end_ms": int(end_ms),
        "window_start_iso": _ms_iso(start_ms), "window_end_iso": _ms_iso(end_ms),
        "days": FUNDING_P90_TRACK_DAYS,
        "is_complete": bool(now_ms >= int(end_ms)),
        "now_iso": _ms_iso(now_ms),
        "trade_count": n,
        "net_usd": round(net_usd, 4),
        "expectancy_usd": round(exp_usd, 4) if exp_usd is not None else None,
        "expectancy_r": round(exp_r, 4) if exp_r is not None else None,
        "fees_paid_usd": round(fees, 4),
        "funding_collected_usd": round(collected, 4),
        "funding_paid_usd": round(paid, 4),
        "funding_net_paid_usd": round(paid - collected, 4),
        "funding_split_basis": split_basis,
        "closed_selection": "status=CLOSED with closed_at in [window_start_ms, window_end_ms)",
        "open_count_in_window": len(open_rows),
        "open_upnl_usd": round(sum(float(r["upnl"] or 0.0) for r in open_rows), 4),
        "open_funding_net_paid_usd": round(sum(float(r["funding_paid"] or 0.0) for r in open_rows), 4),
    }


def funding_p90_report(conn, start_ms=None, end_ms=None, now_ms=None, funding_fetcher=None):
    """Read-only DB (+ optional HL funding event fetcher) report for the 14-day Funding P90 window."""
    from . import storage
    if start_ms is None:
        start_ms, tracked_end = ensure_funding_p90_tracking_window(conn)
    else:
        tracked_end = int(start_ms) + FUNDING_P90_TRACK_DAYS * DAY_MS
    end_ms = int(end_ms) if end_ms is not None else tracked_end
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    closed_rows = [dict(r) for r in conn.execute("SELECT * FROM hl_shadow_positions WHERE sleeve=? AND status='CLOSED'", (FUNDING_P90_SLEEVE_ID,)).fetchall()]
    open_rows = [dict(r) for r in conn.execute("SELECT * FROM hl_shadow_positions WHERE sleeve=? AND status='OPEN'", (FUNDING_P90_SLEEVE_ID,)).fetchall()]
    ev_map = None
    if funding_fetcher is not None:
        ev_map = {}
        for coin in sorted({r["coin"] for r in closed_rows}):
            ev_map[coin] = funding_fetcher(coin, start_ms, end_ms)
    rep = funding_p90_summarize(closed_rows, open_rows, start_ms, end_ms, now_ms=now_ms, funding_events_by_coin=ev_map)
    rep["stored_kv_start_ms"] = int(float(storage.kv_get(conn, FUNDING_P90_TRACK_START_KV, str(FUNDING_P90_LIVE_START_MS)) or FUNDING_P90_LIVE_START_MS))
    return rep


def default_public_funding_fetcher(coin, start_ms, end_ms):
    """Read-only HL mainnet POST fundingHistory -> [(time_ms, rate)] (no Exchange objects)."""
    out = []
    cur = int(start_ms)
    end_ms = int(end_ms)
    while cur <= end_ms:
        payload = json.dumps({"type": "fundingHistory", "coin": coin, "startTime": cur, "endTime": end_ms}).encode("utf-8")
        req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not isinstance(rows, list) or not rows:
            break
        out.extend((int(r["time"]), float(r["fundingRate"])) for r in rows)
        if len(rows) < 500:
            break
        last_t = max(int(r["time"]) for r in rows)
        if last_t <= cur:
            break
        cur = last_t + 1
    out.sort(key=lambda x: x[0])
    return out
