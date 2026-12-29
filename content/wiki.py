"""Wikipedia page views (official API) for places and coeliac topics in the site's 14 languages, last 12 months. usage: wiki.py in.json out.jsonl"""
import asyncio, json, sys, aiohttp
from urllib.parse import quote
from common import *
inp = json.load(open(sys.argv[1])); L = ['en', 'tr', 'de', 'fr', 'es', 'it', 'nl', 'pt', 'pl', 'sv', 'ru', 'ar', 'ja', 'zh']
ents = inp['wiki']; rows = []; sem = asyncio.Semaphore(3); ST = {}
async def j(s, u, **k):
    for i in range(7):
        wait = 3 * (i + 1)
        try:
            async with sem:
                async with s.get(u, timeout=aiohttp.ClientTimeout(total=40), **k) as r:
                    await asyncio.sleep(.15)
                    if r.status == 200: return await r.json()
                    if r.status == 404: return None
                    ST[r.status] = ST.get(r.status, 0) + 1
                    if (r.headers.get('retry-after') or '').isdigit(): wait = max(wait, int(r.headers['retry-after']))
        except Exception as x: ST[repr(x)[:60]] = ST.get(repr(x)[:60], 0) + 1
        await asyncio.sleep(min(wait, 90))
    ST['lost'] = ST.get('lost', 0) + 1
async def one(s, e):
    d = await j(s, 'https://en.wikipedia.org/w/api.php', params={'action': 'query', 'titles': e, 'prop': 'langlinks|pageprops', 'lllimit': '500', 'redirects': '1', 'format': 'json', 'formatversion': '2'})
    if not d: return
    p = d['query']['pages'][0]
    if p.get('missing'): print('missing', e); return
    t = {'en': p['title'], **{x['lang']: x['title'] for x in p.get('langlinks', []) if x['lang'] in L}}
    r = {'q': e, 'title': p['title'], 'dis': 'disambiguation' in p.get('pageprops', {}), 'v': {}}
    async def pv(l, ti):
        v = await j(s, f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{l}.wikipedia/all-access/user/{quote(ti.replace(' ', '_'), safe='')}/monthly/2025120100/2026113000")
        if v: r['v'][l] = [x['views'] for x in v['items']]
    await asyncio.gather(*(pv(l, ti) for l, ti in t.items())); rows.append(r)
async def main():
    async with aiohttp.ClientSession(headers=H) as s: await asyncio.gather(*(one(s, e) for e in ents))
    dump(rows, sys.argv[2]); print(ST)
asyncio.run(main())
