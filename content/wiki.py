"""Wikipedia page views (official API), last 12 months: English article for places, 14 languages for the coeliac topics.
One request a second; waits as long as the API asks. usage: wiki.py in.json out.jsonl"""
import json, sys, time, requests
from urllib.parse import quote
from common import *
inp = json.load(open(sys.argv[1])); L = {'en', 'tr', 'de', 'fr', 'es', 'it', 'nl', 'pt', 'pl', 'sv', 'ru', 'ar', 'ja', 'zh'}
s = requests.Session(); s.headers.update({'User-Agent': UA + ' hello@glutenfreehotelindex.com'}); rows = []; T0 = time.time(); st = {}
def j(u, **k):
    for i in range(6):
        r = s.get(u, timeout=40, **k); st[r.status_code] = st.get(r.status_code, 0) + 1; time.sleep(1)
        if r.status_code == 200: return r.json()
        if r.status_code == 404: return None
        ra = r.headers.get('retry-after', ''); time.sleep(min(120, int(ra) if ra.isdigit() else 10 * (i + 1)))
def pv(l, t):
    d = j(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{l}.wikipedia/all-access/user/{quote(t.replace(' ', '_'), safe='')}/monthly/2025120100/2026113000")
    return [x['views'] for x in d['items']] if d else None
for t in ('Coeliac disease', 'Gluten-free diet'):
    d = j('https://en.wikipedia.org/w/api.php', params={'action': 'query', 'titles': t, 'prop': 'langlinks', 'lllimit': '500', 'redirects': '1', 'format': 'json', 'formatversion': '2'})
    p = d['query']['pages'][0]; ti = {'en': p['title'], **{x['lang']: x['title'] for x in p.get('langlinks', []) if x['lang'] in L}}
    rows.append({'q': t, 'topic': 1, 'titles': ti, 'v': {l: pv(l, x) for l, x in ti.items()}}); print(t, ti, flush=True)
for e in inp['wiki'][:420]:
    if time.time() - T0 > 60 * 60: break
    rows.append({'q': e, 'v': {'en': pv('en', e)}})
print(st); dump(rows, sys.argv[2])
