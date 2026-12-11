#!/usr/bin/env python3
"""Site enrichment. Modes:
  images <in.jsonl> <out.jsonl> <shard> <nshards>  — hotel photos from the hotel's own website (og:image + JSON-LD + <picture>/<img>), verified sizes
  cities <in.jsonl> <out.jsonl>                    — city photo from Wikipedia (coordinate-checked)
  translate <in.jsonl> <outdir> <done_glob>        — translate quotes with Gemini into LANGS (resumable, stops on quota)
"""
import io, unicodedata, json, math, os, re, sys, time, glob, gzip, threading, urllib.parse, urllib.robotparser
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
import requests
from PIL import Image

UA = 'GFHotelIndexBot/1.0 (+https://glutenfreehotelindex.com) python-requests'
LANGS = os.environ.get('TR_LANGS', 'en,tr,de,fr,es,it').split(',')
S = requests.Session(); S.headers.update({'User-Agent': UA, 'Accept-Language': 'en'})

# Reject logos, icons, maps, badges, flags, placeholders, avatars, SVG/GIF, tracking pixels & OTA hosts
BAD = re.compile(
    r'(?:^|[/_\-.?=&])(?:logo|logos|icon|icons|favicon|sprite|sprites|staticmap|gmap|maps?|marker|pin|'
    r'avatar|badge|badges|flag|flags|payment|award|awards|placeholder|blank|pixel|tracking|tracker|beacon|'
    r'spinner|loader|banner[-_]?ad|qr|qrcode|floorplan|1x1|spacer)(?:$|[/_\-.?=&0-9])|'
    r'(?:staticmap|favicon|sprite|placeholder|tripadvisor|booking\.com|bstatic\.com|expediacdn|maps\.googleapis\.com)',
    re.I,
)
BAD_ATTR = re.compile(
    r'\b(?:logo|icon|favicon|sprite|staticmap|map|badge|flag|placeholder|avatar|pixel|tracking|tracker|beacon|spinner|loader|award|qr|qrcode|floorplan)\b',
    re.I,
)
BAD_EXT = re.compile(r'\.(?:svg|gif|ico|bmp)(?:$|[?#])|[?&](?:fm|format)=svg\b', re.I)
OTA_HOSTS = re.compile(
    r'(?:^|\.)(?:booking\.com|expedia\.|hotels\.com|agoda\.|tripadvisor\.|airbnb\.|vrbo\.com|trivago\.|'
    r'kayak\.|priceline\.com|orbitz\.com|travelocity\.com|hostelworld\.com|findmeglutenfree\.com|yelp\.|'
    r'facebook\.com|instagram\.com|twitter\.com|x\.com|youtube\.com)$',
    re.I,
)
LD_LODGING_TYPES = {
    'hotel', 'lodgingbusiness', 'resort', 'bedandbreakfast', 'motel', 'hostel',
    'inn', 'campground', 'vacationrental', 'accommodation', 'localbusiness', 'place',
    'restaurant', 'webpage', 'imageobject',
}
ALLOWED_IMAGE_CT = {'image/jpeg', 'image/jpg', 'image/png', 'image/webp', 'image/avif'}
_ROBOTS_CACHE = {}
_ROBOTS_LOCK = threading.Lock()


def rows(p):
    op = gzip.open if p.endswith('.gz') else open
    with op(p, 'rt') as f:
        for l in f:
            if l.strip(): yield json.loads(l)


def get(url, **kw):
    return S.get(url, timeout=kw.pop('timeout', 15), allow_redirects=True, **kw)


def origin_referer(url):
    try:
        p = urllib.parse.urlparse(url or '')
        if p.scheme in ('http', 'https') and p.netloc:
            return f'{p.scheme}://{p.netloc}/'
    except Exception:
        pass
    return ''


def is_ota_host(url):
    try:
        host = (urllib.parse.urlparse(url or '').hostname or '').lower().removeprefix('www.')
        return bool(host and OTA_HOSTS.search(host))
    except Exception:
        return False


