#!/usr/bin/env python3
"""
Kalshi BTC 15-minute Up/Down prediction tracker.

Every 15-minute window on Kalshi's KXBTC15M series ("BTC price up in next 15 mins?"):
  1. Shortly after the window opens (once Kalshi posts the target price), it pulls live
     BTC data (Coinbase spot, order book, trade flow, 1-min candles, Deribit DVOL),
     runs the short-term signal model, and logs a prediction: UP or DOWN + probability.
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
import math
import os
import sys
import time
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
PREDICT_DELAY_SEC = 5         # guess right at the start of each window (once Kalshi posts the target)
POLL_SEC = 10                 # main-loop poll interval
EDGE_MIN = 0.05               # paper-trade only if model beats Kalshi's ask by this much
TILT_K = 0.15                 # how hard signals push the forecast (fraction of 1 sigma)
VOL_BLEND = 0.5               # weight on realized vol (rest = Deribit implied vol)
HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "btc15_predictions.csv")
XLSX_PATH = os.path.join(HERE, "btc15_predictions.xlsx")

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD"
DERIBIT = "https://www.deribit.com/api/v2/public"
ET = ZoneInfo("America/New_York")

COLUMNS = [
    # what you'll look at
    "window_start_et", "window_end_et", "target_price", "spot", "prediction", "confidence",
    "settle_value", "result", "correct",
    # details
    "ticker", "predicted_at_et", "secs_left", "model_p_up", "baseline_p_up",
    "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "edge_vs_kalshi",
    "signal_score", "sigma_15m_usd", "book_imb", "flow_imb", "rsi14", "vwap60",
    "paper_side", "paper_price", "brier_model", "brier_baseline", "brier_kalshi", "paper_pnl",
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


# ----------------------------------------------------------------------------- data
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
    rets = [math.log(closes[i] / closes[i + 1]) for i in range(min(60, len(closes) - 1))]
    m = sum(rets) / len(rets)
    vol_1m_real = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))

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
    vol_1m = (VOL_BLEND * vol_1m_real + (1 - VOL_BLEND) * vol_1m_impl
              if vol_1m_impl else vol_1m_real)

    # Combine into one score in [-1, 1]  (+ = bullish). Heuristic weights, untuned:
    # the spreadsheet's model-vs-baseline Brier comparison tells you if they help.
    ema_stack = 1 if ema9 > ema21 > ema55 else (-1 if ema9 < ema21 < ema55 else 0)
    vwap_sig = clip((spot - vwap) / (vol_1m * spot * math.sqrt(15)))
    mom_sig = clip(ret5 / (vol_1m * math.sqrt(5)))
    rsi_sig = (-(rsi - 70) / 30) if rsi > 70 else ((30 - rsi) / 30 if rsi < 30 else 0.0)
    score = (0.25 * book_imb + 0.25 * flow_imb + 0.15 * vwap_sig
             + 0.15 * ema_stack + 0.10 * mom_sig + 0.10 * rsi_sig)

    return {"spot": spot, "vol_1m": vol_1m, "score": clip(score), "book_imb": book_imb,
            "flow_imb": flow_imb, "rsi": rsi, "vwap": vwap}


def model_probability(spot, strike, secs_left, sig):
    """P(settlement >= strike). Settlement = 60-second average of BRTI, which lowers
    variance in the final minute: effective time ~= T - 40s."""
    eff_min = max(secs_left - 40, 5) / 60
    sigma_usd = sig["vol_1m"] * spot * math.sqrt(eff_min)
    tilt = TILT_K * sig["score"] * sigma_usd
    p_model = norm_cdf((spot + tilt - strike) / sigma_usd)
    p_base = norm_cdf((spot - strike) / sigma_usd)
    return p_model, p_base, sig["vol_1m"] * spot * math.sqrt(15)


# ----------------------------------------------------------------------------- storage
def load_rows():
    if not os.path.exists(CSV_PATH):
        return []
    with open(CSV_PATH, newline="") as f:
        return list(csv.DictReader(f))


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
    "ticker": "Kalshi ticker", "predicted_at_et": "Predicted at (ET)",
    "secs_left": "Secs left", "spot": "BTC at guess", "target_price": "Target price",
    "model_p_up": "Model P(Up)", "baseline_p_up": "Baseline P(Up)",
    "kalshi_yes_bid": "Kalshi YES bid", "kalshi_yes_ask": "Kalshi YES ask",
    "kalshi_p_up": "Kalshi P(Up) (mid)", "prediction": "Guess (Over/Under)",
    "confidence": "Chance guess is right", "edge_vs_kalshi": "Edge vs Kalshi",
    "signal_score": "Signal score", "sigma_15m_usd": "15m sigma ($)",
    "book_imb": "Book imbalance", "flow_imb": "Flow imbalance", "rsi14": "RSI 14",
    "vwap60": "VWAP 60m", "paper_side": "Paper trade", "paper_price": "Paper entry",
    "settle_value": "Actual (Kalshi settle)", "result": "Actual Over/Under", "correct": "Correct?",
    "brier_model": "Brier (model)", "brier_baseline": "Brier (baseline)",
    "brier_kalshi": "Brier (Kalshi)", "paper_pnl": "Paper P&L ($)",
}
NUMERIC = {"secs_left", "spot", "target_price", "model_p_up", "baseline_p_up",
           "kalshi_yes_bid", "kalshi_yes_ask", "kalshi_p_up", "confidence",
           "edge_vs_kalshi", "signal_score", "sigma_15m_usd", "book_imb", "flow_imb",
           "rsi14", "vwap60", "paper_price", "settle_value", "brier_model",
           "brier_baseline", "brier_kalshi", "paper_pnl"}
PCT = {"model_p_up", "baseline_p_up", "kalshi_p_up", "confidence", "edge_vs_kalshi"}
USD = {"spot", "target_price", "sigma_15m_usd", "vwap60", "settle_value"}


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
                                           else 17 if i <= 9 else 13)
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
        ("Accuracy when confidence ≥ 60%",
         f'=IFERROR(COUNTIFS({rng("correct")},"YES",{rng("confidence")},">=0.6")/'
         f'(COUNTIFS({rng("correct")},"YES",{rng("confidence")},">=0.6")+'
         f'COUNTIFS({rng("correct")},"NO",{rng("confidence")},">=0.6")),"")', "0.0%"),
        ("Avg Brier — model (lower = better)", f'=IFERROR(AVERAGE({rng("brier_model")}),"")', "0.0000"),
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
    s.append([])
    s.append(["How to read this: accuracy near 50% is normal for 15-min BTC."])
    s.append(["The real test: does the model's Brier score beat the baseline and Kalshi's price?"])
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


def make_prediction(m):
    strike = m.get("floor_strike")
    if strike is None:
        return None
    close = parse_ts(m["close_time"])
    sig = fetch_signals()
    secs_left = (close - datetime.now(timezone.utc)).total_seconds()
    p_model, p_base, sigma15 = model_probability(sig["spot"], float(strike), secs_left, sig)
    yb, ya = fnum(m.get("yes_bid_dollars"), 0), fnum(m.get("yes_ask_dollars"), 0)
    nb, na = fnum(m.get("no_bid_dollars"), 0), fnum(m.get("no_ask_dollars"), 0)
    k_mid = (yb + ya) / 2 if ya > 0 else None

    paper_side, paper_price = "", ""
    if ya > 0 and p_model - ya >= EDGE_MIN:
        paper_side, paper_price = "BUY YES", ya
    elif na > 0 and (1 - p_model) - na >= EDGE_MIN:
        paper_side, paper_price = "BUY NO", na

    pred = "OVER" if p_model >= 0.5 else "UNDER"
    return {
        "window_start_et": fmt_et(parse_ts(m["open_time"])),
        "window_end_et": fmt_et(close),
        "ticker": m["ticker"],
        "predicted_at_et": fmt_et(datetime.now(timezone.utc)),
        "secs_left": round(secs_left),
        "spot": round(sig["spot"], 2),
        "target_price": float(strike),
        "model_p_up": round(p_model, 4),
        "baseline_p_up": round(p_base, 4),
        "kalshi_yes_bid": yb, "kalshi_yes_ask": ya,
        "kalshi_p_up": round(k_mid, 4) if k_mid is not None else "",
        "prediction": pred,
        "confidence": round(max(p_model, 1 - p_model), 4),
        "edge_vs_kalshi": round(p_model - k_mid, 4) if k_mid is not None else "",
        "signal_score": round(sig["score"], 3),
        "sigma_15m_usd": round(sigma15, 2),
        "book_imb": round(sig["book_imb"], 3),
        "flow_imb": round(sig["flow_imb"], 3),
        "rsi14": round(sig["rsi"], 1),
        "vwap60": round(sig["vwap"], 2),
        "paper_side": paper_side, "paper_price": paper_price,
    }


def settle(row):
    m = market_by_ticker(row["ticker"])
    res = (m.get("result") or "").lower()
    if res not in ("yes", "no"):
        return False
    y = 1.0 if res == "yes" else 0.0
    row["settle_value"] = fnum(m.get("expiration_value"), "")
    row["result"] = "OVER" if y else "UNDER"
    row["correct"] = "YES" if row["prediction"] == row["result"] else "NO"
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
    if openpyxl is None:
        log("openpyxl not installed — logging to CSV only (pip install openpyxl).")
    while True:
        try:
            changed = False
            # 1) predict the current window once
            m = current_market()
            if m and not any(r["ticker"] == m["ticker"] for r in rows):
                since_open = (datetime.now(timezone.utc) - parse_ts(m["open_time"])).total_seconds()
                if since_open >= PREDICT_DELAY_SEC:
                    row = make_prediction(m)
                    if row:
                        rows.append(row)
                        changed = True
                        log(f"{row['ticker']}: target ${row['target_price']:,.2f}, spot "
                            f"${row['spot']:,.2f} -> {row['prediction']} "
                            f"(P(Up)={row['model_p_up']:.1%}, Kalshi {row['kalshi_p_up'] or 'n/a'}"
                            f"{', paper ' + row['paper_side'] if row['paper_side'] else ''})")
            # 2) settle finished windows
            now_et = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
            for r in rows:
                if not r.get("result") and r["window_end_et"] < now_et:
                    if settle(r):
                        changed = True
                        log(f"{r['ticker']}: settled {r['result']} @ {r['settle_value']} — "
                            f"predicted {r['prediction']} -> {'✓' if r['correct'] == 'YES' else '✗'}")
            if changed:
                save_rows(rows)
                done = [r for r in rows if r.get("correct")]
                if done:
                    acc = sum(r["correct"] == "YES" for r in done) / len(done)
                    log(f"Running accuracy: {acc:.1%} over {len(done)} settled windows")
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
