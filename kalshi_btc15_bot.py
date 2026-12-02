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
     own price), and a paper-trade P&L (no real money is ever traded).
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
from datetime import datetime, timezone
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
EDGE_MIN = 0.08               # paper-trade only if the model beats Kalshi's ask by this much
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
    "confident", "model_used",
    "ticker", "predicted_at_et", "secs_left", "final_p_up", "model_p_up", "baseline_p_up",
    "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "edge_vs_kalshi",
    "signal_score", "sigma_15m_usd", "book_imb", "flow_imb", "rsi14", "vwap60",
    "paper_side", "paper_price", "brier_final", "brier_model", "brier_baseline", "brier_kalshi", "paper_pnl",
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


def kalshi_fee(price):
    """Kalshi taker fee per contract (rounded up to the cent)."""
    return math.ceil(0.07 * price * (1 - price) * 100) / 100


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


def trained_probability(model, buf, candles, strike, close_dt, prev):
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
        return math.sqrt(max(var, 1e-6)) / model.get("coinbase_vol_scale", 1.0), len(d)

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
    "ticker": "Kalshi ticker", "predicted_at_et": "Predicted at (ET)",
    "secs_left": "Secs left", "spot": "BTC at guess", "target_price": "Target price",
    "final_p_up": "Final P(Up) (model + Kalshi)", "model_p_up": "Model P(Up)", "baseline_p_up": "Baseline P(Up)",
    "kalshi_yes_bid": "Kalshi YES bid", "kalshi_yes_ask": "Kalshi YES ask",
    "kalshi_p_up": "Kalshi P(Up) (mid)", "prediction": "Guess (Over/Under)",
    "confidence": "Chance guess is right", "edge_vs_kalshi": "Edge vs Kalshi",
    "signal_score": "Signal score", "sigma_15m_usd": "15m sigma ($)",
    "book_imb": "Book imbalance", "flow_imb": "Flow imbalance", "rsi14": "RSI 14",
    "vwap60": "VWAP 60m", "paper_side": "Paper trade", "paper_price": "Paper entry",
    "settle_value": "Actual (Kalshi settle)", "result": "Actual Over/Under", "correct": "Correct?",
    "brier_final": "Brier (final)", "brier_model": "Brier (model)", "brier_baseline": "Brier (baseline)",
    "brier_kalshi": "Brier (Kalshi)", "paper_pnl": "Paper P&L ($)",
    "spot_coinbase": "Coinbase price", "n_exchanges": "# exchanges in price",
    "vol_1m_pct": "Volatility (%/min)",
}
NUMERIC = {"secs_left", "final_p_up", "brier_final", "spot_coinbase", "n_exchanges", "vol_1m_pct", "spot", "target_price", "model_p_up", "baseline_p_up",
           "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "confidence",
           "edge_vs_kalshi", "signal_score", "sigma_15m_usd", "book_imb", "flow_imb",
           "rsi14", "vwap60", "paper_price", "settle_value", "brier_model",
           "brier_baseline", "brier_kalshi", "paper_pnl"}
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
            elif c == "paper_pnl":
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
        ("Paper trades taken", f'=COUNTIF({rng("paper_side")},"BUY*")', "0"),
        ("Paper P&L ($, 1 contract each, after fees)", f'=SUM({rng("paper_pnl")})', "$0.00;[Red]-$0.00"),
    ]
    s.append(["BTC 15-min Kalshi tracker", ""])
    s["A1"].font = Font(bold=True, size=14)
    for label, formula, fmt in items:
        s.append([label, formula])
        s.cell(row=s.max_row, column=2).number_format = fmt
    # Breakdown by checkpoint
    s.append([])
    s.append(["By checkpoint", "Guesses settled", "Accuracy", "Brier (final)",
              "Brier (Kalshi)", "Paper trades", "Paper P&L", "Confident: settled", "Confident: accuracy"])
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
            f'=COUNTIFS({crit},{rng("paper_side")},"BUY*")',
            f'=SUMIFS({rng("paper_pnl")},{crit})',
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
    s.append(["Later checkpoints are more accurate because less time is left; the edge-vs-Kalshi"
              " and paper P&L columns show whether any timing actually pays."])
    s.column_dimensions["A"].width = 44
    s.column_dimensions["B"].width = 16
    try:
        wb.save(XLSX_PATH)
    except PermissionError:
        log("Spreadsheet is open in another app — skipped xlsx update (CSV is still current).")


# ----------------------------------------------------------------------------- kalshi
def current_market():
    data = get(f"{KALSHI}/markets", {"series_ticker": SERIES, "status": "open", "limit": 10})
    now = datetime.now(timezone.utc)
    for m in data.get("markets", []):
        if parse_ts(m["open_time"]) <= now < parse_ts(m["close_time"]):
            return m
    return None