def robots_allowed(url):
    try:
        p = urllib.parse.urlparse(url or '')
        if p.scheme not in ('http', 'https') or not p.netloc:
            return False
        origin = f'{p.scheme}://{p.netloc}'
        with _ROBOTS_LOCK:
            rp = _ROBOTS_CACHE.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            try:
                resp = S.get(origin + '/robots.txt', timeout=6, allow_redirects=True)
                if resp.status_code == 200 and len(resp.text) < 500000:
                    rp.parse(resp.text.splitlines())
                elif resp.status_code in (401, 403):
                    rp.disallow_all = True
                else:
                    rp.allow_all = True
            except Exception:
                rp.allow_all = True
            with _ROBOTS_LOCK:
                _ROBOTS_CACHE[origin] = rp
        return rp.can_fetch('GFHotelIndexBot', url) and rp.can_fetch('*', url)
    except Exception:
        return True


def is_bad_image_candidate(url, alt='', cls='', elem_id=''):
    u = (url or '').strip()
    if not u:
        return True
    lo = u.lower()
    if lo.startswith(('data:', 'blob:', 'javascript:', 'cid:', 'mailto:', 'tel:')):
        return True
    if BAD_EXT.search(lo):
        return True
    if BAD.search(u):
        return True
    attr_text = ' '.join(x for x in (alt, cls, elem_id) if x)
    if attr_text and BAD_ATTR.search(attr_text):
        return True
    return False


def parse_srcset(srcset_value):
    """Parse HTML srcset / data-srcset safely (handles commas inside CDN URLs) and return
    [(url, score)] sorted highest resolution first, excluding tiny <300w candidates."""
    if not srcset_value:
        return []
    # Split candidate entries by descriptor boundary: ", <next-url>" where preceding token is descriptor or URL
    raw_entries = re.split(r',\s+(?=\S)', srcset_value.strip())
    scored = []
    for entry in raw_entries:
        parts = entry.strip().split()
        if not parts:
            continue
        url = parts[0].strip()
        if not url or url.lower().startswith('data:'):
            continue
        desc = parts[1].lower() if len(parts) > 1 else ''
        score = 500.0
        m_w = re.match(r'^(\d+)w$', desc)
        m_x = re.match(r'^(\d+(?:\.\d+)?)x$', desc)
        if m_w:
            w = int(m_w.group(1))
            if w < 300:
                continue
            score = float(w)
        elif m_x:
            x = float(m_x.group(1))
            if x <= 0:
                continue
            score = 600.0 * x
        scored.append((url, score))
    scored.sort(key=lambda item: -item[1])
    return scored


def _pick_best_srcset(srcset_value, alt='', cls='', elem_id=''):
    for url, _ in parse_srcset(srcset_value):
        if not is_bad_image_candidate(url, alt=alt, cls=cls, elem_id=elem_id):
            return url
    return ''


def _jsonld_type_names(node):
    t = node.get('@type')
    if isinstance(t, str):
        return {t.split('/')[-1].lower()}
    if isinstance(t, list):
        return {str(x).split('/')[-1].lower() for x in t if isinstance(x, str)}
    return set()


def _extract_ld_image_values(val, out):
    if isinstance(val, str):
        out.append(val)
    elif isinstance(val, list):
        for item in val:
            _extract_ld_image_values(item, out)
    elif isinstance(val, dict):
        # Reject tiny ImageObjects when dimensions are explicitly tiny
        try:
            w = int(str(val.get('width', '') or 0).replace('px', '').strip() or 0)
            h = int(str(val.get('height', '') or 0).replace('px', '').strip() or 0)
            if (w and w < 300) or (h and h < 200):
                return
        except Exception:
            pass
        for k in ('url', 'contentUrl', '@id'):
            u = val.get(k)
            if isinstance(u, str) and (u.startswith('http') or u.startswith('/')):
                out.append(u)
        if 'image' in val:
            _extract_ld_image_values(val['image'], out)


