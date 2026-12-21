"""Pump.fun 6H paper sprint v3: early momentum, hard budget.

Dev feedback: v1 net -3.937 SOL (218 fills, 111 mints) and v2
net -2.730 SOL (60 fills, 30 mints), both below hold-cash.
Local grade-local tuning on the dev kit showed the failure was
entry timing, not sizing: waiting for +150% to +400% rises with
20 SOL of inflow bought other traders' exits. V3 enters early
instead: a coin needs only 1.5 SOL of real inflow, 5 trades,
and a +10% to +80% rise inside its first ~10 minutes. The
second lesson was budget: every extra buy past the first 25
lost money on the dev window, so the bot buys at most 25 coins
(0.50 SOL each, 1.00 SOL once inflow passes 15 SOL) and then
stops, whatever else pumps. Exits stay tight: cut at -15%,
bank at 2x, trail 15% below peak once up +60%, and drop any
position that has not run within about half an hour.
Deterministic: no randomness, no clock, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 2                # 0.50 SOL per coin
MIN_REAL_QUOTE = 3 * SOL // 2   # 1.5 SOL of genuine inflow
MIN_PRICE_RISE_BPS = 1_000      # +10% from creation price
MAX_PRICE_RISE_BPS = 8_000      # skip already-vertical +80%
MIN_TRADES = 5                  # some breadth, not one wallet
MAX_AGE_SLOTS = 1_500           # ~10 min: momentum must be fresh
MAX_BUYS = 25                   # hard budget: later buys lost money
TAKE_PROFIT_BPS = 10_000        # sell at 2x entry price
STOP_LOSS_BPS = -1_500          # sell at -15%
TRAIL_ARM_BPS = 6_000           # trailing stop arms at +60%
TRAIL_DROP_BPS = 1_500          # exit 15% below peak once armed
MAX_HOLD_SLOTS = 2_250          # ~30 min: no nursing flat coins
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
        held_slots = state.slot - held_since.get(mint, state.slot)
        stale = held_slots > MAX_HOLD_SLOTS and gain_bps < TRAIL_ARM_BPS
        if gain_bps >= TAKE_PROFIT_BPS or gain_bps <= STOP_LOSS_BPS or trail_hit or stale:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            free -= tx
            slots += 1

    # Entries: early momentum only, strongest inflow first, hard cap.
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
            early = MIN_PRICE_RISE_BPS <= rise_bps <= MAX_PRICE_RISE_BPS
            if early:
                candidates.append((curve.real_quote_reserves, mint))
        candidates.sort(reverse=True)

    for inflow, mint in candidates:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        if len(bought) >= MAX_BUYS:
            break
        cap = state.max_buy_lamports(mint)
        stake = STAKE * 2 if inflow >= 15 * SOL else STAKE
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
