#!/usr/bin/env python3
"""Site enrichment. Modes:
  images <in.jsonl> <out.jsonl> <shard> <nshards>  — hotel photos from the hotel's own website (og:image + large <img>), verified sizes
  cities <in.jsonl> <out.jsonl>                    — city photo from Wikipedia (coordinate-checked)
  translate <in.jsonl> <outdir> <done_glob>        — translate quotes with Gemini into LANGS (resumable, stops on quota)
"""
import io, json, math, os, re, sys, time, glob, gzip, urllib.parse
from concurrent.futures import ThreadPoolExecutor
import requests
from PIL import Image

UA = 'GFHotelBot/1.0 (+gluten-free hotel directory; photo preview of the hotel website)'
LANGS = ['en', 'tr', 'de', 'fr', 'es', 'it']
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

def city_image(c):
    tries = [c['name']] + ([f"{c['name']}, {c['admin1']}"] if c.get('admin1') else []) + [f"{c['name']}, {c['country']}"]
    for t in tries:
        try:
            j = get('https://en.wikipedia.org/api/rest_v1/page/summary/' + urllib.parse.quote(t.replace(' ', '_')), timeout=12).json()
        except Exception: continue
        co, im = j.get('coordinates'), j.get('originalimage') or j.get('thumbnail')
        if not co or not im or j.get('type') == 'disambiguation': continue
        if dist(co['lat'], co['lon'], c['lat'], c['lon']) > 40: continue
        src = im['source']
        if BAD.search(src) or src.lower().endswith('.svg'): continue
        thumb = (j.get('thumbnail') or {}).get('source', src)
        # ask for a 1280px rendition when the thumb is a scaled one
        big = re.sub(r'/(\d+)px-', '/1280px-', thumb) if '/thumb/' in thumb else src
        return {'slug': c['slug'], 'img': big, 'page': j.get('content_urls', {}).get('desktop', {}).get('page', '')}
    return {'slug': c['slug'], 'img': '', 'page': ''}

def mode_cities(inp, out):
    with open(out, 'w') as f, ThreadPoolExecutor(16) as ex:
        for res in ex.map(city_image, list(rows(inp))):
            f.write(json.dumps(res) + '\n')

MODELS = ['gemini-3.1-flash-lite', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite-preview', 'gemini-2.5-flash-lite']
PROMPT = """Translate each hotel website quote into these languages: {langs}. The quotes are about gluten-free food at hotels (for people with coeliac disease).
Keep the meaning exact, do not add or soften claims, keep it short and natural. Keep proper names. "gluten free" must stay accurate in each language (Turkish: glutensiz, German: glutenfrei, French: sans gluten, Spanish: sin gluten, Italian: senza glutine).
Also give "src": the ISO 639-1 code of the original language.
Return ONLY a JSON object mapping each id to {{"src": "..", "en": "..", "tr": "..", "de": "..", "fr": "..", "es": "..", "it": ".."}}.
Quotes:
{items}"""

def call(model, key, prompt):
    body = {'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'temperature': 0.1, 'responseMimeType': 'application/json'}}
    r = requests.post(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}', json=body, timeout=180)
    if r.status_code in (429, 403, 404, 400): return r.status_code, None
    r.raise_for_status()
    t = r.json()['candidates'][0]['content']['parts'][0]['text']
    return 200, json.loads(t[t.find('{'):t.rfind('}') + 1])

def mode_translate(inp, outdir, done_glob, batch=40, budget_min=320):
    key = os.environ['GEMINI_API_KEY']
    done = set()
    for p in glob.glob(done_glob):
        for r in rows(p): done.add(r['id'])
    todo = [r for r in rows(inp) if r.get('quote') and r['id'] not in done]
    print('to translate', len(todo), 'already', len(done), flush=True)
    os.makedirs(outdir, exist_ok=True)
    out = open(os.path.join(outdir, f'tr_{int(time.time())}.jsonl'), 'w')
    dead, strikes, t0, i, n = set(), {}, time.time(), 0, 0
    while i < len(todo) and time.time() - t0 < budget_min * 60:
        chunk = todo[i:i + batch]
        prompt = PROMPT.format(langs=', '.join(LANGS), items='\n'.join(json.dumps({'id': r['id'][:8] + str(k), 'q': r['quote'][:400]}, ensure_ascii=False) for k, r in enumerate(chunk)))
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

if __name__ == '__main__':
    m = sys.argv[1]
    if m == 'images': mode_images(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
    elif m == 'cities': mode_cities(sys.argv[2], sys.argv[3])
    elif m == 'translate': mode_translate(sys.argv[2], sys.argv[3], sys.argv[4])
