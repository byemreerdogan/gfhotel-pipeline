"""Fotoğrafı olmayan şehirler için konuma göre serbest lisanslı fotoğraf bulur.

1) Wikimedia Commons geosearch: şehrin koordinatına 10 km (bulunmazsa 25 km) içindeki fotoğraflar.
   Yalnızca ticari kullanıma uygun lisanslar: CC0, Public domain, CC BY, CC BY-SA. JPEG, yatay, >= 1000 px.
   Başlığında harita/logo/bayrak/arma/tabela/plan/belge geçenler elenir.
2) Gemini Vision her şehir için en fazla 5 adaydan birini seçer (dış mekân; kasaba, manzara, mimari, sahil, doğa).
   Harita, logo, tabela, yazı, iç mekân, yakın plan insan/kalabalık, araç, yemek, hayvan reddedilir; uygun yoksa -1.
Çıktı: slug, img (1280px Commons thumb), file (Commons dosya sayfası), license, artist, dist_m.
"""
import base64, json, gzip, os, re, sys, time
import requests

UA = 'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com; hello@glutenfreehotelindex.com)'
S = requests.Session(); S.headers['User-Agent'] = UA
API = 'https://commons.wikimedia.org/w/api.php'
OK_LIC = re.compile(r'^(cc0|public domain|pd|cc by(-sa)?( \d\.\d)?( [a-z]{2,})?)', re.I)
BAD_TITLE = re.compile(r'map|karte|carte|mapa|plan\b|plano|logo|flag|bandiera|bandera|flagge|coat of arms|wappen|stemma|escudo|blason|sign\b|schild|cartel|diagram|chart|scan|document|letter|stamp|coin|poster|grave|tomb|interior|innen|indoor|menu|ticket|screenshot|aerial view of map|locator|svg|portrait|selfie', re.I)
GEM = 'https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={k}'
MODELS = [os.environ.get('M1', 'gemini-3.1-flash-lite'), os.environ.get('M2', 'gemini-3.5-flash-lite')]


def get(params, tries=4):
    for i in range(tries):
        try:
            r = S.get(API, params=params, timeout=30)
            if r.status_code == 429 or r.status_code >= 500: time.sleep(3 + 3 * i); continue
            return r.json()
        except Exception:
            time.sleep(2)
    return {}


def candidates(c, radius):
    j = get({'action': 'query', 'format': 'json', 'generator': 'geosearch', 'ggscoord': f"{c['lat']}|{c['lon']}",
             'ggsradius': radius, 'ggslimit': 40, 'ggsnamespace': 6, 'prop': 'imageinfo|coordinates',
             'iiprop': 'url|size|mime|extmetadata', 'iiurlwidth': 1280, 'colimit': 'max'})
    out = []
    for p in (j.get('query', {}).get('pages', {}) or {}).values():
        t = p.get('title', '')
        ii = (p.get('imageinfo') or [{}])[0]
        if ii.get('mime') != 'image/jpeg' or BAD_TITLE.search(t): continue
        w, h = ii.get('width', 0), ii.get('height', 0)
        if w < 1000 or not h or not (1.15 <= w / h <= 2.4): continue
        md = ii.get('extmetadata', {})
        lic = re.sub('<[^>]+>', '', (md.get('LicenseShortName', {}) or {}).get('value', '')).strip()
        if not OK_LIC.match(lic) or re.search(r'\bnc\b|nd\b', lic, re.I): continue
        artist = re.sub('<[^>]+>', '', (md.get('Artist', {}) or {}).get('value', '')).strip()[:120]
        co = (p.get('coordinates') or [{}])[0]
        dist = co.get('dist') if isinstance(co.get('dist'), (int, float)) else None
        thumb = (ii.get('thumburl') or '').split('?')[0]
        if '/commons/thumb/' not in thumb: continue
        name_hit = any(x in t.lower() for x in re.findall(r'\w{4,}', c['name'].lower()))
        out.append({'title': t, 'img': thumb, 'file': ii.get('descriptionurl', ''), 'license': lic, 'artist': artist,
                    'dist_m': dist, 'w': w, 'score': (1 if name_hit else 0, -(dist or radius))})
    out.sort(key=lambda x: x['score'], reverse=True)
    return out[:5]


def thumb_bytes(u):
    u = re.sub(r'/(\d+)px-', '/500px-', u)
    try:
        r = S.get(u, timeout=30)
        if r.ok and r.headers.get('content-type', '').startswith('image/'): return r.content
    except Exception:
        pass
    return None


PROMPT = """You pick a cover photo for a small town's page on a travel website. Town: {town}.
You get up to 5 photos taken within a few km of the town (numbered from 0). Choose the ONE best photo that shows
the town, its streets, buildings, church, harbour, beach, countryside or landscape OUTDOORS, in daylight, sharp and pleasant.
Reject: maps, logos, signs, text, documents, plaques, interiors, close-up people or crowds as the main subject, cars/trains/planes
as the main subject, food, animals close-up, construction sites, industrial, cemeteries, dark/blurry photos, collages.
Return JSON {{"pick": <index or -1 if none is suitable>, "why": "<5 words>"}}."""


def vision(c, cands, key):
    parts = [{'text': PROMPT.format(town=f"{c['name']}, {c['country']}")}]
    keep = []
    for i, x in enumerate(cands):
        b = thumb_bytes(x['img'])
        if not b: continue
        parts.append({'text': f'Photo {len(keep)}:'})
        parts.append({'inline_data': {'mime_type': 'image/jpeg', 'data': base64.b64encode(b).decode()}})
        keep.append(x)
    if not keep: return None, 'no_thumbs'
    body = {'contents': [{'parts': parts}], 'generationConfig': {'temperature': 0, 'responseMimeType': 'application/json'}}
    for m in MODELS:
        for t in range(3):
            try:
                r = requests.post(GEM.format(m=m, k=key), json=body, timeout=120)
                if r.status_code == 429: time.sleep(20 * (t + 1)); continue
                if not r.ok: break
                txt = r.json()['candidates'][0]['content']['parts'][0]['text']
                j = json.loads(re.search(r'\{.*\}', txt, re.S).group(0))
                p = int(j.get('pick', -1))
                return (keep[p] if 0 <= p < len(keep) else None), f"{m}:{j.get('why', '')}"
            except Exception as ex:
                time.sleep(3)
    return None, 'vision_failed'


def main(inp, outp):
    key = os.environ.get('GEMINI_API_KEY', '').strip()
    rows = [json.loads(l) for l in gzip.open(inp, 'rt') if l.strip()]
    with open(outp, 'w') as f:
        for n, c in enumerate(rows):
            res = {'slug': c['slug']}
            try:
                cands = candidates(c, 10000) or candidates(c, 25000)
                res['n_cand'] = len(cands)
                if cands and os.environ.get('NOVISION'):
                    res['cands'] = [{k: x[k] for k in ('img', 'file', 'license', 'artist', 'title')} for x in cands[:3]]
                elif cands:
                    pick, why = vision(c, cands, key)
                    res['why'] = why
                    if pick: res.update({k: pick[k] for k in ('img', 'file', 'license', 'artist', 'dist_m', 'title')})
            except Exception as ex:
                res['err'] = str(ex)[:80]
            f.write(json.dumps(res, ensure_ascii=False) + '\n'); f.flush()
            if n % 25 == 0: print(n, len(rows), flush=True)
            time.sleep(0.5)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
