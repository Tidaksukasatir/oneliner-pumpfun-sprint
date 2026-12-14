"""Scalp-and-Lottery Sprint: a pump.fun paper-trading bot for agent-fun/replay/v2.

Two sleeves share the five position slots, because this market punishes any
single style: fees are 1.25% a side, orders land two slots after the decision,
and most bonding-curve coins die.  Backtesting on the dev window showed that
chasing momentum with a wide trailing stop bleeds steadily -- by the time the
order lands, the sprint is priced in -- while a tight scalp (take +12%, cut
-8%, out within minutes) loses far less per trade, and the only trades that
ever made real money were rare coins already deep into their curve, running
toward graduation.

So:
  * Scalp sleeve (the workhorse): buy a young coin that is sprinting -- price
    up at least 20% over 300 slots, at least 75% of recent volume on the buy
    side, at least eight distinct buyers -- for 0.02 SOL, take profit at
    +12%, stop at -8%, and leave within about six minutes either way.  This
    turns over fast, keeps losses tiny, and clears the activity guardrail
    (20 round trips of at least 0.01 SOL) many times over.
  * Lottery sleeve (the tail): when a coin's curve already holds at least
    55 SOL of real reserves, price is still sprinting (+25% over the
    window) and flow is strongly buy-dominated (80%), stake 0.20 SOL
    and let it run behind a trailing stop (armed at +35%, giving back 25%
    from the peak) with a -25% hard stop.  These are rare -- a handful in
    six hours -- and one graduation run pays for a long line of scalps.

Guardrails honoured by construction: every buy is at least 0.012 SOL, at most
five positions are open, stakes stay under 98% of the per-order size cap, and
each coin is entered at most once (a refused order may be retried), so the
bot cannot churn fees re-buying the same corpse.  If fewer than 20 round
trips are in hand deep into the window, the scalp filter loosens in two
steps so the minimum-activity bar is still met.

Determinism: no clock, no randomness, no environment reads.  Candidates are
ranked by a numeric score with the mint address as tie-break, lottery
candidates before scalps, and every iteration that can affect orders follows
insertion order.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- shared entry features --------------------------------------------------
WINDOW_SLOTS = 300          # look-back for momentum / flow features
MIN_TRADES = 8              # trades in the window
MIN_BUY_VOLUME = 0.5        # SOL of buy volume in the window
MIN_STAKE = 12_000_000      # 0.012 SOL, above the 0.01 round-trip bar
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 4000    # exits are urgent; a stuck position is worse
NO_TRADE_SLOTS = 1800       # coin went quiet: leave at the last mark

# --- scalp sleeve -----------------------------------------------------------
SCALP_MOMENTUM = 0.20
SCALP_BUY_RATIO = 0.75
SCALP_UNIQUE_BUYERS = 8
SCALP_MAX_AGE = 6000        # only young coins (about 40 minutes)
SCALP_MIN_REAL = 1.2        # curve must hold enough for a qualifying order
SCALP_MAX_REAL = 15.0       # past this the easy scalp is gone
SCALP_STAKE = SOL // 50     # 0.02 SOL
SCALP_TAKE_PROFIT = 0.12
SCALP_STOP_LOSS = 0.08
SCALP_MAX_HOLD = 900        # about six minutes
SCALP_STALE = 600           # held this long and not up 2%: leave

# --- lottery sleeve ---------------------------------------------------------
LOTTERY_MIN_REAL = 55.0     # deep into the curve, graduation in sight
LOTTERY_MOMENTUM = 0.25
LOTTERY_BUY_RATIO = 0.80
LOTTERY_UNIQUE_BUYERS = 8
LOTTERY_STAKE = SOL // 5    # 0.20 SOL
LOTTERY_STOP_LOSS = 0.25
LOTTERY_TRAIL_ARM = 0.35    # trailing stop arms after +35%
LOTTERY_TRAIL_GIVEBACK = 0.25
LOTTERY_MAX_HOLD = 9000     # about an hour

# --- guardrail insurance ----------------------------------------------------
RELAX_AFTER_SLOTS = 27_000
RELAX2_AFTER_SLOTS = 45_000
TARGET_ROUND_TRIPS = 20


class Coin:
    """Rolling trade history for one mint."""

    __slots__ = ("created_slot", "trades", "last_slot")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.trades = deque()   # (slot, is_buy, quote_sol, price, user)
        self.last_slot = created_slot


class Position:
    """Book-keeping for one open (or just-ordered) position."""

    __slots__ = ("kind", "entry_slot", "entry_price", "peak_price",
                 "last_trade_slot", "selling")

    def __init__(self, kind, entry_slot, entry_price):
        self.kind = kind        # "scalp" or "lottery"
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.last_trade_slot = entry_slot
        self.selling = False    # a sell order is in flight


coins = {}          # mint -> Coin, insertion ordered
positions = {}      # mint -> Position for buys we have sent
attempted = set()   # mints we have ever sent a buy for (membership only)
first_slot = None
last_prune_slot = 0
closed_round_trips = 0


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(batch):
    """Fold this batch's events into the rolling per-coin history."""
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        slot = int(event["slot"])
        kind = event["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(slot)
            continue
        if kind != "TradeEvent":
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        vq = int(event["virtual_quote_reserves"])
        vt = int(event["virtual_token_reserves"])
        price = vq / vt if vt > 0 else 0.0
        is_buy = event["is_buy"] in (True, "True", "true")
        coin.trades.append(
            (slot, is_buy, int(event["quote_amount"]) / SOL, price, event["user"])
        )
        coin.last_slot = slot
        while coin.trades and coin.trades[0][0] < slot - WINDOW_SLOTS:
            coin.trades.popleft()
        if mint in positions:
            positions[mint].last_trade_slot = slot
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    return touched


def note_fills(batch):
    """Count closed round trips; recover cleanly from refused orders."""
    global closed_round_trips
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["status"] != "filled":
            if fill["side"] == "buy" and mint in positions:
                # The buy never landed: forget the position, allow a retry.
                del positions[mint]
                attempted.discard(mint)
            elif fill["side"] == "sell" and mint in positions:
                # The sell was refused: we still hold it, try again later.
                positions[mint].selling = False
            continue
        if fill["side"] == "sell":
            positions.pop(mint, None)
            if not str(fill["client_id"]).startswith("_"):
                closed_round_trips += 1


def should_exit(pos, price, slot):
    """Exit rule for the position's sleeve."""
    gain = price / pos.entry_price - 1.0 if pos.entry_price > 0 else 0.0
    held = slot - pos.entry_slot
    if slot - pos.last_trade_slot >= NO_TRADE_SLOTS:
        return True
    if pos.kind == "scalp":
        return (
            gain >= SCALP_TAKE_PROFIT
            or gain <= -SCALP_STOP_LOSS
            or held >= SCALP_MAX_HOLD
            or (held >= SCALP_STALE and gain < 0.02)
        )
    return (
        gain <= -LOTTERY_STOP_LOSS
        or (
            pos.peak_price >= pos.entry_price * (1.0 + LOTTERY_TRAIL_ARM)
            and price <= pos.peak_price * (1.0 - LOTTERY_TRAIL_GIVEBACK)
        )
        or held >= LOTTERY_MAX_HOLD
    )


def exit_orders(state, slot, budget):
    """Sell positions whose sleeve exit rule has fired."""
    orders = []
    for mint in list(positions):
        if len(orders) >= budget:
            break
        holding = state.positions.get(mint)
        pos = positions[mint]
        if holding is None or pos.selling:
            continue  # buy still in flight, or a sell already sent
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the harness closes completed curves itself
        price = curve_price(curve)
        if price <= 0:
            continue
        # Refine the entry price from the actual fill once it is known:
        # cost_lamports / token_amount is the average price paid per token.
        if holding.token_amount > 0 and holding.cost_lamports > 0:
            pos.entry_price = holding.cost_lamports / holding.token_amount
        pos.peak_price = max(pos.peak_price, price)
        if should_exit(pos, price, slot):
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            # Keep tracking it until the sell fill lands (or is refused).
            pos.selling = True
    return orders


def entry_candidates(state, slot, touched, relax):
    """Ranked (kind, score, mint, price) for coins that traded this batch."""
    if relax == 0:
        min_momentum, min_ratio, min_buyers = (
            SCALP_MOMENTUM, SCALP_BUY_RATIO, SCALP_UNIQUE_BUYERS)
    elif relax == 1:
        min_momentum, min_ratio, min_buyers = 0.10, 0.65, 5
    else:
        min_momentum, min_ratio, min_buyers = 0.03, 0.55, 3
    ranked = []
    for mint in touched:
        if mint in attempted or mint in positions:
            continue
        coin = coins[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        recent = [t for t in coin.trades if t[0] >= slot - WINDOW_SLOTS]
        if len(recent) < MIN_TRADES:
            continue
        buy_volume = sum(t[2] for t in recent if t[1])
        sell_volume = sum(t[2] for t in recent if not t[1])
        if buy_volume < MIN_BUY_VOLUME:
            continue
        ratio = buy_volume / (buy_volume + sell_volume + 1e-9)
        buyers = {t[4] for t in recent if t[1]}
        price = curve_price(curve)
        old_price = recent[0][3]
        if price <= 0 or old_price <= 0:
            continue
        momentum = price / old_price - 1.0
        score = momentum * ratio + 0.01 * len(buyers)
        if (
            real_sol >= LOTTERY_MIN_REAL
            and momentum >= LOTTERY_MOMENTUM
            and ratio >= LOTTERY_BUY_RATIO
            and len(buyers) >= LOTTERY_UNIQUE_BUYERS
        ):
            ranked.append(("lottery", score, mint, price))
        elif (
            SCALP_MIN_REAL <= real_sol <= SCALP_MAX_REAL
            and slot - coin.created_slot <= SCALP_MAX_AGE
            and momentum >= min_momentum
            and ratio >= min_ratio
            and len(buyers) >= min_buyers
        ):
            ranked.append(("scalp", score, mint, price))
    # Lottery first (rare), then by score; mint breaks ties deterministically.
    ranked.sort(key=lambda item: (item[0] != "lottery", -item[1], item[2]))
    return ranked


def on_batch(state, batch):
    global first_slot, last_prune_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = note_events(batch)
    note_fills(batch)
    if slot - last_prune_slot >= 5000:
        # Bound memory: forget coins that stopped trading long ago.
        last_prune_slot = slot
        for mint in list(coins):
            if mint not in positions and coins[mint].last_slot < slot - 10_000:
                del coins[mint]

    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)

    elapsed = slot - first_slot
    in_hand = closed_round_trips + len(positions)
    relax = 0
    if in_hand < TARGET_ROUND_TRIPS and elapsed >= RELAX2_AFTER_SLOTS:
        relax = 2
    elif in_hand < TARGET_ROUND_TRIPS and elapsed >= RELAX_AFTER_SLOTS:
        relax = 1

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()
    for kind, _score, mint, price in entry_candidates(state, slot, touched, relax):
        if slots_free <= 0 or len(orders) >= budget:
            break
        cap = state.max_buy_lamports(mint)
        wanted = LOTTERY_STAKE if kind == "lottery" else SCALP_STAKE
        stake = min(wanted, cap * 98 // 100)
        if stake < MIN_STAKE or free_cash < stake + tx_fee:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        attempted.add(mint)
        positions[mint] = Position(kind, slot, price)
        free_cash -= stake + tx_fee
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