def extract_jsonld_images(raw_json):
    """Extract candidate image URLs from JSON-LD objects, arrays, and nested @graph lists."""
    out = []
    try:
        data = json.loads(raw_json)
    except Exception:
        return out

    def walk(node, inside_relevant=False):
        if isinstance(node, list):
            for el in node:
                walk(el, inside_relevant=inside_relevant)
            return
        if not isinstance(node, dict):
            return
        types = _jsonld_type_names(node)
        relevant = inside_relevant or not types or bool(types & LD_LODGING_TYPES)
        if '@graph' in node:
            walk(node['@graph'], inside_relevant=False)
        if 'imageobject' in types:
            _extract_ld_image_values(node, out)
        elif relevant:
            for k in ('image', 'images', 'photo', 'photos', 'primaryImageOfPage'):
                if k in node:
                    _extract_ld_image_values(node[k], out)
        for k in ('mainEntity', 'mainEntityOfPage', 'subjectOf', 'containsPlace', 'about', 'itemListElement'):
            if k in node:
                walk(node[k], inside_relevant=relevant)

    walk(data, inside_relevant=False)
    return out


class _HotelImageHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta_urls = []
        self.jsonld_urls = []
        self.picture_urls = []
        self.img_urls = []
        self._in_jsonld = False
        self._jsonld_buf = []
        self._in_picture = False
        self._pic_sources = []
        self._pic_img = None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        a = {k.lower(): (v or '') for k, v in attrs if k}
        if t == 'meta':
            prop = (a.get('property') or a.get('name') or '').lower().strip()
            if prop in ('og:image', 'og:image:secure_url', 'og:image:url', 'twitter:image', 'twitter:image:src'):
                c = a.get('content', '').strip()
                if c:
                    self.meta_urls.append(c)
        elif t == 'link':
            rel = {x.lower() for x in a.get('rel', '').split()}
            if 'image_src' in rel:
                h = a.get('href', '').strip()
                if h:
                    self.meta_urls.append(h)
        elif t == 'script':
            st = a.get('type', '').lower()
            if 'ld+json' in st:
                self._in_jsonld = True
                self._jsonld_buf = []
        elif t == 'picture':
            self._in_picture = True
            self._pic_sources = []
            self._pic_img = None
        elif t == 'source' and self._in_picture:
            stype = a.get('type', '').lower()
            if 'svg' not in stype and 'gif' not in stype:
                ss = a.get('data-srcset') or a.get('srcset') or ''
                if ss:
                    self._pic_sources.append((ss, a))
        elif t == 'img':
            if self._in_picture:
                self._pic_img = a
            else:
                u = self._extract_from_img_attrs(a)
                if u:
                    self.img_urls.append(u)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == 'script' and self._in_jsonld:
            self._in_jsonld = False
            raw = ''.join(self._jsonld_buf).strip()
            self._jsonld_buf = []
            if raw:
                self.jsonld_urls.extend(extract_jsonld_images(raw))
        elif t == 'picture' and self._in_picture:
            self._in_picture = False
            img_a = self._pic_img or {}
            alt = img_a.get('alt', '')
            cls = img_a.get('class', '')
            elem_id = img_a.get('id', '')
            # Reject whole <picture> if fallback <img> is explicitly a logo/icon/map/pixel
            if not self._is_tiny_or_bad_img_attrs(img_a, allow_srcset=bool(self._pic_sources)):
                for ss, sa in self._pic_sources:
                    best = _pick_best_srcset(ss, alt=alt, cls=cls or sa.get('class', ''), elem_id=elem_id)
                    if best:
                        self.picture_urls.append(best)
                u = self._extract_from_img_attrs(img_a)
                if u:
                    self.picture_urls.append(u)
            self._pic_sources = []
            self._pic_img = None

    def handle_data(self, data):
        if self._in_jsonld:
            self._jsonld_buf.append(data)

    @staticmethod
    def _parse_dim(v):
        m = re.match(r'^\s*(\d+)', str(v or ''))
        return int(m.group(1)) if m else 0

    def _is_tiny_or_bad_img_attrs(self, a, allow_srcset=False):
        alt = a.get('alt', '')
        cls = a.get('class', '')
        elem_id = a.get('id', '')
        if BAD_ATTR.search(' '.join(x for x in (alt, cls, elem_id) if x)):
            return True
        w = self._parse_dim(a.get('width'))
        h = self._parse_dim(a.get('height'))
        has_ss = allow_srcset or bool(a.get('data-srcset') or a.get('srcset'))
        if not has_ss and ((w and w < 150) or (h and h < 100)):
            return True
        if (w and w <= 16) or (h and h <= 16):  # always reject 1x1 / 16x16 tracking pixels & favicons
            return True
        return False

    def _extract_from_img_attrs(self, a):
        if self._is_tiny_or_bad_img_attrs(a):
            return ''
        alt = a.get('alt', '')
        cls = a.get('class', '')
        elem_id = a.get('id', '')
        ss = a.get('data-srcset') or a.get('srcset') or ''
        if ss:
            best = _pick_best_srcset(ss, alt=alt, cls=cls, elem_id=elem_id)
            if best:
                return best
        for k in ('data-src', 'data-lazy-src', 'data-original', 'src'):
            v = (a.get(k) or '').strip()
            if v and not is_bad_image_candidate(v, alt=alt, cls=cls, elem_id=elem_id):
                return v
        return ''


