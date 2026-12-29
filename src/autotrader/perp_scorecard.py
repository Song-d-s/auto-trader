"""Daily cost-adjusted perp sleeve scorecard (read-only; no Exchange objects, no orders).

Groups:
- hl_testnet_mandate: closed hl_testnet_trades grouped by mandate label / strategy string.
  Raw testnet PnL (DB pnl = gross closedPnl - testnet fee, before funding) shown next to
  mainnet-restated PnL computed from actual testnet fills repriced at mainnet reference
  price (HL mainnet 1m open at fill minute, or Binance USD-M perp 1m open at the same
  minute when HL 1m is past retention), taker 4.5 bps / maker 1.5 bps fees, 1.5 bps
  adverse taker slippage (0 on maker), and real HL mainnet hourly funding rates.
- shadow: closed hl_shadow_positions per sleeve (all sleeves present in DB or config,
  including retired ones). Shadow rows already simulate HL fees, slippage and exact
  mainnet funding on mainnet books; funding_paid > 0 means cost paid.
- paper_dex: venue_paper_closed grouped by paper venue. New rows carry exact stored fees_paid
  (taker entry, maker on TP) and funding_paid (real HL hourly funding, netted in pnl);
  legacy rows (fees_paid NULL) use legacy fee recompute and funding 0; R uses venue cfg risk_usd.
"""
import json
import math
import os
import statistics
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import storage
from .config import DATA_DIR, load_config
from .util import utc_iso
from .venue_paper import trade_pnl, venue_cfg

COST_MODEL = {
    "taker_fee_bps": 4.5,
    "maker_fee_bps": 1.5,
    "slippage_bps": 1.5,
}
MIN_SAMPLE_TRADES = 30
MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"
BINANCE_FAPI = "https://fapi.binance.com"
REPORTS_DIR = DATA_DIR / "reports"
CACHE_DIR = DATA_DIR / "cache" / "perp_scorecard"

TESTNET_GROUP = "hl_testnet_mandate"
SHADOW_GROUP = "shadow"
PAPER_GROUP = "paper_dex"


# ---------------------------------------------------------------------------
# Pure math helpers (unit-testable without network or DB)
# ---------------------------------------------------------------------------

def iso_to_ms(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def percentile(sorted_vals, p):
    """Linear-interpolated percentile for values in [0, 100]; p is percent (e.g. 90)."""
    vals = sorted(float(v) for v in sorted_vals)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (float(p) / 100.0)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(vals) - 1)
    frac = k - lo
    return vals[lo] * (1.0 - frac) + vals[hi] * frac


def restated_exec_price(ref_px, is_buy, is_maker, cost_model=None):
    cm = cost_model or COST_MODEL
    slip = 0.0 if is_maker else float(cm.get("slippage_bps", 1.5)) / 10000.0
    mult = (1.0 + slip) if is_buy else (1.0 - slip)
    return float(ref_px) * mult


def restated_fee_bps(is_maker, cost_model=None):
    cm = cost_model or COST_MODEL
    return float(cm.get("maker_fee_bps", 1.5) if is_maker else cm.get("taker_fee_bps", 4.5))


def segment_coin_fills(coin_fills, rel_eps=1e-3):
    """Split a coin's chronological fills into round-trip segments ending when net qty ~ 0.

    Returns {"closed": [seg_list, ...], "open_fills": [...], "open_net_q": float}.
    """
    fl = sorted(coin_fills, key=lambda f: (int(f["t_ms"]), int(f.get("tid") or 0)))
    segs, cur = [], []
    q = 0.0
    peak_abs_q = 0.0
    for f in fl:
        sz = abs(float(f["sz"]))
        dq = sz if f["is_buy"] else -sz
        if not cur:
            q = 0.0
            peak_abs_q = 0.0
        cur.append(f)
        q += dq
        peak_abs_q = max(peak_abs_q, abs(q))
        if abs(q) <= max(1e-9, peak_abs_q * rel_eps):
            segs.append(cur)
            cur, q, peak_abs_q = [], 0.0, 0.0
    return {"closed": segs, "open_fills": cur, "open_net_q": q}


def _norm_fill(raw):
    if "is_buy" in raw:
        out = dict(raw)
        out.setdefault("t_ms", int(raw.get("time", 0)))
        return out
    return {
        "coin": raw.get("coin"),
        "t_ms": int(raw.get("t_ms", raw.get("time"))),
        "is_buy": str(raw.get("side", "B")) == "B",
        "sz": float(raw["sz"]),
        "px": float(raw["px"]),
        "is_maker": not bool(raw.get("crossed")),
        "closed_pnl": float(raw.get("closedPnl") or 0.0),
        "fee": float(raw.get("fee") or 0.0),
        "oid": str(raw.get("oid") or ""),
        "tid": raw.get("tid"),
    }


def restated_fill_set(raw_fills, ref_px_fn, funding_events, open_ms=None, close_ms=None, cost_model=None):
    """Reprice a closed trade's fills at mainnet reference price with scorecard cost model.

    Gross P&L = -sum(signed_qty * exec_px) (exact for round trips returning to flat).
    Funding paid = sum(pos_qty_before_ft * avg_entry_cost_px * rate) for funding timestamps
    ft in (open_ms, close_ms]; positive = paid by position, negative = received.
    Returns dict with gross_pnl, fees_paid, funding_paid, net_pnl, maker_notional, entry_notional,
    init_entry_notional, init_entry_px, raw_gross_pnl, raw_fees_paid, fallback_refs, fee_paid_share.
    """
    cm = cost_model or COST_MODEL
    fills = sorted((_norm_fill(r) for r in raw_fills), key=lambda x: x["t_ms"])
    trade_cash = 0.0
    fees_paid = 0.0
    maker_not = entry_not = init_entry_not = 0.0
    init_entry_qty = 0.0
    seen_exit = False
    pos = 0.0
    basis_cost = 0.0  # signed cost basis (pos * avg_entry_px)
    path = []  # (t_ms, pos_after, avg_px_after)
    fallback_refs = 0
    raw_gross = sum(float(r.get("closed_pnl", r.get("closedPnl", 0.0))) for r in fills)
    raw_fees = sum(float(r.get("fee", 0.0)) for r in fills)
    t_first = fills[0]["t_ms"] if fills else int(open_ms or 0)
    t_last = fills[-1]["t_ms"] if fills else int(close_ms or 0)

    for f in fills:
        ref = ref_px_fn(f["t_ms"])
        if ref is None or ref <= 0:
            ref = f["px"]
            fallback_refs += 1
        ep = restated_exec_price(ref, f["is_buy"], f["is_maker"], cm)
        sz = float(f["sz"])
        dq = sz if f["is_buy"] else -sz
        notional = ep * sz
        fee = notional * restated_fee_bps(f["is_maker"], cm) / 10000.0
        fees_paid += fee
        trade_cash -= dq * ep

        is_opening = (pos == 0.0 and dq != 0.0) or (pos * dq > 0)
        new_pos = pos + dq
        if pos == 0.0 or is_opening:
            basis_cost += dq * ep
        elif new_pos == 0.0:
            basis_cost = 0.0
        elif pos * new_pos < 0:
            basis_cost = new_pos * ep
        else:
            basis_cost *= (new_pos / pos)
        pos = new_pos
        avg_px = (basis_cost / pos) if abs(pos) > 1e-12 else 0.0
        path.append((f["t_ms"], pos, avg_px))

        if f["is_maker"]:
            maker_not += notional
        if is_opening:
            entry_not += notional
            if not seen_exit:
                init_entry_not += notional
                init_entry_qty += sz
        if not is_opening:
            seen_exit = True

    gross = trade_cash
    funding_paid = 0.0
    if funding_events and path:
        lo_ms = int(open_ms) if open_ms is not None else t_first
        hi_ms = int(close_ms) if close_ms is not None else t_last
        pidx = 0
        cur_pos, cur_avg = 0.0, 0.0
        for ft, rate in sorted(funding_events, key=lambda e: e[0]):
            ft_ms = int(ft)
            if ft_ms <= lo_ms or ft_ms > hi_ms:
                continue
            while pidx < len(path) and path[pidx][0] < ft_ms:
                cur_pos, cur_avg = path[pidx][1], path[pidx][2]
                pidx += 1
            if abs(cur_pos) > 1e-12:
                funding_paid += cur_pos * cur_avg * float(rate)

    net = gross - fees_paid - funding_paid
    init_px = (init_entry_not / init_entry_qty) if init_entry_qty > 0 else 0.0
    return {
        "gross_pnl": gross,
        "fees_paid": fees_paid,
        "funding_paid": funding_paid,
        "net_pnl": net,
        "maker_entry_share": (maker_not / entry_not) if entry_not > 0 else None,
        "entry_notional": entry_not,
        "init_entry_notional": init_entry_not,
        "init_entry_px": init_px,
        "raw_gross_pnl": raw_gross,
        "raw_fees_paid": raw_fees,
        "fallback_refs": fallback_refs,
        "n_fills": len(fills),
    }


