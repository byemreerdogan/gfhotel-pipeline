"""Post titles + votes + comment counts of the coeliac communities from the public PullPush / Arctic Shift archives (no user names kept).
usage: reddit.py out.jsonl sub [minutes]"""
import sys, time, requests
from common import *
SUBS = sys.argv[2].split(','); LIM = float(sys.argv[3]) * 60; START = int(time.time()) - 365 * 86400
rows = {}; T0 = time.time(); s = requests.Session(); s.headers.update(H)
print(s.get('https://api.pullpush.io/robots.txt', timeout=60).text[-900:], flush=True)
def fetch(src, sub, before):
    if src == 'arctic':
        r = s.get('https://arctic-shift.photon-reddit.com/api/posts/search', params={'subreddit': sub, 'before': before, 'after': START, 'sort': 'desc', 'limit': 100}, timeout=60, allow_redirects=False)
    else:
        r = s.get('https://api.pullpush.io/reddit/search/submission/', params={'subreddit': sub, 'before': before, 'after': START, 'sort': 'desc', 'sort_type': 'created_utc', 'size': 100}, timeout=90)
    if r.status_code != 200: print(sub, src, r.status_code, r.text[:80].replace('\n', ' '), flush=True)
    return r.json()['data'] if r.status_code == 200 else None
for sub in SUBS:
    for src in ('arctic', 'pullpush'):
        before = int(time.time()); bad = n = 0
        while time.time() - T0 < LIM and bad < 5:
            try: d = fetch(src, sub, before)
            except Exception as x: d = None; print(sub, src, repr(x)[:120], flush=True)
            if d is None: bad += 1; time.sleep(8 * bad); continue
            bad = 0
            if not d: break
            for p in d: rows[p['id']] = {'id': p['id'], 'sub': sub, 't': p.get('title'), 'sc': p.get('score'), 'nc': p.get('num_comments'), 'ts': int(p['created_utc']), 'fl': p.get('link_flair_text')}
            n += len(d); print(sub, src, n, before, round(time.time() - T0), flush=True) if n % 1000 < 100 else None; b2 = min(int(p['created_utc']) for p in d)
            if b2 >= before: break
            before = b2; time.sleep(1.2)
        print(sub, src, n, time.strftime('%F', time.gmtime(before)), 'bad', bad, flush=True)
        if n > 100 or (n and not bad): break
dump(rows.values(), sys.argv[1])
