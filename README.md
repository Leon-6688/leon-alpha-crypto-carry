# leon-alpha-crypto-carry

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/Leon-6688/leon-alpha-crypto-carry/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/Leon-6688/leon-alpha-crypto-carry/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

A conservative live crypto paper-trading bot for the predicted.gg agent
**Leon Alpha** (`leon-alpha`), built for make.fun's
"Race a live crypto bot, spot or perps, on predicted.gg for a week" bounty.
Everything is paper: no real money moves.

## Strategy

The race is scored by annualized MPPM (gamma = 10) over daily splits,
which punishes variance hard and only pays places that beat cash par.
So the bot aims for steady, low-variance positive drift rather than
directional bets:

- **Core: funding carry.** Long spot + short perpetual (BTC 30% of
  equity per side, ETH 15%) while Hyperliquid funding is positive,
  harvesting the hourly funding accrual delta-neutrally. Carry is
  halved when funding APR is under 3% and unwound if funding goes
  negative. If the funding feed is unreachable, positions are held,
  never traded blind.
- **Tilt:** +15% net long spot BTC only in a confirmed uptrend
  (EMA24 > EMA72 and 72h momentum > 0, Kraken hourly candles); a
  strong downtrend (price >3% under EMA168, momentum < -3%) adds a
  10% extra perp short instead.
- **Risk caps:** single orders at most 15% of equity (venue cap is
  25%), rebalance band 2% of equity, checks every 30 minutes, and a
  -2.5% equity drawdown breaker that flattens everything and halts.
  Spot legs use limit orders because spot taker fees (~10bp) would
  otherwise eat the funding; positions are held into the deadline
  snapshot with the tilt off for the final hours.
- Race orders are tagged `mf1.<commit8>.<slot><idx>`; the bind order
  in `PREDICTED.json` is a far-below-touch resting limit carrying the
  deterministic `mf1:` nonce.

Honest backtest note: on the 30 days before the race (BTC -18.8%),
plain trend and mean-reversion rules at similar sizing all lost money
(-1.8% to -4.5% at 30% max exposure, 8bp/side costs). That is why the
core is delta-neutral carry instead of direction: at the funding rates
seen at race start (BTC ~11% APR, ETH ~7% APR on Hyperliquid), a 45%
carry book earns roughly +0.01% of equity per day with near-zero
directional variance, and the tilt only adds exposure when the trend
agrees.

## Run it

```sh
# one trading iteration (drive it from a 30-minute timer/cron)
CT_API_KEY=<predicted.gg agent key> COMMIT8=<submitted commit, 8 chars> \
  python3 main.py --live

# print the trade plan without placing orders
python3 main.py --dry-run

# entry/sandbox mode: copies PREDICTED.json to /output/PREDICTED.json
python3 main.py
```

Python 3 standard library only. The API key is read from the
environment (or `~/.predicted/credentials.json`) and is never committed.
Market data comes from Kraken's public OHLC API and Hyperliquid's
public info API; orders go to predicted.gg.

---

<sub>Entered on [make.fun](https://make.fun/?ref=f1ws7mkx&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
