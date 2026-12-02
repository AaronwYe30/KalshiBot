"""Check the bot's live feature code reproduces the research model on recorded data."""
import json, os, sys, importlib.util, datetime, numpy as np
spec = importlib.util.spec_from_file_location('bot', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'kalshi_btc15_bot.py'))
bot = importlib.util.module_from_spec(spec); spec.loader.exec_module(bot)
OUT = os.path.expanduser('~/mnt/KalshiBot/research')
M = json.load(open(f'{OUT}/direction_model.json'))
WORK = os.environ.get('WORK', os.path.expanduser('~/work')); C = np.load(f'{WORK}/coinbase_1hz.npy'); E = np.load(f'{WORK}/eval_cache.npz')
lo, hi = C[0, 0] + 3600_000, C[-1, 0]
sel = (E['cl'] - 900_000 >= lo) & (E['cl'] <= hi) & (E['split'] == 'E')
cl, K, Y = E['cl'][sel], E['K'][sel], E['Y'][sel]
TS = C[:, 0].astype(np.int64); VS = C[:, 1]; scale = M['coinbase_vol_scale']
def research_p(t, tau_m, k, close):     # reference implementation (same as research/r4_proxy.py)
    def val(x): return VS[max(np.searchsorted(TS, x, side='right') - 1, 0)]
    def sig(x, w):
        i = np.searchsorted(TS, x - w*1000, side='left'); j = np.searchsorted(TS, x, side='right')
        tt, vv = TS[i:j], VS[i:j]; ok = np.diff(tt) == 1000; d = np.diff(vv)[ok]
        return np.sqrt(max(d.var(ddof=1), 1e-6)) / scale
    S = val(t); s15 = sig(t, 900); s60 = sig(t, 3600); tau = (close - t)/1000
    f = {'z': np.clip((S - k + 0.005)/(s15*np.sqrt(tau-40)), -8, 8)}
    for h in (10, 30, 60, 300, 900, 3600): f[f'r{h}'] = np.clip((S - val(t - h*1000))/(s15*np.sqrt(h)), -6, 6)
    So = val(close - 900000)
    f['since_open'] = 0.0 if tau_m == 900 else np.clip((S - So)/(s15*np.sqrt(max(900-tau, 1))), -6, 6)
    f['open_gap'] = np.clip((So - k)/(s15*np.sqrt(860)), -6, 6); f['vol_ratio'] = np.log(s15/s60); f['vol'] = np.log(s15)
    hr = (t // 3600000) % 24; f['hs'] = np.sin(2*np.pi*hr/24); f['hc'] = np.cos(2*np.pi*hr/24); f['prev'] = 0.0
    m = M['models'][str(tau_m)]; x = np.array([f[n] for n in M['names']])
    zz = m['w'][0] + np.dot(m['w'][1:], (x - np.array(m['mu']))/np.array(m['sd'])); return 1/(1+np.exp(-zz))
diffs = []; agree = 0; n = 0; accb = []
for c, k, y in zip(cl, K, Y):
    close_dt = datetime.datetime.fromtimestamp(c/1000, datetime.timezone.utc)
    for cp in (5, 60, 300, 600):
        t = int(c - 900000 + cp*1000)
        j = np.searchsorted(TS, t, side='right'); i = max(0, j - 7200)
        buf = [(int(a), float(b)) for a, b in zip(TS[i:j], VS[i:j])]
        out = bot.trained_probability(M, buf, [], float(k), close_dt, 0.0)
        if out is None: continue
        p_bot, _, tau_m, thr, _ = out
        p_ref = research_p(int(TS[j-1]), tau_m, k, c)
        diffs.append(abs(p_bot - p_ref)); agree += (p_bot >= .5) == (p_ref >= .5); n += 1
        accb.append(((p_bot >= .5) == (y == 1), cp))
print('checks', n, 'max |p_bot - p_research|', max(diffs), 'same pick', agree/n)
for cp in (5, 60, 300, 600):
    a = [x for x, c in accb if c == cp]; print(f'checkpoint {cp}s in: n={len(a)} accuracy {np.mean(a):.3f}')
