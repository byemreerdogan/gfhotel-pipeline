"""For every site: robots.txt, ads.txt, sitemaps -> all gluten-free travel articles; Pinterest save counts; article facts.
usage: crawl.py in.json out.jsonl shard n"""
import asyncio, gzip, json, re, sys, time
from urllib.parse import quote, urljoin, urlparse
from urllib.robotparser import RobotFileParser
import aiohttp
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from common import *

inp = json.load(open(sys.argv[1])); out = sys.argv[2]; SH, N = int(sys.argv[3]), int(sys.argv[4])
T0 = time.time(); BUDGET = 75 * 60
PLACES = {norm(p) for p in inp['places']}
PLACES = {p for p in PLACES if len(p) > 3}
PRX = re.compile(r'(?<![a-z0-9])(' + '|'.join(sorted(map(re.escape, PLACES), key=len, reverse=True)) + r')(?![a-z0-9])')
src = {}
for s in inp['sources']:
    src.setdefault(host(s['URL']), []).append(s['URL'])
doms = sorted(set(inp['domains']) | set(src))[SH::N]
rows = []; pin_sem = asyncio.Semaphore(4); dom_sem = asyncio.Semaphore(24)
pin_fail = 0
ADS = {'mediavine': 'mediavine.com', 'raptive': 'cafemedia.com', 'raptive2': 'adthrive.com', 'ezoic': 'ezoic', 'monumetric': 'monumetric',
       'shemedia': 'shemedia', 'journey': 'journeymv', 'adsense': 'google.com, pub-'}
AFF = {'stay22': 'stay22', 'booking': r'booking\.com/[^"\']*aid=|awin1\.com', 'expedia': r'expedia\.com/affiliate|expedia\.stay|anrdoezrs|jdoqocy|tkqlhce|dpbolvw',
       'getyourguide': r'getyourguide\.[a-z.]+/[^"\']*partner_id|widget\.getyourguide', 'viator': r'viator\.com/[^"\']*pid=', 'amazon': r'amzn\.to|tag=[a-z0-9-]+-2[01]',
       'travelpayouts': 'tp.media|travelpayouts'}
CNUM = re.compile(r'(\d[\d.,]*)\s*(?:comments?|responses?|replies|thoughts? on|kommentare?|commentaires?|comentarios?|commenti|reacties|kommentar(?:er)?|yorum|komentarz\w*)\b', re.I)


async def get(s, u, t=25, binary=False):
    try:
        async with s.get(u, timeout=aiohttp.ClientTimeout(total=t), allow_redirects=True, max_redirects=6) as r:
            b = await r.content.read(12_000_000)
            return r.status, (b if binary else b.decode(r.charset or 'utf-8', 'replace')), str(r.url)
    except Exception as x:
        return 0, repr(x)[:120], u


async def pins(s, u):
    global pin_fail
    if pin_fail > 25: return None
    async with pin_sem:
        st, b, _ = await get(s, 'https://widgets.pinterest.com/v1/urls/count.json?url=' + quote(u, safe=''), 20)
        await asyncio.sleep(0.12)
    m = re.search(r'"count":\s*(\d+)', b or '')
    if st == 200 and m: pin_fail = 0; return int(m[1])
    if st != 200: pin_fail += 1
    return 0 if st == 200 else None


def facts(html):
    t = HTMLParser(html); d = {}
    n = t.css_first('title'); d['title'] = (n.text() if n else '').strip()[:250]
    n = t.css_first('h1'); d['h1'] = (n.text() if n else '').strip()[:250]
    n = t.css_first('html'); d['lang'] = ((n.attributes.get('lang') or '') if n else '')[:5]
    def meta(*names):
        for m in t.css('meta'):
            if (m.attributes.get('property') or m.attributes.get('name') or '').lower() in names: return (m.attributes.get('content') or '')[:300]
    d['pub'] = (meta('article:published_time') or '')[:10]; d['mod'] = (meta('article:modified_time', 'og:updated_time') or '')[:10]
    d['robots'] = meta('robots') or ''
    cc = [0]
    for m in re.finditer(r'"commentCount"\s*:\s*"?(\d+)', html): cc.append(int(m[1]))
    cc.append(len({x.attributes.get('id') for x in t.css('[id^="comment-"]') if re.fullmatch(r'comment-\d+', x.attributes.get('id') or '')}))
    for sel in ('.comments-title', '#comments h2', '#comments h3', '.comment-count', '.comments-link', '.entry-comments-link', '#comments-title'):
        for x in t.css(sel):
            m = CNUM.search(x.text()[:200]) or re.search(r'\((\d+)\)', x.text()[:200])
            if m: cc.append(int(re.sub(r'\D', '', m[1]) or 0))
            elif re.search(r'\bone (thought|comment|response)', x.text(), re.I): cc.append(1)
    d['comments'] = max(c for c in cc if c < 20000)
    d['aff'] = [k for k, v in AFF.items() if re.search(v, html, re.I)]
    d['schema'] = sorted(set(re.findall(r'"@type"\s*:\s*"(\w+)"', html)))[:15]
    for bad in t.css('script,style,nav,footer,header,noscript,#comments,.comments-area'): bad.decompose()
    b = t.css_first('article') or t.css_first('main') or t.body
    d['words'] = len(b.text(separator=' ').split()) if b else 0
    d['h2'] = [x.text().strip()[:90] for x in t.css('h2')][:14]
    return d


