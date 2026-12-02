"""Backtest KalshiBot's current model vs a trained per-checkpoint logistic model vs Kalshi's price.
Train: research P closes 2026-09-23..10-20. Select: 10-21..10-31. Test: recorded markets closing 2026-11-29+
(never used for any choice). Holdout P (11-01..11-28) is never loaded. Writes model + report to $OUT."""
import json, os, datetime, numpy as np
from math import erf
SRC = os.environ.get('SRC', os.path.expanduser('~/mnt/KalshiBTCTrader/data'))
WORK = os.environ.get('WORK', os.path.expanduser('~/work'))
OUT = os.environ.get('OUT', os.path.expanduser('~/mnt/KalshiBot/research'))
A = np.load(f'{WORK}/brti_1hz.npy'); TS = A[:, 0].astype(np.int64); VS = A[:, 1]
UTC = datetime.timezone.utc
ms = lambda y, m, d: int(datetime.datetime(y, m, d, tzinfo=UTC).timestamp() * 1000)
H0, H1 = ms(2026, 11, 1), ms(2026, 11, 29)          # Holdout P: closes in [H0, H1) never used
TAUS = [900, 840, 600, 300]                         # KalshiBot checkpoints: 0:00/0:05, 1:00, 5:00, 10:00 in
def val(t):
    k = np.searchsorted(TS, t, side='right') - 1
    kk = np.maximum(k, 0)
    return VS[kk], np.where(k >= 0, t - TS[kk], 10**12)
def settle(cl):                                      # mean of the 60 one-second values before close
    t = cl[:, None] - 60000 + 1000 * np.arange(60)[None, :]
    v, age = val(t.ravel()); v = v.reshape(t.shape); age = age.reshape(t.shape)
    return v.mean(1), (age == 0).all(1)
# ---------------- markets
mk = []
for ln in open(f'{SRC}/derived/labels/KXBTC15M.jsonl'):
    r = json.loads(ln)
    if r['result'] not in ('yes', 'no') or not r.get('usable', True): continue
    if ms(2026, 9, 23) <= r['close_ms'] < H0:
        mk.append([r['close_ms'], float(r['target']), r['result'] == 'yes', 'P', float(r['official_value'])])