def img_size(url, referer=None):
    try:
        if is_bad_image_candidate(url) or is_ota_host(url):
            return None
        ref = referer if referer is not None else origin_referer(url)
        headers = {'Referer': ref} if ref else {}
        r = S.get(url, timeout=12, stream=True, headers=headers)
        if r.status_code != 200:
            r.close()
            return None
        ct = r.headers.get('content-type', '').lower().split(';')[0].strip()
        if ct not in ALLOWED_IMAGE_CT and (not ct.startswith('image/') or 'svg' in ct or 'gif' in ct or 'icon' in ct):
            r.close()
            return None
        buf = b''
        for ch in r.iter_content(32768):
            buf += ch
            if len(buf) > 400000:
                break
            try:
                im = Image.open(io.BytesIO(buf))
                w, h = im.size
                if w and h:
                    r.close()
                    return w, h
            except Exception:
                pass
        r.close()
    except Exception:
        return None
    return None


def candidates(html, base):
    parser = _HotelImageHTMLParser()
    try:
        parser.feed(html or '')
        parser.close()
    except Exception:
        pass
    out = []
    out.extend(parser.meta_urls)
    out.extend(parser.jsonld_urls)
    out.extend(parser.picture_urls)
    out.extend(parser.img_urls)
    for m in re.finditer(r'background(?:-image)?\s*:\s*url\(["\']?([^"\')]+\.(?:jpe?g|webp|png|avif)[^"\')]*)', html or '', re.I):
        out.append(m.group(1))
    seen, res = set(), []
    for u in out:
        raw_u = (u or '').strip().replace('&amp;', '&')
        if not raw_u or raw_u.lower().startswith(('data:', 'blob:', 'javascript:')):
            continue
        joined = urllib.parse.urljoin(base, raw_u)
        if not joined.startswith(('http://', 'https://')):
            continue
        if is_bad_image_candidate(joined) or is_ota_host(joined) or joined in seen:
            continue
        seen.add(joined)
        res.append(joined)
    return res[:25]


def hotel_images(r):
    try:
        return _hotel_images(r)
    except Exception as ex:
        return {'id': r['id'], 'img': [], 'err': str(ex)[:100]}


def _hotel_images(r):
    found, tried = [], 0
    for page in [r.get('website'), r.get('evidence_url')]:
        if not page or len(found) >= 5:
            continue
        if is_ota_host(page) or not robots_allowed(page):
            continue
        try:
            resp = get(page)
            if resp.status_code != 200 or 'html' not in resp.headers.get('content-type', '').lower():
                continue
            html = resp.text[:1500000]
        except Exception:
            continue
        ref = origin_referer(resp.url) or origin_referer(page)
        for u in candidates(html, resp.url):
            if len(found) >= 5 or tried >= 14:
                break
            if any(u == f[0] for f in found):
                continue
            tried += 1
            sz = img_size(u, referer=ref)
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