async def site(s, dom):
    async with dom_sem:
        info = {'k': 'site', 'dom': dom, 'platform': dom in PLATFORMS}
        listed = src.get(dom, [])
        if dom in PLATFORMS:
            for u in listed: rows.append({'k': 'url', 'dom': dom, 'url': u, 'listed': 1, 'pins': await pins(s, u)})
            rows.append(info); return
        base = 'https://' + (urlparse(listed[0]).netloc if listed else dom)
        st, rb, fin = await get(s, base + '/robots.txt')
        if st == 0 and not listed:
            base = 'https://www.' + dom; st, rb, fin = await get(s, base + '/robots.txt')
        rp = RobotFileParser(); rp.parse(rb.splitlines() if st == 200 and '<html' not in rb[:400].lower() else [])
        ok = lambda u: rp.can_fetch(UA, u)
        info['robots'] = st
        st, a, _ = await get(s, base + '/ads.txt')
        info['ads'] = [k for k, v in ADS.items() if st == 200 and v in a.lower()] if '<html' not in a[:400].lower() else []
        st, home, _ = await get(s, base + '/') if ok(base + '/') else (0, '', '')
        info['home'] = st
        info['dedicated'] = bool(GF.search(dom) or (st == 200 and len(GF.findall(home[:300000])) >= 12))
        info['ads'] += [k + '_tag' for k, v in {'mediavine': 'scripts.mediavine.com', 'raptive': 'ads.adthrive.com', 'journey': 'scripts.grow.me|journeymv', 'ezoic': 'ezojs|ezoic', 'adsense': 'adsbygoogle'}.items() if re.search(v, home)]
        sm = re.findall(r'(?im)^\s*sitemap:\s*(\S+)', rb) if info['robots'] == 200 else []
        queue = list(dict.fromkeys([urljoin(base, x) for x in sm] or [base + p for p in ('/sitemap_index.xml', '/sitemap.xml', '/wp-sitemap.xml')]))
        seen, urls = set(), {}
        while queue and len(seen) < 60 and len(urls) < 40000 and time.time() - T0 < BUDGET * .5:
            q = queue.pop(0)
            if q in seen or not ok(q): continue
            seen.add(q); st, b, _ = await get(s, q, 40, True)
            if st != 200 or not isinstance(b, bytes): continue
            if b[:2] == b'\x1f\x8b':
                try: b = gzip.decompress(b)
                except Exception: continue
            x = b.decode('utf-8', 'replace'); locs = re.findall(r'<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>', x, re.S)
            if '<sitemapindex' in x[:3000]:
                queue += [l for l in locs if not re.search(r'image|video|product|tag|author|recipe', l, re.I)]
            else:
                mods = re.findall(r'<lastmod>\s*(.*?)\s*</lastmod>', x)
                for i, l in enumerate(locs): urls.setdefault(l.replace('&amp;', '&'), mods[i][:10] if len(mods) == len(locs) else '')
            await asyncio.sleep(.4)
        info['sitemap_urls'] = len(urls)
        cand = {}
        for u, mod in urls.items():
            p = norm(urlparse(u).path.replace('/', ' ')); pl = PRX.findall(p)
            if SKIP.search(u + '/') or not p: continue
            if not info['dedicated'] and not GF.search(u): continue
            if not (pl or TRAVEL.search(p)) or (RECIPE.search(p) and not pl): continue
            cand[u] = {'k': 'url', 'dom': dom, 'url': u, 'lastmod': mod, 'places': sorted(set(pl))[:6]}
        info['travel_urls'] = len(cand)
        keep = list(cand)[:1500]
        for u in listed:
            if u not in cand: cand[u] = {'k': 'url', 'dom': dom, 'url': u, 'places': []}; keep.append(u)
            cand[u]['listed'] = 1
        async def p1(u): cand[u]['pins'] = await pins(s, u)
        await asyncio.gather(*(p1(u) for u in keep))
        order = sorted(keep, key=lambda u: (-cand[u].get('listed', 0), -(cand[u].get('pins') or 0)))[:90]
        fails = 0
        for u in order:
            if time.time() - T0 > BUDGET or fails > 6: break
            if not ok(u): cand[u]['st'] = 'robots'; continue
            st, h, fin = await get(s, u, 30); cand[u]['st'] = st
            if st == 200:
                fails = 0
                try: cand[u].update(facts(h))
                except Exception as x: cand[u]['err'] = repr(x)[:80]
            else: fails += 1
            await asyncio.sleep(1.0)
        rows.extend(cand[u] for u in keep); rows.append(info)
        print(f"{int(time.time()-T0):5d}s {dom} robots={info['robots']} home={info['home']} urls={len(urls)} travel={len(keep)} ads={info['ads']}", flush=True)


async def main():
    async with aiohttp.ClientSession(headers=H, connector=aiohttp.TCPConnector(limit=80)) as s:
        async def safe(d):
            try: await site(s, d)
            except Exception as x: rows.append({'k': 'site', 'dom': d, 'err': repr(x)[:200]}); print('ERR', d, repr(x)[:200], flush=True)
        await asyncio.gather(*(safe(d) for d in doms))
    dump(rows, out); print('pin_fail', pin_fail)
asyncio.run(main())
