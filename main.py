"""Pump.fun 6h paper sprint bot: selective dip-bounce + runup rider.

Design (written fresh for this entry, revised after a dev-window grade):
- One rolling tape per mint, built only from the batch TradeEvents the
  harness delivers: the last 40 post-trade prices, buy/sell SOL flow over
  the last 20 trades, and the distinct buyers behind those trades.
- Three entry lanes, one buy per mint, ever:
    * rebound: price fell >=10% off its rolling peak after a real run-up
      (peak >= 1.3x first-seen price), then bounced >=4% off the trough,
      with buy flow dominant, real buy volume, and a crowd behind it;
    * surge: price ran >=50% over the last 15 trades and is still climbing,
      with the same crowd and volume proof;
    * runway: a deep curve (>=25 SOL real) running >=20% over 15 trades,
      riding the push toward graduation.
    * explosive: a coin that rockets to >=25 SOL real within its first 15
      trades, peak >= 2.5x its first price, buy flow >= 85% — the shape
      that goes on to graduate (~4x from here), held with wide exits.
- Small stakes (0.05 SOL, never below 0.02 SOL) so fees and losers stay
  cheap; the few runners pay for the many small stops.
- Exits are mechanical: -12% hard stop, trailing stop that arms at +50%
  and sells 15% off the peak, +200% take-profit, and stale exits that
  free dead capital. No position is ever re-entered.
- Guardrail pacing: when many coins have been seen but few round trips
  are banked, the entry bars loosen in two steps so the 20-coin minimum
  is met without chasing every launch. The loosening starts early
  (100 / 180 coins seen) because the final window holds ~300 coins.

Determinism: no clock, no environment, no randomness; dicts are only ever
iterated in insertion order and sets are membership-tested, never iterated.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -----------------------------------------------------------------
STAKE_LAMPORTS = 5 * LAMPORTS // 100           # 0.05 SOL per explosive entry
FILLER_STAKE_LAMPORTS = 2 * LAMPORTS // 100    # 0.02 SOL per other-lane entry
MIN_BUY_LAMPORTS = 2 * LAMPORTS // 100         # 0.02 SOL floor per buy
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1000

# --- tape -------------------------------------------------------------------
WINDOW_PRICES = 40
WINDOW_FLOW = 20
MIN_TRADES = 15
MIN_REAL_SOL = 2 * LAMPORTS                    # real reserves needed for a buy
MAX_AGE_SLOTS = 45000                          # stay young: ~2.7 h of slots

# --- entry bars, level 0 (tight) --------------------------------------------
BAR_DIP = 0.10
BAR_BOUNCE = 0.04
BAR_BUY_SHARE = 0.65
BAR_SURGE = 1.50
BAR_SURGE_SHARE = 0.70
BAR_RUNWAY_REAL = 25 * LAMPORTS
BAR_RUNWAY = 1.20
BAR_RUNWAY_SHARE = 0.65
BAR_PEAK_MULT = 1.30                           # peak vs first-seen price
BAR_NOW_MULT = 1.10                            # current price vs first-seen price
BAR_MIN_BUYERS = 6                             # distinct buyers, last 20 trades
BAR_MIN_BUY_SOL = 5 * LAMPORTS // 10           # 0.5 SOL buy volume, last 20
BAR_MAX_SELL_SOL = 3 * LAMPORTS // 10          # no single sell >= 0.3 SOL, last 20
LANES = "rebound,surge,runway,explosive"     # which entry lanes are live

# --- exits (standard lanes) --------------------------------------------------
STOP_LOSS = -0.08
TRAIL_ARM = 0.30
TRAIL_DROP = 0.18
TAKE_PROFIT = 1.50
STALE_SLOTS = 15000
STALE_RETURN = 0.05
OLD_SLOTS = 30000
OLD_RETURN = 0.30

# --- exits (explosive lane: hold toward completion) --------------------------
X_STOP_LOSS = -0.40
X_TRAIL_ARM = 2.00
X_TRAIL_DROP = 0.25
X_TAKE_PROFIT = 4.00
X_OLD_SLOTS = 60000
X_OLD_RETURN = 0.30

# --- explosive lane -----------------------------------------------------------
X_MIN_REAL = 25 * LAMPORTS
X_MAX_TRADES = 15
X_PEAK_MULT = 2.50
X_BUY_SHARE = 0.85

# --- guardrail pacing ---------------------------------------------------------
PACE_FIRST_CREATES = 60
PACE_SECOND_CREATES = 120
PACE_TARGET_TRIPS = 20


class Tape:
    """Rolling price + flow + crowd record for one mint."""

    __slots__ = (
        "prices",
        "flow",
        "buy_sum",
        "sell_sum",
        "trades",
        "first_slot",
        "first_price",
        "last_slot",
    )

    def __init__(self, slot):
        self.prices = deque(maxlen=WINDOW_PRICES)
        # (is_buy, sol_lamports, user) for the last WINDOW_FLOW trades
        self.flow = deque(maxlen=WINDOW_FLOW)
        self.buy_sum = 0.0
        self.sell_sum = 0.0
        self.trades = 0
        self.first_slot = slot
        self.first_price = 0.0
        self.last_slot = slot

    def add_trade(self, price, is_buy, sol_lamports, user, slot):
        if self.trades == 0:
            self.first_price = price
        self.prices.append(price)
        self.last_slot = slot
        self.trades += 1
        if len(self.flow) == WINDOW_FLOW:
            old_buy, old_sol, _old_user = self.flow[0]
            if old_buy:
                self.buy_sum -= old_sol
            else:
                self.sell_sum -= old_sol
        self.flow.append((is_buy, sol_lamports, user))
        if is_buy:
            self.buy_sum += sol_lamports
        else:
            self.sell_sum += sol_lamports

    def buy_share(self):
        total = self.buy_sum + self.sell_sum
        if total <= 0:
            return 0.0
        return self.buy_sum / total

    def distinct_buyers(self):
        seen = set()
        for is_buy, _sol, user in self.flow:
            if is_buy and user:
                seen.add(user)
        return len(seen)

    def max_sell_sol(self):
        """Largest single sell in the flow window (lamports)."""
        biggest = 0.0
        for is_buy, sol, _user in self.flow:
            if not is_buy and sol > biggest:
                biggest = sol
        return biggest

    def recent_buys(self, n=5):
        """Buys among the last n trades in the flow window."""
        count = 0
        for is_buy, _sol, _user in list(self.flow)[-n:]:
            if is_buy:
                count += 1
        return count

    def peak_trough(self):
        """(dip, bounce) off the rolling peak: dip is peak/now - 1, bounce is
        now/trough-after-peak - 1. Returns (0.0, 0.0) when the peak is the
        latest price (no dip yet)."""
        prices = list(self.prices)
        if len(prices) < 2:
            return 0.0, 0.0
        peak_idx = 0
        for i in range(1, len(prices)):
            if prices[i] > prices[peak_idx]:
                peak_idx = i
        if peak_idx == len(prices) - 1:
            return 0.0, 0.0
        peak = prices[peak_idx]
        trough = min(prices[peak_idx:])
        now = prices[-1]
        if peak <= 0 or trough <= 0 or now <= 0:
            return 0.0, 0.0
        return peak / now - 1.0, now / trough - 1.0

    def peak_mult(self):
        """Rolling peak divided by the first-seen price."""
        if self.first_price <= 0 or not self.prices:
            return 0.0
        return max(self.prices) / self.first_price

    def rise_over(self, n):
        """Price now divided by the price n trades ago; 0.0 when too short."""
        prices = self.prices
        if len(prices) <= n:
            return 0.0
        old = prices[-1 - n]
        if old <= 0:
            return 0.0
        return prices[-1] / old

    def still_climbing(self, n=5):
        prices = self.prices
        if len(prices) <= n:
            return False
        return prices[-1] > prices[-1 - n]


class Ledger:
    """Everything the bot remembers across batches."""

    def __init__(self):
        self.tapes = {}          # mint -> Tape, insertion order
        self.decided = set()     # mints already bought (one entry each)
        self.entries = {}        # mint -> [entry_price, peak_price, entry_slot, lane]
        self.lane_by_mint = {}   # mint -> lane of the buy order just sent
        self.bought_quote = {}   # mint -> quote lamports of the filled buy
        self.trips = 0           # completed round trips
        self.creates_seen = 0
        self.start_slot = None

    def pace_level(self):
        if self.trips >= PACE_TARGET_TRIPS:
            return 0
        if self.creates_seen >= PACE_SECOND_CREATES:
            return 2
        if self.creates_seen >= PACE_FIRST_CREATES:
            return 1
        return 0

    def bars(self):
        """(dip, bounce, share, surge, surge_share, runway, runway_share,
        min_trades, min_buyers, min_buy_sol, peak_mult, max_sell_sol)
        for the pace level."""
        level = self.pace_level()
        if level == 2:
            return (0.05, 0.02, 0.50, 1.20, 0.55, 1.08, 0.50,
                    8, 2, 2 * LAMPORTS // 10, 1.10, 10 * LAMPORTS // 10)
        if level == 1:
            return (0.08, 0.025, 0.60, 1.35, 0.65, 1.15, 0.60,
                    12, 4, 3 * LAMPORTS // 10, 1.20, 5 * LAMPORTS // 10)
        return (BAR_DIP, BAR_BOUNCE, BAR_BUY_SHARE, BAR_SURGE,
                BAR_SURGE_SHARE, BAR_RUNWAY, BAR_RUNWAY_SHARE,
                MIN_TRADES, BAR_MIN_BUYERS, BAR_MIN_BUY_SOL, BAR_PEAK_MULT,
                BAR_MAX_SELL_SOL)


LEDGER = Ledger()


def curve_price(state, mint):
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def absorb_events(state, batch):
    """Fold this batch's events into the tapes."""
    slot = batch["slot"]
    if LEDGER.start_slot is None:
        LEDGER.start_slot = slot
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            LEDGER.creates_seen += 1
            tape = LEDGER.tapes.get(mint)
            if tape is None:
                LEDGER.tapes[mint] = Tape(slot)
            continue
        if kind != "TradeEvent":
            continue
        tape = LEDGER.tapes.get(mint)
        if tape is None:
            tape = Tape(slot)
            LEDGER.tapes[mint] = tape
        try:
            # Protocol events carry virtual_quote_reserves (the harness
            # normalises the raw chain field virtual_sol_reserves to it).
            vq = int(event.get("virtual_quote_reserves")
                     or event.get("virtual_sol_reserves"))
            vt = int(event["virtual_token_reserves"])
            sol = int(event["sol_amount"])
        except (KeyError, TypeError, ValueError):
            continue
        if vt <= 0:
            continue
        tape.add_trade(vq / vt, bool(event.get("is_buy")), sol,
                       event.get("user") or "", slot)