def market_by_ticker(ticker):
    return get(f"{KALSHI}/markets/{ticker}")["market"]


def make_prediction(m, checkpoint_sec=None, trained=None, sampler=None, prev=0.0):
    strike = m.get("floor_strike")
    if strike is None:
        return None
    close = parse_ts(m["close_time"])
    sig = fetch_signals()
    secs_left = (close - datetime.now(timezone.utc)).total_seconds()
    p_model, p_base, sigma15 = model_probability(sig["spot"], float(strike), secs_left, sig)
    model_used, confident, spot_used = "signals (warming up)", "", sig["spot"]
    if trained and sampler:
        out = trained_probability(trained, sampler.snapshot(), sig["candles"], float(strike), close, prev)
        if out:
            p_model, p_base, tau_m, conf_thr, spot_used = out
            model_used = f"trained ({tau_m}s model)"
            confident = "YES" if abs(p_model - 0.5) >= conf_thr else "no"
    elif not trained:
        model_used = "signals"
    yb, ya = fnum(m.get("yes_bid_dollars"), 0), fnum(m.get("yes_ask_dollars"), 0)
    nb, na = fnum(m.get("no_bid_dollars"), 0), fnum(m.get("no_ask_dollars"), 0)
    k_mid = (yb + ya) / 2 if ya > 0 else None

    # Final guess: blend the model with Kalshi's own price (usually well calibrated).
    p_final = (MARKET_WEIGHT * k_mid + (1 - MARKET_WEIGHT) * p_model) if k_mid is not None else p_model

    # Paper trades use the raw model: it has to disagree with the market by EDGE_MIN.
    paper_side, paper_price = "", ""
    if ya > 0 and p_model - ya >= EDGE_MIN:
        paper_side, paper_price = "BUY YES", ya
    elif na > 0 and (1 - p_model) - na >= EDGE_MIN:
        paper_side, paper_price = "BUY NO", na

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
        "confidence": round(max(p_final, 1 - p_final), 4),
        "edge_vs_kalshi": round(p_model - k_mid, 4) if k_mid is not None else "",
        "signal_score": round(sig["score"], 3),
        "sigma_15m_usd": round(sigma15, 2),
        "book_imb": round(sig["book_imb"], 3),
        "flow_imb": round(sig["flow_imb"], 3),
        "rsi14": round(sig["rsi"], 1),
        "vwap60": round(sig["vwap"], 2),
        "paper_side": paper_side, "paper_price": paper_price,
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
    if row.get("paper_side"):
        price = float(row["paper_price"])
        won = (row["paper_side"] == "BUY YES") == bool(y)
        row["paper_pnl"] = round((1 - price if won else -price) - kalshi_fee(price), 2)
    else:
        row["paper_pnl"] = 0
    return True


# ----------------------------------------------------------------------------- main
def main():
    rows = load_rows()
    log(f"Started. {len(rows)} past predictions loaded. Logging to {XLSX_PATH}")
    trained = load_trained_model()
    sampler = PriceSampler()
    sampler.start()
    if trained:
        log(f"Trained model loaded ({MODEL_PATH}). It needs ~{WARMUP_MIN_SEC // 60} min of 1-second "
            "prices first; until then guesses use the signal model.")
    else:
        log("No trained model file found — using the signal model.")
    if openpyxl is None:
        log("openpyxl not installed — logging to CSV only (pip install openpyxl).")
    while True:
        try:
            changed = False
            # 1) guess at each checkpoint of the current window
            m = current_market()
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
                    row = make_prediction(m, cp, trained, sampler, prev)
                    if row:
                        rows.append(row)
                        changed = True
                        log(f"{row['ticker']} @{label}: target ${row['target_price']:,.2f}, spot "
                            f"${row['spot']:,.2f} -> {row['prediction']} "
                            f"({row['confidence']:.1%} sure; model P(Up) {row['model_p_up']:.1%}, "
                            f"Kalshi {row['kalshi_p_up'] or 'n/a'}"
                            f"{', paper ' + row['paper_side'] if row['paper_side'] else ''}"
                            f"{', CONFIDENT' if row['confident'] == 'YES' else ''}; {row['model_used']})")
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
            for t in newly:
                rs = [r for r in rows if r["ticker"] == t]
                marks = " ".join(f"{r.get('checkpoint') or 'start'}:{r['prediction'][0]}"
                                 f"{'✓' if r['correct'] == 'YES' else '✗'}" for r in rs)
                log(f"{t}: settled {rs[0]['result']} @ {rs[0]['settle_value']} — {marks}")
            if changed:
                save_rows(rows)
                done = [r for r in rows if r.get("correct")]
                if done:
                    acc = sum(r["correct"] == "YES" for r in done) / len(done)
                    log(f"Running accuracy: {acc:.1%} over {len(done)} settled guesses (all checkpoints)")
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"Error (will retry): {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
        sys.exit(0)
