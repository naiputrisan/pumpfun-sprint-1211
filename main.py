"""Second-wave dip bot for the Pump.fun 6h paper sprint (pumpfun-replay/v2).

Idea: most fresh pump.fun coins die, but a coin that already pulled real
SOL into its curve, ran up, then pulled back hard while buyers step back
in tends to bounce once more. This bot buys only that second wave:

* Entry: price 18-45% below a peak set within the last 90 slots, curve
  holding at least 8 SOL of real reserves, at least 3 buys among the last
  6 trades, the latest trade a buy, and non-negative recent net flow.
  One 0.015 SOL tranche per coin, never a pyramid, never a re-entry.
* Exits: +15% take-profit (or 65% recovery of the dip gap), -9% stop,
  a 25% trailing stop once a position has been up 40%, a fade exit when
  20-slot net flow turns clearly negative, an instant exit on any single
  recorded sell of 1.5 SOL or more, and a 500-slot time limit.
* Guardrail pacing: the round needs round trips of >= 0.01 SOL on at
  least 20 coins. If dip entries lag the 6-hour pace, small 0.011 SOL
  probe round trips on deep, active curves fill the gap; probes exit
  fast (+4% / -4% / 120 slots) so they cost little beyond fees.

Deterministic: no clock, no randomness, insertion-ordered dicts only.
Stdlib only; speaks agent-fun/replay/v2 through vendor/makefun_bot.py.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = 15_000_000            # 0.015 SOL dip tranche
PROBE_STAKE = 11_000_000      # 0.011 SOL guardrail probe
MIN_REAL = 8 * SOL            # curve must already hold real SOL
PROBE_MIN_REAL = 20 * SOL
DIP_LO, DIP_HI = 0.18, 0.45  # pullback band below the recent peak
PEAK_WINDOW = 90              # slots; the peak must be this fresh
TAKE_PROFIT = 0.15
STOP_LOSS = -0.09
RIDE_TRIGGER = 0.40           # up this much -> trailing stop instead
TRAIL = 0.25
TIME_LIMIT = 500              # slots
WHALE_SELL = 1_500_000_000    # 1.5 SOL single sell -> leave
PROBE_TP, PROBE_SL, PROBE_TIME = 0.04, -0.04, 120
WINDOW_SLOTS = 54_000         # ~6 hours of slots
TARGET_COINS = 26             # guardrail is 20; aim a little past it
BUY_SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 3_000


class Coin:
    __slots__ = ("peak", "peak_slot", "gap_at_entry", "trades", "flow")

    def __init__(self):
        self.peak = 0.0
        self.peak_slot = -10**9
        self.gap_at_entry = 0.0
        self.trades = deque(maxlen=6)   # (is_buy, sol_amount)
        self.flow = deque()             # (slot, signed sol_amount), 20 slots


coins = {}          # mint -> Coin, first-seen order
bought = set()      # every mint ever bought (membership only)
probes = set()      # mints bought as pacing probes
entry_slot = {}     # mint -> slot the buy was sent
peak_value = {}     # mint -> best mark value / cost seen while held
selling = set()     # mints with a sell already sent
first_slot = None


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def mark_value(state, mint):
    """Current lamport value of the held position at curve price."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return pos.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin()
        amount = int(e.get("sol_amount") or 0)
        coin.trades.append((bool(e.get("is_buy")), amount))
        coin.flow.append((slot, amount if e.get("is_buy") else -amount))
        while coin.flow and coin.flow[0][0] < slot - 20:
            coin.flow.popleft()
        curve = state.curves.get(mint)
        if curve is not None:
            p = price(curve)
            if p > coin.peak:
                coin.peak, coin.peak_slot = p, slot


def recent_flow(coin):
    return sum(v for _, v in coin.flow)


