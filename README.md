# Kalshi BTC 15-min Over/Under tracker

Guesses every Kalshi "BTC price up in next 15 mins?" market (series `KXBTC15M`) and scores itself.

## What it does each window
1. **Guesses at 4 checkpoints:** 0:05, 1:00, 5:00 and 10:00 into each window, one row each.
   - **Trained model:** a model trained on about 4,000 real windows (`research/direction_model.json`) makes the call from BTC's 1-second price path. That covers distance to the target, short-term momentum, the move since the window opened, volatility, time of day, and the previous window's result.
   - **Warm-up:** the bot records the Coinbase price every second. It needs about 10 minutes of that before the trained model kicks in; until then it uses the older signal model. The "Model used" column shows which one made each guess.
   - **Final guess:** the result is blended 50/50 with Kalshi's own price, giving **OVER/UNDER** + **Chance guess is right**.
   - **"Confident?" = YES** marks the trained model's top-25% most confident calls. In testing these were right far more often (about 88% at 5:00 in, vs about 69% overall).
2. **After the window settles:** pulls Kalshi's official result and colors every guess **green if right, red if wrong**.

The **Summary** tab has an **"Is it luck?" check** (bets won vs. the wins Kalshi's prices implied, with a z-score) and a **calibration table** (stated confidence vs. how often it was right). It also breaks results down **by checkpoint**, including accuracy on confident guesses only. See `research/README.md` for the backtest.

It only reads public data. It needs no API keys and never places a trade.

## Run it
**First time only (setup):**
```bash
cd ~/Documents/Projects/KalshiBot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then fill in your Kalshi key (see "Live Kalshi stream" below)
```

**Already set up before the live stream was added?** Run this once:
```bash
cd ~/Documents/Projects/KalshiBot
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

**Every time you start the bot:**
```bash
cd ~/Documents/Projects/KalshiBot
source .venv/bin/activate
caffeinate -i python kalshi_btc15_bot.py
```
`caffeinate -i` keeps your Mac from going idle-asleep while the bot runs; plain `python kalshi_btc15_bot.py` also works. Closing the laptop lid still sleeps it, unless it's plugged into an external display.

On launch it asks **"How much money do you want to start with?"** Type an amount, or press Enter for $100. This is **paper money**: the bot never places real orders.

**How it bets:** for each guess it compares its probability with Kalshi's price.
- **Size:** if a side is cheap enough, it makes a quarter-Kelly paper bet. The bet is bigger when the edge is bigger, capped at 10% of cash.
- **Fee:** Kalshi's taker fee is charged on every bet: round_up(0.07 × contracts × price × (1 − price)).
- **Side:** the bet can be on the opposite side from the guess. For example, it might guess UNDER but buy a cheap OVER.
- **No bets right at the line:** no bet when BTC is within $12 of the target. The bot reads Coinbase, but Kalshi settles on the BRTI index, and the two can differ by up to about $10. The log says "no bet (BTC within $12 of target)".
- **Shadow bets (hypothesis H-NL1):** when the near-line rule blocks a bet, the bot records what it *would* have bet and scores it at settlement, without touching the bankroll. The log shows `[shadow: would bet …]`, and the Summary tab tracks the result. The hypothesis and its pass/fail test are in `research/HYPOTHESES.md`.
- **Realistic fills:** Kalshi's price is re-read right before each bet, and the fill is assumed 1¢ worse than the quoted ask.
- **Confident flag:** marks a top-25% call from the trained model, and only if the final guess is at least 60% sure.
- **One bet per window:** once it bets in a 15-minute window, the later checkpoints still guess and get scored, but they don't bet. The log shows "no bet (already bet this window)".

**Results:** after each window it prints this run's bankroll, P&L after fees and fees paid. Press Ctrl+C for a session summary.

Leave the terminal open. The computer must stay awake. Press **Ctrl+C** to stop.

**Past predictions on restart:** at startup the bot reads its log (`btc15_predictions.csv`). It prints "N past predictions loaded", so it won't guess the same checkpoint twice and still fills in results for windows that were in progress. Rows from earlier runs keep counting toward accuracy, but **not** toward the new run's bankroll.

**Start with a completely clean log:** stop the bot with Ctrl+C, then:
```bash
cd ~/Documents/Projects/KalshiBot
rm btc15_predictions.csv btc15_predictions.xlsx
source .venv/bin/activate
caffeinate -i python kalshi_btc15_bot.py
```
This permanently deletes all past guesses and results.

**`NotOpenSSLWarning` at startup:** harmless. The venv uses macOS's built-in Python 3.9, which is built with an older SSL library, and everything still works. To remove the warning, rebuild the venv on a newer Python from python.org or Homebrew. For example, with Homebrew:
```bash
cd ~/Documents/Projects/KalshiBot
rm -rf .venv
brew install python
"$(brew --prefix python)/bin/python3" -m venv .venv
source .venv/bin/activate
pip install requests openpyxl
```

Output files are saved next to the script:
- `btc15_predictions.xlsx`: the spreadsheet (Summary + Predictions tabs). It's rebuilt after every update, so **close it in Excel** before the next update or that update is skipped. The CSV still records it, and the next save catches up.
- `btc15_predictions.csv`: the raw log (source of truth).

## Live Kalshi stream (needs your API key)
Kalshi's REST prices, which the bot used before, were measured **~13 seconds stale**. The bot now reads Kalshi's **live WebSocket** instead. It uses the same read-only connection and signing code as KalshiBTCTrader (copied into `kalshi_live.py`). From that stream:
- **`ticker` channel:** live YES/NO prices, used for the guess blend and every paper bet.
- **`cfbenchmarks_value` channel:** the BRTI index, once per second. This is the exact BTC price Kalshi settles on and the model was trained on, and it replaces the Coinbase stand-in.

**Setup:** open `.env` in this folder and fill in the **same two values** as in KalshiBTCTrader's `.env`:
```
KALSHI_PROD_KEY_ID=...
KALSHI_PROD_PRIVATE_KEY_PATH=...
```
- `.env` is gitignored.
- The key is only used to sign the connection; the bot never places orders.
- At startup it logs `Kalshi key loaded…` and then `Kalshi live stream connected`.

**What the log shows:**
- `Kalshi 0.455 (live)`: a live price. `(REST)` means the stream is down.
- **Paper bets require a live price.** Without one, the log says `no bet (no live Kalshi price)`. Guesses continue either way.
- The spreadsheet's "Kalshi price source" and "BTC price source" columns record which source each guess used.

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
| `BANKROLL_DEFAULT` | 100 | default answer to the starting-money question (press Enter) |
| `KELLY_FRACTION` | 0.25 | bet this share of the Kelly-optimal amount |
| `MAX_BET_FRACTION` | 0.10 | never put more than 10% of available cash on one bet |
| `PRICE_MARGIN` | 0.02 | bet only with at least 2¢ of expected profit per contract after fees |
| `SLIPPAGE` | 0.01 | assumed fill is this much worse than the quoted ask |
| `NEAR_LINE_USD` | 12 | no bet when BTC is within this many dollars of the target |
| `BETS_REQUIRE_LIVE_QUOTE` | True | paper bets only on live Kalshi prices |
| `CONFIDENT_MIN` | 0.60 | the "Confident" flag also needs the final guess to be this sure |

`kalshi_btc15_bot.backup_v1.py` (first version) and `kalshi_btc15_bot.backup_v2.py` (checkpoints, before the trained model) are kept in case you want to compare.
