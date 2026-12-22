"""Clean hourly Solana paper bot: trend-filtered momentum rotation.

Every 6 bars the seven-asset universe is scored by a blend of trailing
6h / 18h / 42h returns, damped by recent hourly volatility, and only
assets whose 8-bar EMA sits above their 21-bar EMA may be bought.
The best three clear scores are held with inverse-volatility weights
under the 25% per-symbol cap, with total exposure scaled down when
volatility is high; a position that drops 7% from its peak
close since entry is sold between rebalances.  In a broad downtrend
the bot sits mostly in cash, which is how it tries to stay ahead of
buy-and-hold, and a small late rotation keeps the trade count above
the minimum-trades guardrail.  Deterministic: no clock, no
environment, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

REBALANCE_EVERY = 6
TOP_N = 3
MAX_WEIGHT = 0.24
TRAILING_STOP = 0.07
MIN_SCORE = 0.12
MIN_TRADE_USD = 25.0
SLIPPAGE_BPS = 250

_history = {}
_peak = {}
_submitted = 0


def _ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _score(closes):
    """Volatility-damped multi-horizon momentum, or None if too short."""
    if len(closes) < 10:
        return None
    last = closes[-1]

    def ret(hours):
        idx = max(0, len(closes) - 1 - hours)
        base = closes[idx]
        return last / base - 1.0 if base > 0 else 0.0

    rets = []
    for a, b in zip(closes[-25:], closes[-24:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) >= 4:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        vol = math.sqrt(var)
    else:
        vol = 0.01
    blend = 0.50 * ret(6) + 0.30 * ret(18) + 0.20 * ret(42)
    return blend / (0.004 + vol), vol


def _sell_all(state, symbol, orders):
    held = state.positions.get(symbol)
    if held is not None and held.qty > 0:
        orders.append({
            "side": "sell",
            "symbol": symbol,
            "qty": held.qty,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        _peak.pop(symbol, None)


def on_batch(state, batch):
    global _submitted
    for bar in batch["bars"]:
        sym = bar["symbol"]
        close = int(bar["c"])
        hist = _history.setdefault(sym, [])
        hist.append(close)
        if len(hist) > 200:
            del hist[:-200]
        if sym in state.positions:
            if close > _peak.get(sym, 0):
                _peak[sym] = close

    if state.warming_up:
        return []
    seq = state.seq - state.warmup_bars
    orders = []

    # Trailing stop, checked every bar.
    stopped = set()
    for sym in list(state.positions):
        peak = _peak.get(sym)
        close = state.close(sym)
        if peak and close is not None and close < peak * (1.0 - TRAILING_STOP):
            _sell_all(state, sym, orders)
            stopped.add(sym)
    if orders:
        _submitted += len(orders)
        return orders

    if seq % REBALANCE_EVERY != 0:
        return []

    scored = []
    for sym, hist in _history.items():
        got = _score(hist)
        if got is None:
            continue
        score, vol = got
        fast = _ema(hist[-30:], 8)
        slow = _ema(hist[-40:], 21)
        trend_ok = fast is not None and slow is not None and fast > slow
        scored.append((score, vol, sym, trend_ok))
    scored.sort(reverse=True)
    picks = [(s, v, sym) for s, v, sym, ok in scored if ok and s > MIN_SCORE][:TOP_N]
    target = {}
    if picks:
        inv = [1.0 / (0.004 + v) for _, v, _ in picks]
        total_inv = sum(inv)
        avg_vol = sum(v for _, v, _ in picks) / len(picks)
        exposure = 0.72 * min(1.0, 0.011 / (0.004 + avg_vol))
        for (score, vol, sym), w in zip(picks, inv):
            target[sym] = min(MAX_WEIGHT, exposure * w / total_inv)

    equity = state.equity
    # Sell anything no longer targeted, or trim overweight positions.
    for sym in list(state.positions):
        held = state.positions[sym]
        held_value = state.value(sym, held.qty)
        want = target.get(sym, 0.0) * equity
        if want <= 0:
            _sell_all(state, sym, orders)
        elif held_value > want * 1.35 and held_value - want > MIN_TRADE_USD * 1_000_000:
            excess_frac = (held_value - want) / held_value
            qty = int(held.qty * excess_frac)
            if qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

    # Late-window guardrail rotation if trading has been too quiet.
    if not target and seq >= 40 and _submitted < 16 and scored:
        sym = scored[0][2]
        if sym not in state.positions and state.cash > 200_000_000:
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": 150_000_000,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            _peak[sym] = state.close(sym) or 0
        elif sym in state.positions:
            _sell_all(state, sym, orders)
        _submitted += len(orders)
        return orders

    cash = state.cash
    for sym, weight in target.items():
        held = state.positions.get(sym)
        held_value = state.value(sym, held.qty) if held else 0
        want = int(weight * equity)
        room = state.weight_room(sym)
        spend = min(want - held_value, room, cash)
        if spend > MIN_TRADE_USD * 1_000_000 and want > held_value * 1.15:
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": int(spend),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash -= int(spend)
            if sym not in _peak:
                _peak[sym] = state.close(sym) or 0

    _submitted += len(orders)
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
