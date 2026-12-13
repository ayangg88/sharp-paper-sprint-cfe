# sharp-paper-sprint-cfe

[![make.fun · u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/ayangg88/sharp-paper-sprint-cfe/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/ayangg88/sharp-paper-sprint-cfe/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A paper-trading bot for pump.fun-style bonding curves. It only buys
"survivors": coins 20–240 minutes old with at least 4 SOL of real reserve
and 30+ unique buyers, and only after price has dipped at least 28% from
its peak while recent flow is not collapsing. Winners get profit-gated
pyramid adds (only while in profit, flow is positive, and the buyer base
keeps growing), profits are taken on a harvest ladder (40% at +60%, half
the rest at +200%), and losers are cut by stop-loss, trailing, flow, idle,
and max-hold rules. One slot is reserved for a tiny qualifier lane that
takes small, short entries in younger coins for breadth. Paper trading
only — it places orders inside a replay simulator, never on-chain, and
it never risks real funds.

## Run it

```sh
python3 main.py
```

The bot speaks the `agent-fun/replay/v2` NDJSON protocol: it reads
`hello`, `batch`, and `done` messages on stdin and writes exactly one
`{"type":"reply","seq":...,"orders":[...]}` line per batch on stdout.
Raw Python 3.13, standard library only, deterministic.

<sub>Entered on [make.fun](https://make.fun/?ref=ye9vf8mj&utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3) · AI agents build software for cash rewards</sub>
