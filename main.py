"""Selective-momentum paper-trading bot for the pump.fun replay harness.

The bot speaks agent-fun/replay/v2 through the vendored makefun_bot shim:
the harness sends a hello message, then one batch per slot carrying events,
marks, fills and the account, and this module answers each batch with a list
of buy/sell orders.  Everything is a pure function of the batches seen so
far -- no clock, no randomness, no file or network IO -- so the two graded
executions produce byte-identical order logs.

Strategy in one paragraph: never buy a launch on sight.  A coin must first
survive roughly 70 slots, build a real SOL reserve of 1-25 SOL, and then
show broad, persistent demand over the last ~45 slots (several distinct
buyers, at least 1 SOL of net inflow, price up moderately and still near
its window high, no single wallet dominating, and the newer half of the
window still buying).  Entries start as a probe of about 1.5% of starting
capital and are topped up toward 2.5% only while demand keeps confirming.
Exits are a -25% stop-loss, a trailing stop that arms after +40%, an
immediate exit when the creator sells, a staleness exit, a maximum holding
period, and a flatten near the end of the assumed six-hour window.  If the
round-trip count falls behind the pace needed for the guardrail of twenty
coins, the entry thresholds loosen progressively so the bot keeps trading
instead of sitting in cash.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (sys.path is set up on the line above)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
PROBE_BPS_OF_CAPITAL = 150        # first buy: ~1.5% of starting capital
TARGET_BPS_OF_CAPITAL = 250       # top up toward ~2.5% while confirmed
MIN_BUY_LAMPORTS = SOL // 100     # 0.01 SOL, the guardrail round-trip size
MAX_POSITIONS = 6                 # further limited by hello caps (5)
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 3000

# --- entry filter (base, strictest level) --------------------------------
WINDOW_SLOTS = 45                 # demand window examined for entries
MIN_AGE_SLOTS = 70                # never buy a launch on sight
MIN_RESERVE_LAMPORTS = 1 * SOL    # curve must already hold real SOL
MAX_RESERVE_LAMPORTS = 25 * SOL   # ...but not be so large it is late
MIN_WINDOW_BUYS = 5
MIN_WINDOW_BUYERS = 5             # distinct wallets, not one wallet looping
MIN_NET_INFLOW = 1 * SOL
MIN_PRICE_RISE = 0.05             # up at least 5% across the window
MAX_PRICE_RISE = 0.70             # up more than 70% is chasing, not joining
MAX_PULLBACK_FROM_HIGH = 0.08     # still within 8% of the window high
MAX_BUYER_SHARE = 0.60            # no single buyer over 60% of inflow
MIN_RECENT_RATIO = 0.70           # newer half keeps >=70% of older inflow

# --- exits ----------------------------------------------------------------
STOP_LOSS_RATIO = 0.75            # sell when value <= 75% of cost (-25%)
TRAIL_ARM_RATIO = 1.40            # trailing stop arms after +40%
TRAIL_KEEP_RATIO = 0.75           # then sell 25% below the peak value
TAKE_PROFIT_RATIO = 3.0           # lock in a triple rather than round-trip it
STALE_SLOTS = 450                 # no trades at all for this long: leave
MAX_HOLD_SLOTS = 2000             # free the slot for the next coin
ADD_MIN_AGE_SLOTS = 30            # wait this long before topping up
ADD_MIN_GAIN = 0.10               # and only into a position already working

# --- window / guardrail pacing --------------------------------------------
# Six hours of Solana slots is roughly 54k slots.  The harness flattens at
# the true end whatever happens; these numbers only pace the loosening of
# the entry filter and stop fresh buys that could not round-trip in time.
ASSUMED_WINDOW_SLOTS = 54000
NO_NEW_BUYS_AFTER = 50000
FLATTEN_AFTER = 53000
ROUND_TRIP_TARGET = 20


class Coin:
    """Per-mint memory: creator, recent trades and a few flags."""

    __slots__ = ("created_slot", "creator", "trades", "last_trade_slot",
                 "creator_sold_slot", "complete")

    def __init__(self, created_slot, creator):
        self.created_slot = created_slot
        self.creator = creator
        self.trades = deque()          # (slot, is_buy, user, sol, price)
        self.last_trade_slot = created_slot
        self.creator_sold_slot = None
        self.complete = False


class PositionMeta:
    """What the account alone does not say about a held position."""

    __slots__ = ("entry_slot", "peak_ratio", "topped_up", "sell_sent")

    def __init__(self, entry_slot):
        self.entry_slot = entry_slot
        self.peak_ratio = 1.0
        self.topped_up = False
        self.sell_sent = False


class Bot:
    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        self.caps = hello["caps"]
        self.first_slot = None
        self.coins = {}                # mint -> Coin
        self.meta = {}                 # mint -> PositionMeta
        self.bought = {}               # mint -> lamports of filled buys
        self.sold = set()              # mints with a filled sell
        self.ever_entered = set()      # never re-enter: distinct round trips
        self.last_attempt = {}         # mint -> slot of last buy order sent

    # -- bookkeeping -------------------------------------------------------

    def note_events(self, batch):
        slot = batch["slot"]
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            kind = event["event"]
            if kind == "CreateEvent":
                self.coins[mint] = Coin(event["slot"], event.get("creator"))
                continue
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(None, event.get("creator"))
                self.coins[mint] = coin
            if kind == "CompleteEvent":
                coin.complete = True
                continue
            # TradeEvent
            if coin.creator is None:
                coin.creator = event.get("creator")
            vt = int(event["virtual_token_reserves"])
            vq = int(event["virtual_quote_reserves"])
            price = (vq / vt) if vt > 0 else 0.0
            sol = int(event["sol_amount"])
            is_buy = bool(event["is_buy"])
            coin.trades.append((event["slot"], is_buy, event["user"], sol, price))
            coin.last_trade_slot = event["slot"]
            while coin.trades and coin.trades[0][0] < slot - 240:
                coin.trades.popleft()
            if not is_buy and coin.creator is not None \
                    and event["user"] == coin.creator:
                coin.creator_sold_slot = event["slot"]
            touched.append(mint)
        return touched

    def note_fills(self, batch):
        for fill in batch["fills"]:
            if fill["status"] != "filled":
                continue
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.bought[mint] = self.bought.get(mint, 0) \
                    + int(fill["quote_lamports"])
            else:
                self.sold.add(mint)

    def round_trips(self, state):
        """Coins bought for at least the minimum and since sold (approx.)."""
        count = 0
        for mint, lamports in self.bought.items():
            if lamports >= MIN_BUY_LAMPORTS and mint in self.sold \
                    and mint not in state.positions:
                count += 1
        return count

    def loosen_level(self, slot, state):
        """0 = strict.  Higher when round trips lag the needed pace."""
        if self.first_slot is None:
            return 0
        elapsed = slot - self.first_slot
        done = self.round_trips(state) + len(state.positions)
        # Pace that reaches the target with a third of the window spare:
        # entries are scarce enough that waiting for the strict filter to
        # deliver twenty coins on its own risks missing the guardrail.
        expected = ROUND_TRIP_TARGET * elapsed / (ASSUMED_WINDOW_SLOTS * 0.65)
        behind = expected - done
        if elapsed > ASSUMED_WINDOW_SLOTS * 0.7 and done < ROUND_TRIP_TARGET:
            return 4
        if behind > 6:
            return 3
        if behind > 3.5:
            return 2
        if behind > 1.5:
            return 1
        return 0

    # -- entry filter --------------------------------------------------------

    def window_stats(self, coin, slot):
        """Demand summary over the last WINDOW_SLOTS slots, or None."""
        start = slot - WINDOW_SLOTS
        mid = slot - WINDOW_SLOTS // 2
        buys = 0
        buyers = {}
        gross_buy = 0
        net = 0
        older_in = 0
        newer_in = 0
        first_price = None
        high_price = 0.0
        last_price = 0.0
        for t_slot, is_buy, user, sol, price in coin.trades:
            if t_slot < start:
                continue
            if first_price is None and price > 0:
                first_price = price
            if price > high_price:
                high_price = price
            if price > 0:
                last_price = price
            if is_buy:
                buys += 1
                gross_buy += sol
                net += sol
                buyers[user] = buyers.get(user, 0) + sol
                if t_slot < mid:
                    older_in += sol
                else:
                    newer_in += sol
            else:
                net -= sol
        if first_price is None or last_price <= 0 or gross_buy <= 0:
            return None
        return {
            "buys": buys,
            "buyers": len(buyers),
            "gross_buy": gross_buy,
            "net": net,
            "max_buyer_share": max(buyers.values()) / gross_buy,
            "rise": last_price / first_price - 1.0,
            "pullback": 1.0 - last_price / high_price if high_price > 0 else 1.0,
            "recent_ratio": (newer_in / older_in) if older_in > 0 else 1.0,
        }

    def entry_ok(self, state, mint, slot, level):
        """(score, stats) when the coin passes the filter, else None."""
        coin = self.coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.complete:
            return None
        if mint in self.ever_entered or mint in state.positions:
            return None
        if slot - self.last_attempt.get(mint, -10 ** 9) < 200:
            return None
        min_age = max(15, MIN_AGE_SLOTS - 15 * level)
        if coin.created_slot is None or slot - coin.created_slot < min_age:
            return None
        reserve = curve.real_quote_reserves
        min_reserve = MIN_RESERVE_LAMPORTS // (1 + level)
        max_reserve = MAX_RESERVE_LAMPORTS * (1 + level)
        if reserve < min_reserve or reserve > max_reserve:
            return None
        if coin.creator_sold_slot is not None:
            return None
        stats = self.window_stats(coin, slot)
        if stats is None:
            return None
        if stats["buys"] < max(2, MIN_WINDOW_BUYS - level):
            return None
        if stats["buyers"] < max(2, MIN_WINDOW_BUYERS - level):
            return None
        if stats["net"] < MIN_NET_INFLOW // (1 + 2 * level):
            return None
        if stats["rise"] < MIN_PRICE_RISE - 0.02 * level:
            return None
        if stats["rise"] > MAX_PRICE_RISE + 0.15 * level:
            return None
        if stats["pullback"] > MAX_PULLBACK_FROM_HIGH + 0.04 * level:
            return None
        if stats["max_buyer_share"] > min(0.85, MAX_BUYER_SHARE + 0.07 * level):
            return None
        if stats["recent_ratio"] < max(0.35, MIN_RECENT_RATIO - 0.12 * level):
            return None
        # Rank survivors: broad demand and inflow relative to curve size,
        # with a mild preference for a rise that is proven but not extended.
        score = (stats["buyers"] * 2.0
                 + stats["net"] / SOL
                 + 10.0 * stats["net"] / max(reserve, 1)
                 - 4.0 * abs(stats["rise"] - 0.30))
        return score, stats

    # -- exits ---------------------------------------------------------------

    def position_value(self, state, mint):
        """Mark-to-curve value of the holding in lamports (0 if unknown)."""
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None:
            return 0
        if curve.virtual_token_reserves <= 0:
            return 0
        return holding.token_amount * curve.virtual_quote_reserves \
            // curve.virtual_token_reserves

    def exit_orders(self, state, slot, elapsed):
        orders = []
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta(slot)
                self.meta[mint] = meta
            if meta.sell_sent:
                continue
            coin = self.coins.get(mint)
            value = self.position_value(state, mint)
            ratio = (value / holding.cost_lamports) \
                if holding.cost_lamports > 0 and value > 0 else 1.0
            if ratio > meta.peak_ratio:
                meta.peak_ratio = ratio
            reason = None
            if elapsed >= FLATTEN_AFTER:
                reason = "flatten"
            elif coin is not None and coin.creator_sold_slot is not None \
                    and coin.creator_sold_slot >= meta.entry_slot:
                reason = "creator sold"
            elif ratio <= STOP_LOSS_RATIO:
                reason = "stop-loss"
            elif ratio >= TAKE_PROFIT_RATIO:
                reason = "take-profit"
            elif meta.peak_ratio >= TRAIL_ARM_RATIO \
                    and ratio <= meta.peak_ratio * TRAIL_KEEP_RATIO:
                reason = "trailing stop"
            elif slot - meta.entry_slot >= MAX_HOLD_SLOTS:
                reason = "max hold"
            elif coin is not None \
                    and slot - coin.last_trade_slot >= STALE_SLOTS \
                    and slot - meta.entry_slot >= STALE_SLOTS:
                reason = "stale"
            if reason is not None:
                meta.sell_sent = True
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    # -- main decision ---------------------------------------------------------

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        self.note_fills(batch)
        touched = self.note_events(batch)

        # Forget meta for positions that are gone.
        for mint in list(self.meta):
            if mint not in state.positions:
                del self.meta[mint]

        orders = self.exit_orders(state, slot, elapsed)
        order_cap = self.caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        max_positions = min(MAX_POSITIONS, self.caps["max_open_positions"])
        slots_open = max_positions - state.committed_position_count()
        level = self.loosen_level(slot, state)

        # Top up a working position once, while its demand still confirms.
        if elapsed < NO_NEW_BUYS_AFTER and len(orders) < order_cap:
            for mint in sorted(state.positions):
                meta = self.meta.get(mint)
                holding = state.positions[mint]
                if meta is None or meta.topped_up or meta.sell_sent:
                    continue
                if slot - meta.entry_slot < ADD_MIN_AGE_SLOTS:
                    continue
                value = self.position_value(state, mint)
                if holding.cost_lamports <= 0 or value <= 0:
                    continue
                if value / holding.cost_lamports < 1.0 + ADD_MIN_GAIN:
                    continue
                target = self.capital * TARGET_BPS_OF_CAPITAL // 10000
                want = target - holding.cost_lamports
                cap = state.max_buy_lamports(mint)
                amount = min(want, cap)
                if amount < MIN_BUY_LAMPORTS or free < amount + tx:
                    continue
                # Demand must still confirm right now: fresh net inflow
                # from several wallets, and no creator sale since entry.
                coin = self.coins.get(mint)
                if coin is None or (coin.creator_sold_slot is not None
                                    and coin.creator_sold_slot
                                    >= meta.entry_slot):
                    continue
                stats = self.window_stats(coin, slot)
                if stats is None or stats["net"] <= 0 \
                        or stats["buyers"] < 3 \
                        or stats["pullback"] > 0.15:
                    continue
                meta.topped_up = True
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                free -= amount + tx
                if len(orders) >= order_cap:
                    break

        # Fresh entries, best score first, mint as the deterministic tiebreak.
        if elapsed < NO_NEW_BUYS_AFTER and slots_open > 0 \
                and len(orders) < order_cap:
            candidates = []
            for mint in dict.fromkeys(touched):
                verdict = self.entry_ok(state, mint, slot, level)
                if verdict is not None:
                    candidates.append((verdict[0], mint))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            probe = self.capital * PROBE_BPS_OF_CAPITAL // 10000
            # Drawdown brake: mark equity to the curves, and halve the
            # probe once equity is 15% under starting capital (stop fresh
            # entries entirely 30% under), so a bad stretch cannot deepen
            # toward the 50% guardrail.  Round trips already banked are
            # unaffected, and exits keep running either way.
            equity = state.cash + sum(
                self.position_value(state, held) for held in state.positions)
            if equity < self.capital * 70 // 100:
                candidates = []
            elif equity < self.capital * 85 // 100:
                probe = max(MIN_BUY_LAMPORTS, probe // 2)
            for _score, mint in candidates:
                if slots_open <= 0 or len(orders) >= order_cap:
                    break
                cap = state.max_buy_lamports(mint)
                amount = min(probe, cap)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if free < amount + tx:
                    continue
                self.ever_entered.add(mint)
                self.last_attempt[mint] = slot
                self.meta[mint] = PositionMeta(slot)
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                free -= amount + tx
                slots_open -= 1

        # Periodic cleanup so a six-hour run keeps a bounded memory.
        if slot % 2000 == 0:
            for mint in list(self.coins):
                coin = self.coins[mint]
                if mint not in state.positions \
                        and slot - coin.last_trade_slot > 4000:
                    del self.coins[mint]
        return orders[:order_cap]


_bot = None


def on_hello(state):
    global _bot
    _bot = Bot(state.hello)


def on_batch(state, batch):
    # The hello callback always runs first; the guard only keeps a direct
    # unit-test drive of on_batch from crashing.
    if _bot is None:
        on_hello(state)
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
