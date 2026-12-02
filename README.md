# Kalshi BTC 15-min Over/Under tracker

Guesses every Kalshi "BTC price up in next 15 mins?" market (series `KXBTC15M`) and scores itself.

## What it does each window
1. **Guesses at 4 checkpoints:** 0:05, 1:00, 5:00 and 10:00 into each window, one row each.
   - **Trained model:** a model trained on about 4,000 real windows (`research/direction_model.json`) makes the call from BTC's 1-second price path. That covers distance to the target, short-term momentum, the move since the window opened, volatility, time of day, and the previous window's result.
   - **Warm-up:** the bot records the Coinbase price every second. It needs about 10 minutes of that before the trained model kicks in; until then it uses the older signal model. The "Model used" column shows which one made each guess.
   - **Final guess:** the result is blended 50/50 with Kalshi's own price, giving **OVER/UNDER** + **Chance guess is right**.
   - **"Confident?" = YES** marks the trained model's top-25% most confident calls. In testing these were right far more often (about 88% at 5:00 in, vs about 69% overall).
2. **After the window settles:** pulls Kalshi's official result and colors every guess **green if right, red if wrong**.

The **Summary** tab breaks results down **by checkpoint**, including accuracy on confident guesses only. See `research/README.md` for the backtest.

It only reads public data. It needs no API keys and never places a trade.

## Run it
**First time only (setup):**
```bash
cd ~/Documents/Projects/KalshiBot
python3 -m venv .venv
source .venv/bin/activate
pip install requests openpyxl
```

**Every time you start the bot:**
```bash
cd ~/Documents/Projects/KalshiBot
source .venv/bin/activate
python kalshi_btc15_bot.py
```
Leave the terminal open. The computer must stay awake. Press **Ctrl+C** to stop. It picks up where it left off from `btc15_predictions.csv` next time.

Output files are saved next to the script:
- `btc15_predictions.xlsx`: the spreadsheet (Summary + Predictions tabs). It's rebuilt after every update, so **close it in Excel** before the next update or that update is skipped. The CSV still records it, and the next save catches up.
- `btc15_predictions.csv`: the raw log (source of truth).

## Settings (top of the script)
| Setting | Default | Meaning |
|---|---|---|
| `CHECKPOINTS_SEC` | `[5, 60, 300, 600]` | when to guess, in seconds after the window opens |
| `CHECKPOINT_GRACE_SEC` | 45 | skip a checkpoint that was missed by more than this (e.g. the bot was off) |
| `MARKET_WEIGHT` | 0.5 | share of the final guess taken from Kalshi's price (0 = model only) |
| `TILT_K` | 0.15 | how strongly signals move the forecast (0 = pure volatility model) |
| `DIST_DOF` | 4 | fat-tail setting for the warm-up signal model |
| `USE_TRAINED_MODEL` | True | use the trained model once warmed up |
| `WARMUP_MIN_SEC` | 600 | seconds of 1-second prices needed before using it |
| `EDGE_MIN` | 0.08 | paper-trade only if the raw model beats Kalshi's ask by 8 points |

`kalshi_btc15_bot.backup_v1.py` (first version) and `kalshi_btc15_bot.backup_v2.py` (checkpoints, before the trained model) are kept in case you want to compare.
