#!/usr/bin/env python3
"""Find a single real photo (not a collage / map / coat of arms) for a city from Wikimedia Commons.

Input  (jsonl): {"slug","name","admin1","country","lat","lon","page","cur"}
Output (jsonl): {"slug","img","page","lic","artist","how"}  — img is a 1280px Commons thumbnail URL.

Order: 1) photos used in the city's own Wikipedia article, 2) Commons photos geotagged within 3 km of the centre.
Only freely licensed files hosted on Commons are accepted (CC0 / PD / CC BY / CC BY-SA). No API key needed.
Usage: python pipeline/wiki_alt_images.py in.jsonl out.jsonl
"""
import json
import re
import sys
import time
import urllib.parse

import requests

S = requests.Session()
S.headers['User-Agent'] = 'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com; hello@glutenfreehotelindex.com)'

BAD = re.compile(r'montage|collage|composite|mosaic|gonfalon|coat[_ ]of|wappen|stemma|escudo|blason|flag|(^|[_\-\s])map([_\-\s.]|$)|karte|carte|mapa|locator|location|logo|seal|emblem|dimos|\.svg|'
                 r'portrait|selfie|interior|inside|detail|plaque|grave|tomb|coin|stamp|signature|diagram|chart|plan|satellite|nasa|iss0|'
                 r'bus[_ \-]|tram|train|locomotive|aircraft|airbus|boeing|car[_ \-]|truck|menu|food|dish|poster|sign[_ \-]', re.I)
GOOD = re.compile(r'skyline|panorama|view|vista|veduta|blick|ansicht|aerial|harbou?r|port|old[_ ]town|altstadt|centro|centre|center|downtown|piazza|plaza|square|'
                  r'cathedral|duomo|church|castle|beach|coast|bay|lake|river|bridge|promenade|seafront|town|city|village|street', re.I)
LIC_OK = re.compile(r'^(cc0|pd|public domain|cc[- ]by(-sa)?[- ]?[0-9.]*.*)$', re.I)


def api(host, **params):
    params.setdefault('format', 'json')
    params.setdefault('formatversion', '2')
    for k in range(4):
        try:
            r = S.get(f'https://{host}/w/api.php', params=params, timeout=20)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(3 * (k + 1)); continue
            return r.json() if r.status_code == 200 else {}
        except Exception:
            time.sleep(2)
    return {}


def strip_html(s):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', s or '')).strip()[:120]


def norm(s):
    return re.sub(r'[^a-z0-9]', '', urllib.parse.unquote(s).lower().replace('_', ''))


def infos(titles):
    out = []
    for i in range(0, len(titles), 40):
        j = api('commons.wikimedia.org', action='query', titles='|'.join(titles[i:i + 40]), prop='imageinfo',
                iiprop='url|size|mime|extmetadata', iiurlwidth=1280)
        for p in (j.get('query') or {}).get('pages') or []:
            ii = (p.get('imageinfo') or [None])[0]
            if ii:
                out.append((p.get('title', ''), ii))
        time.sleep(0.15)
    return out


def score(title, ii, city):
    fn = title.split(':', 1)[-1]
    if BAD.search(fn):
        return None
    if ii.get('mime') != 'image/jpeg':
        return None
    w, h = ii.get('width') or 0, ii.get('height') or 0
    if w < 1000 or not h or not (1.2 <= w / h <= 2.4):
        return None
    if '/wikipedia/commons/' not in (ii.get('thumburl') or ''):
        return None
    md = ii.get('extmetadata') or {}
    lic = strip_html((md.get('LicenseShortName') or {}).get('value', ''))
    if not LIC_OK.match(lic):
        return None
    sc = 0
    toks = [t for t in re.findall(r'[a-z0-9]{4,}', norm(city['name']))] or [norm(city['name'])]
    if any(t and t in norm(fn) for t in toks):
        sc += 10
    if GOOD.search(fn):
        sc += 5
    if w >= 2000:
        sc += 1
    return sc, lic, strip_html((md.get('Artist') or {}).get('value', ''))


def best(cands, city, min_score):
    top = None
    for title, ii in cands:
        r = score(title, ii, city)
        if r and r[0] >= min_score and (not top or r[0] > top[0]):
            top = (r[0], title, ii, r[1], r[2])
    return top


def from_article(city):
    m = re.match(r'https?://([a-z\-]+)\.wikipedia\.org/wiki/(.+)$', city.get('page') or '')
    if not m:
        return None
    host, title = m.group(1) + '.wikipedia.org', urllib.parse.unquote(m.group(2))
    j = api(host, action='query', titles=title, prop='images', imlimit=60, redirects=1)
    pages = (j.get('query') or {}).get('pages') or []
    files = [im['title'] for p in pages for im in (p.get('images') or [])]
    # file titles may carry a local namespace name; Commons understands "File:"
    files = ['File:' + f.split(':', 1)[-1] for f in files]
    return best(infos(files), city, 0) if files else None


def from_geo(city):
    if city.get('lat') is None or city.get('lon') is None:
        return None
    j = api('commons.wikimedia.org', action='query', list='geosearch', gscoord=f"{city['lat']}|{city['lon']}",
            gsradius=3000, gsnamespace=6, gslimit=60)
    files = [g['title'] for g in (j.get('query') or {}).get('geosearch') or []]
    return best(infos(files), city, 5) if files else None


def main(inp, out):
    rows = [json.loads(l) for l in open(inp, encoding='utf-8') if l.strip()]
    t0 = time.time()
    with open(out, 'w', encoding='utf-8') as f:
        for i, c in enumerate(rows):
            res, how = None, ''
            try:
                res, how = from_article(c), 'article'
                if not res:
                    res, how = from_geo(c), 'geo'
            except Exception as ex:
                print('err', c.get('slug'), ex, flush=True)
            if res:
                _, title, ii, lic, artist = res
                f.write(json.dumps({'slug': c['slug'], 'img': ii['thumburl'], 'page': ii.get('descriptionurl', ''),
                                    'lic': lic, 'artist': artist, 'how': how}, ensure_ascii=False) + '\n')
            else:
                f.write(json.dumps({'slug': c['slug'], 'img': ''}) + '\n')
            if i % 50 == 0:
                print(i, len(rows), round(time.time() - t0), flush=True)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
