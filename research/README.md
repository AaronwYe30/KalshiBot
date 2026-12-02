# Research: trained direction model for KalshiBot

Built 2026-12-02 from the KalshiBTCTrader data. That folder was only **read**; nothing in it was changed.
Holdout P (markets closing Nov 1–28) was never loaded.

## Data
- **Training:** 3,696 settled windows, Sep 23 – Oct 31 (labels reproduce Kalshi's official values).
- **Test:** 304 windows, Nov 29 – Dec 2, rebuilt from the recorded 1-second BTC index (BRTI). These were never used for any choice.
- **Kalshi's own price:** the last trade at 5:00 and 10:00 into the window (Sep–Oct), and the recorded order book (Nov 29+).

## Results (`backtest_report.txt`)
Accuracy on the **test** windows:

| Checkpoint | Current bot | Trained | Kalshi price | Trained, top-25% confident |
|---|---|---|---|---|
| 0:05 | 52.5% | 48.8% | 52.4% | 58.7% |
| 1:00 | 56.4% | 57.4% | 58.0% | 68.0% |
| 5:00 | 70.0% | 68.6% | 67.9% | 88.0% |
| 10:00 | 78.3% | 78.6% | 78.1% | 100% |

- **All three pick about equally well.** With about 300 test windows, ±5 points is noise.
- **The trained model gives better probabilities.** Its log loss is lower than the current bot's at every checkpoint, on both validation and test. Blended 50/50 with Kalshi's price, it had the best log loss of anything tested at 1:00, 5:00 and 10:00.
- **The real accuracy lever is confidence.** The top 25% most-confident guesses are right far more often. The bot flags them in the "Confident?" column.

## Live price stand-in (`r4_proxy.py`)
The model was trained on BRTI, which needs Kalshi API keys, so the bot uses a 1-second Coinbase mid instead.
- **Accuracy of the stand-in:** over 56 recorded windows it gave the same Over/Under pick 93–100% of the time, with probabilities within about 1–2 points.
- **Scaling:** Coinbase's 1-second volatility is about 0.887× BRTI's, so the bot rescales it.

## Files
- `direction_model.json`: one logistic model per checkpoint, refit on all research data. This is the file the bot loads.
- `r1_series.py` → `r5_verify_bot.py`: rebuild everything in order.
  - Set `SRC` to `KalshiBTCTrader/data` and `WORK` to a scratch folder.
  - `r5_verify_bot.py` checks that the bot's live code reproduces the research model exactly (max difference about 1e-15).
