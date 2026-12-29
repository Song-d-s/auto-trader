"""Account-level daily loss & max-open-position guard for HL testnet (pure math + kv helpers).

Rules (testnet/paper only):
- If daily loss reaches 2% of HL testnet equity (daily realized + open uPnL loss vs unified
  spot USDC + uPnL equity), flatten all positions, cancel orders and pause new entries
  until 00:00 UTC (non-sticky kv pause; never sets the sticky hl_testnet halt flag).
- Allow at most 3 open positions at once (open positions + reserved pending slots <= 3).
- Events go to signal_log (HL_TN_RISK_PAUSE, HL_TN_MAX_POS) and are surfaced in hl_status.
"""
from datetime import datetime, timezone

DAY_MS = 86_400_000
DAILY_LOSS_FRAC = 0.02
MAX_OPEN_POSITIONS = 3

RISK_PAUSE_KV = "hl_tn_risk_pause_until_ms"
RISK_PAUSE_LOGGED_KV = "hl_tn_risk_pause_logged_until_ms"
MAX_POS_LOG_TS_KV = "hl_tn_maxpos_last_log_s"

NEAR_DONCHIAN_LABEL = "NEAR Donchian Breakout"
NEAR_DONCHIAN_CHECK_TRADES = 15


def mandate_auto_disable_reason(label, closed_count, closed_pnl_sum, max_trades=NEAR_DONCHIAN_CHECK_TRADES):
    """Return a disable reason for a labeled mandate reaching max_trades with net loss, else None.

    Currently scoped to NEAR Donchian Breakout per user instruction; other labels are untouched.
    """
    if label != NEAR_DONCHIAN_LABEL:
        return None
    n = int(closed_count or 0)
    net = float(closed_pnl_sum or 0.0)
    if n >= int(max_trades) and net < 0.0:
        return f"{label} reached {n} closed trades with net ${net:+.2f} < $0 — auto-disabled"
    return None


def next_utc_midnight_ms(now_ms):
    """Next 00:00:00.000 UTC strictly after now_ms (exact midnight rolls to next day)."""
    return (int(now_ms) // DAY_MS + 1) * DAY_MS


def iso_from_ms(ms):
    return datetime.fromtimestamp(int(ms) / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def daily_loss_usd(daily_realized_pnl, upnl):
    """Positive loss magnitude = -(daily realized PnL + open unrealized PnL), floored at 0."""
    return max(0.0, -(float(daily_realized_pnl or 0.0) + float(upnl or 0.0)))


def testnet_equity_and_upnl(spot_state, pos_map, fallback_equity):
    """Unified HL testnet equity = spot USDC total + open uPnL (hl_status convention).

    Falls back to fallback_equity when spot USDC balance is missing/zero. Pure.
    """
    upnl = sum(float(p.get("unrealizedPnl") or 0.0) for p in (pos_map or {}).values())
    usdc = None
    for b in ((spot_state or {}).get("balances") or []):
        if b.get("coin") == "USDC":
            try:
                usdc = float(b.get("total"))
            except Exception:
                usdc = None
    eq = (usdc + upnl) if (usdc is not None and usdc > 0) else float(fallback_equity or 0.0)
    return eq, upnl


def effective_max_open_positions(hl_cfg, cap=MAX_OPEN_POSITIONS):
    """Configured max_open_positions bounded above by cap (default 3)."""
    raw = int((hl_cfg or {}).get("max_open_positions", cap) or cap)
    return max(1, min(int(cap), raw))


def entry_slot_block_reason(occupied_coins, max_open=MAX_OPEN_POSITIONS):
    """Return reason string when distinct open/pending coins reach max_open, else None.

    occupied_coins should be the union of exchange open coins, DB open coins and
    PENDING order coins so in-flight maker orders cannot push the account past the cap.
    """
    n = len(set(occupied_coins or ()))
    return "max_open_positions_reached" if n >= int(max_open) else None


def evaluate_daily_risk_guard(equity, daily_realized_pnl, upnl, now_ms, pause_until_ms=0,
                              loss_frac=DAILY_LOSS_FRAC, max_open=MAX_OPEN_POSITIONS):
    """Pure daily-loss guard evaluation.

    Returns pause_until_ms to persist (extended to next 00:00 UTC on breach; 0 once expired).
    """
    eq = max(0.0, float(equity or 0.0))
    thr = eq * float(loss_frac)
    loss = daily_loss_usd(daily_realized_pnl, upnl)
    breach = bool(eq > 0 and loss >= thr)
    stored = int(pause_until_ms or 0)
    if breach:
        pu = max(stored, next_utc_midnight_ms(now_ms))
    else:
        pu = stored if now_ms < stored else 0
    paused = bool(pu and now_ms < pu)
    return {
        "equity": round(eq, 4),
        "day_loss_usd": round(loss, 4),
        "loss_frac": float(loss_frac),
        "threshold_usd": round(thr, 4),
        "breach": breach,
        "paused": paused,
        "pause_until_ms": pu,
        "pause_until_iso": iso_from_ms(pu) if pu else None,
        "max_open_positions": int(max_open),
    }