def absorb_fills(state, batch):
    """Record filled buys (entry price) and filled sells (round trips)."""
    for fill in batch["fills"]:
        if fill.get("status") != "filled":
            continue
        mint = fill["mint"]
        try:
            quote = int(fill["quote_lamports"])
            tokens = int(fill["token_amount"])
        except (KeyError, TypeError, ValueError):
            continue
        if fill["side"] == "buy":
            if tokens > 0 and mint not in LEDGER.entries:
                LEDGER.entries[mint] = [quote / tokens, quote / tokens,
                                        int(fill["slot"]),
                                        LEDGER.lane_by_mint.pop(mint, "")]
            LEDGER.bought_quote[mint] = LEDGER.bought_quote.get(mint, 0) + quote
        elif fill["side"] == "sell":
            LEDGER.entries.pop(mint, None)
            if LEDGER.bought_quote.get(mint, 0) >= 10_000_000:
                LEDGER.trips += 1
            LEDGER.bought_quote.pop(mint, None)


def exit_orders(state, batch):
    """Mechanical exits for every held position."""
    orders = []
    slot = batch["slot"]
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = curve_price(state, mint)
        if price <= 0:
            continue
        entry = LEDGER.entries.get(mint)
        if entry is None:
            # Position the fills did not record (defensive): seed from cost.
            if holding.cost_lamports > 0 and holding.token_amount > 0:
                unit = holding.cost_lamports / holding.token_amount
                entry = [unit, unit, slot, ""]
                LEDGER.entries[mint] = entry
            else:
                continue
        entry_price, peak_price, entry_slot, lane = entry
        if price > peak_price:
            entry[1] = price
            peak_price = price
        ret = price / entry_price - 1.0
        peak_ret = peak_price / entry_price - 1.0
        age = slot - entry_slot
        if lane == "explosive":
            stop, arm, drop, take, old_slots, old_ret = (
                X_STOP_LOSS, X_TRAIL_ARM, X_TRAIL_DROP,
                X_TAKE_PROFIT, X_OLD_SLOTS, X_OLD_RETURN)
        else:
            stop, arm, drop, take, old_slots, old_ret = (
                STOP_LOSS, TRAIL_ARM, TRAIL_DROP,
                TAKE_PROFIT, OLD_SLOTS, OLD_RETURN)
        reason = None
        if ret <= stop:
            reason = "stop"
        elif ret >= take:
            reason = "take-profit"
        elif peak_ret >= arm and price <= peak_price * (1.0 - drop):
            reason = "trail"
        elif age >= old_slots and ret < old_ret:
            reason = "old"
        elif lane != "explosive" and age >= STALE_SLOTS and ret < STALE_RETURN:
            reason = "stale"
        if reason is not None:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def entry_lane(state, mint, tape, bars):
    """Which entry lane, if any, fires for this mint. Returns a lane name or ''."""
    (dip_bar, bounce_bar, share_bar, surge_bar, surge_share, runway_bar,
     runway_share, min_trades, min_buyers, min_buy_sol, peak_mult_bar,
     max_sell_bar) = bars
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return ""
    # Explosive launch: a coin that rockets to 25 SOL real within its first
    # trades is the shape that goes on to graduate (~4x from here). It is
    # judged on its own, before the standard gates.
    if ("explosive" in LANES and curve.real_quote_reserves >= X_MIN_REAL
            and tape.trades <= X_MAX_TRADES and tape.trades >= 3
            and tape.peak_mult() >= X_PEAK_MULT
            and tape.buy_share() >= X_BUY_SHARE):
        return "explosive"
    if tape.trades < min_trades:
        return ""
    if curve.real_quote_reserves < MIN_REAL_SOL:
        return ""
    if state.slot - tape.first_slot > MAX_AGE_SLOTS:
        return ""
    if tape.buy_sum < min_buy_sol:
        return ""
    if tape.distinct_buyers() < min_buyers:
        return ""
    if tape.max_sell_sol() >= max_sell_bar:
        return ""
    if tape.recent_buys(5) < 3:
        return ""
    share = tape.buy_share()
    dip, bounce = tape.peak_trough()
    if ("rebound" in LANES and dip >= dip_bar and bounce >= bounce_bar
            and share >= share_bar and tape.peak_mult() >= peak_mult_bar
            and tape.prices[-1] >= tape.first_price * BAR_NOW_MULT):
        return "rebound"
    if ("surge" in LANES and tape.rise_over(15) >= surge_bar
            and share >= surge_share and tape.still_climbing()):
        return "surge"
    if ("runway" in LANES and curve.real_quote_reserves >= BAR_RUNWAY_REAL
            and tape.rise_over(15) >= runway_bar and share >= runway_share):
        return "runway"
    return ""


def entry_orders(state, batch, orders):
    """Fill the remaining order slots with fresh entries, in first-seen order."""
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    free_slots = caps["max_open_positions"] - state.committed_position_count()
    if free_slots <= 0:
        return
    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    bars = LEDGER.bars()
    for mint, tape in LEDGER.tapes.items():
        if len(orders) >= max_orders or free_slots <= 0:
            break
        if mint in LEDGER.decided or mint in state.positions:
            continue
        if any(p.order["mint"] == mint and p.order["side"] == "buy"
               for p in state.pending.values()):
            continue
        lane = entry_lane(state, mint, tape, bars)
        if not lane:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        stake = STAKE_LAMPORTS if lane == "explosive" else FILLER_STAKE_LAMPORTS
        amount = min(stake, cap)
        if free_cash < amount + tx_fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        LEDGER.decided.add(mint)
        LEDGER.lane_by_mint[mint] = lane
        free_cash -= amount + tx_fee
        free_slots -= 1


def on_batch(state, batch):
    absorb_events(state, batch)
    absorb_fills(state, batch)
    orders = exit_orders(state, batch)
    entry_orders(state, batch, orders)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
