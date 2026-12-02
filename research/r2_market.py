"""Kalshi's own price for each recorded KXBTC15M market at each decision time (from the recorded
ticker channel; markets closing 2026-11-29 onward, all research period). Read-only on the source."""
import glob, json, os, subprocess, collections, numpy as np, datetime
SRC = os.environ.get('SRC', os.path.expanduser('~/mnt/KalshiBTCTrader/data'))
WORK = os.environ.get('WORK', os.path.expanduser('~/work'))
TAUS = [900, 840, 780, 720, 660, 600, 540, 480, 420, 360, 300, 240, 180, 120, 60, 30]
q = collections.defaultdict(list)
for f in sorted(glob.glob(f'{SRC}/raw/*/*/ticker__*.jsonl.zst')):
    p = subprocess.Popen(['zstdcat', f], stdout=subprocess.PIPE, text=True)
    for ln in p.stdout:
        try:
            m = json.loads(json.loads(ln)['raw'])['msg']
            t = m['market_ticker']
            if not t.startswith('KXBTC15M-'):
                continue
            q[t].append((m['ts_ms'], float(m['yes_bid_dollars']), float(m['yes_ask_dollars'])))
        except Exception:
            pass
def close_ms(t):  # KXBTC15M-26DEC010900-00 -> close time 09:00 ET on 2026-12-01
    s = t.split('-')[1]; mon = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}[s[2:5]]
    from zoneinfo import ZoneInfo
    d = datetime.datetime(2000+int(s[:2]), mon, int(s[5:7]), int(s[7:9]), int(s[9:11]), tzinfo=ZoneInfo('America/New_York'))
    return int(d.timestamp()*1000)
out = {}
for t, rows in q.items():
    a = np.array(sorted(rows)); cl = close_ms(t); px = {}
    for tau in TAUS:
        at = cl - tau*1000 + (5000 if tau == 900 else 0)   # the bot's first guess is 5 s after the open
        k = np.searchsorted(a[:, 0], at, side='right') - 1
        if k < 0 or at - a[k, 0] > 30000 or a[k, 0] < cl - 900000:
            continue
        b, s = a[k, 1], a[k, 2]
        if b > 0 and s > 0: px[tau] = (b + s) / 2
        elif s > 0: px[tau] = s
        elif b > 0: px[tau] = b
    out[t] = {'close': cl, 'px': px}
json.dump(out, open(f'{WORK}/market_recorded.json', 'w'))
print('markets with quotes', len(out), 'at 900s:', sum(900 in v['px'] for v in out.values()), 'at 300s:', sum(300 in v['px'] for v in out.values()))
