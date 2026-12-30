"""Internet Archive lookups for hotel pages: is a known page still served (live), and name search for unknown ones (find).

One request at a time per runner, pause between requests, back off on 429. Raw findings only; the decision is made elsewhere.
"""
import json, math, random, re, sys, time, urllib.parse as U
import requests

S = requests.Session()
S.headers['User-Agent'] = 'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)'
GAP = 1.0
CNT = {'req': 0, '429': 0, 'err': 0}
GEN = set('hotel hotels the a an and of la le les el los il lo di de del della des du der die das am im zum b bb bed breakfast guest house inn resort spa apartments lodge hostel villa pension agriturismo camping hostal suites restaurant ristorante gasthof gasthaus albergo garni amp by'.split())


def get(url):
    for i in range(5):
        time.sleep(GAP + random.random() * .4)
        CNT['req'] += 1
        try:
            r = S.get(url, timeout=60)
        except Exception:
            CNT['err'] += 1; time.sleep(10 * (i + 1)); continue
        if r.status_code == 429 or r.status_code >= 500:
            CNT['429'] += 1; time.sleep(30 * (i + 1)); continue
        return r
    return None


def cdx(prefix, **kw):
    q = {'url': 'booking.com/hotel/' + prefix, 'matchType': 'prefix', 'fl': 'original,timestamp,statuscode', **kw}
    r = get('https://web.archive.org/cdx/search/cdx?' + U.urlencode(q))
    return None if r is None or r.status_code != 200 else [x.split(' ') for x in r.text.split('\n') if x.count(' ') == 2]


def km(a, b, c, d):
    p = math.pi / 180
    h = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1, h)))


def page(url, ts):
    r = get(f'https://web.archive.org/web/{ts}id_/{url}')
    if r is None or r.status_code != 200: return None
    x = r.text
    m = re.search(r'data-atlas-latlng="(-?[\d.]+),(-?[\d.]+)"', x) or re.search(r'latitude"?\s*[:=]\s*[\'"]?(-?\d+\.\d+)[\s\S]{0,160}?longitude"?\s*[:=]\s*[\'"]?(-?\d+\.\d+)', x)
    t = re.search(r'<title[^>]*>([\s\S]*?)</title>', x)
    a = re.search(r'hp_address_subtitle[^>]*>([\s\S]*?)</', x) or re.search(r'"streetAddress"\s*:\s*"([^"]+)', x)
    return {'la': float(m[1]) if m else None, 'lo': float(m[2]) if m else None, 't': (t[1].strip()[:140] if t else ''), 'a': (a[1].strip()[:160] if a else '')}


def live(j):
    rows = cdx(j['k'] + '.', **{'from': '2020', 'limit': '400'})
    if rows is None: return {'st': 'err'}
    ok = max((t for _, t, s in rows if s == '200'), default=''); mv = max((t for _, t, s in rows if s[:1] in '345'), default='')
    return {'ok': ok, 'mv': mv, 'n': len(rows)}


def find(j):
    c = {}
    for p in j['p']:
        rows = cdx(j['cc'] + '/' + p, collapse='urlkey', limit='600', filter='statuscode:200')
        if rows is None: return {'st': 'err'}
        for u, t, _ in rows:
            m = re.search(r'/hotel/([a-z]{2}/[^./?]+)(\.[a-z-]+)?\.html$', u.split('?')[0])
            if m and (m[1] not in c or t > c[m[1]][1]): c[m[1]] = (u.split('?')[0], t)
    nt, ct = set(j['nt']), set(j['ct'])
    def extra(s): return len([w for w in re.findall('[a-z0-9]+', s.split('/', 1)[1]) if w not in GEN and w not in nt and w not in ct])
    L = sorted(c, key=lambda s: (extra(s), len(s)))[:6]
    out = []
    for s in L:
        if extra(s) > 2 and out: break
        v = page(*c[s])
        if not v: continue
        d = km(j['la'], j['lo'], v['la'], v['lo']) if v['la'] is not None else None
        out.append({'s': s, 'ts': c[s][1], 'x': extra(s), 'd': d, 't': v['t'], 'a': v['a']})
        if d is not None and d < .3 and extra(s) == 0: break
    return {'n': len(c), 'c': out}


def main(inp, out, shard, n):
    J = [json.loads(x) for i, x in enumerate(open(inp)) if i % n == shard]
    t0 = time.time()
    with open(out, 'w') as f:
        for i, j in enumerate(J):
            if time.time() - t0 > 5400: print('sure doldu', i, len(J)); break
            try: r = (live if j['t'] == 'live' else find)(j)
            except Exception as ex: r = {'st': 'err', 'ex': type(ex).__name__}
            f.write(json.dumps({'id': j['id'], 't': j['t'], 'k': j.get('k') if j['t'] == 'live' else None, **r}) + '\n'); f.flush()
            if i % 20 == 0: print(i, len(J), round(time.time() - t0), CNT, flush=True)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
