"""Shared paper perpetual trading engine for multi-DEX sleeves.

Uses public market data via VenueAdapter instances and simulates fills locally
with explicit taker/maker fee and slippage assumptions. Never signs or sends a
real exchange order. One net position per (venue, coin).
"""
import json
import signal
import time
import urllib.request

from . import storage
from .config import load_config
from .hl_portfolio import compute_signal_series, direction_allows, stop_frac_at
from .storage import kv_get, kv_set, log_signal
from .venues import assert_paper_only, get_venue

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS venue_paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue TEXT NOT NULL,
    coin TEXT NOT NULL,
    side TEXT NOT NULL,
    size REAL NOT NULL,
    entry_price REAL NOT NULL,
    sl_price REAL NOT NULL,
    tp_price REAL NOT NULL,
    leverage REAL NOT NULL,
    margin_usd REAL NOT NULL,
    risk_usd REAL NOT NULL,
    open_ts_ms INTEGER NOT NULL,
    mandate TEXT,
    funding_paid REAL NOT NULL DEFAULT 0,
    last_funding_ts_ms INTEGER
);
CREATE TABLE IF NOT EXISTS venue_paper_closed (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue TEXT NOT NULL,
    coin TEXT NOT NULL,
    side TEXT NOT NULL,
    size REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    pnl REAL NOT NULL,
    reason TEXT NOT NULL,
    open_ts_ms INTEGER,
    close_ts_ms INTEGER NOT NULL,
    fees_paid REAL,
    funding_paid REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_vpp_venue ON venue_paper_positions(venue);
CREATE INDEX IF NOT EXISTS idx_vpc_venue ON venue_paper_closed(venue);
"""

DEFAULT_SIGNAL = {"kind": "ema_state", "tf_min": 15, "params": {"fast": 9, "slow": 21, "min_adx": 20}}
HOUR_MS = 3_600_000
HL_MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_ENTRY_WINDOW_MS = 90_000
_FUND_FETCH_TS = {}


def default_hl_funding_fetcher(coin, start_ms, end_ms):
    """Read-only public HL mainnet fundingHistory -> sorted [(time_ms, fundingRate)]."""
    out = []
    cur = int(start_ms)
    end_ms = int(end_ms)
    while cur <= end_ms:
        payload = json.dumps({"type": "fundingHistory", "coin": coin, "startTime": cur, "endTime": end_ms}).encode("utf-8")
        req = urllib.request.Request(HL_MAINNET_INFO_URL, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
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


def default_venue_cfg(venue_id):
    defaults = {
        "dydx": ["BTC", "ETH", "SOL"],
        "aster": ["BTC", "ETH", "SOL"],
        "lighter": ["BTC", "ETH", "SOL"],
        "hyperliquid": ["BTC", "ETH"],
    }
    return {
        "enabled": True,
        "execution_mode": "paper",
        "virtual_capital_usd": 1000.0,
        "leverage": 5.0,
        "risk_usd": 1.5,
        "max_margin_per_position_usd": 30.0,
        "max_positions": 4,
        "min_order_notional_usd": 10.0,
        "stop": {"mode": "fixed", "bps": 150},
        "tp_rr": 1.5,
        "exit_flip": True,
        "direction": "both",
        "taker_fee_bps": 5.0,
        "maker_fee_bps": 2.0,
        "slip_bps": 2.0,
        "cooldown_min": 20,
        "coins": defaults.get(venue_id, ["BTC", "ETH"]),
        "signal": dict(DEFAULT_SIGNAL),
    }


def venue_cfg(venue_id, full_cfg=None):
    full_cfg = full_cfg if full_cfg is not None else load_config()
    base = default_venue_cfg(venue_id)
    base.update((full_cfg.get("perp_venues") or {}).get(venue_id, {}))
    base["execution_mode"] = base.get("execution_mode", "paper")
    return base


def ensure_tables(conn):
    conn.executescript(SCHEMA_SQL)
    pos_cols = {r[1] for r in conn.execute("PRAGMA table_info(venue_paper_positions)").fetchall()}
    if "funding_paid" not in pos_cols:
        conn.execute("ALTER TABLE venue_paper_positions ADD COLUMN funding_paid REAL NOT NULL DEFAULT 0")
    if "last_funding_ts_ms" not in pos_cols:
        conn.execute("ALTER TABLE venue_paper_positions ADD COLUMN last_funding_ts_ms INTEGER")
    cl_cols = {r[1] for r in conn.execute("PRAGMA table_info(venue_paper_closed)").fetchall()}
    if "fees_paid" not in cl_cols:
        conn.execute("ALTER TABLE venue_paper_closed ADD COLUMN fees_paid REAL")
    if "funding_paid" not in cl_cols:
        conn.execute("ALTER TABLE venue_paper_closed ADD COLUMN funding_paid REAL NOT NULL DEFAULT 0")
    conn.commit()


def entry_slip_price(side, px, slip_bps):
    return px * (1.0 + slip_bps / 10000.0) if side == "BUY" else px * (1.0 - slip_bps / 10000.0)


def exit_slip_price(side, px, slip_bps):
    return px * (1.0 - slip_bps / 10000.0) if side == "BUY" else px * (1.0 + slip_bps / 10000.0)


def trade_pnl(side, size, entry_eff, exit_eff, entry_fee_bps, exit_fee_bps=None):
    """Return (pnl_before_funding, total_fees).

    With exit_fee_bps supplied: taker entry_fee_bps on entry leg, exit_fee_bps on exit leg.
    With exit_fee_bps omitted: legacy single blended rate (kept for legacy closed rows).
    """
    sgn = 1.0 if side == "BUY" else -1.0
    gross = sgn * (exit_eff - entry_eff) * size
    if exit_fee_bps is None:
        fees = (entry_eff + exit_eff) * size * (entry_fee_bps / 10000.0) * 0.5
    else:
        fees = (entry_eff * (entry_fee_bps / 10000.0) + exit_eff * (exit_fee_bps / 10000.0)) * size
    return round(gross - fees, 6), round(fees, 6)


def position_upnl(side, size, entry_px, mark_px):
    sgn = 1.0 if side == "BUY" else -1.0
    return round(sgn * (mark_px - entry_px) * size, 4)


def _accrue_open_funding(conn, rows, now_ms, fetcher=None, throttle_ms=120_000):
    """Accrue settled HL hourly funding up to the last completed hour boundary.

    Returns {position_id: (funding_paid_total, last_funding_ts_ms)}. Positive funding_paid =
    cost paid (BUY pays positive rate, SELL receives it); negative = net funding received.
    On fetch failure, advances nothing so no hour is skipped.
    """
    out = {}
    if not rows:
        return out
    fetcher = fetcher or default_hl_funding_fetcher
    target_hr = (int(now_ms) // HOUR_MS) * HOUR_MS
    for r in rows:
        f_paid = float(r["funding_paid"] or 0.0)
        last_ft = int(r["last_funding_ts_ms"] or r["open_ts_ms"])
        if last_ft >= target_hr:
            out[r["id"]] = (f_paid, last_ft)
            continue
        ent_ts = _FUND_FETCH_TS.get(r["id"], 0)
        if now_ms - ent_ts < throttle_ms and ent_ts > 0:
            out[r["id"]] = (f_paid, last_ft)
            continue
        try:
            evs = fetcher(r["coin"], last_ft, now_ms)
            fund_add = 0.0
            sgn = 1.0 if r["side"] == "BUY" else -1.0
            for ft, rate in evs or []:
                if last_ft < int(ft) <= target_hr:
                    fund_add += sgn * float(rate) * float(r["size"]) * float(r["entry_price"])
            new_last = target_hr
            f_paid = round(f_paid + fund_add, 8)
            conn.execute(
                "UPDATE venue_paper_positions SET funding_paid=?, last_funding_ts_ms=? WHERE id=?",
                (f_paid, new_last, r["id"]),
            )
            _FUND_FETCH_TS[r["id"]] = now_ms
            out[r["id"]] = (f_paid, new_last)
        except Exception as e:
            log_signal(conn, f"venue_paper_funding", r["coin"], "VP_FUND_ERR", f"{r['id']}", f"{type(e).__name__}: {str(e)[:80]}")
            out[r["id"]] = (f_paid, last_ft)
    return out


def _close_row(conn, venue, row, exit_px_raw, reason, fee_taker_bps, fee_maker_bps, slip_bps, now_ms, funding_paid=0.0):
    side = row["side"]
    exit_eff = exit_slip_price(side, exit_px_raw, slip_bps if reason != "take_profit" else 0.0)
    entry_eff = row["entry_price"]
    exit_fee_bps = fee_maker_bps if reason == "take_profit" else fee_taker_bps
    pnl_after_fees, fees = trade_pnl(side, row["size"], entry_eff, exit_eff, fee_taker_bps, exit_fee_bps)
    funding_paid = round(float(funding_paid or 0.0), 6)
    pnl = round(pnl_after_fees - funding_paid, 6)
    conn.execute("DELETE FROM venue_paper_positions WHERE id=?", (row["id"],))
    conn.execute(
        "INSERT INTO venue_paper_closed(venue, coin, side, size, entry_price, exit_price, pnl, reason, open_ts_ms, close_ts_ms, fees_paid, funding_paid) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (venue, row["coin"], side, row["size"], round(entry_eff, 8), round(exit_eff, 8), pnl, reason, row["open_ts_ms"], now_ms, round(fees, 6), funding_paid),
    )
    kv_set(conn, f"vp_cd_{venue}_{row['coin']}", str(now_ms))
    log_signal(
        conn, f"{venue}_paper", row["coin"], "VP_CLOSE", reason,
        f"{side} {row['size']:.6g} exit={exit_eff:.6g} pnl=${pnl:+.4f} fees=${fees:.4f} funding_paid=${funding_paid:+.4f}",
    )
    return pnl


def _open_position(conn, venue, coin, side, mark, sl_frac, cfg, now_ms, label):
    lev = float(cfg.get("leverage", 5.0))
    risk_usd = min(float(cfg.get("risk_usd", 1.5)), float(cfg.get("max_risk_per_trade_usd", cfg.get("risk_usd", 1.5))))
    tp_rr = float(cfg.get("tp_rr", 2.0))
    slip = float(cfg.get("slip_bps", 2.0))
    entry_eff = entry_slip_price(side, mark, slip)
    sgn = 1.0 if side == "BUY" else -1.0
    sl_px = entry_eff * (1.0 - sgn * sl_frac)
    tp_px = entry_eff * (1.0 + sgn * sl_frac * tp_rr)
    max_not = float(cfg.get("max_margin_per_position_usd", 30.0)) * lev
    notional = min(risk_usd / sl_frac, max_not)
    if notional < float(cfg.get("min_order_notional_usd", 10.0)):
        return None
    margin_usd = notional / lev
    size = notional / entry_eff
    cur = conn.execute(
        "INSERT INTO venue_paper_positions(venue, coin, side, size, entry_price, sl_price, tp_price, leverage, margin_usd, risk_usd, open_ts_ms, mandate, funding_paid, last_funding_ts_ms) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
        (venue, coin, side, size, entry_eff, sl_px, tp_px, lev, margin_usd, risk_usd, now_ms, label, now_ms),
    )
    log_signal(
        conn, f"{venue}_paper", coin, "VP_OPEN", label,
        f"{side} size={size:.6g} entry={entry_eff:.6g} SL={sl_px:.6g} TP={tp_px:.6g} risk=${risk_usd:.2f} {lev:g}x",
    )
    return cur.lastrowid


def _marks_safe(adapter, fallback, extra_coins=None):
    coins = set(extra_coins or [])
    for item in fallback or []:
        try:
            c = item["coin"] if not isinstance(item, str) else item
        except Exception:
            continue
        if c:
            coins.add(c)
    try:
        bm = getattr(adapter, "book_mids", None)
        if callable(bm) and coins:
            m = bm(sorted(coins))
        else:
            m = adapter.mids()
        return {k: float(v) for k, v in (m or {}).items() if v}, None
    except Exception as e:
        return {}, f"{type(e).__name__}: {str(e)[:100]}"


def entry_window_open(now_ms, close_ms, tf_min, entry_window_ms=DEFAULT_ENTRY_WINDOW_MS):
    """True only inside [close_ms, close_ms + min(tf_ms, entry_window_ms)] (no mid-bar stale entries)."""
    span_ms = int(tf_min) * 60_000
    win = min(span_ms, int(entry_window_ms or DEFAULT_ENTRY_WINDOW_MS))
    return close_ms <= int(now_ms) <= close_ms + win


def tick_venue_paper(conn, venue_id, full_cfg=None, adapter=None, now_ms=None, funding_fetcher=None):
    full_cfg = full_cfg if full_cfg is not None else load_config()
    cfg = venue_cfg(venue_id, full_cfg)
    assert_paper_only(cfg)
    ensure_tables(conn)
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    adapter = adapter or get_venue(venue_id)
    running = cfg.get("enabled", True) and kv_get(conn, f"vp_running_{venue_id}", "1") == "1"

    open_rows = conn.execute("SELECT * FROM venue_paper_positions WHERE venue=?", (venue_id,)).fetchall()
    if not cfg.get("enabled", True) and not open_rows:
        return {"venue": venue_id, "enabled": False, "running": False, "closed": 0, "opened": 0}
    coins_cfg = cfg.get("coins") or adapter.default_coins()
    marks, m_err = _marks_safe(adapter, open_rows, extra_coins=coins_cfg if running else None)
    fund_map = _accrue_open_funding(conn, open_rows, now_ms, fetcher=funding_fetcher)

    fee_taker = float(cfg.get("taker_fee_bps", 5.0))
    fee_maker = float(cfg.get("maker_fee_bps", 2.0))
    slip = float(cfg.get("slip_bps", 2.0))

    closed_now = 0
    for row in open_rows:
        coin = row["coin"]
        mark = marks.get(coin)
        if not mark or mark <= 0:
            continue
        f_paid = fund_map.get(row["id"], (float(row["funding_paid"] or 0.0), 0))[0]
        side = row["side"]
        reason = None
        exit_px = None
        if side == "BUY":
            if mark <= row["sl_price"]:
                reason, exit_px = "stop_loss", row["sl_price"]
            elif mark >= row["tp_price"]:
                reason, exit_px = "take_profit", row["tp_price"]
        else:
            if mark >= row["sl_price"]:
                reason, exit_px = "stop_loss", row["sl_price"]
            elif mark <= row["tp_price"]:
                reason, exit_px = "take_profit", row["tp_price"]
        if reason:
            _close_row(conn, venue_id, row, exit_px, reason, fee_taker, fee_maker, slip, now_ms, funding_paid=f_paid)
            closed_now += 1
    conn.commit()

    if not running:
        return {"venue": venue_id, "running": False, "closed": closed_now, "opened": 0}

    # Signal-driven exits & entries on closed candles
    sig_cfg = cfg.get("signal") or DEFAULT_SIGNAL
    tf_min = int(sig_cfg.get("tf_min", 15))
    kind = sig_cfg.get("kind", "ema_cross")
    params = sig_cfg.get("params") or {}
    coins = coins_cfg
    max_pos = int(cfg.get("max_positions", 4))
    cd_ms = int(float(cfg.get("cooldown_min", 20)) * 60_000)
    entry_win_ms = int(cfg.get("entry_window_ms", DEFAULT_ENTRY_WINDOW_MS) or DEFAULT_ENTRY_WINDOW_MS)

    open_after_sl = {r["coin"]: r for r in conn.execute("SELECT * FROM venue_paper_positions WHERE venue=?", (venue_id,)).fetchall()}
    cur_open = len(open_after_sl)
    used_margin = sum(r["margin_usd"] for r in open_after_sl.values())
    cap_margin = float(cfg.get("virtual_capital_usd", 1000.0)) * 0.8

    opened = 0
    for coin in coins:
        mark = marks.get(coin)
        if not mark or mark <= 0:
            continue
        try:
            tf = adapter.candles(coin, tf_min, limit=320)
            if len(tf["c"]) < 60:
                continue
            dirs, atr_tf = compute_signal_series(tf, kind, params)
            i = len(dirs) - 1
            sdir = dirs[i]
            sct = int(tf["close_t"][i])
        except Exception as e:
            print(f"[{venue_id}] signal {coin} error: {type(e).__name__}: {str(e)[:100]}", flush=True)
            continue

        row = open_after_sl.get(coin)
        if row is not None:
            pos_dir = 1 if row["side"] == "BUY" else -1
            if cfg.get("exit_flip", False) and sdir == -pos_dir and sdir != 0:
                f_paid = fund_map.get(row["id"], (float(row["funding_paid"] or 0.0), 0))[0]
                _close_row(conn, venue_id, row, mark, "exit_flip", fee_taker, fee_maker, slip, now_ms, funding_paid=f_paid)
                open_after_sl.pop(coin, None)
                cur_open -= 1
                used_margin -= row["margin_usd"]
            continue

        if not entry_window_open(now_ms, sct, tf_min, entry_win_ms):
            continue
        if sct <= int(kv_get(conn, f"vp_lastsig_{venue_id}_{coin}", "0") or "0"):
            continue
        if cur_open >= max_pos or not direction_allows(sdir, cfg.get("direction", "both")):
            continue
        last_cd = float(kv_get(conn, f"vp_cd_{venue_id}_{coin}", "0") or "0")
        if now_ms - last_cd < cd_ms:
            continue
        side = "BUY" if sdir > 0 else "SELL"
        sl_frac = stop_frac_at(cfg.get("stop") or {"mode": "fixed", "bps": 180}, i, atr_tf, tf["c"], gate_min_stop=30.0)
        margin_est = min(float(cfg.get("risk_usd", 1.5)) / sl_frac, float(cfg.get("max_margin_per_position_usd", 30.0)) * float(cfg.get("leverage", 5.0))) / float(cfg.get("leverage", 5.0))
        if used_margin + margin_est > cap_margin:
            continue
        pid = _open_position(conn, venue_id, coin, side, mark, sl_frac, cfg, now_ms, f"{kind} {tf_min}m")
        if pid is not None:
            kv_set(conn, f"vp_lastsig_{venue_id}_{coin}", str(sct))
            opened += 1
            cur_open += 1
            used_margin += margin_est
            row2 = conn.execute("SELECT * FROM venue_paper_positions WHERE id=?", (pid,)).fetchone()
            if row2:
                open_after_sl[coin] = row2

    return {"venue": venue_id, "running": True, "closed": closed_now, "opened": opened, "error": m_err}


def build_venue_snapshot(conn, venue_id, full_cfg=None, adapter=None):
    full_cfg = full_cfg if full_cfg is not None else load_config()
    cfg = venue_cfg(venue_id, full_cfg)
    assert_paper_only(cfg)
    ensure_tables(conn)
    adapter = adapter or get_venue(venue_id)
    now_ms = int(time.time() * 1000)

    positions = conn.execute("SELECT * FROM venue_paper_positions WHERE venue=? ORDER BY open_ts_ms DESC", (venue_id,)).fetchall()
    closed = conn.execute("SELECT * FROM venue_paper_closed WHERE venue=? ORDER BY id DESC LIMIT 12", (venue_id,)).fetchall()
    realized = conn.execute("SELECT COALESCE(SUM(pnl),0) FROM venue_paper_closed WHERE venue=?", (venue_id,)).fetchone()[0] or 0.0
    marks, err = _marks_safe(adapter, positions)

    pos_out = []
    upnl_sum = 0.0
    margin_sum = 0.0
    fund_open_sum = 0.0
    for r in positions:
        m = marks.get(r["coin"]) or r["entry_price"]
        up = position_upnl(r["side"], r["size"], r["entry_price"], m)
        f_p = float(r["funding_paid"] or 0.0)
        upnl_sum += up
        fund_open_sum += f_p
        margin_sum += r["margin_usd"]
        lev = r["leverage"]
        roe = (m - r["entry_price"]) / r["entry_price"] * (1 if r["side"] == "BUY" else -1) * lev * 100.0 if r["entry_price"] else 0.0
        pos_out.append({
            "id": r["id"], "coin": r["coin"], "side": r["side"], "size": r["size"],
            "entry_price": r["entry_price"], "mark_price": m, "upnl": round(up, 4),
            "funding_paid": round(f_p, 6),
            "roe_pct": round(roe, 2), "sl_price": r["sl_price"], "tp_price": r["tp_price"],
            "sl_pct": round(-abs(r["entry_price"] - r["sl_price"]) / r["entry_price"] * 100, 2),
            "tp_pct": round(abs(r["tp_price"] - r["entry_price"]) / r["entry_price"] * 100, 2),
            "leverage": lev, "margin_usd": r["margin_usd"], "risk_usd": r["risk_usd"],
            "mandate": r["mandate"] or "", "age_min": max(0, int((now_ms - r["open_ts_ms"]) / 60_000)),
        })

    closed_out = []
    for c in closed:
        ts = c["close_ts_ms"] or now_ms
        closed_out.append({
            "id": c["id"], "coin": c["coin"], "side": c["side"], "size": c["size"],
            "entry_price": c["entry_price"], "exit_price": c["exit_price"], "pnl": round(c["pnl"], 4),
            "reason": c["reason"], "time": time.strftime("%H:%M:%S", time.localtime(ts / 1000.0)),
        })

    base_cap = float(cfg.get("virtual_capital_usd", 1000.0))
    eq = base_cap + realized + upnl_sum - fund_open_sum
    running = bool(cfg.get("enabled", True)) and kv_get(conn, f"vp_running_{venue_id}", "1") == "1"
    sig = cfg.get("signal") or DEFAULT_SIGNAL
    return {
        "venue": venue_id,
        "display_name": adapter.display_name,
        "execution_mode": "paper",
        "running": running,
        "equity": round(eq, 2),
        "base_capital": round(base_cap, 2),
        "realized_pnl": round(realized, 4),
        "unrealized_pnl": round(upnl_sum - fund_open_sum, 4),
        "funding_paid_open": round(fund_open_sum, 6),
        "free_usdc": round(max(0.0, eq - margin_sum), 2),
        "margin_used": round(margin_sum, 2),
        "open_count": len(pos_out),
        "max_open_positions": int(cfg.get("max_positions", 4)),
        "positions": pos_out,
        "closed": closed_out,
        "closed_count": int(conn.execute("SELECT COUNT(*) FROM venue_paper_closed WHERE venue=?", (venue_id,)).fetchone()[0]),
        "strategy": f"{sig.get('kind')} {sig.get('tf_min')}m · TP {float(cfg.get('tp_rr', 2.0)):g}R · {float(cfg.get('leverage', 5.0)):g}x · {', '.join(cfg.get('coins') or [])}",
        "error_note": err or "",
    }


def perform_venue_action(conn, venue_id, action):
    full_cfg = load_config()
    cfg = venue_cfg(venue_id, full_cfg)
    assert_paper_only(cfg)
    ensure_tables(conn)
    adapter = get_venue(venue_id)
    now_ms = int(time.time() * 1000)
    if action == "toggle-on":
        kv_set(conn, f"vp_running_{venue_id}", "1")
        log_signal(conn, f"{venue_id}_paper", venue_id, "VP_TOGGLE", "toggle-on", "paper sleeve started")
        return {"ok": True, "action": action, "running": True}
    if action in ("toggle-off", "flatten"):
        marks, _ = _marks_safe(adapter, [])
        rows = conn.execute("SELECT * FROM venue_paper_positions WHERE venue=?", (venue_id,)).fetchall()
        fmap = _accrue_open_funding(conn, rows, now_ms, throttle_ms=0)
        for r in rows:
            exit_px = marks.get(r["coin"]) or r["entry_price"]
            f_p = fmap.get(r["id"], (float(r["funding_paid"] or 0.0), 0))[0]
            _close_row(conn, venue_id, r, exit_px, "manual_stop", float(cfg.get("taker_fee_bps", 5.0)), float(cfg.get("maker_fee_bps", 2.0)), float(cfg.get("slip_bps", 2.0)), now_ms, funding_paid=f_p)
        if action == "toggle-off":
            kv_set(conn, f"vp_running_{venue_id}", "0")
        log_signal(conn, f"{venue_id}_paper", venue_id, "VP_TOGGLE", action, f"closed {len(rows)} paper positions")
        return {"ok": True, "action": action, "closed_positions": len(rows), "running": action != "toggle-off"}
    raise ValueError(f"Unknown venue paper action {action!r}")


class _VenueTickTimeout(BaseException):
    pass


def run_venue_paper_loop():
    import threading
    full_cfg = load_config()
    venues = [v for v in ((full_cfg.get("perp_venues") or {}).keys() or ["dydx", "aster", "lighter"]) if venue_cfg(v, full_cfg).get("enabled", True)]
    conn = storage.connect()
    ensure_tables(conn)
    stop_flag = {"stop": False}

    def _sig(_a, _b):
        stop_flag["stop"] = True

    tick_timeout = float(full_cfg.get("venue_paper_tick_timeout_sec", 90) or 90)
    use_alarm = threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer")

    def _on_alarm(_a, _b):
        raise _VenueTickTimeout(f"venue tick exceeded {tick_timeout:.0f}s")

    if use_alarm:
        signal.signal(signal.SIGALRM, _on_alarm)

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    interval = int(full_cfg.get("venue_paper_poll_sec", 25) or 25)
    print(f"venue-paper loop started for {venues} (PAPER ONLY, zero real orders)", flush=True)
    while not stop_flag["stop"]:
        for vid in venues:
            if stop_flag["stop"]:
                break
            try:
                if use_alarm:
                    signal.setitimer(signal.ITIMER_REAL, tick_timeout)
                try:
                    res = tick_venue_paper(conn, vid)
                finally:
                    if use_alarm:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                print(f"[{time.strftime('%H:%M:%S')}] {vid} paper tick: {res}", flush=True)
            except _VenueTickTimeout as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print(f"[{time.strftime('%H:%M:%S')}] {vid} paper TICK TIMEOUT: {e}", flush=True)
            except Exception as e:
                conn.rollback()
                print(f"[{time.strftime('%H:%M:%S')}] {vid} paper tick ERROR: {type(e).__name__}: {str(e)[:160]}", flush=True)
        deadline = time.time() + interval
        while time.time() < deadline and not stop_flag["stop"]:
            time.sleep(0.5)
    conn.close()
    print("venue-paper loop stopped cleanly.", flush=True)