def max_drawdown_usd(equity_curve):
    """Max peak-to-trough drawdown (positive USD) of a cumulative PnL curve starting at 0."""
    peak = 0.0
    eq = 0.0
    mdd = 0.0
    for v in equity_curve:
        eq += float(v)
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > mdd:
            mdd = dd
    return mdd


def daily_sharpe(daily_pnls, equity_ref):
    """Annualized Sharpe from daily PnL list (zero-filled calendar days), sqrt(365), sample stdev."""
    if len(daily_pnls) < 2 or not equity_ref or equity_ref <= 0:
        return None
    rets = [float(p) / float(equity_ref) for p in daily_pnls]
    sd = statistics.stdev(rets)
    if sd <= 1e-15:
        return None
    return (statistics.mean(rets) / sd) * math.sqrt(365.0)


def compute_sleeve_metrics(trades, equity_ref=100.0, maker_fill_rate=None, open_count=0, min_sample=MIN_SAMPLE_TRADES):
    """Aggregate closed trade dicts into the standard scorecard metric block.

    Each trade: {net_pnl, gross_pnl, fees_paid, funding_paid, r_multiple, hold_hours, close_ts_ms}.
    Expectancy_r = mean per-trade R; expectancy_usd = mean per-trade net USD.
    Sharpe uses daily net USD aggregated on close date, zero-filled over calendar span, equity_ref base.
    Max drawdown is max peak-to-trough on closed-trade cumulative net USD curve.
    """
    rows = sorted(trades, key=lambda t: int(t.get("close_ts_ms") or 0))
    n = len(rows)
    pnls = [float(t["net_pnl"]) for t in rows]
    gross = sum(float(t.get("gross_pnl") or 0.0) for t in rows)
    fees = sum(float(t.get("fees_paid") or 0.0) for t in rows)
    fund = sum(float(t.get("funding_paid") or 0.0) for t in rows)
    net = sum(pnls)
    wins = sum(1 for p in pnls if p > 0)
    r_vals = [float(t["r_multiple"]) for t in rows if t.get("r_multiple") is not None and math.isfinite(float(t["r_multiple"]))]
    holds = [float(t["hold_hours"]) for t in rows if t.get("hold_hours") is not None]
    mdd = max_drawdown_usd(pnls)
    sharpe = None
    if n >= 2:
        t0 = min(int(t["close_ts_ms"]) for t in rows if t.get("close_ts_ms") is not None) if any(t.get("close_ts_ms") is not None for t in rows) else None
        if t0 is not None:
            dmap = {}
            for t in rows:
                ct = t.get("close_ts_ms")
                if ct is None:
                    continue
                day = datetime.fromtimestamp(int(ct) / 1000.0, timezone.utc).strftime("%Y-%m-%d")
                dmap[day] = dmap.get(day, 0.0) + float(t["net_pnl"])
            days = sorted(dmap.keys())
            if days:
                cur = datetime.strptime(days[0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                last_d = datetime.strptime(days[-1], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                series = []
                while cur <= last_d and len(series) < 400:
                    series.append(dmap.get(cur.strftime("%Y-%m-%d"), 0.0))
                    cur += timedelta(days=1)
                sharpe = daily_sharpe(series, equity_ref)

    insufficient = n < int(min_sample)
    win_rate = (wins / n) if n else None
    avg_r = (statistics.mean(r_vals) if r_vals else None)
    avg_hold = (statistics.mean(holds) if holds else None)
    return {
        "trade_count": n,
        "open_count": int(open_count or 0),
        "win_rate": round(win_rate, 4) if win_rate is not None else None,
        "avg_r": round(avg_r, 4) if avg_r is not None else None,
        "expectancy_r": round(avg_r, 4) if avg_r is not None else None,
        "expectancy_usd": round(net / n, 4) if n else None,
        "gross_pnl": round(gross, 4),
        "fees_paid": round(fees, 4),
        "funding_paid": round(fund, 4),
        "net_pnl": round(net, 4),
        "max_drawdown_usd": round(mdd, 4),
        "max_drawdown_pct": round(mdd / equity_ref * 100.0, 3) if equity_ref and equity_ref > 0 else None,
        "sharpe_daily": round(sharpe, 3) if sharpe is not None else None,
        "maker_fill_rate": round(float(maker_fill_rate), 4) if maker_fill_rate is not None else None,
        "avg_hold_hours": round(avg_hold, 2) if avg_hold is not None else None,
        "insufficient_sample": insufficient,
        "flag": "insufficient sample" if insufficient else "ok",
    }


def initial_risk_usd(entry_px, sl_px, side, notional, stop_frac_fallback=0.012):
    """Initial stop risk in USD; rejects SLs ratcheted past entry (uses fallback stop fraction)."""
    protective = False
    if sl_px and entry_px and entry_px > 0:
        protective = (sl_px < entry_px) if side == "BUY" else (sl_px > entry_px)
    if protective:
        return notional * abs(entry_px - sl_px) / entry_px
    return notional * float(stop_frac_fallback or 0.012)


# ---------------------------------------------------------------------------
# Read-only market data with disk cache (no Exchange imports)
# ---------------------------------------------------------------------------

def _default_post_json(url, payload, timeout=15):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "autotrader-scorecard/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _default_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "autotrader-scorecard/1.0"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _merge_coverage(intervals, lo, hi):
    merged = []
    for a, b in sorted(intervals + [[lo, hi]]):
        if merged and a <= merged[-1][1] + 60_000:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _covered_by(intervals, lo, hi):
    for a, b in intervals:
        if a <= lo and b >= hi:
            return True
    return False


class MainnetMarketData:
    """Read-only public price/funding cache: HL mainnet info + Binance 1m kline fallback."""

    def __init__(self, cache_dir=None, post_json=None, get_json=None, offline=False, sleep_s=0.08):
        self.cache_dir = Path(cache_dir or CACHE_DIR)
        self.post_json = post_json or _default_post_json
        self.get_json = get_json or _default_get_json
        self.offline = offline
        self.sleep_s = sleep_s
        self._mem_prices = {}
        self._mem_funding = {}
        self._src_maps = {}
        self._loaded_cov = {}

    def _load_json(self, name, default):
        p = self.cache_dir / name
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _save_json(self, name, obj):
        if self.offline:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_dir / f"{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(obj), encoding="utf-8")
        os.replace(tmp, self.cache_dir / name)

    def _fetch_hl_1m(self, coin, start_ms, end_ms):
        cfile = f"hl_1m_open_{coin}.json"
        data = self._load_json(cfile, {"bars": {}, "cov": []})
        bars = {int(k): float(v) for k, v in (data.get("bars") or {}).items()}
        cov = data.get("cov") or []
        chunk_ms = 2 * 24 * 3600_000  # 2880 bars < 5000 cap
        cur = (int(start_ms) // 60_000) * 60_000
        end_ms = int(end_ms)
        while cur <= end_ms:
            cend = min(end_ms, cur + chunk_ms - 60_000)
            if not _covered_by(cov, cur, cend):
                if not self.offline:
                    rows = self.post_json(MAINNET_INFO_URL, {
                        "type": "candleSnapshot",
                        "req": {"coin": coin, "interval": "1m", "startTime": cur, "endTime": cend},
                    }) or []
                    for r in rows:
                        t = int(r["t"])
                        if cur <= t <= cend:
                            bars[t] = float(r["o"])
                    cov = _merge_coverage(cov, cur, cend)
                    self._save_json(cfile, {"bars": bars, "cov": cov})
                    if self.sleep_s:
                        time.sleep(self.sleep_s)
            cur = cend + 60_000
        return bars

    def _fetch_binance_1m(self, coin, start_ms, end_ms):
        cfile = f"bn_1m_open_{coin}.json"
        data = self._load_json(cfile, {"bars": {}, "cov": []})
        bars = {int(k): float(v) for k, v in (data.get("bars") or {}).items()}
        cov = data.get("cov") or []
        chunk_ms = 2 * 24 * 3600_000  # 2880 bars; API limit is 1500 so paginate inside
        cur = (int(start_ms) // 60_000) * 60_000
        end_ms = int(end_ms)
        while cur <= end_ms:
            cend = min(end_ms, cur + chunk_ms - 60_000)
            if not _covered_by(cov, cur, cend):
                if not self.offline:
                    p = cur
                    max_seen = None
                    while p <= cend:
                        url = (f"{BINANCE_FAPI}/fapi/v1/klines?symbol={coin}USDT&interval=1m"
                               f"&startTime={p}&endTime={cend + 59_999}&limit=1500")
                        rows = self.get_json(url) or []
                        if not rows:
                            break
                        for r in rows:
                            t = int(r[0])
                            if cur <= t <= cend:
                                bars[t] = float(r[1])
                                max_seen = t if max_seen is None else max(max_seen, t)
                        nxt = int(rows[-1][0]) + 60_000
                        if nxt <= p:
                            break
                        p = nxt
                        if len(rows) >= 1500 and self.sleep_s:
                            time.sleep(self.sleep_s)
                    if max_seen is not None and self.sleep_s:
                        time.sleep(self.sleep_s)
                    cov = _merge_coverage(cov, cur, cend)
                    self._save_json(cfile, {"bars": bars, "cov": cov})
            cur = cend + 60_000
        return bars

    def price_map_for_range(self, coins, start_ms, end_ms):
        lo_m = (int(start_ms) // 60_000) * 60_000
        hi_m = (int(end_ms) // 60_000) * 60_000
        for coin in coins:
            if _covered_by(self._loaded_cov.get(coin, []), lo_m, hi_m):
                continue
            prev_src = self._src_maps.get(coin) or {"hl": {}, "bn": {}}
            hl = dict(prev_src["hl"])
            hl.update(self._fetch_hl_1m(coin, start_ms, end_ms))
            missing_minutes = [m for m in range(lo_m, hi_m + 1, 60_000) if m not in hl]
            bn = dict(prev_src["bn"])
            if missing_minutes and not self.offline:
                ranges = []
                for m in missing_minutes:
                    if ranges and m <= ranges[-1][1] + 10 * 60_000:
                        ranges[-1][1] = m
                    else:
                        ranges.append([m, m])
                for rlo, rhi in ranges:
                    bn.update(self._fetch_binance_1m(coin, rlo, rhi))
            elif missing_minutes and self.offline:
                cached_bn = self._load_json(f"bn_1m_open_{coin}.json", {"bars": {}}).get("bars", {})
                for k, v in cached_bn.items():
                    bn.setdefault(int(k), float(v))
            merged = dict(bn)
            merged.update(hl)
            self._mem_prices[coin] = merged
            self._src_maps[coin] = {"hl": hl, "bn": bn}
            self._loaded_cov[coin] = _merge_coverage(self._loaded_cov.get(coin, []), lo_m, hi_m)

    def ref_price(self, coin, t_ms):
        m = (int(t_ms) // 60_000) * 60_000
        mp = self._mem_prices.get(coin) or {}
        if m in mp:
            return mp[m]
        for back in range(1, 6):
            if m - back * 60_000 in mp:
                return mp[m - back * 60_000]
        return None

    def ref_price_with_source(self, coin, t_ms):
        m = (int(t_ms) // 60_000) * 60_000
        srcs = self._src_maps.get(coin) or {}
        if m in (srcs.get("hl") or {}):
            return srcs["hl"][m], "hl_1m"
        if m in (srcs.get("bn") or {}):
            return srcs["bn"][m], "binance_1m"
        return self.ref_price(coin, t_ms), "nearest_or_fallback"

    def funding_events(self, coin, start_ms, end_ms):
        cfile = f"funding_{coin}.json"
        data = self._load_json(cfile, {"events": {}})
        events = {int(k): float(v) for k, v in (data.get("events") or {}).items()}
        if not self.offline:
            page_start = int(start_ms)
            end_ms = int(end_ms)
            guard = 0
            while page_start <= end_ms and guard < 20:
                guard += 1
                rows = self.post_json(MAINNET_INFO_URL, {
                    "type": "fundingHistory", "coin": coin, "startTime": page_start, "endTime": end_ms,
                }) or []
                if not rows:
                    break
                last_t = None
                for r in rows:
                    ft = int(r["time"])
                    events[ft] = float(r["fundingRate"])
                    last_t = ft if last_t is None else max(last_t, ft)
                if len(rows) < 500 or last_t is None:
                    break
                page_start = last_t + 1
                if self.sleep_s:
                    time.sleep(self.sleep_s)
            self._save_json(cfile, {"events": events})
        lo = int(start_ms) - 3_600_000
        hi = int(end_ms) + 3_600_000
        return sorted((t, r) for t, r in events.items() if lo <= t <= hi)


# ---------------------------------------------------------------------------
# DB + fills collection (pure transform helpers separated for tests)
# ---------------------------------------------------------------------------

def mandate_stop_frac_approx(m):
    st = (m or {}).get("stop") or {}
    if st.get("mode") == "fixed" and st.get("bps"):
        return float(st["bps"]) / 10000.0
    return float(st.get("min_bps", 120.0)) / 10000.0


def shadow_pending_fill_rates(conn):
    rates = {}
    try:
        rows = conn.execute(
            "SELECT sleeve, status, COUNT(*) c FROM hl_shadow_pending WHERE status IN ('FILLED','CANCELLED') GROUP BY sleeve, status"
        ).fetchall()
        agg = {}
        for r in rows:
            d = agg.setdefault(r["sleeve"], {"FILLED": 0, "CANCELLED": 0})
            d[r["status"]] = int(r["c"])
        for sid, d in agg.items():
            tot = d["FILLED"] + d["CANCELLED"]
            rates[sid] = (d["FILLED"] / tot) if tot > 0 else None
    except Exception:
        pass
    return rates


def _row_val(r, key, default=None):
    try:
        keys = r.keys()
        if key not in keys:
            return default
    except AttributeError:
        if not isinstance(r, dict) or key not in r:
            return default
    v = r[key]
    return default if v is None else v


def _window_net_and_count(trades, ref_now_ms, window_ms):
    lo = int(ref_now_ms) - int(window_ms)
    sub = [float(t["net_pnl"]) for t in trades if t.get("close_ts_ms") is not None and lo <= int(t["close_ts_ms"]) <= int(ref_now_ms)]
    return round(sum(sub), 4), len(sub)


def build_testnet_sleeves(conn, closed_rows, open_rows, fills_raw, md, hl_cfg, cost_model=None, now_ms=None):
    cm = cost_model or COST_MODEL
    ref_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    mandates = hl_cfg.get("mandates") or {}
    label_to_m = {m.get("label"): (coin, m) for coin, m in mandates.items()}
    cap_default = float(hl_cfg.get("virtual_capital_usd") or 80.0)

    by_coin = {}
    for raw in fills_raw or []:
        norm = _norm_fill(raw)
        c = norm.get("coin") or raw.get("coin") or ""
        norm["coin"] = c
        by_coin.setdefault(c, []).append(norm)

    # Segment fills per coin into round trips and map 1-to-1 to closed DB rows per coin.
    segs_by_coin = {}
    for coin, fl in by_coin.items():
        s = segment_coin_fills(fl)
        segs_by_coin[coin] = s["closed"]

    rows_by_coin = {}
    for r in closed_rows:
        rows_by_coin.setdefault(r["coin"], []).append(r)
    matched_seg_for_row = {}
    used_seg_idx = {c: set() for c in rows_by_coin}
    for coin, rlist in rows_by_coin.items():
        rlist = sorted(rlist, key=lambda r: (int(r["open_ts_ms"] or 0), int(r["id"])))
        rlist_closed_sorted = sorted(rlist, key=lambda r: iso_to_ms(r["closed_at"]) or int(r["open_ts_ms"] or 0))
        segs = sorted(segs_by_coin.get(coin, []), key=lambda sg: sg[-1]["t_ms"])
        if len(segs) == len(rlist_closed_sorted):
            for r, sg in zip(rlist_closed_sorted, segs):
                matched_seg_for_row[int(r["id"])] = sg
        else:
            # Greedy nearest-by-close-time matching with 20-minute tolerance
            cand = []
            for r in rlist_closed_sorted:
                ct = iso_to_ms(r["closed_at"]) or int(r["open_ts_ms"] or 0)
                for si, sg in enumerate(segs):
                    cand.append((abs(sg[-1]["t_ms"] - ct), int(r["id"]), si))
            cand.sort()
            used_r = set()
            for diff, rid, si in cand:
                if rid in used_r or si in used_seg_idx[coin] or diff > 20 * 60_000:
                    continue
                row_obj = next(x for x in rlist_closed_sorted if int(x["id"]) == rid)
                matched_seg_for_row[rid] = segs[si]
                used_r.add(rid)
                used_seg_idx[coin].add(si)

    # Group closed rows into sleeves: active mandate labels first, plus extra strategy labels.
    groups = {}
    for coin, m in mandates.items():
        lbl = m.get("label") or coin
        groups.setdefault(lbl, {"id": f"tn:{lbl}", "label": lbl, "coin": coin, "kind": m.get("kind"), "m": m, "rows": []})
    for r in closed_rows:
        lbl = r["strategy"] or "(unlabeled/legacy)"
        if lbl not in groups:
            groups[lbl] = {"id": f"tn:{lbl}", "label": lbl, "coin": r["coin"], "kind": None, "m": None, "rows": []}
        groups[lbl]["rows"].append(r)

    open_cnt_by_strategy = {}
    for r in open_rows:
        lbl = r["strategy"] or "(unlabeled/legacy)"
        open_cnt_by_strategy[lbl] = open_cnt_by_strategy.get(lbl, 0) + 1

    # Preload market data for all needed coin windows and funding events
    coins_needed = {g["coin"] for g in groups.values() if g["rows"]} | set(by_coin.keys())
    if groups:
        all_open_ms = [int(r["open_ts_ms"]) for g in groups.values() for r in g["rows"] if r["open_ts_ms"]]
        if all_open_ms:
            now_ms = int(time.time() * 1000)
            md.price_map_for_range(sorted(coins_needed), min(all_open_ms) - 120_000, now_ms)
    fund_cache = {}
    out = []
    for lbl, g in sorted(groups.items(), key=lambda kv: kv[0]):
        m = g["m"]
        stop_frac_fb = mandate_stop_frac_approx(m) if m else 0.012
        equity_ref = cap_default
        restated_trades, raw_trades = [], []
        fill_matches = 0
        maker_shares = []
        fallback_refs_tot = 0
        for r in g["rows"]:
            open_ms = int(r["open_ts_ms"] or 0)
            close_ms = iso_to_ms(r["closed_at"]) or open_ms
            coin = r["coin"]
            if coin not in fund_cache:
                coin_rows = [rr for rr in closed_rows if rr["coin"] == coin]
                earliest = min(int(rr["open_ts_ms"] or 0) for rr in coin_rows)
                latest_close = max(iso_to_ms(rr["closed_at"]) or int(rr["open_ts_ms"] or 0) for rr in coin_rows)
                fund_cache[coin] = md.funding_events(coin, earliest - 3_600_000, max(latest_close, close_ms) + 3_600_000)
            sg = matched_seg_for_row.get(int(r["id"]))
            if sg:
                fill_matches += 1
                # Funding over closed trade window from DB open/close timestamps
                ev = fund_cache[coin]
                res = restated_fill_set(sg, lambda ts, c=coin: md.ref_price(c, ts), ev, open_ms, close_ms, cm)
                fallback_refs_tot += res["fallback_refs"]
                ms_share = res["maker_entry_share"]
                if ms_share is not None:
                    maker_shares.append(ms_share)
                r_raw_net = float(r["pnl"] if r["pnl"] is not None else (res["raw_gross_pnl"] - res["raw_fees_paid"]))
                r_raw_gross = res["raw_gross_pnl"]
                r_raw_fees = res["raw_fees_paid"]
                init_not = res["init_entry_notional"] or float(r["size"] or 0) * float(r["entry_price"] or 0)
                init_px = res["init_entry_px"] or float(r["entry_price"] or 0)
            else:
                notional = float(r["size"] or 0) * float(r["entry_price"] or 0)
                exit_not = float(r["size"] or 0) * float(r["exit_price"] or r["entry_price"] or 0)
                sgn = 1.0 if r["side"] == "BUY" else -1.0
                r_raw_net = float(r["pnl"] or 0.0)
                r_raw_fees = (notional + exit_not) * 0.00045
                r_raw_gross = r_raw_net + r_raw_fees
                res = {
                    "gross_pnl": sgn * (float(r["exit_price"] or 0) - float(r["entry_price"] or 0)) * float(r["size"] or 0),
                    "fees_paid": r_raw_fees,
                    "funding_paid": 0.0,
                    "net_pnl": r_raw_net,
                    "init_entry_notional": notional,
                    "init_entry_px": float(r["entry_price"] or 0),
                }
                init_not = notional
                init_px = float(r["entry_price"] or 0)
            risk_usd = initial_risk_usd(init_px, r["sl_price"], r["side"], init_not, stop_frac_fb)
            risk_usd = risk_usd if risk_usd > 1e-6 else max(init_not * 0.012, 1e-6)
            hold_h = max(0.0, (close_ms - open_ms) / 3_600_000.0)
            restated_trades.append({
                "net_pnl": res["net_pnl"], "gross_pnl": res["gross_pnl"],
                "fees_paid": res["fees_paid"], "funding_paid": res["funding_paid"],
                "r_multiple": res["net_pnl"] / risk_usd, "hold_hours": hold_h, "close_ts_ms": close_ms,
            })
            raw_trades.append({
                "net_pnl": r_raw_net, "gross_pnl": r_raw_gross,
                "fees_paid": r_raw_fees, "funding_paid": 0.0,
                "r_multiple": r_raw_net / risk_usd, "hold_hours": hold_h, "close_ts_ms": close_ms,
            })

        mfr = (statistics.mean(maker_shares) if maker_shares else None)
        metrics = compute_sleeve_metrics(restated_trades, equity_ref=equity_ref, maker_fill_rate=mfr,
                                        open_count=open_cnt_by_strategy.get(lbl, 0))
        raw_metrics = compute_sleeve_metrics(raw_trades, equity_ref=equity_ref, maker_fill_rate=mfr)
        out.append({
            "id": g["id"], "group": TESTNET_GROUP, "label": lbl,
            "coin": g["coin"], "kind": g["kind"],
            **metrics,
            "net_7d_usd": _window_net_and_count(restated_trades, ref_now_ms, 7 * 86_400_000)[0],
            "trades_7d": _window_net_and_count(restated_trades, ref_now_ms, 7 * 86_400_000)[1],
            "raw_testnet_net_pnl": round(sum(t["net_pnl"] for t in raw_trades), 4),
            "raw_testnet": raw_metrics,
            "fill_matched_trades": fill_matches,
            "fallback_price_refs": fallback_refs_tot,
            "basis_note": "Headline metrics = mainnet-restated; raw_testnet = recorded testnet pnl (net of testnet fees, pre-funding)",
        })
    return out


def build_shadow_sleeves(conn, hl_cfg, now_ms=None):
    ref_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    cfg_sleeves = list(hl_cfg.get("shadow_sleeves") or [])
    from . import hl_shadow_lab
    extra_fn = getattr(hl_shadow_lab, "all_shadow_sleeves", None)
    if extra_fn is not None:
        try:
            cfg_sleeves = extra_fn(hl_cfg)
        except Exception:
            pass
    meta_by_id = {s["id"]: s for s in cfg_sleeves if s.get("id")}
    db_sleeves = [r[0] for r in conn.execute("SELECT DISTINCT sleeve FROM hl_shadow_positions").fetchall()]
    all_ids = list(dict.fromkeys([s["id"] for s in cfg_sleeves if s.get("id")] + db_sleeves))
    closed = conn.execute("SELECT * FROM hl_shadow_positions WHERE status='CLOSED'").fetchall()
    open_cnt = {}
    for r in conn.execute("SELECT sleeve, COUNT(*) c FROM hl_shadow_positions WHERE status='OPEN' GROUP BY sleeve").fetchall():
        open_cnt[r["sleeve"]] = int(r["c"])
    mfr_map = shadow_pending_fill_rates(conn)

    by_s = {}
    for r in closed:
        by_s.setdefault(r["sleeve"], []).append(r)
    out = []
    for sid in all_ids:
        sl = meta_by_id.get(sid) or {}
        rows = by_s.get(sid, [])
        vcap = float(sl.get("virtual_capital_usd") or (100.0 if sid == "scalp_short_5m" else 120.0))
        trades = []
        for r in rows:
            close_ms = iso_to_ms(r["closed_at"]) or int(r["open_ts_ms"] or 0)
            open_ms = int(r["open_ts_ms"] or 0)
            risk = float(r["risk_usd"] or 0) or 1.0
            net = float(r["pnl"] or 0.0)
            gross = float(r["upnl"] if r["upnl"] is not None else (net + float(r["fees"] or 0) + float(r["funding_paid"] or 0)))
            trades.append({
                "net_pnl": net, "gross_pnl": gross,
                "fees_paid": float(r["fees"] or 0.0), "funding_paid": float(r["funding_paid"] or 0.0),
                "r_multiple": net / risk, "hold_hours": max(0.0, (close_ms - open_ms) / 3_600_000.0),
                "close_ts_ms": close_ms,
            })
        label = sl.get("label") or (f"{sid} (unlisted)" if sid not in meta_by_id else sid)
        out.append({
            "id": f"sh:{sid}", "sleeve_id": sid, "group": SHADOW_GROUP, "label": label,
            "kind": sl.get("kind"),
            **compute_sleeve_metrics(trades, equity_ref=vcap, maker_fill_rate=mfr_map.get(sid), open_count=open_cnt.get(sid, 0)),
            "net_7d_usd": _window_net_and_count(trades, ref_now_ms, 7 * 86_400_000)[0],
            "trades_7d": _window_net_and_count(trades, ref_now_ms, 7 * 86_400_000)[1],
            "basis_note": "Shadow sim on mainnet books; fees/slippage/HL funding already netted in pnl; funding_paid > 0 = paid",
        })
    return out


def build_paper_sleeves(conn, full_cfg, now_ms=None):
    ref_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    pv = full_cfg.get("perp_venues") or {}
    venue_ids = list(dict.fromkeys(list(pv.keys()) + [r[0] for r in conn.execute("SELECT DISTINCT venue FROM venue_paper_closed").fetchall()]))
    rows = conn.execute("SELECT * FROM venue_paper_closed").fetchall()
    by_v = {}
    for r in rows:
        by_v.setdefault(r["venue"], []).append(r)
    open_cnt = {}
    try:
        for r in conn.execute("SELECT venue, COUNT(*) c FROM venue_paper_positions GROUP BY venue").fetchall():
            open_cnt[r["venue"]] = int(r["c"])
    except Exception:
        pass

    out = []
    for vid in sorted(venue_ids):
        vc = venue_cfg(vid, full_cfg)
        risk_cfg = float(vc.get("risk_usd") or 1.5)
        vcap = float(vc.get("virtual_capital_usd") or 1000.0)
        fee_taker = float(vc.get("taker_fee_bps", 5.0))
        fee_maker = float(vc.get("maker_fee_bps", 2.0))
        trades = []
        has_new = False
        has_legacy = False
        for r in by_v.get(vid, []):
            close_ms = int(r["close_ts_ms"] or 0)
            open_ms = int(r["open_ts_ms"] or 0)
            net = float(r["pnl"] if r["pnl"] is not None else 0.0)
            stored_fees = _row_val(r, "fees_paid")
            if stored_fees is not None:
                has_new = True
                fees = float(stored_fees)
                funding = float(_row_val(r, "funding_paid", 0.0) or 0.0)
                gross = net + fees + funding
            else:
                has_legacy = True
                fee_bps = fee_maker if r["reason"] == "take_profit" else fee_taker
                pnl_calc, fees = trade_pnl(r["side"], float(r["size"]), float(r["entry_price"]), float(r["exit_price"]), fee_bps)
                funding = 0.0
                gross = net + fees
            trades.append({
                "net_pnl": net, "gross_pnl": gross, "fees_paid": fees, "funding_paid": funding,
                "r_multiple": (net / risk_cfg) if risk_cfg > 0 else None,
                "hold_hours": max(0.0, (close_ms - open_ms) / 3_600_000.0), "close_ts_ms": close_ms,
            })
        note = "Fees recomputed legacy; funding 0; R / risk_usd"
        if has_new and not has_legacy:
            note = "Stored exact fees (taker entry, maker TP) & HL hourly funding netted in pnl; R / risk_usd"
        elif has_new and has_legacy:
            note = "New rows: stored exact taker/maker fees + HL funding netted in pnl; legacy rows: legacy fee recompute, funding 0; R / risk_usd"
        out.append({
            "id": f"vp:{vid}", "venue": vid, "group": PAPER_GROUP, "label": f"{vid.upper()} paper DEX",
            "kind": (vc.get("signal") or {}).get("kind"),
            **compute_sleeve_metrics(trades, equity_ref=vcap, maker_fill_rate=None, open_count=open_cnt.get(vid, 0)),
            "net_7d_usd": _window_net_and_count(trades, ref_now_ms, 7 * 86_400_000)[0],
            "trades_7d": _window_net_and_count(trades, ref_now_ms, 7 * 86_400_000)[1],
            "basis_note": note,
        })
    return out


def weekly_system_summary(tn_sleeves, sh_sleeves, now_ms=None, days=7):
    """One weekly system line: total net across live (testnet restated) and shadow sleeves over trailing `days`."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    tn_net = round(sum(float(s.get("net_7d_usd") or 0.0) for s in tn_sleeves or []), 4)
    sh_net = round(sum(float(s.get("net_7d_usd") or 0.0) for s in sh_sleeves or []), 4)
    tn_n = sum(int(s.get("trades_7d") or 0) for s in tn_sleeves or [])
    sh_n = sum(int(s.get("trades_7d") or 0) for s in sh_sleeves or [])
    active_sleeves = sum(1 for s in list(tn_sleeves or []) + list(sh_sleeves or []) if int(s.get("trades_7d") or 0) > 0)
    start_ms = now_ms - int(days) * 86_400_000
    fmt = lambda ms: datetime.fromtimestamp(ms / 1000.0, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "window_days": int(days),
        "window_start_iso": fmt(start_ms),
        "window_end_iso": fmt(now_ms),
        "live_testnet_net_usd": tn_net,
        "shadow_net_usd": sh_net,
        "total_net_usd": round(tn_net + sh_net, 4),
        "live_testnet_trades": tn_n,
        "shadow_trades": sh_n,
        "total_trades": tn_n + sh_n,
        "sleeves_with_trades": active_sleeves,
        "basis": "Live = HL testnet mandates at mainnet-restated net (after fees/slip/HL funding); shadow = simulated mainnet net. Paper DEX excluded.",
        "line_text": f"last {int(days)}d system net {round(tn_net + sh_net, 4):+.2f} $ (live testnet restated {tn_net:+.2f} $ + shadow {sh_net:+.2f} $) across {tn_n + sh_n} closed trades ({active_sleeves} active sleeves)",
    }


# ---------------------------------------------------------------------------
# Report assembly + rendering + CLI entry
# ---------------------------------------------------------------------------

def build_ab_comparisons(tn_sleeves, sh_sleeves, hl_cfg):
    """Pair every Taste & Scale mandate with its no-add shadow sleeve."""
    from .hl_portfolio import pyramid_spec

    tn_by_label = {s.get("label"): s for s in tn_sleeves or []}
    sh_by_sid = {s.get("sleeve_id"): s for s in sh_sleeves or []}
    out = []
    for coin, m in sorted((hl_cfg.get("mandates") or {}).items()):
        pspec = pyramid_spec(m)
        if pspec is None:
            continue
        mlabel = m.get("label") or coin
        ts = tn_by_label.get(mlabel)
        no = sh_by_sid.get(f"ab_noadd_{coin}")
        if ts is None or no is None:
            continue
        ts_exp = ts.get("expectancy_usd")
        no_exp = no.get("expectancy_usd")
        diff = round(ts_exp - no_exp, 6) if (ts_exp is not None and no_exp is not None) else None
        raw_exp = (ts.get("raw_testnet") or {}).get("expectancy_usd")
        raw_diff = round(raw_exp - no_exp, 6) if (raw_exp is not None and no_exp is not None) else None
        insuff = bool(ts.get("insufficient_sample", True) or no.get("insufficient_sample", True))
        out.append({
            "coin": coin,
            "pair_label": f"{mlabel} vs no-add shadow",
            "mandate_label": mlabel,
            "ts_sleeve_id": ts.get("id"),
            "noadd_sleeve_id": no.get("id"),
            "ts_expectancy_usd": ts_exp,
            "ts_trade_count": ts.get("trade_count", 0),
            "ts_raw_expectancy_usd": raw_exp,
            "ts_net_pnl": ts.get("net_pnl"),
            "ts_raw_net_pnl": ts.get("raw_testnet_net_pnl"),
            "noadd_expectancy_usd": no_exp,
            "noadd_trade_count": no.get("trade_count", 0),
            "noadd_net_pnl": no.get("net_pnl"),
            "diff_usd": diff,
            "diff_raw_usd": raw_diff,
            "insufficient_sample": insuff,
            "flag": "insufficient sample" if insuff else "ok",
        })
    return out


def build_scorecard(conn=None, offline=False, md=None, fills_raw=None, now_ms=None, full_cfg=None):
    own = conn is None
    if own:
        conn = storage.connect()
    try:
        full_cfg = full_cfg or load_config()
        hl_cfg = full_cfg.get("hyperliquid_testnet") or {}
        closed_rows = conn.execute("SELECT * FROM hl_testnet_trades WHERE status='CLOSED'").fetchall()
        open_rows = conn.execute("SELECT * FROM hl_testnet_trades WHERE status='OPEN'").fetchall()

        if fills_raw is None and not offline:
            try:
                import hyperliquid.utils.constants as C
                from hyperliquid.info import Info
                agent_path = DATA_DIR / "hl_testnet_agent.json"
                master = (json.loads(agent_path.read_text()).get("master") if agent_path.exists() else "") or ""
                if master and closed_rows:
                    info = Info(C.TESTNET_API_URL, skip_ws=True)
                    start_ms = min(int(r["open_ts_ms"]) for r in closed_rows if r["open_ts_ms"]) - 30_000
                    end_ms = int(now_ms or time.time() * 1000)
                    raw = []
                    page_start = start_ms
                    seen_tids = set()
                    for _ in range(20):
                        batch = info.user_fills_by_time(master, page_start, end_ms) or []
                        new = [b for b in batch if b.get("tid") not in seen_tids]
                        for b in new:
                            seen_tids.add(b.get("tid"))
                        raw.extend(new)
                        if len(batch) < 2000 or not batch:
                            break
                        last_t = max(int(b["time"]) for b in batch)
                        if last_t <= page_start:
                            break
                        page_start = last_t + 1
                    fills_raw = raw
            except Exception:
                fills_raw = []
        fills_raw = fills_raw or []

        md = md or MainnetMarketData(offline=offline)
        ref_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        tn = build_testnet_sleeves(conn, closed_rows, open_rows, fills_raw, md, hl_cfg, now_ms=ref_now_ms)
        sh = build_shadow_sleeves(conn, hl_cfg, now_ms=ref_now_ms)
        vp = build_paper_sleeves(conn, full_cfg, now_ms=ref_now_ms)
        all_sl = tn + sh + vp
        ab_cmp = build_ab_comparisons(tn, sh, hl_cfg)
        weekly_sys = weekly_system_summary(tn, sh, now_ms=ref_now_ms)

        today = datetime.fromtimestamp(ref_now_ms / 1000.0, timezone.utc).strftime("%Y-%m-%d")
        report = {
            "date": today,
            "generated_at": utc_iso(),
            "cost_model": dict(COST_MODEL),
            "min_sample_trades": MIN_SAMPLE_TRADES,
            "ab_comparisons": ab_cmp,
            "weekly_system": weekly_sys,
            "methodology": {
                "weekly_system": "weekly_system nets closed trades over the trailing 7 days across live HL testnet mandates (mainnet-restated net) plus shadow sleeves; paused/excluded paper DEX sleeves omitted.",
                "flag_rule": f"Sleeves with fewer than {MIN_SAMPLE_TRADES} closed trades flagged 'insufficient sample'.",
                "testnet_raw": "DB hl_testnet_trades.pnl (gross closedPnl minus testnet fill fees; funding not netted in column).",
                "testnet_restated": "Actual testnet fills repriced at mainnet reference (HL mainnet 1m open at fill minute, or Binance USD-M perp 1m open same minute when HL 1m exceeds retention); taker 4.5 bps / maker 1.5 bps fees, 1.5 bps adverse taker slippage (0 maker slip), real HL mainnet hourly funding over (open, close].",
                "expectancy": "expectancy_usd = mean net PnL per closed trade; expectancy_r = mean net R per closed trade (R denominator = initial stop risk USD for testnet, risk_usd column for shadow/paper).",
                "max_drawdown": "Max peak-to-trough drawdown on cumulative closed-trade net USD curve (ordered by close time).",
                "ab_pyramid": "A/B pairs each Taste & Scale testnet mandate (restated headline, raw also shown) with a shadow sleeve using identical signal/SL/TP/entry-mode params but full target size at entry and zero pyramid adds. diff_usd = T&S restated exp - no-add shadow exp.",
                "sharpe_daily": "Annualized sqrt(365) Sharpe of daily net USD returns normalized by reference equity, zero-filled over calendar days from first to last close date.",
                "maker_fill_rate": "Testnet: share of entry notional filled passively (crossed=False); shadow: FILLED/(FILLED+CANCELLED) limit orders; paper DEX: null (immediate market-style fills).",
                "funding_sign": "funding_paid > 0 = net cost paid by sleeve; < 0 = net funding received.",
            },
            "sleeves": all_sl,
            "by_group": {
                TESTNET_GROUP: tn,
                SHADOW_GROUP: sh,
                PAPER_GROUP: vp,
            },
        }
        return report
    finally:
        if own:
            conn.close()


def _fmt_usd_signed(v):
    if v is None:
        return "—"
    v = float(v)
    return f"-${abs(v):.2f}" if v < -0.004 else (f"+${v:.2f}" if v > 0.004 else "$0.00")


def _fmt_pct(v):
    return f"{v * 100:.1f}%" if v is not None else "—"


def _fmt_num(v, digits=2, signed=False):
    if v is None:
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def _md_row(cells):
    return "| " + " | ".join(str(c) for c in cells) + " |"


def render_scorecard_md(report):
    lines = [
        f"# Perp sleeve scorecard — {report['date']}",
        "",
        f"Generated `{report['generated_at']}` · Cost model: taker {COST_MODEL['taker_fee_bps']} bps, maker {COST_MODEL['maker_fee_bps']} bps, slip {COST_MODEL['slippage_bps']} bps (taker only), real HL mainnet funding. Flag: <{report['min_sample_trades']} closed trades = `insufficient sample`.",
        f"**Weekly system (last 7d):** total net **{_fmt_usd_signed((report.get('weekly_system') or {}).get('total_net_usd'))}** — live testnet restated {_fmt_usd_signed((report.get('weekly_system') or {}).get('live_testnet_net_usd'))} ({(report.get('weekly_system') or {}).get('live_testnet_trades', 0)} trades) + shadow {_fmt_usd_signed((report.get('weekly_system') or {}).get('shadow_net_usd'))} ({(report.get('weekly_system') or {}).get('shadow_trades', 0)} trades); paper DEX excluded. Window `{(report.get('weekly_system') or {}).get('window_start_iso', '')}` to `{(report.get('weekly_system') or {}).get('window_end_iso', '')}`.",
        "",
        "## HL testnet mandates (raw vs mainnet-restated)",
        "",
        _md_row(["Mandate", "N (open)", "Win%", "Avg R", "Exp R", "Exp $", "Raw net $", "Restated net $", "Fees $", "Fund $", "MaxDD $", "Sharpe", "Maker%", "Hold h", "Flag"]),
        _md_row(["---"] * 15),
    ]
    for s in report["by_group"][TESTNET_GROUP]:
        lines.append(_md_row([
            s["label"], f"{s['trade_count']} ({s['open_count']})", _fmt_pct(s["win_rate"]),
            _fmt_num(s["avg_r"], 2, True), _fmt_num(s["expectancy_r"], 2, True), _fmt_num(s["expectancy_usd"], 3, True),
            _fmt_num(s["raw_testnet_net_pnl"], 2, True), _fmt_num(s["net_pnl"], 2, True),
            _fmt_num(s["fees_paid"], 2), _fmt_num(s["funding_paid"], 2, True),
            _fmt_num(s["max_drawdown_usd"], 2), _fmt_num(s["sharpe_daily"], 2),
            _fmt_pct(s["maker_fill_rate"]), _fmt_num(s["avg_hold_hours"], 1),
            "insufficient sample" if s["insufficient_sample"] else "ok",
        ]))

    lines += [
        "",
        "## Shadow sleeves (mainnet books, simulated)",
        "",
        _md_row(["Sleeve", "N (open)", "Win%", "Avg R", "Exp R", "Exp $", "Gross $", "Fees $", "Fund $", "Net $", "MaxDD $", "Sharpe", "Maker%", "Hold h", "Flag"]),
        _md_row(["---"] * 15),
    ]
    for s in report["by_group"][SHADOW_GROUP]:
        lines.append(_md_row([
            s["label"], f"{s['trade_count']} ({s['open_count']})", _fmt_pct(s["win_rate"]),
            _fmt_num(s["avg_r"], 2, True), _fmt_num(s["expectancy_r"], 2, True), _fmt_num(s["expectancy_usd"], 3, True),
            _fmt_num(s["gross_pnl"], 2, True), _fmt_num(s["fees_paid"], 2), _fmt_num(s["funding_paid"], 2, True),
            _fmt_num(s["net_pnl"], 2, True), _fmt_num(s["max_drawdown_usd"], 2), _fmt_num(s["sharpe_daily"], 2),
            _fmt_pct(s["maker_fill_rate"]), _fmt_num(s["avg_hold_hours"], 1),
            "insufficient sample" if s["insufficient_sample"] else "ok",
        ]))

    lines += [
        "",
        "## Paper DEX sleeves",
        "",
        _md_row(["Venue", "N (open)", "Win%", "Avg R", "Exp R", "Exp $", "Fees $", "Net $", "MaxDD $", "Sharpe", "Hold h", "Flag"]),
        _md_row(["---"] * 12),
    ]
    for s in report["by_group"][PAPER_GROUP]:
        lines.append(_md_row([
            s["label"], f"{s['trade_count']} ({s['open_count']})", _fmt_pct(s["win_rate"]),
            _fmt_num(s["avg_r"], 2, True), _fmt_num(s["expectancy_r"], 2, True), _fmt_num(s["expectancy_usd"], 3, True),
            _fmt_num(s["fees_paid"], 2), _fmt_num(s["net_pnl"], 2, True), _fmt_num(s["max_drawdown_usd"], 2),
            _fmt_num(s["sharpe_daily"], 2), _fmt_num(s["avg_hold_hours"], 1),
            "insufficient sample" if s["insufficient_sample"] else "ok",
        ]))

    ab = report.get("ab_comparisons") or []
    if ab:
        lines += ["", "## Pyramiding A/B (Taste & Scale vs no-add shadow)", "", _md_row(["Pair", "T&S restated exp $ (N)", "No-add shadow exp $ (N)", "Diff $", "Flag"]), _md_row(["---"] * 5)]
        for a in ab:
            lines.append(_md_row([
                a["pair_label"], f"{_fmt_num(a.get('ts_expectancy_usd'), 3, True)} ({a.get('ts_trade_count', 0)})",
                f"{_fmt_num(a.get('noadd_expectancy_usd'), 3, True)} ({a.get('noadd_trade_count', 0)})",
                _fmt_num(a.get("diff_usd"), 3, True), a.get("flag", ""),
            ]))

    ranked = [s for s in report["sleeves"] if not s["insufficient_sample"] and s["expectancy_usd"] is not None]
    ranked.sort(key=lambda s: s["expectancy_usd"], reverse=True)
    lines += ["", "## Notes", ""]
    if ranked:
        best, worst = ranked[0], ranked[-1]
        lines.append(f"- Largest sufficient-sample net expectancy: **{best['label']}** ({_fmt_num(best['expectancy_usd'], 3, True)} $/trade, N={best['trade_count']}); lowest: **{worst['label']}** ({_fmt_num(worst['expectancy_usd'], 3, True)} $/trade, N={worst['trade_count']}).")
    else:
        lines.append("- Every sleeve has fewer than 30 closed trades — all are flagged `insufficient sample`.")
    lines.append("- `funding_paid` > 0 means funding cost paid; < 0 means funding received. Raw testnet PnL column does not net funding.")
    lines.append("- Testnet restated reference is 1m candle open at fill minute (HL mainnet 1m where retained, else Binance USD-M perp 1m open at same minute).")
    return "\n".join(lines) + "\n"


def write_scorecard_reports(report, reports_dir=None):
    d = Path(reports_dir or REPORTS_DIR)
    d.mkdir(parents=True, exist_ok=True)
    date_str = report["date"]
    json_path = d / f"scorecard_{date_str}.json"
    md_path = d / f"scorecard_{date_str}.md"
    tmp = json_path.with_name(f"{json_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, json_path)
    md_path.write_text(render_scorecard_md(report), encoding="utf-8")
    return str(json_path), str(md_path)
