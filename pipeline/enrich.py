#!/usr/bin/env python3
"""Site enrichment. Modes:
  images <in.jsonl> <out.jsonl> <shard> <nshards>  — hotel photos from the hotel's own website (og:image + large <img>), verified sizes
  cities <in.jsonl> <out.jsonl>                    — city photo from Wikipedia (coordinate-checked)
  translate <in.jsonl> <outdir> <done_glob>        — translate quotes with Gemini into LANGS (resumable, stops on quota)
"""
import io, unicodedata, json, math, os, re, sys, time, glob, gzip, urllib.parse
from concurrent.futures import ThreadPoolExecutor
import requests
from PIL import Image

UA = 'GFHotelBot/1.0 (+https://gfhotel.byemreerdogan.workers.dev/about) python-requests'
LANGS = os.environ.get('TR_LANGS', 'en,tr,de,fr,es,it').split(',')
S = requests.Session(); S.headers.update({'User-Agent': UA, 'Accept-Language': 'en'})
BAD = re.compile(r'logo|icon|favicon|sprite|avatar|badge|flag|payment|tripadvisor|booking\.com|award|placeholder|blank|pixel|spinner|loader|svg|gif|map|marker|banner-ad|qr', re.I)

def rows(p):
    op = gzip.open if p.endswith('.gz') else open
    with op(p, 'rt') as f:
        for l in f:
            if l.strip(): yield json.loads(l)

def get(url, **kw):
    return S.get(url, timeout=kw.pop('timeout', 15), allow_redirects=True, **kw)

def img_size(url):
    try:
        r = S.get(url, timeout=12, stream=True, headers={'Referer': ''})
        if r.status_code != 200 or 'image' not in r.headers.get('content-type', ''): return None
        buf = b''
        for ch in r.iter_content(32768):
            buf += ch
            if len(buf) > 400000: break
            try:
                im = Image.open(io.BytesIO(buf)); w, h = im.size
                if w and h: r.close(); return w, h
            except Exception: pass
        r.close()
    except Exception: return None
    return None

