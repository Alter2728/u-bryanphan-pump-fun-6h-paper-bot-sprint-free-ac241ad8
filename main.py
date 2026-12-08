"""Skin-in-the-game launch sniper for the pump.fun 6H paper-bot sprint.

Idea (from offline analysis of the kit's dev window, 128k events / 1,222
coins, 2026-11-02/03):

* Most fresh coins pop a little after creation and then fade; the money
  is in catching the pop and leaving before the dump. The dump is usually
  one wallet selling several SOL in a single trade, which gaps the price
  down 40-60% in one slot -- no stop-loss can catch that, so the defence
  is picking launches whose early buyers are NOT a coordinated bundle.
* The single strongest early signal found is the creator's own buy:
  requiring the creator to have bought at least 1 SOL (and at most
  2.5 SOL) cuts the dev-window loss of the plain launch sniper from
  about -0.18 SOL to about +0.03 SOL in the kit's own offline sim, and
  halves the drawdown. A creator with real money in is far less likely
  to be a zero-effort spam launch, and the bundled dump rings tend to
  use a creator who bought almost nothing.
* The rest of the filter is the classic organic-launch shape: exactly
  three distinct outside buyers and 3-30 SOL of real reserves inside
  the first three slots, price not yet doubled since creation. The buy
  carries a tight 3% slippage cap, so a fill that ran away during the
  two-slot latency is rejected for free instead of buying the top.
* Exits are impatient: +20% take-profit, -8% stop-loss, out after
  20 slots held, or immediately if the creator sells after entry.
  A rejected buy gets one retry on the next batch while the coin is
  still inside its three-slot window.

Dev-window grade (grade-local, process driver, 2026-12-08, this kit):
net PnL +0.0497 SOL, win rate 30%, 20 round trips over 20 coins,
max drawdown 0.25%, fees 0.0249 SOL. 90% bootstrap interval
[-0.0148, +0.1265] SOL, so the edge is thin and the final window is
a fresh 6h sample -- this is still a lottery ticket, but it is the
first pump.fun variant in this account's history to grade positive
on the dev window (prior best was -0.062 SOL). Guardrails pass on
dev (20 coins >= 20, drawdown 0.25% <= 50%).

The bot is a pure function of the hello message and the batches the
harness sends: no clock, no randomness, no I/O, no environment access,
so the two graded executions produce byte-identical action logs. Only
the standard library is used, through the kit's vendor shim.

Protocol: agent-fun/replay/v2, newline-delimited JSON on stdin/stdout.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- entry knobs (tuned on the kit's dev window with its offline sim) -------
MAX_AGE = 3                  # slots after creation in which a first buy may be decided
MIN_BUYERS = 3               # distinct non-creator buyers seen before entry
MAX_BUYERS = 3               # exactly three: more smells like a bundled launch
MIN_REAL_SOL = 3 * SOL       # curve real SOL at decision time, lower bound
MAX_REAL_SOL = 30 * SOL      # curve real SOL at decision time, upper bound
MIN_DEV_BUY = 1 * SOL        # creator's own buys: at least 1 SOL of skin in the game
MAX_DEV_BUY = 5 * SOL // 2   # ... and at most 2.5 SOL (a whale creator is a dump risk)
MAX_RUNUP_BPS = 20_000       # skip a coin already 2x its create price
STAKE = 15 * SOL // 100      # 0.15 SOL per coin
MIN_BUY = SOL // 100         # 0.01 SOL: smallest buy worth the tx fee
BUY_SLIP_BPS = 300           # reject a fill landing >3% worse than decided
SELL_SLIP_BPS = 10_000       # exits always go out wide open
MAX_RETRIES = 2              # buy attempts per coin: one retry after a rejection

# --- exit knobs ---------------------------------------------------------------
TAKE_PROFIT_BPS = 2_000      # +20% on cost plus tx fees paid
STOP_LOSS_BPS = 800          # -8% on cost plus tx fees paid
MAX_HOLD_SLOTS = 20          # leave after this many slots regardless

PROTOCOL_FEE_BPS = 95        # fallback curve fees from the hello message
CREATOR_FEE_BPS = 30


def _ceil_div(a, b):
    return -(-a // b)


def _curve_fee(amount, bps):
    return _ceil_div(amount * bps, BPS)


def _sell_proceeds(tokens, vq, vt):
    """Lamports a sell of `tokens` returns, net of curve fees (tx fee extra)."""
    if tokens <= 0 or vt <= 0:
        return 0
    quote = tokens * vq // (vt + tokens)
    if quote <= 0:
        return 0
    return quote - _curve_fee(quote, PROTOCOL_FEE_BPS) - _curve_fee(quote, CREATOR_FEE_BPS)


class Coin:
    """The short tape of one young coin, built from the batches' events."""

    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0",
        "dev_buy", "dev_sold", "trades", "buyers",
        "done", "attempts", "bought_once",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0          # virtual quote reserves at creation
        self.vt0 = vt0          # virtual token reserves at creation
        self.dev_buy = 0        # lamports the creator bought
        self.dev_sold = False   # the creator sold at least once
        self.trades = 0
        self.buyers = set()     # distinct non-creator buyers
        self.done = False       # never consider this coin again
        self.attempts = 0       # buy orders sent (filled or not)
        self.bought_once = False

    def note_trade(self, event):
        sol = int(event["sol_amount"])
        self.trades += 1
        user = event["user"]
        if user == self.creator:
            if event["is_buy"]:
                self.dev_buy += sol
            else:
                self.dev_sold = True
            return
        if event["is_buy"]:
            self.buyers.add(user)

    def runup_bps(self, vq, vt):
        """Current price as basis points of the create price (10000 = flat)."""
        if self.vq0 <= 0 or self.vt0 <= 0 or vt <= 0:
            return BPS
        return vq * self.vt0 * BPS // (vt * self.vq0)


