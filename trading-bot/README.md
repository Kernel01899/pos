# Paper trading bot

Six agents, every decision logged with a written reason. **Paper trading only: it never places real orders and has no wallet or keys.**

| Agent | Job |
|---|---|
| Scanner | Flags volume spikes and buy-heavy flow. Never trades. |
| RugCheck | Filters thin, brand-new, one-sided or inflated pools. Nothing executes before a pass. |
| Sizer | Sizes from current equity (10%), max 3 open positions. |
| Executor | Opens/closes paper positions with fees (0.3%) and liquidity-based slippage. Stop 10%, take profit 2R, max hold 2h. |
| Logger | Writes every decision, with its reason, to `logs/decisions.jsonl`. |
| Equity | Balance, wins/losses, equity curve. |

## Run

```
python3 -m bot --source live          # real prices from DexScreener (read-only)
python3 -m bot --source sim --ticks 40 --tick-seconds 0   # offline random-walk demo
python3 -m unittest discover -s tests
```

No dependencies (standard library only, Python 3.10+).

## Limits you should know about

- **RugCheck uses market-data proxies.** DexScreener has no holder, LP-lock or honeypot data, so a real honeypot would still pass. A serious version needs on-chain sell simulation.
- The `sim` source is a random walk: its profits mean nothing.
- Paper results flatter reality (latency, failed transactions, MEV, rugs after entry). Collect weeks of live paper results before believing any number.
- The live feed (`token-profiles/latest`) mostly returns established tokens, so few entries trigger. Tune `bot/config.py` or swap in a newer-pairs source.
