"""Pump.fun 6H paper sprint v2: proven-coin concentration.

Dev feedback on v1 (2026-12-21): net PnL -3.937 SOL, rank
1772/1938, 218 fills across 111 mints, below hold-cash. The
diagnosis is overtrading: a +80% rise with 8 SOL of inflow is
common noise on pump.fun, and 0.20 SOL stakes spread over a
hundred coins paid fees to the curve all day. V2 therefore
trades far less and sizes up only on proof: a coin must show
at least 20 SOL of real inflow, at least 30 trades, and a
+150% to +400% rise inside its first half hour before it earns
a 0.50 SOL stake (0.75 SOL once inflow passes 40 SOL, so the
strongest proof gets the largest size), and the bot buys at
most 30 coins in total
so early mediocrity cannot consume the whole budget. Exits
tighten with the same logic: cut at -30% instead of -45%,
trail 25% below peak once up +50%, bank at 3x, and drop any
position that has not run within about an hour, because in a
six-hour sprint a flat coin is a fee with a ticker.
Deterministic: no randomness, no clock, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 2                # 0.50 SOL: concentrate, do not sprinkle
MIN_REAL_QUOTE = 20 * SOL       # proof of genuine inflow, not noise
MIN_PRICE_RISE_BPS = 15_000     # +150% from creation price
MAX_PRICE_RISE_BPS = 40_000     # skip already-vertical +400%
MIN_TRADES = 30                 # one wallet cannot fake this cheaply
MAX_AGE_SLOTS = 4_500           # ~30 min: momentum must be fresh
MAX_BUYS = 30                   # hard budget: selectivity over activity
TAKE_PROFIT_BPS = 20_000        # sell at 3x entry price
STOP_LOSS_BPS = -3_000          # sell at -30%
TRAIL_ARM_BPS = 5_000           # trailing stop arms at +50%
TRAIL_DROP_BPS = 2_500          # exit 25% below peak once armed
MAX_HOLD_SLOTS = 9_000          # ~1h: no nursing flat coins
SLIPPAGE_BPS = 2_500

first_price = {}   # mint -> price at creation (quote/token, scaled)
peak_price = {}    # mint -> highest price seen while held
held_since = {}    # mint -> slot first seen in positions
bought = set()     # mints ever bought: never rebuy


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**18 // curve.virtual_token_reserves


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        p = price(curve)
        if e["event"] == "CreateEvent" and p > 0:
            first_price.setdefault(mint, p)
        if mint in state.positions and p > peak_price.get(mint, 0):
            peak_price[mint] = p
    for mint in state.positions:
        held_since.setdefault(mint, state.slot)

    # Exits first: freeing slots and cash matters more than entries.
    for mint, holding in list(state.positions.items()):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        p = price(curve)
        entry = holding.cost_lamports * 10**18 // holding.token_amount
        if p <= 0 or entry <= 0:
            continue
        gain_bps = (p - entry) * 10_000 // entry
        peak = peak_price.get(mint, p)
        peak_gain_bps = (peak - entry) * 10_000 // entry
        trail_hit = (
            peak_gain_bps >= TRAIL_ARM_BPS
            and peak > 0
            and (peak - p) * 10_000 // peak >= TRAIL_DROP_BPS
        )
        stale = state.slot - held_since.get(mint, state.slot) > MAX_HOLD_SLOTS and gain_bps < TRAIL_ARM_BPS
        if gain_bps >= TAKE_PROFIT_BPS or gain_bps <= STOP_LOSS_BPS or trail_hit or stale:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            free -= tx
            slots += 1

    # Entries: proven coins only, strongest inflow first, hard cap.
    candidates = []
    if len(bought) < MAX_BUYS:
        for mint, curve in state.curves.items():
            if mint in bought or mint in state.positions or curve.complete:
                continue
            base = first_price.get(mint)
            if not base or curve.trades < MIN_TRADES:
                continue
            if curve.real_quote_reserves < MIN_REAL_QUOTE:
                continue
            if curve.created_slot is not None and state.slot - curve.created_slot > MAX_AGE_SLOTS:
                continue
            p = price(curve)
            if p <= 0:
                continue
            rise_bps = (p - base) * 10_000 // base
            if MIN_PRICE_RISE_BPS <= rise_bps <= MAX_PRICE_RISE_BPS:
                candidates.append((curve.real_quote_reserves, mint))
        candidates.sort(reverse=True)

    for inflow, mint in candidates:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        if len(bought) >= MAX_BUYS:
            break
        cap = state.max_buy_lamports(mint)
        stake = STAKE * 3 // 2 if inflow >= 40 * SOL else STAKE
        amount = min(cap, stake)
        if amount < SOL // 20 or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        bought.add(mint)
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