def candidates(html, base):
    out = []
    for pat in [r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["\'][^>]*content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)["\']',
                r'<link[^>]+rel=["\']image_src["\'][^>]*href=["\']([^"\']+)']:
        out += re.findall(pat, html, re.I)
    for m in re.finditer(r'"image"\s*:\s*(\[[^\]]*\]|"[^"]+")', html):
        out += re.findall(r'"(https?:[^"]+?\.(?:jpe?g|webp|png)[^"]*)"', m.group(1).replace('\\/', '/'), re.I)
    for m in re.finditer(r'<img\b[^>]*>', html, re.I):
        t = m.group(0)
        src = re.search(r'\b(?:data-src|data-lazy-src|src)=["\']([^"\']+\.(?:jpe?g|webp|png)(?:\?[^"\']*)?)["\']', t, re.I)
        ss = re.search(r'\b(?:data-srcset|srcset)=["\']([^"\']+)["\']', t, re.I)
        if ss:
            parts = [p.strip().split(' ') for p in ss.group(1).split(',') if p.strip()]
            best = max(parts, key=lambda p: int(re.sub(r'\D', '', p[1]) or 0) if len(p) > 1 else 0)
            out.append(best[0])
        elif src: out.append(src.group(1))
    for m in re.finditer(r'background(?:-image)?\s*:\s*url\(["\']?([^"\')]+\.(?:jpe?g|webp)[^"\')]*)', html, re.I):
        out.append(m.group(1))
    seen, res = set(), []
    for u in out:
        u = urllib.parse.urljoin(base, u.strip().replace('&amp;', '&'))
        if not u.startswith('http') or BAD.search(u.split('?')[0]) or u in seen: continue
        seen.add(u); res.append(u)
    return res[:25]

def hotel_images(r):
    try:
        return _hotel_images(r)
    except Exception as ex:
        return {'id': r['id'], 'img': [], 'err': str(ex)[:100]}

def _hotel_images(r):
    found, tried = [], 0
    for page in [r.get('website'), r.get('evidence_url')]:
        if not page or len(found) >= 5: continue
        try:
            resp = get(page)
            if resp.status_code != 200 or 'html' not in resp.headers.get('content-type', ''): continue
            html = resp.text[:1500000]
        except Exception: continue
        for u in candidates(html, resp.url):
            if len(found) >= 5 or tried >= 14: break
            if any(u == f[0] for f in found): continue
            tried += 1
            sz = img_size(u)
            if sz and sz[0] >= 480 and sz[1] >= 300 and 0.6 <= sz[0] / sz[1] <= 2.6:
                found.append([u, sz[0], sz[1]])
    return {'id': r['id'], 'img': found}

def mode_images(inp, out, shard, nshards):
    todo = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    t0 = time.time()
    with open(out, 'w') as f, ThreadPoolExecutor(48) as ex:
        for i, res in enumerate(ex.map(hotel_images, todo)):
            f.write(json.dumps(res) + '\n')
            if i % 500 == 0: print(i, len(todo), round(time.time() - t0), flush=True)

def dist(a, b, c, d):
    p = math.pi / 180
    x = 0.5 - math.cos((c - a) * p) / 2 + math.cos(a * p) * math.cos(c * p) * (1 - math.cos((d - b) * p)) / 2
    return 12742 * math.asin(math.sqrt(x))

def wget(url, params=None):
    for k in range(4):
        try:
            r = S.get(url, params=params, timeout=15)
            if r.status_code == 429 or r.status_code >= 500: time.sleep(3 * (k + 1)); continue
            return r.json() if r.status_code == 200 else None
        except Exception: time.sleep(2)
    return None

def bigthumb(src):
    return re.sub(r'/(\d+)px-', '/1280px-', src) if '/thumb/' in src else src

def city_image(c):
    nm = c['name']
    tries = [nm] + ([f"{nm}, {c['admin1']}"] if c.get('admin1') else []) + [f"{nm}, {c['country']}"]
    for t in tries:
        j = wget('https://en.wikipedia.org/api/rest_v1/page/summary/' + urllib.parse.quote(t.replace(' ', '_')))
        if not j: continue
        co, im, orig = j.get('coordinates'), j.get('thumbnail'), j.get('originalimage') or {}
        if not co or not (im or orig) or j.get('type') == 'disambiguation': continue
        if dist(co['lat'], co['lon'], c['lat'], c['lon']) > 40: continue
        src = (orig if orig.get('width', 9999) <= 1600 or not im else im)['source']
        if BAD.search(src.split('/')[-1]) or '.svg' in src.lower(): continue
        if src != orig.get('source') and orig.get('width', 0) > 1280: src = bigthumb(src)
        return {'slug': c['slug'], 'img': src, 'page': j.get('content_urls', {}).get('desktop', {}).get('page', '')}
    j = wget('https://en.wikipedia.org/w/api.php', {'action': 'query', 'format': 'json', 'generator': 'geosearch', 'ggscoord': f"{c['lat']}|{c['lon']}", 'ggsradius': 10000, 'ggslimit': 20, 'prop': 'pageimages|info', 'pithumbsize': 1280, 'inprop': 'url'})
    key = re.sub(r'[^a-z]', '', nm.lower())
    for p in ((j or {}).get('query', {}).get('pages', {}) or {}).values():
        title = re.split(r'[,(]', p.get('title', ''))[0]
        if re.sub(r'[^a-z]', '', title.lower()) == key and p.get('thumbnail'):
            src = p['thumbnail']['source']
            if BAD.search(src.split('/')[-1]) or '.svg' in src.lower(): continue
            return {'slug': c['slug'], 'img': src, 'page': p.get('fullurl', '')}
    return {'slug': c['slug'], 'img': '', 'page': ''}

def mode_cities(inp, out):
    with open(out, 'w') as f, ThreadPoolExecutor(6) as ex:
        for res in ex.map(city_image, list(rows(inp))):
            f.write(json.dumps(res) + '\n')

MODELS = ['gemini-3.1-flash-lite', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite-preview', 'gemini-2.5-flash-lite']
PROMPT = """Translate each hotel website quote into these languages: {langs}. The quotes are about gluten-free food at hotels (for people with coeliac disease).
Keep the meaning exact, do not add or soften claims, keep it short and natural. Keep proper names. "gluten free" must stay accurate in each language (e.g. Turkish: glutensiz, German: glutenfrei, French: sans gluten, Spanish: sin gluten, Italian: senza glutine, Dutch: glutenvrij, Portuguese: sem glúten, Polish: bezglutenowy, Swedish: glutenfri). Arabic, Japanese, Chinese (Simplified), Russian must be natural native text.
Also give "src": the ISO 639-1 code of the original language.
Return ONLY a JSON object mapping each id to an object with "src" plus one key per language code listed above.
Quotes:
{items}"""

def call(model, key, prompt):
    body = {'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'temperature': 0.1, 'responseMimeType': 'application/json'}}
    r = requests.post(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}', json=body, timeout=180)
    if r.status_code in (429, 403, 404, 400): return r.status_code, None
    r.raise_for_status()
    t = r.json()['candidates'][0]['content']['parts'][0]['text']
    return 200, json.loads(t[t.find('{'):t.rfind('}') + 1])

def mode_translate(inp, outdir, done_glob, batch=int(os.environ.get('TR_BATCH', 40)), budget_min=320):
    key = os.environ['GEMINI_API_KEY']
    done = set()
    for p in glob.glob(done_glob):
        for r in rows(p): done.add(r['id'])
    todo = [r for r in rows(inp) if r.get('quote') and r['id'] not in done]
    print('to translate', len(todo), 'already', len(done), flush=True)
    os.makedirs(outdir, exist_ok=True)
    out = open(os.path.join(outdir, f"{os.environ.get('TR_PREFIX', 'tr')}_{int(time.time())}.jsonl"), 'w')
    dead, strikes, t0, i, n = set(), {}, time.time(), 0, 0
    while i < len(todo) and time.time() - t0 < budget_min * 60:
        chunk = todo[i:i + batch]
        prompt = PROMPT.format(langs=', '.join(LANGS), items='\n'.join(json.dumps({'id': r['id'][:8] + str(k), 'q': r['quote'][:500]}, ensure_ascii=False) for k, r in enumerate(chunk)))
        res = None
        for m in MODELS:
            if m in dead: continue
            try:
                st, res = call(m, key, prompt)
            except Exception as ex:
                print(m, 'error', str(ex)[:120], flush=True); time.sleep(5); st = 0
            if st == 200 and res: strikes[m] = 0; break
            if st in (429, 403, 404, 400):
                strikes[m] = strikes.get(m, 0) + 1
                print(m, 'unavailable', st, strikes[m], flush=True)
                if st != 429 or strikes[m] >= 3: dead.add(m)
                else: time.sleep(30)
            res = None
        if res is None:
            if all(m in dead for m in MODELS): print('all models exhausted', flush=True); break
            continue
        for k, r in enumerate(chunk):
            v = res.get(r['id'][:8] + str(k))
            if isinstance(v, dict) and all(isinstance(v.get(l), str) and v.get(l) for l in LANGS):
                out.write(json.dumps({'id': r['id'], **{l: v[l] for l in LANGS}, 'src': v.get('src', '')}, ensure_ascii=False) + '\n'); n += 1
        out.flush(); i += batch
        time.sleep(4.5)
    print('translated', n, 'remaining', len(todo) - i, flush=True)


# ---------- booking links: resolve Stay22 redirects once, keep only hotel pages ----------
GENERIC = set('hotel hotels hôtel hotell albergo hostal hostel resort spa the and und et la le les el il di de du des da do b bb b&b inn suites suite apartments apartment aparthotel guesthouse guest house pension gasthof gasthaus pensione residence residenza villa casa camping lodge motel boutique city centre center by a an'.split())
def toks(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return [t for t in re.split(r'[^a-z0-9]+', s) if len(t) > 1]

def resolve(u):
    for _ in range(6):
        try:
            r = S.get(u, allow_redirects=False, timeout=15)
        except Exception:
            return ''
        loc = r.headers.get('location')
        if r.status_code == 429: time.sleep(5); continue
        if not loc: return u if 'stay22' not in u else ''
        u = urllib.parse.urljoin(u, loc)
        if 'stay22.com' not in urllib.parse.urlparse(u).netloc: return u
    return ''

def links_for(r):
    try:
        name, city, country = r['name'], r.get('city') or '', r.get('country') or ''
        addr = ', '.join(x for x in [r.get('address'), city, country] if x)
        q = f"hotelname={urllib.parse.quote(name)}&address={urllib.parse.quote(addr)}&aid=demo_affiliate_id"
        out = {'id': r['id']}
        nt = set(toks(name)) - GENERIC - set(toks(city)) - set(toks(country))
        b = resolve('https://www.stay22.com/allez/booking?' + q)
        m = re.search(r'booking\.com/hotel/([a-z]{2})/([^./?]+)\.', b)
        if m:
            st = set(toks(m.group(2))) - GENERIC
            ok = bool(nt & st) or (not nt and bool(set(toks(name)) & st))
            out['b'] = f'https://www.booking.com/hotel/{m.group(1)}/{m.group(2)}.html' if ok else ''
            out['bmis'] = 0 if ok else 1
        else:
            m2 = re.search(r'dest_id=(-?\d+)&dest_type=hotel', b)
            out['bid'] = m2.group(1) if m2 else ''
        if out.get('bmis'): return out
        e = urllib.parse.unquote(resolve('https://www.stay22.com/allez/expedia?' + q))
        m = re.search(r'expedia\.com/(?:[^?]*?)(h\d+)\.Hotel-Information', e)
        out['e'] = m.group(1) if m else ''
        h = urllib.parse.unquote(resolve('https://www.stay22.com/allez/hotelscom?' + q))
        m = re.search(r'hotels\.com/(ho\d+)', h)
        out['h'] = m.group(1) if m else ''
        a = resolve('https://www.stay22.com/allez/agoda?' + q)
        m = re.search(r'[?&]hid=(\d+)', a)
        out['a'] = m.group(1) if m else ''
        return out
    except Exception as ex:
        return {'id': r['id'], 'err': str(ex)[:80]}

def mode_links(inp, out, shard, nshards):
    todo = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    t0 = time.time()
    with open(out, 'w') as f, ThreadPoolExecutor(6) as ex:
        for i, res in enumerate(ex.map(links_for, todo)):
            f.write(json.dumps(res) + '\n')
            if i % 300 == 0: print(i, len(todo), round(time.time() - t0), flush=True)

# ---------- links v2: several name/address variants, stricter + smarter name check ----------
from difflib import SequenceMatcher
def same_hotel(name, slug, city, country, website):
    ct = set(toks(city)) | set(toks(country))
    nt = set(toks(name)) - GENERIC - ct
    st = set(toks(slug)) - GENERIC
    if not st: return False
    if nt & st: return True
    for a in nt:
        for b in st:
            if len(a) > 3 and len(b) > 3 and SequenceMatcher(None, a, b).ratio() >= 0.86: return True
    dom = re.sub(r'^www\.', '', urllib.parse.urlparse(website or '').netloc).split('.')[0]
    dt = set(toks(dom.replace('-', ' '))) - GENERIC - ct
    if dt and (dt & st or any(len(x) > 4 and x in dom for x in st)): return True
    if not nt: return st <= (set(toks(name)) | ct | GENERIC)
    return False

def links2_for(r):
    try:
        name, city, country = r['name'], r.get('city') or '', r.get('country') or ''
        full = ', '.join(x for x in [r.get('address'), city, country] if x)
        cc = ', '.join(x for x in [city, country] if x)
        vars_ = [f"hotelname={urllib.parse.quote(name)}&address={urllib.parse.quote(full)}", f"hotelname={urllib.parse.quote(name)}&address={urllib.parse.quote(cc)}"]
        if country: vars_.append(f"hotelname={urllib.parse.quote(name)}&address={urllib.parse.quote(country)}")
        out = {'id': r['id']}
        for vi, v in enumerate(vars_):
            b = resolve('https://www.stay22.com/allez/booking?' + v + '&aid=demo_affiliate_id')
            m = re.search(r'booking\.com/hotel/([a-z]{2})/([^./?]+)\.', b)
            if m and same_hotel(name, m.group(2), city, country, r.get('website')):
                out['b'] = f'https://www.booking.com/hotel/{m.group(1)}/{m.group(2)}.html'; break
            if not out.get('bid'):
                m2 = re.search(r'dest_id=(-?\d+)&dest_type=hotel', b)
                if m2 and vi == 0: out['bid'] = m2.group(1)
        for key, prov, pat in [('e', 'expedia', r'expedia\.com/(?:[^?]*?)(h\d+)\.Hotel-Information'), ('h', 'hotelscom', r'hotels\.com/(ho\d+)'), ('a', 'agoda', r'[?&]hid=(\d+)')]:
            for vi, v in enumerate(vars_[:2]):
                u = resolve(f'https://www.stay22.com/allez/{prov}?' + v + '&aid=demo_affiliate_id')
                m = re.search(pat, urllib.parse.unquote(u))
                if m: out[key] = m.group(1); out[key + 'v'] = vi; break
        return out
    except Exception as ex:
        return {'id': r['id'], 'err': str(ex)[:80]}

def mode_links2(inp, out, shard, nshards):
    todo = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    t0 = time.time()
    with open(out, 'w') as f, ThreadPoolExecutor(6) as ex:
        for i, res in enumerate(ex.map(links2_for, todo)):
            f.write(json.dumps(res) + '\n')
            if i % 300 == 0: print(i, len(todo), round(time.time() - t0), flush=True)

if __name__ == '__main__':
    m = sys.argv[1]
    if m == 'images': mode_images(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
    elif m == 'cities': mode_cities(sys.argv[2], sys.argv[3])
    elif m == 'links2': mode_links2(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
    elif m == 'links': mode_links(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
    elif m == 'translate': mode_translate(sys.argv[2], sys.argv[3], sys.argv[4])
