"""How well does a 1-second Coinbase mid stand in for BRTI (which the bot can't read without Kalshi keys)?
Compares 1-s volatility, price level and the trained model's output computed from each source."""
import json, os, numpy as np
WORK = os.environ.get('WORK', os.path.expanduser('~/work')); OUT = os.path.expanduser('~/mnt/KalshiBot/research')
B = np.load(f'{WORK}/brti_1hz.npy'); C = np.load(f'{WORK}/coinbase_1hz.npy')
E = np.load(f'{WORK}/eval_cache.npz'); M = json.load(open(f'{OUT}/direction_model.json'))
lo, hi = C[0, 0] + 3600_000, min(C[-1, 0], B[-1, 0])
def mk(A):
    TS = A[:, 0].astype(np.int64); VS = A[:, 1]
    d1 = np.diff(VS); ok1 = np.diff(TS) == 1000
    c1 = np.concatenate([[0], np.cumsum(np.where(ok1, d1, 0))]); c2 = np.concatenate([[0], np.cumsum(np.where(ok1, d1 * d1, 0))]); cn = np.concatenate([[0], np.cumsum(ok1)])
    def val(t):
        k = np.maximum(np.searchsorted(TS, t, side='right') - 1, 0); return VS[k]
    def sig(t, w):
        j = np.searchsorted(TS, t, side='right') - 1; i = np.minimum(np.searchsorted(TS, t - w * 1000, side='left'), j)
        n = cn[j] - cn[i]; s1 = c1[j] - c1[i]; s2 = c2[j] - c2[i]
        return np.sqrt(np.maximum((s2 - s1 * s1 / np.maximum(n, 1)) / np.maximum(n - 1, 1), 1e-6))
    return val, sig
vb, sb = mk(B); vc, sc = mk(C)
sel = (E['cl'] - 900_000 >= lo) & (E['cl'] <= hi) & (E['split'] == 'E')
cl, K, Y = E['cl'][sel], E['K'][sel], E['Y'][sel]
print('markets fully inside the Coinbase recording:', len(cl))
grid = np.arange(lo, hi, 1000)
print('price gap Coinbase - BRTI ($): median %.2f, 90%% of |gap| below %.2f' % (np.median(vc(grid) - vb(grid)), np.percentile(np.abs(vc(grid) - vb(grid)), 90)))
r = sc(grid[::60], 900) / sb(grid[::60], 900)
print('15-min 1-s volatility ratio Coinbase/BRTI: median %.3f (10-90%%: %.3f-%.3f)' % (np.median(r), *np.percentile(r, [10, 90])))
NAMES = M['names']
def feats(val, sig, tau, scale):
    t = cl - tau * 1000; S = val(t); s15 = sig(t, 900) / scale; s60 = sig(t, 3600) / scale
    f = {'z': np.clip((S - K + 0.005) / (s15 * np.sqrt(tau - 40)), -8, 8)}
    for h in (10, 30, 60, 300, 900, 3600): f[f'r{h}'] = np.clip((S - val(t - h * 1000)) / (s15 * np.sqrt(h)), -6, 6)
    So = val(cl - 900000)
    f['since_open'] = np.clip((S - So) / (s15 * np.sqrt(max(900 - tau, 1))), -6, 6) if tau < 900 else np.zeros(len(cl))
    f['open_gap'] = np.clip((So - K) / (s15 * np.sqrt(860)), -6, 6)
    f['vol_ratio'] = np.log(s15 / s60); f['vol'] = np.log(s15)
    hr = (t // 3600000) % 24; f['hs'] = np.sin(2 * np.pi * hr / 24); f['hc'] = np.cos(2 * np.pi * hr / 24); f['prev'] = np.zeros(len(cl))
    return np.stack([f[n] for n in NAMES], 1)
def p(X, m):
    Z = (X - np.array(m['mu'])) / np.array(m['sd']); w = np.array(m['w'])
    return 1 / (1 + np.exp(-(w[0] + Z @ w[1:])))
scale = float(np.median(r))
for tau in M['taus']:
    m = M['models'][str(tau)]
    pb = p(feats(vb, sb, tau, 1.0), m); pc = p(feats(vc, sc, tau, 1.0), m); ps = p(feats(vc, sc, tau, scale), m)
    agree = lambda a, b: np.mean((a >= .5) == (b >= .5))
    print(f'tau {tau}: |p_coinbase - p_brti| median {np.median(np.abs(pc-pb)):.3f}, same pick {agree(pc,pb):.3f}, acc brti {np.mean((pb>=.5)==(Y==1)):.3f} coinbase {np.mean((pc>=.5)==(Y==1)):.3f}'
          f' | vol-rescaled: |dp| {np.median(np.abs(ps-pb)):.3f}, same pick {agree(ps,pb):.3f}, acc {np.mean((ps>=.5)==(Y==1)):.3f}')
json.dump({'coinbase_vol_scale': scale}, open(f'{OUT}/proxy_calibration.json', 'w'))
