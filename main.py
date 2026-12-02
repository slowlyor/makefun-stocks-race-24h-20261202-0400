"""Trend-strength ladder bot for stocks-race-24h-20261202-0400.

Trades the four tokenized stocks (NVDAX, QQQX, SPYX, TSLAX) on 1-minute
on-chain bars, long only, starting from $1,000 paper USDC.

Idea: a full round trip costs about 30-42 bps in fees, slippage and impact,
while most 1-minute moves are a few bps, so the bot does not chase every
tick. Instead it scales into a symbol in slices as its trend strengthens
and scales out as it weakens:

- Trend score per symbol, 0..4: +1 when the close is above its 30-bar EMA,
  +1 when above its 120-bar EMA, +1 when the trailing 60-bar return is
  positive, +1 more when it is above +40 bps.
- The target slice count is the score, capped by a market regime gate:
  when the average 60-bar return across the four symbols is negative the
  bot holds at most 2 slices per symbol, so it stays light while the
  market as a whole falls.
- A new target must persist for 30 bars before the bot starts moving
  toward it (hysteresis against chop), then it moves one slice per bar.
- Hard exit: if a symbol's trailing 60-bar return falls to -60 bps or
  worse, the whole position is sold at once.
- Each slice is 5% of equity, at most 4 slices (20%) per symbol. Orders
  are filled at the next bar's open, so every decision is made only on
  bars already closed.

Deterministic: no network, no wall clock, no files outside the repo, no
randomness. All state comes from the hello message and the bars received.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (all in bar counts / basis points) ---
SLICE_BPS = 500            # one slice = 5% of equity
MAX_SLICES = 5             # cap on slices per symbol (score caps at 4 anyway)
HOLD_BARS = 30             # bars a new higher target must persist before buying
EXIT_BARS = 30             # bars a new lower target must persist before selling
R60_A_BPS = 0              # first 60-bar-return score point above this
R60_B_BPS = 40             # second 60-bar-return score point above this
HARD_EXIT_BPS = -60        # sell everything if 60-bar return is this or worse
MKT_FLAT_BPS = -30         # market 60-bar return at/below this: hold nothing
MKT_CAP_BPS = 0            # market 60-bar return below this: cap slices
MKT_CAP_SLICES = 2         # slice cap while the market return is negative
MAX_SLIPPAGE_BPS = 10_000  # leave slippage wide open; fills are near the close
LAST_TRADABLE_SEQ = 1439   # 1,440-bar window: no orders on the final batch

# --- per-run state, all derived from hello and the bars received ---
SYMBOLS = []
closes = {}    # symbol -> list of closes, oldest first
ema30 = {}     # symbol -> 30-bar EMA of closes (float)
ema120 = {}    # symbol -> 120-bar EMA of closes (float)
slices = {}    # symbol -> slices currently held (target counts)
pending = {}   # symbol -> (target, seq since which it has been the target)
min_notional = 1_000_000  # quote units; replaced from hello.fees


def on_hello(state):
    global min_notional
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    for s in state.hello["symbols"]:
        sym = s["symbol"]
        SYMBOLS.append(sym)
        closes[sym] = []
        ema30[sym] = None
        ema120[sym] = None
        slices[sym] = 0
        pending[sym] = (0, 0)


def _ema(prev, price, period):
    """One EMA step. prev is None on the first bar: the EMA starts at the price."""
    if prev is None:
        return float(price)
    k = 2.0 / (period + 1)
    return price * k + prev * (1.0 - k)


def _ret_bps(now, then):
    """Return from `then` to `now` in basis points, as a float."""
    return (now / then - 1.0) * 10000.0


def _score(sym, seq, close):
    """Trend-strength score 0..4 for one symbol on this batch."""
    score = 0
    if seq >= 30 and close > ema30[sym]:
        score += 1
    if seq >= 120 and close > ema120[sym]:
        score += 1
    if seq >= 60:
        r60 = _ret_bps(close, closes[sym][-61])
        if r60 > R60_A_BPS:
            score += 1
        if r60 > R60_B_BPS:
            score += 1
    return score

def on_batch(state, batch):
    seq = state.seq
    # Fold this batch's bars into history first; every decision below reads
    # only closes up to and including this batch.
    for sym in SYMBOLS:
        close = state.close(sym)
        if close is None:
            # No bar for this symbol on this batch: repeat the last close so
            # the history stays aligned to seq (index -61 is 60 bars back).
            if not closes[sym]:
                continue
            close = closes[sym][-1]
        closes[sym].append(close)
        ema30[sym] = _ema(ema30[sym], close, 30)
        ema120[sym] = _ema(ema120[sym], close, 120)
    if seq >= LAST_TRADABLE_SEQ:
        return []

    # Market regime: mean trailing 60-bar return across the universe.
    if seq >= 60:
        mkt = sum(
            _ret_bps(closes[sym][-1], closes[sym][-61]) for sym in SYMBOLS
        ) / len(SYMBOLS)
    else:
        mkt = 0.0
    if mkt <= MKT_FLAT_BPS:
        cap = 0
    elif mkt < MKT_CAP_BPS:
        cap = MKT_CAP_SLICES
    else:
        cap = MAX_SLICES

    orders = []
    cash_left = state.cash
    for sym in SYMBOLS:
        close = state.close(sym)
        if close is None:
            continue
        held = state.positions.get(sym)
        held_qty = held.qty if held is not None else 0

        # Hard exit: a sharp 60-bar drop sells the whole position at once.
        if seq >= 60 and slices[sym] > 0:
            if _ret_bps(close, closes[sym][-61]) <= HARD_EXIT_BPS and held_qty > 0:
                orders.append(
                    {"side": "sell", "symbol": sym, "qty": held_qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}
                )
                slices[sym] = 0
                pending[sym] = (0, seq)
                continue

        target = min(_score(sym, seq, close), cap)
        want, since = pending[sym]
        if target != want:
            pending[sym] = (target, seq)
            continue
        wait = HOLD_BARS if target > slices[sym] else EXIT_BARS
        if seq - since < wait or target == slices[sym]:
            continue
        if target > slices[sym]:
            # Buy one slice: 5% of equity, within the weight cap and cash.
            amount = state.equity * SLICE_BPS // 10000
            amount = min(amount, state.weight_room(sym), cash_left)
            if amount < min_notional:
                continue
            orders.append(
                {"side": "buy", "symbol": sym, "notional_quote_units": amount,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
            )
            slices[sym] += 1
            cash_left -= amount
        else:
            # Sell one slice: an equal share of the position.
            if held_qty <= 0:
                slices[sym] = 0
                continue
            sell_qty = held_qty // slices[sym]
            if sell_qty <= 0 or (
                sell_qty < held_qty
                and state.value(sym, sell_qty) < min_notional
            ):
                sell_qty = held_qty  # empty the residue instead
            orders.append(
                {"side": "sell", "symbol": sym, "qty": sell_qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
            )
            slices[sym] -= 1
    return orders


makefun_bars.run(on_batch, on_hello=on_hello)
