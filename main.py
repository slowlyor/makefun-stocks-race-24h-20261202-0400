"""v2: aligned multi-horizon trend bot with progressive scale-outs and a small
mean-reversion dip layer for the stocks-race-24h-20261202-0400 competition.

Strategy, per asset (NVDAX, QQQX, SPYX, TSLAX), on 1-minute closes:

* TREND (the money-maker). Enter long when the move is aligned across three
  horizons: the 240-minute return clears a per-asset threshold, the 120-minute
  return clears half of it, the 60-minute return clears a quarter of it, and the
  price sits above its 120-bar EMA. One asset's rally is a multi-hour event, so
  a signal that is already true on all three horizons still has room to run;
  a signal true on only one horizon is usually noise. Size is 25% of equity.
* Exits. A trailing stop 125 bp below the peak since entry, a momentum exit when
  the 60-minute return turns below -50 bp, and a stale exit when a position has
  sat for 600 bars without gaining 50 bp. On the way up the bot banks profit in
  three scale-outs (a quarter of the remainder at +120 bp, another quarter at
  +180 bp, half of the remainder at +240 bp) and trims a third once when the
  60-minute return first goes negative while the trade is in profit, so a
  choppy rally still pays before the stop is hit.
* DIP (trade-count insurance, small size). After a sharp 15-minute drop
  (NVDAX -90 bp, TSLAX -75 bp, QQQX -38 bp, SPYX -23 bp) buy 5% of equity and
  exit on a +40 bp bounce, a -60 bp stop, or after 45 bars. Sharp drops bounce
  a little on average, not enough to be a profit centre, so this layer is kept
  small; its job is to keep the bot active on days with no trend.
* Robustness. A 120-bar cooldown after any full exit (no chasing the same
  signal straight back in), a drawdown brake that blocks new entries while
  equity is more than 3% below its peak, and no new entries in the last 60
  bars of the window (a position opened there has no time to out-earn its
  round-trip cost). No shorts, no leverage, no network, no wall clock, no
  unseeded randomness: every decision is a deterministic function of the bars
  seen so far, so two runs on the same data produce the same orders.

Protocol: agent-fun/bars-replay/v1, spoken through the kit's Python shim
(vendor/makefun_bars.py, a byte-for-byte copy of the kit SDK).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]

# --- tunables (basis points unless noted) -----------------------------------
# Per-asset 240-minute return threshold for a trend entry. Roughly one
# standard deviation of each asset's 240-minute return, floored so the move
# still clears the ~35 bp round-trip cost. NVDAX moves furthest, SPYX least.
ENTRY_BP = {"NVDAX": 108, "TSLAX": 72, "QQQX": 45, "SPYX": 27}
TRAIL_BP = 125          # trailing stop below the peak since entry
MOM_EXIT_BP = -50       # 60-minute return that ends a trend position
SCALE_OUT_BP = (120, 180, 240)  # scale-out levels above the entry price
TREND_SIZE = 0.25       # fraction of equity per trend position
COOLDOWN_BARS = 120     # bars to wait after a full exit before re-entering
# (retuned from 240: the 240-bar wait left the bot idle after exits and the
# full dev window at only 21 trades, too close to the 20-trade guardrail;
# 120 bars lets a persistent multi-hour signal be re-entered once it has
# genuinely cooled off, lifting the full window to 23 trades while the
# 2nd-half and time-reversed trials stay above the v1 bars)
STALE_BARS = 600        # a trend position this old without +50 bp is closed
STALE_BP = 50
EMA_SPAN = 120
LAST_ENTRY_BAR = 1380   # no new entries in the last 60 bars of the window
DD_BRAKE_BP = 300       # block new entries while equity is this far under peak
SLIPPAGE_BPS = 150      # max slippage vs the latest close on every order

# Dip layer: 15-minute drop that triggers a small mean-reversion buy.
DIP_DROP_BP = {"NVDAX": 90, "TSLAX": 75, "QQQX": 38, "SPYX": 23}
DIP_SIZE = 0.05
DIP_BOUNCE_BP = 40
DIP_STOP_BP = 60
DIP_MAX_HOLD = 45

MIN_NOTIONAL = 1_000_000  # 1 USDC, in micro-USDC


class Bot:
    """Per-run state. All decisions read only this state and the bars."""

    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}
        self.ema = {}
        self.peak = {}        # highest close since entry, per symbol
        self.entry_bar = {}
        self.entry_px = {}
        self.kind = {}        # "trend" or "dip"
        self.scale_level = {}
        self.trimmed = {}
        self.cool_until = {}
        self.peak_equity = 0

    # -- signal helpers (float ratios, deterministic on CPython) ------------
    def ret_bp(self, sym, bars_back):
        c = self.closes[sym]
        return (c[-1] / c[-1 - bars_back] - 1.0) * 10000.0

    def trend_up(self, sym):
        eb = ENTRY_BP[sym]
        return (
            self.ret_bp(sym, 240) > eb
            and self.ret_bp(sym, 120) > eb * 0.5
            and self.ret_bp(sym, 60) > eb * 0.25
            and self.closes[sym][-1] > self.ema[sym]
        )

    # -- one batch ----------------------------------------------------------
    def on_batch(self, state, batch):
        # Record only the bars this batch actually carried (an asset may be
        # absent from a batch; repeating its last close would fake a flat bar).
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
        if state.warming_up:
            return []
        for sym in SYMBOLS:
            c = self.closes[sym]
            if not c:
                continue
            p = c[-1]
            prev = self.ema.get(sym)
            alpha = 2.0 / (EMA_SPAN + 1)
            self.ema[sym] = float(p) if prev is None else p * alpha + prev * (1.0 - alpha)

        if self.peak_equity == 0:
            self.peak_equity = state.equity
        elif state.equity > self.peak_equity:
            self.peak_equity = state.equity
        scored_seq = state.seq - state.warmup_bars
        brake = state.equity * 10000 < self.peak_equity * (10000 - DD_BRAKE_BP)
        late = scored_seq >= LAST_ENTRY_BAR

        orders = []
        cash_left = state.cash
        for sym in SYMBOLS:
            try:
                made = self._decide_symbol(state, sym, brake, late, cash_left)
            except Exception as exc:  # never let one symbol kill the run
                print(f"batch {state.seq} {sym}: {exc!r}", file=sys.stderr)
                made = []
            for o in made:
                if o["side"] == "buy":
                    cash_left -= int(o["notional_quote_units"])
            orders.extend(made)
            if len(orders) >= 16:
                break
        return orders[:16]

    def _decide_symbol(self, state, sym, brake, late, cash_left):
        c = self.closes[sym]
        if len(c) < 241 and len(c) < 16:
            return []
        p = c[-1]
        held = state.positions.get(sym)
        qty = held.qty if held is not None else 0
        equity = state.equity

        if qty > 0:
            return self._manage_position(state, sym, p, qty)
        # flat: consider an entry
        if brake or late:
            return []
        if state.seq < self.cool_until.get(sym, -1):
            return []
        if len(c) >= 241 and self.trend_up(sym):
            notional = int(equity * TREND_SIZE)
            notional = min(notional, state.weight_room(sym), cash_left)
            if notional < MIN_NOTIONAL:
                return []
            self._open(state, sym, p, "trend")
            return [{"side": "buy", "symbol": sym,
                     "notional_quote_units": notional,
                     "max_slippage_bps": SLIPPAGE_BPS}]
        if len(c) >= 16 and self.ret_bp(sym, 15) < -DIP_DROP_BP[sym]:
            notional = int(equity * DIP_SIZE)
            notional = min(notional, state.weight_room(sym), cash_left)
            if notional < MIN_NOTIONAL:
                return []
            self._open(state, sym, p, "dip")
            return [{"side": "buy", "symbol": sym,
                     "notional_quote_units": notional,
                     "max_slippage_bps": SLIPPAGE_BPS}]
        return []

    def _open(self, state, sym, price, kind):
        self.entry_bar[sym] = state.seq
        self.entry_px[sym] = price
        self.peak[sym] = price
        self.kind[sym] = kind
        self.scale_level[sym] = 0
        self.trimmed[sym] = False

    def _close_all(self, state, sym):
        self.cool_until[sym] = state.seq + COOLDOWN_BARS
        self.peak.pop(sym, None)
        self.kind.pop(sym, None)
        self.scale_level.pop(sym, None)
        self.trimmed.pop(sym, None)

    def _sell(self, sym, qty):
        return [{"side": "sell", "symbol": sym, "qty": str(qty),
                 "max_slippage_bps": SLIPPAGE_BPS}]

    def _manage_position(self, state, sym, p, qty):
        if sym not in self.peak or p > self.peak[sym]:
            self.peak[sym] = p
        peak = self.peak[sym]
        entry_px = self.entry_px.get(sym, p)
        age = state.seq - self.entry_bar.get(sym, state.seq)
        kind = self.kind.get(sym, "trend")

        if kind == "dip":
            if (
                p >= entry_px * (1.0 + DIP_BOUNCE_BP / 10000.0)
                or p <= entry_px * (1.0 - DIP_STOP_BP / 10000.0)
                or age >= DIP_MAX_HOLD
            ):
                self._close_all(state, sym)
                return self._sell(sym, qty)
            return []

        # trend position: scale out on the way up, trim on first momentum fade
        lvl = self.scale_level.get(sym, 0)
        if lvl < len(SCALE_OUT_BP) and p >= entry_px * (1.0 + SCALE_OUT_BP[lvl] / 10000.0):
            sell_qty = qty // 4 if lvl < len(SCALE_OUT_BP) - 1 else qty // 2
            if sell_qty > 0 and state.value(sym, sell_qty, p) >= MIN_NOTIONAL:
                self.scale_level[sym] = lvl + 1
                return self._sell(sym, sell_qty)
            self.scale_level[sym] = lvl + 1
        if (
            not self.trimmed.get(sym, False)
            and len(self.closes[sym]) >= 61
            and self.ret_bp(sym, 60) < 0
            and p > entry_px
        ):
            self.trimmed[sym] = True
            sell_qty = qty // 3
            if sell_qty > 0 and state.value(sym, sell_qty, p) >= MIN_NOTIONAL:
                return self._sell(sym, sell_qty)

        stale = age > STALE_BARS and p < entry_px * (1.0 + STALE_BP / 10000.0)
        stop_hit = p <= peak * (1.0 - TRAIL_BP / 10000.0)
        mom_exit = len(self.closes[sym]) >= 61 and self.ret_bp(sym, 60) < MOM_EXIT_BP
        if stale or stop_hit or mom_exit:
            self._close_all(state, sym)
            return self._sell(sym, qty)
        return []


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
