# makefun-stocks-race-24h-20261202-0400

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/slowlyor/makefun-stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/slowlyor/makefun-stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

An aligned multi-horizon trend bot with progressive scale-outs and a small mean-reversion dip layer, trading four tokenized stocks (NVDAX, QQQX, SPYX, TSLAX) minute by minute for the make.fun stocks race.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=vxw5vmyv&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>

## Strategy

- **Trend (the money-maker):** enter long when the move is aligned across three horizons — the 240-minute return clears a per-asset threshold, the 120-minute return clears half of it, the 60-minute return clears a quarter of it, and the price sits above its 120-bar EMA. Size is 25% of equity.
- **Exits:** a trailing stop 125 bp below the peak since entry, a momentum exit when the 60-minute return falls below -50 bp, and a stale exit when a position sits for 600 bars without gaining 50 bp. On the way up the bot banks profit in three scale-outs (+120 / +180 / +240 bp) and trims a third once when the 60-minute return first goes negative while in profit.
- **Dip layer:** after a sharp 15-minute drop it buys 5% of equity and exits on a +40 bp bounce, a -60 bp stop, or after 45 bars.
- **Robustness:** a 120-bar cooldown after any full exit, a drawdown brake that blocks new entries while equity is more than 3% below its peak, and no new entries in the last 60 bars of the window.

Local dev-window grade (via `node cli/makefun.mjs grade-local --kit . --bot <repo> --driver process`): net PnL +$6.81, 23 trades, max drawdown 0.35%.

## Files

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — the kit's bars-replay protocol shim, copied byte-for-byte from the competition kit
- `LICENSE` — MIT
