# KalshiBot hypotheses log

Ideas to revisit, written down **before** the evidence comes in, so the test can't be bent to fit the result.

---

## H-NL1: Near-the-line bets have an edge

**Logged:** 2026-12-02, 08:55 ET. **Status:** OPEN (collecting shadow bets). **Revisit:** about 2026-12-09, or once 100 shadow bets have settled.

### The idea
The bot may have an edge when BTC is **within $12 of the target**, and its final probability beats Kalshi's ask by at least 2¢ after the fee and 1¢ slippage. In those cases, buying the bot's side may make money even though Kalshi's price strongly disagrees.

### Where it came from
The overnight run of 2026-12-01/02 (00:18 → 08:40 ET) placed 5 bets with BTC within $12 of the target. They went **2 won, 3 lost, +$11.44** in total.

| Time (ET) | BTC − target | Bet | Result |
|---|---|---|---|
| 00:20:05 | −$10.68 | 2×YES @ 34¢ | won, +$1.28 |
| 04:45:39 | +$4.16 | 4×NO @ 37¢ | lost, −$1.55 |
| 06:35:02 | −$0.80 | 2×NO @ 42¢ | lost, −$0.88 |
| 07:10:04 | −$9.73 | 3×NO @ 45¢ | lost, −$1.41 |
| **07:55:02** | **−$0.80** | **19×NO @ 25¢** | **won, +$14.00** |

**The +$14 bet:** 5 minutes left. Model 55.5% Under; Kalshi 24.5% Under. Settled $9.01 below the target.

**These 5 bets inspired the idea, so they do NOT count toward the test.**

### Why to be skeptical
- **The bot can't see the line precisely.** It reads Coinbase, but Kalshi settles on CF Benchmarks' BRTI. On 15 h of recorded data the median gap was about −$2.70, and 90% of gaps were under $9.54.
- **Kalshi moves first.** KalshiBTCTrader's deep analysis (2026-12-02) found Kalshi moves 0.1–0.3 s **before** BRTI and Coinbase data reach the Mac.
- **The market wins these disagreements.** On about 4,000 historical windows, the model never beat Kalshi's price, and in the final minutes the market was more accurate when they disagreed.
- **The alternative explanation is luck.** A 25¢ contract is supposed to win about 1 time in 4 and pay about 3×. One win is what that looks like.

### The test (fixed now; don't change it after seeing results)
- **Data:** shadow bets recorded by `kalshi_btc15_bot.py` from the restart after 2026-12-02 08:55 ET.
  - A shadow bet is what the bot **would** have bet when the near-line rule blocked it. It's sized the same way (quarter-Kelly, 1¢ slippage, Kalshi taker fee), at most one per window, and never touches the paper bankroll.
- **Sample:** at least **100 settled shadow bets**. Last night's rate (about 5 in 8.5 h) suggests roughly a week.
- **PASS requires both:**
  1. Wins exceed the wins implied by Kalshi's ask with **z ≥ 2.5**. z = (wins − Σask) ÷ √Σ ask×(1−ask).
  2. Shadow **P&L > 0** after fees and slippage.
- **Otherwise FAIL.** Report the result either way. The spreadsheet's Summary tab ("H-NL1 NEAR-LINE SHADOW BETS") computes all of this.
- **Don't change during the test:** `NEAR_LINE_USD`, `KELLY_FRACTION`, `PRICE_MARGIN`, `SLIPPAGE`, `MARKET_WEIGHT` or the model file. If any of them changes, the count restarts.

### A stronger check, if it passes
Replay the same rule on KalshiBTCTrader's recorded order books (Nov 29 onward), using the **real BRTI** instead of Coinbase. This removes the price-gap question entirely.
- Read-only on that folder.
- Never use Holdout P (Nov 1–28) or January 2027 (Holdout E).

### Update 2026-12-02, 11:40 ET: stale prices; the test restarts
An audit in KalshiBTCTrader (`docs/research/kalshibot_audit_2026-12-02/`) compared KalshiBot's logged prices with the recorder's live order book.
- **Kalshi's REST quotes, which the bot used, were a median 13 s stale** (half were 5–21 s old).
- **The +$14 bet above:** the bot saw Kalshi at 75.5% Over, but the real live price was **51.5%**. The "strong disagreement" was mostly the delay.
- **Across all 20 overnight bets,** only 2 would have qualified at the real prices.
  - The same 20 bets at the real ask: +$22.32, with 13 wins vs. 10.2 expected (z = 1.35).

**What changed in the bot:**
- **Live prices:** it now reads Kalshi's live WebSocket. The `ticker` channel gives prices; `cfbenchmarks_value` gives the BRTI index, using KalshiBTCTrader's signing code.
- **Real BTC index:** the model reads BRTI instead of Coinbase, which removes the price-gap concern.
- **No bets on stale prices:** paper and shadow bets now require a live quote.

**Test rules from here:** only shadow bets with **Kalshi price source = live** count toward the 100. Earlier shadow bets are excluded, and the Summary tab already filters them out. The pass rule is unchanged: z ≥ 2.5 **and** P&L > 0.

### Results
_(fill in when revisited)_