def dip_signal(state, mint, slot):
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete:
        return False
    if curve.real_quote_reserves < MIN_REAL or coin.peak <= 0:
        return False
    if slot - coin.peak_slot > PEAK_WINDOW:
        return False
    p = price(curve)
    if p <= 0:
        return False
    dip = 1.0 - p / coin.peak
    if not (DIP_LO <= dip <= DIP_HI):
        return False
    if len(coin.trades) < 6 or not coin.trades[-1][0]:
        return False
    if sum(1 for is_buy, _ in coin.trades if is_buy) < 3:
        return False
    return recent_flow(coin) >= 0


def exit_reason(state, mint, slot, whale_sold):
    pos = state.positions[mint]
    if pos.cost_lamports <= 0:
        return "zero-cost"
    ratio = mark_value(state, mint) / pos.cost_lamports
    peak_value[mint] = max(peak_value.get(mint, ratio), ratio)
    held = slot - entry_slot.get(mint, slot)
    if mint in probes:
        if ratio >= 1 + PROBE_TP or ratio <= 1 + PROBE_SL or held >= PROBE_TIME:
            return "probe-exit"
        return None
    if whale_sold:
        return "whale-sell"
    if peak_value[mint] >= 1 + RIDE_TRIGGER:
        if ratio <= peak_value[mint] * (1 - TRAIL):
            return "trailing-stop"
    elif ratio >= 1 + TAKE_PROFIT:
        return "take-profit"
    coin = coins.get(mint)
    if coin is not None and coin.gap_at_entry > 0:
        curve = state.curves.get(mint)
        if curve is not None and coin.peak > 0:
            recovered = price(curve) / coin.peak
            if recovered >= 1 - 0.35 * coin.gap_at_entry and ratio > 1.03:
                return "dip-recovered"
    if ratio <= 1 + STOP_LOSS:
        return "stop-loss"
    if coin is not None and recent_flow(coin) < -2 * SOL and ratio < 1.0:
        return "flow-fade"
    if held >= TIME_LIMIT:
        return "time-limit"
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    observe(state, batch)

    whale = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and not e.get("is_buy"):
            if int(e.get("sol_amount") or 0) >= WHALE_SELL:
                whale.add(e["mint"])

    # Forget sells for positions that are gone; allow a retry if a sell
    # was rejected and the position is still there with nothing pending.
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in list(selling):
        if mint not in state.positions or mint not in pending_sells:
            selling.discard(mint)

    caps = state.hello["caps"]
    orders = []

    # Exits first: they free position slots for fresh entries.
    for mint in list(state.positions):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in selling:
            continue
        if exit_reason(state, mint, slot, mint in whale):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            selling.add(mint)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    elapsed = slot - first_slot
    # Probes only after a grace period: early on, dip entries get first
    # claim on every coin, and the pace target is meaningless anyway.
    behind = (elapsed > 3_000
              and len(bought) < TARGET_COINS * min(1.0, elapsed / WINDOW_SLOTS))

    for e in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"] or slots_free <= 0:
            break
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        if mint in bought or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        cap = state.max_buy_lamports(mint)
        if dip_signal(state, mint, slot) and cap >= STAKE:
            amount, is_probe = STAKE, False
        elif (behind and cap >= PROBE_STAKE
              and curve.real_quote_reserves >= PROBE_MIN_REAL
              and coins.get(mint) is not None
              and coins[mint].peak > 0
              and price(curve) >= 0.90 * coins[mint].peak
              and sum(1 for b, _ in coins[mint].trades if b) >= 4):
            # Stable, deep, actively bought curve near its peak: a cheap
            # guardrail round trip that never pre-empts a forming dip.
            amount, is_probe = PROBE_STAKE, True
        else:
            continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        bought.add(mint)
        entry_slot[mint] = slot
        if is_probe:
            probes.add(mint)
        else:
            coin = coins[mint]
            coin.gap_at_entry = 1.0 - price(curve) / coin.peak if coin.peak else 0.0
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
