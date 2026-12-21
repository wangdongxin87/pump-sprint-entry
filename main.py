"""Pump.fun 6H paper sprint: confirmed-momentum rider.

Thinking: most new pump.fun coins die within minutes, so buying
every create (the equal-weight baseline) bleeds fees into dead
curves. This bot only buys after the market has voted: real SOL
reserves must show genuine inflow and price must already be up
materially from creation, with enough distinct trades that one
wallet cannot fake the signal cheaply. Exits are mechanical:
bank a large multiple, cut a deep loss, and trail a peak once a
position has run, because six hours leaves no time to hope.
Deterministic: no randomness, no clock, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 5                # 0.20 SOL per position
MIN_REAL_QUOTE = 8 * SOL        # curve must hold real inflow
MIN_PRICE_RISE_BPS = 8_000      # +80% from creation price
MAX_PRICE_RISE_BPS = 60_000     # skip already-vertical +600%
MIN_TRADES = 12
MAX_AGE_SLOTS = 9_000           # ~1h: momentum must be fresh
TAKE_PROFIT_BPS = 25_000        # sell at 3.5x entry price
STOP_LOSS_BPS = -4_500          # sell at -45%
TRAIL_ARM_BPS = 8_000           # trailing stop arms at +80%
TRAIL_DROP_BPS = 3_500          # exit 35% below peak once armed
SLIPPAGE_BPS = 2_500

first_price = {}   # mint -> price at creation (quote/token, scaled)
peak_price = {}    # mint -> highest price seen while held
held_since = {}    # mint -> slot first seen in positions
bought = set()     # mints ever bought: never rebuy
MAX_HOLD_SLOTS = 18_000  # ~2h: a 6h sprint cannot nurse a flat coin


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

    # Entries: confirmed momentum only, strongest inflow first.
    candidates = []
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

    for _inflow, mint in candidates:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE)
        if amount < SOL // 50 or free < amount + tx:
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
