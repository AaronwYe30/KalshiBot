"""Build a 1-second BRTI series and a 1-second Coinbase mid series from the KalshiBTCTrader data
(read-only). Research dates only: Holdout P days (2026-11-01 .. 11-28) are never opened.
Outputs go to $WORK (default ~/work)."""
import gzip, json, glob, os, subprocess, numpy as np
SRC = os.environ.get('SRC', os.path.expanduser('~/mnt/KalshiBTCTrader/data'))
WORK = os.environ.get('WORK', os.path.expanduser('~/work'))
HOLD = ('2026-11-01', '2026-11-28')
def zlines(path):
    p = subprocess.Popen(['zstdcat', path], stdout=subprocess.PIPE, text=True)
    for ln in p.stdout:
        yield ln
# 1) CF history (5 Hz) -> whole seconds
T, V = [], []
for d in sorted(glob.glob(f'{SRC}/cf/BRTI/*')):
    day = os.path.basename(d)
    if HOLD[0] <= day <= HOLD[1]:
        continue
    for f in sorted(glob.glob(f'{d}/*.json.gz')):
        for r in json.load(gzip.open(f)):
            if r['time'] % 1000 == 0:
                T.append(r['time']); V.append(float(r['value']))
print('cf seconds', len(T))
# 2) recorded 1 Hz BRTI (Kalshi websocket), research days only
for f in sorted(glob.glob(f'{SRC}/raw/*/*/cfbenchmarks_value__*.jsonl.zst')):
    day = f.split('/raw/')[1][:10]
    if HOLD[0] <= day <= HOLD[1]:
        continue
    for ln in zlines(f):
        try:
            m = json.loads(json.loads(ln)['raw'])['msg']; d = json.loads(m['data'])
            if d.get('id') == 'BRTI' and d['time'] % 1000 == 0:
                T.append(d['time']); V.append(float(d['value']))
        except Exception:
            pass
a = np.column_stack([np.array(T, np.int64), np.array(V)])
a = a[np.argsort(a[:, 0], kind='stable')]; _, u = np.unique(a[:, 0], return_index=True); a = a[u]
np.save(f'{WORK}/brti_1hz.npy', a)
print('brti seconds', len(a), 'from', a[0, 0], 'to', a[-1, 0])
# 3) Coinbase ticker -> mid at each whole second (last quote at or before the second)
ct, cm = [], []
for f in sorted(glob.glob(f'{SRC}/spot/raw/*/*/coinbase_ticker__*.jsonl.zst')):
    for ln in zlines(f):
        try:
            r = json.loads(ln); m = json.loads(r['raw'])
            if m.get('type') != 'ticker':
                continue
            ct.append(r['recv_wall_ns'] // 1_000_000); cm.append((float(m['best_bid']) + float(m['best_ask'])) / 2)
        except Exception:
            pass
ct = np.array(ct, np.int64); cm = np.array(cm); o = np.argsort(ct, kind='stable'); ct, cm = ct[o], cm[o]
secs = np.arange((ct[0] // 1000 + 1) * 1000, (ct[-1] // 1000) * 1000 + 1, 1000)
k = np.searchsorted(ct, secs, side='right') - 1
np.save(f'{WORK}/coinbase_1hz.npy', np.column_stack([secs, cm[k]]))
print('coinbase seconds', len(secs), 'from', secs[0], 'to', secs[-1])
