#!/usr/bin/env python3
"""
Kalshi BTC 15-minute Up/Down prediction tracker.

Every 15-minute window on Kalshi's KXBTC15M series ("BTC price up in next 15 mins?"):
  1. At several checkpoints in the window (0:05, 1:00, 5:00, 10:00 in), it pulls live
     BTC data (multi-exchange price, Coinbase order book, trade flow, 1-min candles,
     Deribit DVOL), runs the signal model, blends it with Kalshi's own odds, and logs
     a guess: OVER or UNDER + the chance it's right.
  2. After the window settles, it pulls Kalshi's official result and records whether
     the prediction was right, Brier scores (model vs. no-signal baseline vs. Kalshi's
     own price), and a hypothetical $100 bankroll: Kelly-sized paper bets with Kalshi's
     taker fee charged (no real money is ever traded).
  3. Everything is written to btc15_predictions.csv (source of truth) and rebuilt into
     btc15_predictions.xlsx (Predictions + Summary sheets) after every update.

Read-only: uses only public market-data endpoints. No API keys, no orders.

Run:   pip install requests openpyxl
       python kalshi_btc15_bot.py
Stop:  Ctrl+C (it resumes from the CSV next time you start it).
"""

import csv
import json
import math
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

try:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:  # the bot still runs and logs to CSV without openpyxl
    openpyxl = None

# ----------------------------------------------------------------------------- config
SERIES = "KXBTC15M"
# Guess several times per window: seconds after the window opens. Each is its own row,
# so the Summary tab can compare accuracy and edge by timing.
CHECKPOINTS_SEC = [5, 60, 300, 600]   # 0:05, 1:00, 5:00 and 10:00 into the window
CHECKPOINT_GRACE_SEC = 45     # skip a checkpoint if the bot was off when it came around
POLL_SEC = 5                  # main-loop poll interval
# Hypothetical bankroll (paper only — the bot never places orders)
BANKROLL_DEFAULT = 100.0      # suggested starting paper money; you're asked at each launch
KELLY_FRACTION = 0.25         # bet this share of the Kelly-optimal amount (full Kelly is too swingy)
MAX_BET_FRACTION = 0.10       # never put more than this share of available cash on one bet
PRICE_MARGIN = 0.02           # require at least 2¢ of expected edge per contract after fees
KALSHI_FEE_RATE = 0.07        # taker fee = round_up(0.07 × contracts × price × (1 − price)), per order
SLIPPAGE = 0.01               # assume the fill is 1¢ worse than the quoted ask (prices move before orders land)
NEAR_LINE_USD = 12.0          # no bet when BTC is within this many $ of the target: the bot reads Coinbase,
                              # Kalshi settles on the BRTI index, and the two differ by up to ~$10
CONFIDENT_MIN = 0.60          # "Confident" also requires the final guess to be at least this sure
# Live data (kalshi_live.py): Kalshi's WebSocket gives live prices and the BRTI index Kalshi settles on.
# Kalshi's REST quotes were measured ~13 s stale (median), so paper bets need a live quote.
BETS_REQUIRE_LIVE_QUOTE = True
TILT_K = 0.15                 # how hard signals push the forecast (fraction of 1 sigma)
MARKET_WEIGHT = 0.5           # final guess = this much Kalshi's price + the rest the model
DIST_DOF = 4                  # Student-t degrees of freedom (fat tails); 30+ ~ normal curve
USE_TRAINED_MODEL = True      # use research/direction_model.json (trained on ~4,000 real windows)
WARMUP_MIN_SEC = 600          # 1-second price history needed before the trained model is used
HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "btc15_predictions.csv")
MODEL_PATH = os.path.join(HERE, "research", "direction_model.json")
XLSX_PATH = os.path.join(HERE, "btc15_predictions.xlsx")

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD"
DERIBIT = "https://www.deribit.com/api/v2/public"
ET = ZoneInfo("America/New_York")

COLUMNS = [
    # what you'll look at
    "window_start_et", "window_end_et", "checkpoint", "target_price", "spot", "prediction",
    "confidence", "settle_value", "result", "correct",
    # details
    "confident", "model_used", "quote_source", "price_source",
    "ticker", "predicted_at_et", "secs_left", "final_p_up", "model_p_up", "baseline_p_up",
    "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "edge_vs_kalshi",
    "signal_score", "sigma_15m_usd", "book_imb", "flow_imb", "rsi14", "vwap60",
    "bet_side", "bet_max_price", "bet_ask", "bet_price", "bet_contracts", "bet_cost", "bet_fee", "bet_payout",
    "bet_pnl", "bankroll_after", "session_id", "session_start_bankroll", "no_bet_reason",
    "shadow_gap_usd", "shadow_side", "shadow_ask", "shadow_price", "shadow_contracts", "shadow_fee", "shadow_pnl",
    "brier_final", "brier_model", "brier_baseline", "brier_kalshi",
    "spot_coinbase", "n_exchanges", "vol_1m_pct",
]

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "btc15-tracker/1.0"