class Position:
    """What one open position cost, and how it is doing."""

    __slots__ = ("opened_slot", "tx_paid", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.dev_sold_at_open = dev_sold_at_open


# --- module state (reset every run: the shim builds one process per run) ----
coins = {}          # mint -> Coin, insertion ordered, young coins only
positions = {}      # mint -> Position for positions we hold
buy_pending = set()   # mints with a buy order in flight
sell_pending = set()  # mints with a sell order in flight


def _ingest(batch):
    """Fold this batch's events into the young coins' tapes."""
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(
                    mint,
                    event["slot"],
                    event.get("creator") or event.get("user"),
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is not None and not coin.done:
                coin.note_trade(event)
        else:  # CompleteEvent: the curve is finished, drop the tape
            coin = coins.pop(mint, None)
            if coin is not None:
                coin.done = True


def _digest_fills(state, batch):
    """Update positions and pending sets from this batch's fills."""
    for fill in batch["fills"]:
        mint = fill["mint"]
        client_id = fill["client_id"]
        status = fill["status"]
        if client_id.startswith("_"):
            # A harness close (complete / flatten / writeoff): forget the book.
            positions.pop(mint, None)
            buy_pending.discard(mint)
            sell_pending.discard(mint)
            continue
        if fill["side"] == "buy":
            buy_pending.discard(mint)
            coin = coins.get(mint)
            if status == "filled":
                pos = positions.get(mint)
                if pos is None:
                    positions[mint] = Position(
                        fill["slot"],
                        int(fill["tx_fee_lamports"]),
                        coin.dev_sold if coin is not None else False,
                    )
                else:
                    pos.tx_paid += int(fill["tx_fee_lamports"])
                if coin is not None:
                    coin.bought_once = True
            # rejected / failed: the coin stays eligible, so the next
            # batch's entry pass may retry while the coin is still young
        else:  # sell
            sell_pending.discard(mint)
            if status == "filled":
                positions.pop(mint, None)
                coin = coins.get(mint)
                if coin is not None:
                    coin.done = True


def _position_value(state, mint, holding):
    """Current liquidation value of a holding, net of curve fees and one tx fee."""
    curve = state.curves.get(mint)
    if curve is None:
        return 0
    return _sell_proceeds(
        holding.token_amount,
        curve.virtual_quote_reserves,
        curve.virtual_token_reserves,
    ) - state.tx_fee_lamports()


def _exits(state, batch, orders):
    """Sell every position whose exit rule fired. Appends to orders."""
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    for mint in sorted(state.positions):
        if len(orders) >= cap:
            break
        if mint in sell_pending:
            continue
        holding = state.positions[mint]
        pos = positions.get(mint)
        if pos is None:
            pos = Position(state.slot, tx, False)
            positions[mint] = pos
        value = _position_value(state, mint, holding)
        basis = holding.cost_lamports + pos.tx_paid
        if basis <= 0:
            continue
        leave = False
        if value * BPS >= basis * (BPS + TAKE_PROFIT_BPS):
            leave = True
        elif value * BPS <= basis * (BPS - STOP_LOSS_BPS):
            leave = True
        elif state.slot - pos.opened_slot >= MAX_HOLD_SLOTS:
            leave = True
        else:
            coin = coins.get(mint)
            if coin is not None and coin.dev_sold and not pos.dev_sold_at_open:
                leave = True
        if not leave:
            continue
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIP_BPS,
            }
        )
        sell_pending.add(mint)


def _entries(state, batch, orders):
    """Buy young coins that pass the launch filter. Appends to orders."""
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports() - tx * len(orders)
    cap = caps["max_orders_per_batch"]
    open_slots = caps["max_open_positions"] - state.committed_position_count()
    for mint in list(coins):
        if len(orders) >= cap or open_slots <= 0:
            break
        coin = coins[mint]
        if coin.done or coin.bought_once:
            continue
        age = state.slot - coin.create_slot
        if age > MAX_AGE:
            coin.done = True
            continue
        if mint in buy_pending:
            continue
        if coin.attempts >= MAX_RETRIES:
            coin.done = True
            continue
        if coin.dev_sold or coin.dev_buy < MIN_DEV_BUY or coin.dev_buy > MAX_DEV_BUY:
            coin.done = True
            continue
        if coin.trades < 1:
            continue
        n_buyers = len(coin.buyers)
        if n_buyers < MIN_BUYERS or n_buyers > MAX_BUYERS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            coin.done = True
            continue
        real_sol = curve.real_quote_reserves
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            continue
        if coin.runup_bps(curve.virtual_quote_reserves, curve.virtual_token_reserves) > MAX_RUNUP_BPS:
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIP_BPS,
            }
        )
        buy_pending.add(mint)
        coin.attempts += 1
        free -= amount + tx
        open_slots -= 1


def _prune(state):
    """Drop tapes that can no longer produce a trade."""
    for mint in list(coins):
        coin = coins[mint]
        if coin.done:
            del coins[mint]
        elif (
            state.slot - coin.create_slot > MAX_AGE
            and mint not in positions
            and mint not in buy_pending
        ):
            del coins[mint]


def on_batch(state, batch):
    _ingest(batch)
    _digest_fills(state, batch)
    orders = []
    _exits(state, batch, orders)
    _entries(state, batch, orders)
    _prune(state)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