# check our settlement rule reproduces Kalshi on research P
chk = np.array([m[0] for m in mk]); sv, ok = settle(chk)
off = np.array([m[4] for m in mk])
print('settlement rule check on research P:', int(ok.sum()), 'complete;', 'exact-to-cent matches', int(np.sum(np.abs(np.round(sv[ok], 2) - off[ok]) < 0.006)), 'of', int(ok.sum()))
# recorded period: build labels from BRTI (target = previous settlement)
first = (max(TS[0], H1) // 900000 + 2) * 900000
cls = np.arange(first, TS[-1] - 1000, 900000)
sv, ok = settle(cls)
for i in range(1, len(cls)):
    if ok[i] and ok[i - 1] and cls[i] >= H1:
        K = round(sv[i - 1], 2); s = round(sv[i], 2)
        mk.append([int(cls[i]), K, s >= K, 'E', s])
mk.sort(key=lambda x: x[0])
cl = np.array([m[0] for m in mk], np.int64); K = np.array([m[1] for m in mk]); Y = np.array([m[2] for m in mk], float)
split = np.array([m[3] for m in mk])
assert not np.any((cl >= H0) & (cl < H1)), 'holdout P leaked'
prev = np.zeros(len(mk))
for i in range(1, len(mk)):
    if cl[i] - cl[i - 1] == 900000: prev[i] = 1.0 if Y[i - 1] else -1.0
print('markets: research P', int((split == 'P').sum()), '| recorded test', int((split == 'E').sum()),
      '| test closes', datetime.datetime.fromtimestamp(cl[split == 'E'][0] / 1000, UTC), '->', datetime.datetime.fromtimestamp(cl[-1] / 1000, UTC))
# ---------------- market prices
MP = {tau: np.full(len(mk), np.nan) for tau in TAUS}
idx = {int(c): i for i, c in enumerate(cl)}
for ln in open(f'{SRC}/kalshi/checkpoint_trades/KXBTC15M.jsonl'):
    r = json.loads(ln)
    if r.get('yes_price') is None or r['offset_s'] not in TAUS: continue
    c = (r['checkpoint_s'] + r['offset_s']) * 1000
    i = idx.get(c)
    if i is not None and split[i] == 'P': MP[r['offset_s']][i] = float(r['yes_price'])
rec = json.load(open(f'{WORK}/market_recorded.json'))
for t, v in rec.items():
    i = idx.get(v['close'])
    if i is None or split[i] != 'E': continue
    for tau, p in v['px'].items():
        if int(tau) in MP: MP[int(tau)][i] = p
# ---------------- trained-model features (same definitions as the KalshiBTCTrader direction model)
d1 = np.diff(VS); ok1 = np.diff(TS) == 1000
c1 = np.concatenate([[0], np.cumsum(np.where(ok1, d1, 0))]); c2 = np.concatenate([[0], np.cumsum(np.where(ok1, d1 * d1, 0))]); cn = np.concatenate([[0], np.cumsum(ok1)])
def sig(t, w):
    j = np.searchsorted(TS, t, side='right') - 1; i = np.minimum(np.searchsorted(TS, t - w * 1000, side='left'), j)
    n = cn[j] - cn[i]; s1 = c1[j] - c1[i]; s2 = c2[j] - c2[i]
    return np.sqrt(np.maximum((s2 - s1 * s1 / np.maximum(n, 1)) / np.maximum(n - 1, 1), 1e-6)), n
NAMES = ['z', 'r10', 'r30', 'r60', 'r300', 'r900', 'r3600', 'since_open', 'open_gap', 'vol_ratio', 'vol', 'hs', 'hc', 'prev']
def features(tau):
    t = cl - tau * 1000
    S, age = val(t); s15, n15 = sig(t, 900); s60, n60 = sig(t, 3600)
    f = {'z': np.clip((S - K + 0.005) / (s15 * np.sqrt(tau - 40)), -8, 8)}
    for h in (10, 30, 60, 300, 900, 3600):
        Sh, _ = val(t - h * 1000); f[f'r{h}'] = np.clip((S - Sh) / (s15 * np.sqrt(h)), -6, 6)
    So, _ = val(cl - 900000)
    f['since_open'] = np.clip((S - So) / (s15 * np.sqrt(max(900 - tau, 1))), -6, 6) if tau < 900 else np.zeros(len(cl))
    f['open_gap'] = np.clip((So - K) / (s15 * np.sqrt(860)), -6, 6)
    f['vol_ratio'] = np.log(s15 / s60); f['vol'] = np.log(s15)
    hr = (t // 3600000) % 24
    f['hs'] = np.sin(2 * np.pi * hr / 24); f['hc'] = np.cos(2 * np.pi * hr / 24); f['prev'] = prev
    good = (age <= 5000) & (n15 >= 600) & (n60 >= 2400)
    return np.stack([f[n] for n in NAMES], 1), good, S
# ---------------- KalshiBot's current model, replicated on BRTI (no order book / trade flow / DVOL history exists)
def tcdf4(x):                       # unit-variance Student-t(4) CDF, closed form
    t = x * np.sqrt(2.0); u = t / np.sqrt(4 + t * t)
    return 0.5 + 0.5 * u * (1 + (1 - u * u) / 2) * 1.0 if False else 0.5 + (3 / 8) * (t / np.sqrt(1 + t * t / 4)) * (1 - t * t / (12 * (1 + t * t / 4)))
def bot_model(tau, S):
    t = cl - tau * 1000; fm = t - t % 60000
    C = np.stack([S] + [val(fm - (j - 1) * 60000 - 1)[0] for j in range(1, 121)], 1)    # newest first
    R = np.log(C[:, :-1] / C[:, 1:])
    rv = lambda n: R[:, :n].std(1, ddof=1)
    vol = np.sqrt(0.5 * rv(15) ** 2 + 0.5 * rv(60) ** 2)
    def ema(n, m):
        a = C[:, :m][:, ::-1]; e = a[:, 0].copy(); k = 2 / (n + 1)
        for j in range(a.shape[1]): e = a[:, j] * k + e * (1 - k)
        return e
    e9, e21, e55 = ema(9, 60), ema(21, 60), ema(55, 120)
    stack = np.where((e9 > e21) & (e21 > e55), 1, np.where((e9 < e21) & (e21 < e55), -1, 0))
    seq = C[:, :15][:, ::-1]; dd = np.diff(seq, axis=1)
    g = np.clip(dd, 0, None).sum(1); l = np.clip(-dd, 0, None).sum(1)
    rsi = np.where(l > 0, 100 - 100 / (1 + g / np.maximum(l, 1e-12)), 100.0)
    vwap = C[:, :60].mean(1)                                   # no volume in BRTI: time-weighted stand-in
    vwap_sig = np.clip((S - vwap) / (vol * S * np.sqrt(15)), -1, 1)
    mom = np.clip(np.log(C[:, 0] / C[:, 5]) / (vol * np.sqrt(5)), -1, 1)
    rsi_sig = np.where(rsi > 70, -(rsi - 70) / 30, np.where(rsi < 30, (30 - rsi) / 30, 0.0))
    score = np.clip(0.15 * vwap_sig + 0.15 * stack + 0.10 * mom + 0.10 * rsi_sig, -1, 1)
    sigma = vol * S * np.sqrt(max(tau - 40, 5) / 60)
    return tcdf4((S + 0.15 * score * sigma - K) / sigma)
# ---------------- fitting
def fit(Xm, y, lam):
    Xb = np.column_stack([np.ones(len(Xm)), Xm]); w = np.zeros(Xb.shape[1]); R = lam * np.eye(len(w)); R[0, 0] = 0
    for _ in range(60):
        p = 1 / (1 + np.exp(-Xb @ w)); g = Xb.T @ (p - y) + R @ w; H = (Xb * (p * (1 - p))[:, None]).T @ Xb + R
        st = np.linalg.solve(H, g); w -= st
        if np.abs(st).max() < 1e-9: break
    return w
pred = lambda w, Z: 1 / (1 + np.exp(-(np.column_stack([np.ones(len(Z)), Z]) @ w)))
ll = lambda p, y: float(-np.mean(y * np.log(np.clip(p, 1e-4, 1 - 1e-4)) + (1 - y) * np.log(np.clip(1 - p, 1e-4, 1 - 1e-4))))
acc = lambda p, y: float(np.mean((p >= 0.5) == (y == 1)))
cut = ms(2026, 10, 21)
TR = (split == 'P') & (cl < cut); VA = (split == 'P') & (cl >= cut); TE = split == 'E'; P = split == 'P'
report = []; model = {'names': NAMES, 'taus': TAUS, 'models': {}, 'trained_on': 'research P 2026-09-23..10-31 + recorded 2026-11-29..'}
pr = lambda *a: (print(*a), report.append(' '.join(str(x) for x in a)))
for tau in TAUS:
    X, G, S = features(tau)
    pb = bot_model(tau, S); m = MP[tau]
    mu = X[P & G].mean(0); sd = X[P & G].std(0); sd[sd < 1e-9] = 1.0; Z = (X - mu) / sd
    best = None
    for lam in (0.1, 1, 10, 100, 1000, 10000):
        w = fit(Z[TR & G], Y[TR & G], lam); l = ll(pred(w, Z[VA & G]), Y[VA & G])
        if best is None or l < best[0]: best = (l, lam)
    lam = best[1]
    wP = fit(Z[P & G], Y[P & G], lam)                   # fit on research P only -> honest test on E
    pt = pred(wP, Z); p0 = 0.5 * (1 + np.vectorize(erf)(X[:, 0] / np.sqrt(2)))
    pr(f'\n=== checkpoint {(900 - tau) // 60}:{(900 - tau) % 60:02d} into window (tau {tau}s before close), lambda {lam}')
    for name, sel in (('validation Oct 21-31', VA & G), ('TEST Nov 29+', TE & G)):
        y = Y[sel]
        pr(f'  {name}: n={sel.sum()}  accuracy  current-bot {acc(pb[sel], y):.3f} | trained {acc(pt[sel], y):.3f} | Model0 {acc(p0[sel], y):.3f}'
           f'   logloss  bot {ll(pb[sel], y):.4f} | trained {ll(pt[sel], y):.4f}')
        mm = sel & ~np.isnan(m)
        if mm.sum() > 30:
            y2 = Y[mm]; bl_bot = 0.5 * m[mm] + 0.5 * pb[mm]; bl_tr = 0.5 * m[mm] + 0.5 * pt[mm]
            pr(f'     with Kalshi price (n={mm.sum()}): accuracy  Kalshi {acc(m[mm], y2):.3f} | bot+Kalshi {acc(bl_bot, y2):.3f} | trained+Kalshi {acc(bl_tr, y2):.3f}'
               f'   logloss  Kalshi {ll(m[mm], y2):.4f} | bot+K {ll(bl_bot, y2):.4f} | trained+K {ll(bl_tr, y2):.4f}')
        cf = np.abs(pt[sel] - 0.5); o = np.argsort(-cf)
        pr('     trained, most-confident share -> accuracy: ' + ', '.join(f'top {int(q*100)}% {acc(pt[sel][o[:max(1,int(q*len(o)))]], y[o[:max(1,int(q*len(o)))]]):.3f}' for q in (0.5, 0.25, 0.1)))
    # deploy: refit on everything in the research period (P + recorded), same lambda
    wA = fit(Z[(P | TE) & G], Y[(P | TE) & G], lam)
    pa = pred(wA, Z[(P | TE) & G])
    model['models'][str(tau)] = {'lam': lam, 'w': wA.tolist(), 'mu': mu.tolist(), 'sd': sd.tolist(),
                                 'n_train': int(((P | TE) & G).sum()),
                                 'confident_if_abs_p_minus_half_at_least': float(np.quantile(np.abs(pa - 0.5), 0.75))}
    pr('  top weights (deployed): ' + ', '.join(f'{NAMES[i]} {wA[1 + i]:+.2f}' for i in np.argsort(-np.abs(wA[1:]))[:5]))
prox = f'{OUT}/proxy_calibration.json'
model['coinbase_vol_scale'] = json.load(open(prox))['coinbase_vol_scale'] if os.path.exists(prox) else 1.0
json.dump(model, open(f'{OUT}/direction_model.json', 'w'), indent=1)
open(f'{OUT}/backtest_report.txt', 'w').write('\n'.join(report) + '\n')
np.savez(f'{WORK}/eval_cache.npz', cl=cl, K=K, Y=Y, split=split)
print('\nwrote', f'{OUT}/direction_model.json')