# ----------------------------------------------------------------------------- helpers
def log(msg):
    print(f"[{datetime.now(ET):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def get(url, params=None, retries=3):
    for i in range(retries):
        try:
            r = SESSION.get(url, params=params, timeout=10)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            if i == retries - 1:
                raise
            time.sleep(1.5 * (i + 1))
    return None


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fmt_et(dt):
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def t_cdf_std(x, dof=DIST_DOF):
    """CDF of a Student-t rescaled to unit variance, so sigma keeps its meaning but
    large jumps get realistic odds. dof >= 30 is effectively the normal curve."""
    if dof >= 30:
        return norm_cdf(x)
    t = x * math.sqrt(dof / (dof - 2))           # unit-variance x -> raw t value
    c = math.gamma((dof + 1) / 2) / (math.sqrt(dof * math.pi) * math.gamma(dof / 2))
    f = lambda u: c * (1 + u * u / dof) ** (-(dof + 1) / 2)  # noqa: E731
    a = abs(t)
    n = 400                                       # Simpson's rule on [0, |t|]
    h = a / n if a else 0
    area = (f(0) + f(a) + sum((4 if i % 2 else 2) * f(i * h) for i in range(1, n))) * h / 3
    return 0.5 + area if t >= 0 else 0.5 - area


def clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def fnum(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def kalshi_fee(contracts, price):
    """Kalshi taker fee for one order: round_up(0.07 × C × P × (1 − P)) to the cent."""
    return math.ceil(round(KALSHI_FEE_RATE * contracts * price * (1 - price) * 100, 6)) / 100


def max_price_for(p):
    """Highest price (in 1¢ steps) at which a contract with win probability p still has
    PRICE_MARGIN of expected profit after the fee. 0 if none."""
    best = 0.0
    for c in range(1, 100):
        price = c / 100
        if p - price - KALSHI_FEE_RATE * price * (1 - price) >= PRICE_MARGIN:
            best = price
    return best


def plan_bet(p_up, yes_ask, no_ask, available):
    """Quarter-Kelly paper bet on whichever side has positive edge after fees."""
    best = None
    for side, p, price in (("YES", p_up, yes_ask), ("NO", 1 - p_up, no_ask)):
        if not price or price <= 0 or price >= 1:
            continue
        ask = price
        price = min(round(ask + SLIPPAGE, 4), 0.99)                     # assumed fill, 1¢ worse than quoted
        cost_pc = price + KALSHI_FEE_RATE * price * (1 - price)      # price + fee, per contract
        if p - cost_pc < PRICE_MARGIN:
            continue
        kelly = (p - cost_pc) / (1 - cost_pc)
        stake = min(KELLY_FRACTION * kelly, MAX_BET_FRACTION) * available
        n = int(stake // cost_pc)
        if n >= 1 and (best is None or kelly > best[4]):
            best = (side, price, n, max_price_for(p), kelly, ask)
    if not best:
        return None
    side, price, n, maxp, _, ask = best
    fee = kalshi_fee(n, price)
    return {"bet_side": side, "bet_ask": ask, "bet_price": price, "bet_contracts": n, "bet_max_price": maxp,
            "bet_cost": round(n * price, 2), "bet_fee": fee}


RUN = {"id": "", "start": BANKROLL_DEFAULT}   # set at launch by ask_bankroll()


def ask_bankroll():
    """Ask how much paper money this run starts with (Enter = default)."""
    while True:
        try:
            ans = input(f"How much money do you want to start with? [${BANKROLL_DEFAULT:,.0f}]: ").strip()
        except EOFError:          # not run from a terminal: use the default
            ans = ""
        ans = ans.replace("$", "").replace(",", "")
        if not ans:
            return BANKROLL_DEFAULT
        try:
            v = float(ans)
            if v > 0:
                return v
        except ValueError:
            pass
        print("Please enter a positive dollar amount, e.g. 100 or 250.50")


def session_rows(rows):
    return [r for r in rows if r.get("session_id") == RUN["id"]]


def session_stats(rows):
    bets = [r for r in session_rows(rows) if r.get("bet_side")]
    done = [r for r in bets if r.get("result")]
    pnl = sum(float(r["bet_pnl"]) for r in done)
    fees = sum(float(r["bet_fee"]) for r in bets)
    return {"bets": len(bets), "settled": len(done), "won": sum(float(r["bet_payout"]) > 0 for r in done),
            "pnl": pnl, "fees": fees, "staked": sum(float(r["bet_cost"]) for r in bets),
            "bankroll": RUN["start"] + pnl, "open": len(bets) - len(done)}


def available_cash(rows):
    """Paper cash this run: start + settled bet P&L − money tied up in unsettled bets."""
    cash = RUN["start"]
    for r in session_rows(rows):
        if r.get("bet_side"):
            if r.get("result"):
                cash += fnum(r.get("bet_pnl"), 0)
            else:
                cash -= fnum(r.get("bet_cost"), 0) + fnum(r.get("bet_fee"), 0)
    return cash


# ----------------------------------------------------------------------------- 1-second prices
class PriceSampler(threading.Thread):
    """Records the Coinbase BTC-USD mid once per second (2 hours kept). The trained model was built
    on Kalshi's 1-second BRTI index; a 1-second Coinbase mid tracks it closely (tested: same pick
    93-100% of the time, probabilities within ~1-2 points)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.buf = deque(maxlen=7200)
        self.lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "btc15-tracker/1.0"

    def run(self):
        while True:
            time.sleep(max(0.0, 1.0 - (time.time() % 1.0)) + 0.05)
            try:
                t = self.session.get(f"{COINBASE}/ticker", timeout=3).json()
                mid = (float(t["bid"]) + float(t["ask"])) / 2
                sec = int(round(time.time() - 0.05)) * 1000
                with self.lock:
                    if not self.buf or self.buf[-1][0] < sec:
                        self.buf.append((sec, mid))
            except Exception:  # noqa: BLE001
                pass

    def snapshot(self):
        with self.lock:
            return list(self.buf)


def load_trained_model():
    if not USE_TRAINED_MODEL or not os.path.exists(MODEL_PATH):
        return None
    with open(MODEL_PATH) as f:
        return json.load(f)


def trained_probability(model, buf, candles, strike, close_dt, prev, vol_scale=None):
    """Same 14 features the direction model was trained on, computed from the 1-second buffer
    (older prices fall back to 1-minute candle closes). Returns (p_up, model0_p_up, tau_used,
    confident_threshold) or None while warming up."""
    if not buf or buf[-1][0] - buf[0][0] < WARMUP_MIN_SEC * 1000:
        return None
    ts = [b[0] for b in buf]
    vs = [b[1] for b in buf]
    now = ts[-1]
    close_ms = int(close_dt.timestamp() * 1000)
    secs_left = (close_ms - now) / 1000
    if secs_left <= 60:
        return None
    candle = {int(c[0]) * 1000: c[4] for c in candles}

    import bisect

    def val(t):
        if t >= ts[0]:
            return vs[max(bisect.bisect_right(ts, t) - 1, 0)]
        m = (t // 60000) * 60000 - 60000            # candle whose close is the price at minute m+60s
        for k in range(m, m - 10 * 60000, -60000):
            if k in candle:
                return candle[k]
        return vs[0]

    def sig(t, w):
        i = bisect.bisect_left(ts, t - w * 1000)
        j = bisect.bisect_right(ts, t)
        d = [vs[k + 1] - vs[k] for k in range(i, j - 1) if ts[k + 1] - ts[k] == 1000]
        if len(d) < 2:
            return None, 0
        m = sum(d) / len(d)
        var = sum((x - m) ** 2 for x in d) / (len(d) - 1)
        scale = model.get("coinbase_vol_scale", 1.0) if vol_scale is None else vol_scale
        return math.sqrt(max(var, 1e-6)) / scale, len(d)

    taus = model["taus"]
    tau_m = min(taus, key=lambda x: abs(x - secs_left))
    mdl = model["models"][str(tau_m)]
    t = now
    S = vs[-1]
    s15, n15 = sig(t, 900)
    s60, _ = sig(t, 3600)
    if s15 is None or n15 < WARMUP_MIN_SEC - 60:
        return None
    tau = secs_left
    f = {"z": max(-8, min(8, (S - strike + 0.005) / (s15 * math.sqrt(tau - 40))))}
    for h in (10, 30, 60, 300, 900, 3600):
        f[f"r{h}"] = max(-6, min(6, (S - val(t - h * 1000)) / (s15 * math.sqrt(h))))
    So = val(close_ms - 900_000)
    f["since_open"] = (0.0 if tau_m == 900 else
                       max(-6, min(6, (S - So) / (s15 * math.sqrt(max(900 - tau, 1))))))
    f["open_gap"] = max(-6, min(6, (So - strike) / (s15 * math.sqrt(860))))
    f["vol_ratio"] = math.log(s15 / s60)
    f["vol"] = math.log(s15)
    hr = (t // 3_600_000) % 24
    f["hs"], f["hc"], f["prev"] = math.sin(2 * math.pi * hr / 24), math.cos(2 * math.pi * hr / 24), prev
    w = mdl["w"]
    zsum = w[0] + sum(w[i + 1] * (f[n] - mdl["mu"][i]) / mdl["sd"][i] for i, n in enumerate(model["names"]))
    p = 1 / (1 + math.exp(-max(-30, min(30, zsum))))
    return p, norm_cdf(f["z"]), tau_m, mdl.get("confident_if_abs_p_minus_half_at_least", 1.0), S


# ----------------------------------------------------------------------------- data
def composite_spot(coinbase_mid):
    """Kalshi settles on CF Benchmarks' BRTI, a multi-exchange index. Average the
    mid-prices of several of the exchanges it draws on as a closer stand-in."""
    mids = [coinbase_mid]
    sources = [
        ("https://api.kraken.com/0/public/Ticker", {"pair": "XBTUSD"},
         lambda d: next(iter(d["result"].values())), lambda t: (t["b"][0], t["a"][0])),
        ("https://www.bitstamp.net/api/v2/ticker/btcusd/", None,
         lambda d: d, lambda t: (t["bid"], t["ask"])),
        ("https://api.gemini.com/v1/pubticker/btcusd", None,
         lambda d: d, lambda t: (t["bid"], t["ask"])),
    ]
    for url, params, unwrap, bidask in sources:
        try:
            b, a = (float(x) for x in bidask(unwrap(get(url, params, retries=1))))
            mid = (a + b) / 2
            if abs(mid / coinbase_mid - 1) < 0.01:    # ignore a broken or stale feed
                mids.append(mid)
        except Exception:  # noqa: BLE001
            pass
    mids.sort()
    n = len(mids)
    median = mids[n // 2] if n % 2 else (mids[n // 2 - 1] + mids[n // 2]) / 2
    return median, n


def fetch_signals():
    """Pull live BTC data and compute the short-term signal stack."""
    tick = get(f"{COINBASE}/ticker")
    book = get(f"{COINBASE}/book", {"level": 2})
    trades = get(f"{COINBASE}/trades", {"limit": 1000})
    candles = get(f"{COINBASE}/candles", {"granularity": 60})  # newest first
    spot = float(tick["price"])

    # Order-book imbalance within 0.25% of mid
    mid = (float(book["bids"][0][0]) + float(book["asks"][0][0])) / 2
    def depth(side):
        return sum(float(q) for p, q, *_ in book[side] if abs(float(p) - mid) / mid <= 0.0025)
    b, a = depth("bids"), depth("asks")
    book_imb = (b - a) / (b + a) if b + a else 0.0

    # Taker flow over the last 3 minutes (Coinbase 'side' = maker side)
    now = datetime.now(timezone.utc)
    buy = sell = 0.0
    for t in trades:
        if (now - parse_ts(t["time"])).total_seconds() <= 180:
            if t["side"] == "sell":
                buy += float(t["size"])
            else:
                sell += float(t["size"])
    flow_imb = (buy - sell) / (buy + sell) if buy + sell else 0.0

    closes = [c[4] for c in candles]  # newest first

    def realized(n):
        rets = [math.log(closes[i] / closes[i + 1]) for i in range(min(n, len(closes) - 1))]
        m = sum(rets) / len(rets)
        return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    # mix the last 15 min with the last hour so a sudden pickup in volatility shows up fast
    vol_1m_real = math.sqrt(0.5 * realized(15) ** 2 + 0.5 * realized(60) ** 2)

    def ema(vals_newest_first, n):
        vals = list(reversed(vals_newest_first))
        e, k = vals[0], 2 / (n + 1)
        for v in vals:
            e = v * k + e * (1 - k)
        return e
    ema9, ema21, ema55 = ema(closes[:60], 9), ema(closes[:60], 21), ema(closes[:120], 55)

    seq = list(reversed(closes[:15]))
    gains = sum(max(seq[i] - seq[i - 1], 0) for i in range(1, len(seq)))
    losses = sum(max(seq[i - 1] - seq[i], 0) for i in range(1, len(seq)))
    rsi = 100 - 100 / (1 + gains / losses) if losses else 100.0

    last60 = candles[:60]
    vol_sum = sum(c[5] for c in last60)
    vwap = sum(((c[1] + c[2] + c[4]) / 3) * c[5] for c in last60) / vol_sum if vol_sum else spot
    ret5 = math.log(closes[0] / closes[5])

    # Deribit implied vol (DVOL, annualized %) -> per-minute
    vol_1m_impl = None
    try:
        ms = int(time.time() * 1000)
        dv = get(f"{DERIBIT}/get_volatility_index_data",
                 {"currency": "BTC", "start_timestamp": ms - 600_000,
                  "end_timestamp": ms, "resolution": 60})
        dvol = dv["result"]["data"][-1][4]
        vol_1m_impl = dvol / 100 / math.sqrt(525_600)
    except Exception:  # noqa: BLE001
        pass
    # When options price in more movement than we've seen lately, trust them more.
    if vol_1m_impl is None:
        vol_1m = vol_1m_real
    elif vol_1m_impl > vol_1m_real:
        vol_1m = 0.3 * vol_1m_real + 0.7 * vol_1m_impl
    else:
        vol_1m = 0.5 * vol_1m_real + 0.5 * vol_1m_impl

    # Combine into one score in [-1, 1]  (+ = bullish). Heuristic weights, untuned:
    # the spreadsheet's model-vs-baseline Brier comparison tells you if they help.
    ema_stack = 1 if ema9 > ema21 > ema55 else (-1 if ema9 < ema21 < ema55 else 0)
    vwap_sig = clip((spot - vwap) / (vol_1m * spot * math.sqrt(15)))
    mom_sig = clip(ret5 / (vol_1m * math.sqrt(5)))
    rsi_sig = (-(rsi - 70) / 30) if rsi > 70 else ((30 - rsi) / 30 if rsi < 30 else 0.0)
    score = (0.25 * book_imb + 0.25 * flow_imb + 0.15 * vwap_sig
             + 0.15 * ema_stack + 0.10 * mom_sig + 0.10 * rsi_sig)

    spot_cb = spot
    spot, n_ex = composite_spot(mid)
    return {"candles": candles, "spot": spot, "spot_coinbase": spot_cb, "n_exchanges": n_ex, "vol_1m": vol_1m, "score": clip(score), "book_imb": book_imb,
            "flow_imb": flow_imb, "rsi": rsi, "vwap": vwap}


def model_probability(spot, strike, secs_left, sig):
    """P(settlement >= strike). Settlement = 60-second average of BRTI, which lowers
    variance in the final minute: effective time ~= T - 40s."""
    eff_min = max(secs_left - 40, 5) / 60
    sigma_usd = sig["vol_1m"] * spot * math.sqrt(eff_min)
    tilt = TILT_K * sig["score"] * sigma_usd
    p_model = t_cdf_std((spot + tilt - strike) / sigma_usd)
    p_base = t_cdf_std((spot - strike) / sigma_usd)
    return p_model, p_base, sig["vol_1m"] * spot * math.sqrt(15)


# ----------------------------------------------------------------------------- storage
def load_rows():
    if not os.path.exists(CSV_PATH):
        return []
    with open(CSV_PATH, newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:  # rows logged before checkpoints existed were single opening guesses
        r["checkpoint"] = r.get("checkpoint") or "start"
    return rows


def save_rows(rows):
    tmp = CSV_PATH + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in COLUMNS})
    os.replace(tmp, CSV_PATH)
    write_xlsx(rows)


HEADERS = {
    "window_start_et": "Window start (ET)", "window_end_et": "Window end (ET)",
    "checkpoint": "Checkpoint (min into window)",
    "confident": "Confident? (top 25%)", "model_used": "Model used",
    "quote_source": "Kalshi price source", "price_source": "BTC price source",
    "ticker": "Kalshi ticker", "predicted_at_et": "Predicted at (ET)",
    "secs_left": "Secs left", "spot": "BTC at guess", "target_price": "Target price",
    "final_p_up": "Final P(Up) (model + Kalshi)", "model_p_up": "Model P(Up)", "baseline_p_up": "Baseline P(Up)",
    "kalshi_yes_bid": "Kalshi YES bid", "kalshi_yes_ask": "Kalshi YES ask",
    "kalshi_p_up": "Kalshi P(Up) (mid)", "prediction": "Guess (Over/Under)",
    "confidence": "Chance guess is right", "edge_vs_kalshi": "Edge vs Kalshi",
    "signal_score": "Signal score", "sigma_15m_usd": "15m sigma ($)",
    "book_imb": "Book imbalance", "flow_imb": "Flow imbalance", "rsi14": "RSI 14",
    "vwap60": "VWAP 60m", "bet_side": "Paper bet side", "bet_max_price": "Max price worth paying",
    "bet_ask": "Kalshi ask (quoted)", "bet_price": "Fill price (ask + slippage)",
    "no_bet_reason": "Why no bet",
    "shadow_gap_usd": "Shadow: BTC − target ($)", "shadow_side": "Shadow bet side",
    "shadow_ask": "Shadow: Kalshi ask", "shadow_price": "Shadow: fill price", "shadow_contracts": "Shadow: contracts",
    "shadow_fee": "Shadow: fee ($)", "shadow_pnl": "Shadow P&L ($)", "bet_contracts": "Contracts", "bet_cost": "Cost ($)",
    "bet_fee": "Kalshi fee ($)", "bet_payout": "Payout ($)", "bet_pnl": "Bet P&L after fee ($)",
    "bankroll_after": "Paper bankroll ($)", "session_id": "Run started (ET)",
    "session_start_bankroll": "Run starting bankroll ($)",
    "settle_value": "Actual (Kalshi settle)", "result": "Actual Over/Under", "correct": "Correct?",
    "brier_final": "Brier (final)", "brier_model": "Brier (model)", "brier_baseline": "Brier (baseline)",
    "brier_kalshi": "Brier (Kalshi)",
    "spot_coinbase": "Coinbase price", "n_exchanges": "# exchanges in price",
    "vol_1m_pct": "Volatility (%/min)",
}
NUMERIC = {"secs_left", "final_p_up", "brier_final", "spot_coinbase", "n_exchanges", "vol_1m_pct", "spot", "target_price", "model_p_up", "baseline_p_up",
           "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "confidence",
           "edge_vs_kalshi", "signal_score", "sigma_15m_usd", "book_imb", "flow_imb",
           "rsi14", "vwap60", "settle_value", "brier_model", "brier_baseline", "brier_kalshi",
           "bet_max_price", "bet_ask", "bet_price", "shadow_gap_usd", "shadow_ask", "shadow_price",
           "shadow_contracts", "shadow_fee", "shadow_pnl", "bet_contracts", "bet_cost", "bet_fee", "bet_payout",
           "bet_pnl", "bankroll_after", "session_start_bankroll"}
PCT = {"final_p_up", "model_p_up", "baseline_p_up", "kalshi_p_up", "confidence", "edge_vs_kalshi"}
USD = {"spot", "spot_coinbase", "target_price", "sigma_15m_usd", "vwap60", "settle_value"}


def write_xlsx(rows):
    if openpyxl is None:
        return
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Predictions"
    ws.append([HEADERS[c] for c in COLUMNS])
    for r in rows:
        ws.append([fnum(r.get(c)) if c in NUMERIC and r.get(c) not in ("", None)
                   else (r.get(c) or None) for c in COLUMNS])
    hdr_fill = PatternFill("solid", fgColor="1F2937")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = hdr_fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "A2"
    green, red = PatternFill("solid", fgColor="63BE7B"), PatternFill("solid", fgColor="F8696B")
    for i, c in enumerate(COLUMNS, start=1):
        col = get_column_letter(i)
        ws.column_dimensions[col].width = (20 if c.endswith("_et") or c == "ticker"
                                           else 17 if i <= 12 else 13)
        for cell in ws[col][1:]:
            if c in PCT:
                cell.number_format = "0.0%"
            elif c in USD:
                cell.number_format = "$#,##0.00"
            elif c in ("bet_pnl", "bet_cost", "bet_fee", "bet_payout", "bankroll_after", "session_start_bankroll"):
                cell.number_format = "$0.00;[Red]-$0.00"
            elif c in NUMERIC:
                cell.number_format = "0.000"

    pred_col = COLUMNS.index("prediction") + 1
    corr_col = COLUMNS.index("correct") + 1
    for row_i in range(2, ws.max_row + 1):
        verdict = ws.cell(row=row_i, column=corr_col).value
        if verdict in ("YES", "NO"):
            fill = green if verdict == "YES" else red
            ws.cell(row=row_i, column=pred_col).fill = fill
            ws.cell(row=row_i, column=corr_col).fill = fill
        ws.cell(row=row_i, column=pred_col).font = Font(bold=True)

    # Summary sheet with live formulas over the Predictions sheet
    s = wb.create_sheet("Summary", 0)
    L = {c: get_column_letter(COLUMNS.index(c) + 1) for c in COLUMNS}
    rng = lambda c: f"Predictions!{L[c]}2:{L[c]}100000"  # noqa: E731
    items = [
        ("Predictions logged", f"=COUNTA({rng('ticker')})", "0"),
        ("Settled", f'=COUNTIF({rng("correct")},"YES")+COUNTIF({rng("correct")},"NO")', "0"),
        ("Correct", f'=COUNTIF({rng("correct")},"YES")', "0"),
        ("Accuracy", "=IFERROR(B4/B3,\"\")", "0.0%"),
        ("Accuracy on CONFIDENT guesses (trained model's top 25%)",
         f'=IFERROR(COUNTIFS({rng("correct")},"YES",{rng("confident")},"YES")/'
         f'(COUNTIFS({rng("correct")},"YES",{rng("confident")},"YES")+'
         f'COUNTIFS({rng("correct")},"NO",{rng("confident")},"YES")),"")', "0.0%"),
        ("Accuracy when confidence ≥ 60%",
         f'=IFERROR(COUNTIFS({rng("correct")},"YES",{rng("confidence")},">=0.6")/'
         f'(COUNTIFS({rng("correct")},"YES",{rng("confidence")},">=0.6")+'
         f'COUNTIFS({rng("correct")},"NO",{rng("confidence")},">=0.6")),"")', "0.0%"),
        ("Avg Brier — final guess (lower = better)", f'=IFERROR(AVERAGE({rng("brier_final")}),"")', "0.0000"),
        ("Avg Brier — model alone", f'=IFERROR(AVERAGE({rng("brier_model")}),"")', "0.0000"),
        ("Avg Brier — no-signal baseline", f'=IFERROR(AVERAGE({rng("brier_baseline")}),"")', "0.0000"),
        ("Avg Brier — Kalshi market price", f'=IFERROR(AVERAGE({rng("brier_kalshi")}),"")', "0.0000"),
        (f"PAPER BANKROLL — current run (started {RUN['id']})", "", "@"),
        ("Starting bankroll", RUN["start"], "$#,##0.00"),
        ("Bankroll now (settled bets)", f'={RUN["start"]}+SUMIFS({rng("bet_pnl")},{rng("session_id")},"{RUN["id"]}")', "$#,##0.00"),
        ("P&L after Kalshi fees", f'=SUMIFS({rng("bet_pnl")},{rng("session_id")},"{RUN["id"]}")', "$0.00;[Red]-$0.00"),
        ("Return on starting bankroll", f'=SUMIFS({rng("bet_pnl")},{rng("session_id")},"{RUN["id"]}")/{RUN["start"]}', "0.0%;[Red]-0.0%"),
        ("Bets placed", f'=COUNTIFS({rng("session_id")},"{RUN["id"]}",{rng("bet_side")},"?*")', "0"),
        ("Bets won", f'=COUNTIFS({rng("session_id")},"{RUN["id"]}",{rng("bet_payout")},">0")', "0"),
        ("Total staked", f'=SUMIFS({rng("bet_cost")},{rng("session_id")},"{RUN["id"]}")', "$#,##0.00"),
        ("Kalshi fees paid", f'=SUMIFS({rng("bet_fee")},{rng("session_id")},"{RUN["id"]}")', "$#,##0.00"),
        ("ALL RUNS combined: P&L after fees", f'=SUM({rng("bet_pnl")})', "$0.00;[Red]-$0.00"),
        ("ALL RUNS combined: Kalshi fees paid", f'=SUM({rng("bet_fee")})', "$#,##0.00"),
    ]
    s.append(["BTC 15-min Kalshi tracker", ""])
    s["A1"].font = Font(bold=True, size=14)
    for label, formula, fmt in items:
        s.append([label, formula])
        s.cell(row=s.max_row, column=2).number_format = fmt
    # "Is it luck?" — bets vs. what Kalshi's prices implied, and guess calibration
    def luck(rs, title):
        b = [r for r in rs if r.get("bet_side") and r.get("result")]
        if not b:
            s.append([title, "no settled bets yet"])
            return
        ps = [fnum(r.get("bet_ask")) or fnum(r.get("bet_price")) for r in b]
        wins = sum(fnum(r.get("bet_payout"), 0) > 0 for r in b)
        exp = sum(ps)
        sd = math.sqrt(sum(p * (1 - p) for p in ps)) or 1.0
        z = (wins - exp) / sd
        verdict = ("could easily be luck" if abs(z) < 2 else
                   "unusual — keep collecting" if abs(z) < 3 else "very unlikely to be luck")
        s.append([title, f"{len(b)} bets: won {wins}, Kalshi's prices implied {exp:.1f} "
                         f"(z = {z:+.2f}, {verdict})"])
    s.append([])
    s.append(["IS IT LUCK? (bets won vs. wins implied by Kalshi's price; |z| ≥ 2 is unusual, ≥ 3 strong)"])
    s[f"A{s.max_row}"].font = Font(bold=True)
    luck([r for r in rows if r.get("session_id") == RUN["id"]], "Current run")
    luck(rows, "All runs")
    # only shadow bets priced from the live stream count (REST quotes were ~13 s stale)
    sh = [r for r in rows if r.get("shadow_side") and r.get("result") and r.get("quote_source") == "live"]
    s.append([])
    s.append(["H-NL1 NEAR-LINE SHADOW BETS (live-priced only; blocked bets scored as if placed; see research/HYPOTHESES.md)"])
    s[f"A{s.max_row}"].font = Font(bold=True)
    if sh:
        ps = [fnum(r["shadow_ask"]) for r in sh]
        wins = sum(((r["shadow_side"] == "YES") == (r["result"] == "OVER")) for r in sh)
        exp = sum(ps); sd = math.sqrt(sum(p * (1 - p) for p in ps)) or 1.0
        pnl = sum(fnum(r["shadow_pnl"], 0) for r in sh); fees = sum(fnum(r["shadow_fee"], 0) for r in sh)
        s.append(["Shadow bets settled", len(sh)])
        s.append(["Won vs. implied by Kalshi's price", f"{wins} vs {exp:.1f} (z = {(wins - exp) / sd:+.2f})"])
        s.append(["Shadow P&L after fees + slippage", round(pnl, 2)])
        s[f"B{s.max_row}"].number_format = "$0.00;[Red]-$0.00"
        s.append(["Shadow fees", round(fees, 2)])
        s[f"B{s.max_row}"].number_format = "$0.00"
        s.append(["Test (pre-registered)", "PASS needs ≥100 shadow bets, z ≥ 2.5 AND P&L > 0"
                  + (f" — not enough bets yet ({len(sh)}/100)" if len(sh) < 100 else
                     (" — PASS" if (wins - exp) / sd >= 2.5 and pnl > 0 else " — FAIL"))])
    else:
        s.append(["Shadow bets settled", 0])
    s.append([])
    s.append(["CALIBRATION (all settled guesses): when the bot said X% sure, how often was it right?"])
    s[f"A{s.max_row}"].font = Font(bold=True)
    s.append(["Stated confidence", "Guesses", "Avg stated", "Actually right"])
    for lo_, hi_ in ((0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)):
        g = [r for r in rows if r.get("correct") in ("YES", "NO") and lo_ <= fnum(r.get("confidence"), 0) < hi_]
        rr = s.max_row + 1
        s.append([f"{int(lo_*100)}–{min(int(hi_*100), 100)}%", len(g),
                  (sum(fnum(r["confidence"]) for r in g) / len(g)) if g else None,
                  (sum(r["correct"] == "YES" for r in g) / len(g)) if g else None])
        s[f"C{rr}"].number_format = "0.0%"
        s[f"D{rr}"].number_format = "0.0%"

    # Breakdown by checkpoint
    s.append([])
    s.append(["By checkpoint", "Guesses settled", "Accuracy", "Brier (final)",
              "Brier (Kalshi)", "Paper bets", "Bet P&L after fees", "Confident: settled", "Confident: accuracy"])
    hdr_row = s.max_row
    for cell in s[hdr_row]:
        cell.font = Font(bold=True)
    cps = [f"{c // 60}:{c % 60:02d}" for c in CHECKPOINTS_SEC]
    if any(r.get("checkpoint") == "start" for r in rows):
        cps.append("start")
    for cp in cps:
        crit = f'{rng("checkpoint")},"{cp}"'
        rr = s.max_row + 1
        s.append([
            "start (older rows)" if cp == "start" else cp,
            f'=COUNTIFS({crit},{rng("correct")},"YES")+COUNTIFS({crit},{rng("correct")},"NO")',
            f'=IFERROR(COUNTIFS({crit},{rng("correct")},"YES")/B{rr},"")',
            f'=IFERROR(AVERAGEIFS({rng("brier_final")},{crit}),"")',
            f'=IFERROR(AVERAGEIFS({rng("brier_kalshi")},{crit}),"")',
            f'=COUNTIFS({crit},{rng("bet_side")},"?*")',
            f'=SUMIFS({rng("bet_pnl")},{crit})',
            f'=COUNTIFS({crit},{rng("confident")},"YES",{rng("correct")},"YES")+'
            f'COUNTIFS({crit},{rng("confident")},"YES",{rng("correct")},"NO")',
            f'=IFERROR(COUNTIFS({crit},{rng("confident")},"YES",{rng("correct")},"YES")/H{rr},"")',
        ])
        for col, fmt in zip("BCDEFGHI", ["0", "0.0%", "0.0000", "0.0000", "0", "$0.00;[Red]-$0.00", "0", "0.0%"]):
            s[f"{col}{rr}"].number_format = fmt
    for col in "CDEFGHI":
        s.column_dimensions[col].width = 14
    s.append([])
    s.append(["How to read this: accuracy near 50% is normal for 15-min BTC."])
    s.append(["The real test: does the model's Brier score beat the baseline and Kalshi's price?"])
    s.append(["Later checkpoints are more accurate because less time is left; the bet P&L"
              " columns show whether any timing actually pays after Kalshi's fee."])
    s.column_dimensions["A"].width = 44
    s.column_dimensions["B"].width = 16
    try:
        wb.save(XLSX_PATH)
    except PermissionError:
        log("Spreadsheet is open in another app — skipped xlsx update (CSV is still current).")


# ----------------------------------------------------------------------------- kalshi
def next_ticker(m):
    """Ticker of the window after market m (Kalshi names them by close time in ET, e.g.
    KXBTC15M-26DEC012300-00 closes 23:00 ET on Dec 1). Used to subscribe before it opens."""
    nxt = parse_ts(m["close_time"]).astimezone(ET) + timedelta(minutes=15)
    mon = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"][nxt.month - 1]
    return f"{SERIES}-{nxt:%y}{mon}{nxt:%d%H%M}-{nxt:%M}"


def current_market():
    data = get(f"{KALSHI}/markets", {"series_ticker": SERIES, "status": "open", "limit": 10})
    now = datetime.now(timezone.utc)
    for m in data.get("markets", []):
        if parse_ts(m["open_time"]) <= now < parse_ts(m["close_time"]):
            return m
    return None


def market_by_ticker(ticker):
    return get(f"{KALSHI}/markets/{ticker}")["market"]


def make_prediction(m, checkpoint_sec=None, trained=None, sampler=None, prev=0.0, cash=BANKROLL_DEFAULT,
                    allow_bet=True, allow_shadow=True, feed=None):
    strike = m.get("floor_strike")
    if strike is None:
        return None
    close = parse_ts(m["close_time"])
    sig = fetch_signals()
    secs_left = (close - datetime.now(timezone.utc)).total_seconds()
    p_model, p_base, sigma15 = model_probability(sig["spot"], float(strike), secs_left, sig)
    model_used, confident, spot_used = "signals (warming up)", "", sig["spot"]
    price_source = "Coinbase"
    if trained and sampler:
        out = None
        # Prefer Kalshi's BRTI stream (the exact index the model was trained on and Kalshi settles on).
        brti = feed.brti_buffer() if feed is not None and feed.healthy() else []
        if brti and time.time() * 1000 - brti[-1][0] < 5000:
            out = trained_probability(trained, brti, sig["candles"], float(strike), close, prev, vol_scale=1.0)
            if out:
                price_source = "BRTI (Kalshi index)"
        if not out:
            out = trained_probability(trained, sampler.snapshot(), sig["candles"], float(strike), close, prev)
        if out:
            p_model, p_base, tau_m, conf_thr, spot_used = out
            model_used = f"trained ({tau_m}s model)"
            confident = "YES" if abs(p_model - 0.5) >= conf_thr else "no"
    elif not trained:
        model_used = "signals"
    # Kalshi's price right now: live stream if available, else REST (measured ~13 s stale).
    lq = feed.quote(m["ticker"]) if feed is not None and feed.healthy() else None
    if lq and lq[1] > 0:
        yb, ya = lq[0], lq[1]
        nb, na = round(1 - ya, 4), round(1 - yb, 4)
        quote_source = "live"
    else:
        try:
            q = market_by_ticker(m["ticker"])
        except Exception:  # noqa: BLE001
            q = m
        yb, ya = fnum(q.get("yes_bid_dollars"), 0), fnum(q.get("yes_ask_dollars"), 0)
        nb, na = fnum(q.get("no_bid_dollars"), 0), fnum(q.get("no_ask_dollars"), 0)
        quote_source = "REST (stale)"
    k_mid = (yb + ya) / 2 if ya > 0 else None

    # Final guess: blend the model with Kalshi's own price (usually well calibrated).
    p_final = (MARKET_WEIGHT * k_mid + (1 - MARKET_WEIGHT) * p_model) if k_mid is not None else p_model

    # Paper bet sized by quarter-Kelly on the bot's final probability vs. Kalshi's ask, fee included.
    no_bet_reason = ""
    shadow = {}
    if not allow_bet:
        bet, no_bet_reason = {}, "already bet this window"
    elif BETS_REQUIRE_LIVE_QUOTE and quote_source != "live":
        bet, no_bet_reason = {}, "no live Kalshi price"
    elif abs(spot_used - float(strike)) < NEAR_LINE_USD:
        bet, no_bet_reason = {}, f"BTC within ${NEAR_LINE_USD:.0f} of target"
        # Shadow bet (hypothesis H-NL1, research/HYPOTHESES.md): record what it WOULD have bet,
        # score it at settlement, never touch the bankroll. At most one per window.
        sh = plan_bet(p_final, ya, na, cash) if allow_shadow else None
        if sh:
            shadow = {"shadow_gap_usd": round(spot_used - float(strike), 2), "shadow_side": sh["bet_side"],
                      "shadow_ask": sh["bet_ask"], "shadow_price": sh["bet_price"],
                      "shadow_contracts": sh["bet_contracts"], "shadow_fee": sh["bet_fee"]}
    else:
        bet = plan_bet(p_final, ya, na, cash) or {}
    if bet:
        bet.update(session_id=RUN["id"], session_start_bankroll=RUN["start"])
    if confident == "YES" and max(p_final, 1 - p_final) < CONFIDENT_MIN:
        confident = "no"

    pred = "OVER" if p_final >= 0.5 else "UNDER"
    cp = f"{checkpoint_sec // 60}:{checkpoint_sec % 60:02d}" if checkpoint_sec is not None else ""
    return {
        "window_start_et": fmt_et(parse_ts(m["open_time"])),
        "window_end_et": fmt_et(close),
        "checkpoint": cp,
        "ticker": m["ticker"],
        "predicted_at_et": fmt_et(datetime.now(timezone.utc)),
        "secs_left": round(secs_left),
        "spot": round(spot_used, 2),
        "target_price": float(strike),
        "final_p_up": round(p_final, 4),
        "model_p_up": round(p_model, 4),
        "baseline_p_up": round(p_base, 4),
        "kalshi_yes_bid": yb, "kalshi_yes_ask": ya,
        "kalshi_p_up": round(k_mid, 4) if k_mid is not None else "",
        "prediction": pred,
        "confident": confident, "model_used": model_used,
        "quote_source": quote_source, "price_source": price_source if model_used.startswith("trained") else "",
        "confidence": round(max(p_final, 1 - p_final), 4),
        "edge_vs_kalshi": round(p_model - k_mid, 4) if k_mid is not None else "",
        "signal_score": round(sig["score"], 3),
        "sigma_15m_usd": round(sigma15, 2),
        "book_imb": round(sig["book_imb"], 3),
        "flow_imb": round(sig["flow_imb"], 3),
        "rsi14": round(sig["rsi"], 1),
        "vwap60": round(sig["vwap"], 2),
        **bet,
        "no_bet_reason": no_bet_reason,
        **shadow,
        "spot_coinbase": round(sig["spot_coinbase"], 2),
        "n_exchanges": sig["n_exchanges"],
        "vol_1m_pct": round(sig["vol_1m"] * 100, 4),
    }


def settle(row, cache=None):
    if cache is not None and row["ticker"] in cache:
        m = cache[row["ticker"]]
    else:
        m = market_by_ticker(row["ticker"])
        if cache is not None:
            cache[row["ticker"]] = m
    res = (m.get("result") or "").lower()
    if res not in ("yes", "no"):
        return False
    y = 1.0 if res == "yes" else 0.0
    row["settle_value"] = fnum(m.get("expiration_value"), "")
    row["result"] = "OVER" if y else "UNDER"
    row["correct"] = "YES" if row["prediction"] == row["result"] else "NO"
    if row.get("final_p_up") not in ("", None):
        row["brier_final"] = round((float(row["final_p_up"]) - y) ** 2, 4)
    row["brier_model"] = round((float(row["model_p_up"]) - y) ** 2, 4)
    row["brier_baseline"] = round((float(row["baseline_p_up"]) - y) ** 2, 4)
    if row.get("kalshi_p_up") not in ("", None):
        row["brier_kalshi"] = round((float(row["kalshi_p_up"]) - y) ** 2, 4)
    if row.get("shadow_side"):
        won_s = (row["shadow_side"] == "YES") == bool(y)
        n_s = int(float(row["shadow_contracts"]))
        row["shadow_pnl"] = round((n_s if won_s else 0) - n_s * float(row["shadow_price"]) - float(row["shadow_fee"]), 2)
    if row.get("bet_side"):
        won = (row["bet_side"] == "YES") == bool(y)
        n = int(float(row["bet_contracts"]))
        row["bet_payout"] = float(n) if won else 0.0
        row["bet_pnl"] = round(row["bet_payout"] - float(row["bet_cost"]) - float(row["bet_fee"]), 2)
    return True


# ----------------------------------------------------------------------------- main
_ROWS_REF = []
IND = " " * 22   # lines up continuation lines under the text after "[YYYY-MM-DD HH:MM:SS] "
SIDE_NAME = {"YES": "YES (Over)", "NO": "NO (Under)"}


def _window(r):
    return f"{r['window_start_et'][11:16]}–{r['window_end_et'][11:16]} window"


def _pct_for(p_up, side):
    p = fnum(p_up)
    if p is None:
        return "n/a"
    return f"{(p if side == 'OVER' else 1 - p):.1%}"


def format_guess(r):
    side = r["prediction"]
    target, spot = float(r["target_price"]), float(r["spot"])
    gap = spot - target
    where = f"${abs(gap):,.2f} {'ABOVE' if gap >= 0 else 'BELOW'}"
    left = max(int(float(r["secs_left"])) // 60, 0)
    model = "trained model" if str(r.get("model_used", "")).startswith("trained") else "warm-up model"
    price = "live price" if r.get("quote_source") == "live" else "REST price, may be stale"
    lines = [
        f"{_window(r)} · {r['checkpoint']} in ({left} min left)",
        f"BTC ${spot:,.2f} is {where} the target ${target:,.2f}",
        f"Guess: {side} · {float(r['confidence']):.1%} sure" + ("  [CONFIDENT]" if r.get("confident") == "YES" else ""),
        f"  odds of {side}: {model} says {_pct_for(r['model_p_up'], side)} · "
        f"Kalshi says {_pct_for(r.get('kalshi_p_up'), side)} ({price})",
    ]
    if r.get("bet_side"):
        n, px, ask, fee = r["bet_contracts"], r["bet_price"], r["bet_ask"], r["bet_fee"]
        lines.append(f"Bet: {n} × {SIDE_NAME[r['bet_side']]} at {px * 100:.0f}¢ ({ask * 100:.0f}¢ ask + 1¢ slippage)"
                     f" + ${fee:.2f} fee → ${n * px + fee:,.2f} at risk, pays ${n:,.2f} if it wins")
        fp = fnum(r.get("final_p_up"), 0.5)
        p_side = fp if r["bet_side"] == "YES" else 1 - fp
        lines.append(f"  Why: the bot puts {SIDE_NAME[r['bet_side']].split()[1].strip('()')} at {p_side:.0%}, "
                     f"but Kalshi sells it for {ask * 100:.0f}¢ (= {ask:.0%})")
    else:
        reason = {"": "no edge — Kalshi's price is about where the bot puts the odds",
                  "already bet this window": "already bet in this window (max one per window)",
                  "no live Kalshi price": "no live Kalshi price right now (stream down?)"}.get(
            r.get("no_bet_reason", ""), r.get("no_bet_reason", ""))
        lines.append(f"Bet: none — {reason}")
    if r.get("shadow_side"):
        lines.append(f"Shadow bet (near-line test H-NL1, not real): would buy {r['shadow_contracts']} × "
                     f"{SIDE_NAME[r['shadow_side']]} at {r['shadow_price'] * 100:.0f}¢")
    nxt = {"0:05": "1:00 check", "1:00": "5:00 check", "5:00": "10:00 check", "10:00": "result"}.get(r["checkpoint"])
    if nxt:
        start = datetime.strptime(r["window_start_et"], "%Y-%m-%d %H:%M:%S")
        at = start + timedelta(seconds={"1:00 check": 60, "5:00 check": 300, "10:00 check": 600, "result": 900}[nxt])
        lines.append(f"Next: {nxt} at {at:%H:%M}")
    return lines


def log_block(lines):
    log(lines[0] + "".join("\n" + IND + ln for ln in lines[1:]))


def format_settlement(rs):
    r0 = rs[0]
    target, settle_v = float(r0["target_price"]), float(r0["settle_value"])
    gap = settle_v - target
    lines = [f"{_window(r0)} SETTLED {r0['result']} at ${settle_v:,.2f} "
             f"(${abs(gap):,.2f} {'above' if gap >= 0 else 'below'} the target ${target:,.2f})",
             "Guesses: " + " · ".join(f"{r.get('checkpoint') or 'start'} {r['prediction']} "
                                      f"{'✓' if r['correct'] == 'YES' else '✗'}" for r in rs)]
    bets = [r for r in rs if r.get("bet_side")]
    for b in bets:
        pnl = float(b["bet_pnl"])
        lines.append(f"Bet: {int(float(b['bet_contracts']))} × {SIDE_NAME[b['bet_side']]} "
                     f"{'WON' if pnl > 0 else 'LOST'} → {'+' if pnl >= 0 else '−'}${abs(pnl):,.2f} (after fee)")
    if not bets:
        lines.append("Bet: none this window")
    for sh in [r for r in rs if r.get("shadow_side")]:
        pnl = float(sh["shadow_pnl"])
        lines.append(f"Shadow bet: would have {'WON' if pnl > 0 else 'LOST'} "
                     f"{'+' if pnl >= 0 else '−'}${abs(pnl):,.2f} (not counted in bankroll)")
    return lines


def main():
    rows = load_rows()
    _ROWS_REF.append(rows)
    RUN["start"] = ask_bankroll()
    RUN["id"] = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    trained = load_trained_model()
    sampler = PriceSampler()
    sampler.start()
    feed, stream_line = None, ""
    try:
        from kalshi_live import LiveFeed, signer_from_config
        signer, msg = signer_from_config(HERE)
        if signer:
            feed = LiveFeed(signer, log=log)
            feed.start()
            stream_line = f"Kalshi live stream: connecting ({msg})"
        else:
            stream_line = (f"Kalshi live stream: OFF — {msg}. Using REST prices (~13 s stale)"
                           + ("; paper bets are OFF" if BETS_REQUIRE_LIVE_QUOTE else ""))
    except ImportError as e:
        stream_line = (f"Kalshi live stream: OFF — {e} (run: pip install -r requirements.txt)"
                       + ("; paper bets are OFF" if BETS_REQUIRE_LIVE_QUOTE else ""))
    ready = (datetime.now(ET) + timedelta(seconds=WARMUP_MIN_SEC)).strftime("%H:%M")
    print("═" * 78, flush=True)
    log_block([
        "KalshiBot started",
        f"Paper bankroll: ${RUN['start']:,.2f} (hypothetical — the bot never places real orders; "
        "Kalshi's fee is charged on every paper bet)",
        stream_line,
        (f"Model: warm-up model until ~{ready}, then the trained model (needs 10 min of 1-second prices)"
         if trained else "Model: signal model (no trained model file found)"),
        "Schedule: guesses at 0:05, 1:00, 5:00 and 10:00 into each 15-min window;",
        "          results when each window ends (:00, :15, :30, :45)",
        "Betting: only when Kalshi's live price looks wrong by 2¢+ after fees; max one bet per window",
        f"Log: {XLSX_PATH} ({len(rows)} past guesses loaded)"
        + ("" if openpyxl else " — openpyxl missing, CSV only"),
    ])
    print("═" * 78, flush=True)
    while True:
        try:
            changed = False
            # 1) guess at each checkpoint of the current window
            m = current_market()
            if m and feed is not None:
                feed.track([m["ticker"], next_ticker(m)])
            if m:
                since_open = (datetime.now(timezone.utc) - parse_ts(m["open_time"])).total_seconds()
                done_cps = {r.get("checkpoint", "") for r in rows if r["ticker"] == m["ticker"]}
                for cp in CHECKPOINTS_SEC:
                    label = f"{cp // 60}:{cp % 60:02d}"
                    if label in done_cps or not (cp <= since_open <= cp + CHECKPOINT_GRACE_SEC):
                        continue
                    prev = 0.0   # previous window's result: its target vs this window's target
                    prior = [r for r in rows if r.get("window_end_et") == fmt_et(parse_ts(m["open_time"]))]
                    if prior and m.get("floor_strike") is not None:
                        prev = 1.0 if float(m["floor_strike"]) >= float(prior[0]["target_price"]) else -1.0
                    # at most one paper bet per 15-minute window; later checkpoints still guess
                    already_bet = any(r["ticker"] == m["ticker"] and r.get("bet_side") for r in rows)
                    already_shadow = any(r["ticker"] == m["ticker"] and r.get("shadow_side") for r in rows)
                    row = make_prediction(m, cp, trained, sampler, prev, available_cash(rows),
                                          allow_bet=not already_bet, allow_shadow=not already_shadow,
                                          feed=feed)
                    if row:
                        rows.append(row)
                        changed = True
                        log_block(format_guess(row))
                    break  # at most one checkpoint per loop; data for the next is refetched
            # 2) settle finished windows
            now_et = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
            cache = {}
            newly = set()
            for r in rows:
                if not r.get("result") and r["window_end_et"] < now_et:
                    if settle(r, cache):
                        changed = True
                        newly.add(r["ticker"])
            settle_lines = []
            for t in newly:
                settle_lines += format_settlement([r for r in rows if r["ticker"] == t])
            if newly:   # running paper bankroll after each settled bet, per session
                banks = {}
                for r in rows:
                    if r.get("bet_side") and r.get("result") and r.get("session_id"):
                        sid = r["session_id"]
                        banks[sid] = banks.get(sid, float(r["session_start_bankroll"])) + float(r["bet_pnl"])
                        r["bankroll_after"] = round(banks[sid], 2)
                st = session_stats(rows)
                done = [r for r in rows if r.get("correct")]
                acc = sum(r["correct"] == "YES" for r in done) / len(done) if done else 0
                settle_lines += [
                    f"This run: bankroll ${st['bankroll']:,.2f} (started ${RUN['start']:,.2f}) · "
                    f"P&L {'+' if st['pnl'] >= 0 else '−'}${abs(st['pnl']):,.2f} after ${st['fees']:,.2f} in fees · "
                    f"bets: {st['settled']} settled ({st['won']} won), {st['open']} open",
                    f"Guess accuracy so far: {acc:.1%} of {len(done)} guesses (all checkpoints)"]
                print("─" * 78, flush=True)
                log_block(settle_lines)
                print("─" * 78, flush=True)
            if changed:
                save_rows(rows)
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"Error (will retry): {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        st = session_stats(_ROWS_REF[0]) if _ROWS_REF else None
        if st:
            print()
            log("Stopped. Session summary (paper money):")
            log(f"  Started with   ${RUN['start']:,.2f}")
            log(f"  Ended with     ${st['bankroll']:,.2f}  (settled bets only; {st['open']} still open, not counted)")
            log(f"  P&L after fees ${st['pnl']:+,.2f}  ({st['pnl'] / RUN['start']:+.1%})")
            log(f"  Kalshi fees    ${st['fees']:,.2f} on ${st['staked']:,.2f} staked")
            log(f"  Bets           {st['bets']} placed, {st['won']} of {st['settled']} settled won")
        else:
            log("Stopped.")
        sys.exit(0)
