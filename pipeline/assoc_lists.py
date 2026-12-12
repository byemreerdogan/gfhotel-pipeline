#!/usr/bin/env python3
"""Dünya geneli çölyak derneği / resmi glutensiz programı listelerini toplar (yalnızca herkese açık sayfalar).

Kurallar (kullanıcı kararı, 12 Ara 2026):
- Her istekten önce o sitenin robots.txt'si GFHotelIndexBot adıyla kontrol edilir; izin yoksa atlanır.
- Giriş (üye kodu, login), uygulama içi listeler ve CAPTCHA arkasındaki veriler ALINMAZ.
- Dernekle iletişim kurulmaz. Site başına istekler arasında en az 1,5 sn beklenir.
- "Ziyaretçi önerisi / üye tavsiyesi" türü kayıtlar alınmaz (misafir yorumu sayılır).

Kullanım:  python pipeline/assoc_lists.py OUT_DIR [kaynak ...]
Çıktı: OUT_DIR/<kaynak>.jsonl  satır: {source, program, level, name, address, city, country, lat, lng, website, url, kind, fetched}
  level: certified  (denetimli akreditasyon/sertifika)  |  association (dernek listesinde, otelin kendi bildirimiyle)
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import date

UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"
DELAY = 1.5
_robots, _last = {}, {}
TODAY = date.today().isoformat()


def allowed(url):
    p = urllib.parse.urlparse(url)
    root = f"{p.scheme}://{p.netloc}"
    if root not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(root + "/robots.txt", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                rp.parse(r.read().decode("utf-8", "ignore").splitlines())
        except urllib.error.HTTPError as e:
            rp.parse([] if e.code in (404, 410) else ["User-agent: *", "Disallow: /"])
        except Exception:  # noqa: BLE001
            rp.parse(["User-agent: *", "Disallow: /"])  # robots okunamazsa temkinli ol
        _robots[root] = rp
    return _robots[root].can_fetch(UA, url)


def get(url, as_json=False):
    if not allowed(url):
        print("  robots.txt izin vermiyor:", url, flush=True)
        return None
    host = urllib.parse.urlparse(url).netloc
    wait = DELAY - (time.time() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en;q=0.8,*;q=0.5"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                b = r.read().decode("utf-8", "ignore")
                return json.loads(b) if as_json else b
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 410):
                print("  HTTP", e.code, url, flush=True)
                return None
            time.sleep(5 * (attempt + 1))
        except Exception:  # noqa: BLE001
            time.sleep(5 * (attempt + 1))
    return None


def txt(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def rec(source, program, level, name, **kw):
    r = {"source": source, "program": program, "level": level, "name": txt(name), "fetched": TODAY}
    r.update({k: v for k, v in kw.items() if v not in (None, "")})
    return r


# ------------------------------------------------------------ Coeliac UK (Venue Guide, herkese açık liste)
def coeliac_uk():
    out = []
    labels = {"Gluten Free Accredited": "certified", "Submitted by Venue": "association"}
    for vt in ("hotel", "bb"):
        for page in range(1, 40):
            base = "https://www.coeliac.org.uk/venues/" + (f"page/{page}/" if page > 1 else "")
            q = (f"?action=venue_archive_filter&venue_type_tax%5B0%5D={vt}"
                 "&venue_recommendation_type_tax%5B0%5D=gf-accredited"
                 "&venue_recommendation_type_tax%5B1%5D=submitted-by-venue&filter_post_type=venue")
            s = get(base + q)
            if not s:
                break
            arts = re.findall(r'<article href="(https://www.coeliac.org.uk/venue/[^"]+)"(.*?)</article>', s, re.S)
            if not arts:
                break
            for url, body in arts:
                name = re.search(r'title="([^"]+)"', body)
                spans = [txt(x) for x in re.findall(r"<span[^>]*>([^<]{2,200})</span>", body)]
                lab = next((x for x in spans if x in labels), None)
                if not lab:
                    continue  # ziyaretçi/yerel grup önerisi alınmaz
                addr = next((x for x in spans if x not in labels and x != txt(name.group(1) if name else "")), "")
                out.append(rec("coeliac_uk", "Coeliac UK GF Accreditation" if lab.startswith("Gluten") else "Coeliac UK Venue Guide (submitted by venue)",
                               labels[lab], html.unescape(name.group(1)) if name else url, address=addr.rstrip(". "),
                               country="United Kingdom", url=url, kind=vt))
            if len(arts) < 12:
                break
    return out


# ------------------------------------------------------------ Coeliac Australia (Accredited businesses)
def coeliac_au():
    out = []
    for page in range(1, 80):
        s = get(f"https://coeliac.org.au/wp-admin/admin-ajax.php?action=accredited_business&opc=&page={page}")
        if not s or len(s) < 50:
            break
        items = re.split(r"Find us on", s)
        n0 = len(out)
        for it in items:
            parts = [txt(x) for x in re.split(r"<[^>]+>", it) if txt(x)]
            parts = [p for p in parts if p]
            i = 0
            while i + 1 < len(parts):
                name, addr = parts[i], parts[i + 1]
                if len(name) < 120 and name != addr:
                    out.append(rec("coeliac_au", "Coeliac Australia Gluten Free Accreditation", "certified", name,
                                   address=addr, country="Australia", url="https://coeliac.org.au/live/accredited-businesses/"))
                i += 3 if i + 2 < len(parts) and parts[i + 2] == addr else 2
        if len(out) == n0:
            break
    return out


# ------------------------------------------------------------ GIG GFFS (Validated Gluten-Free Safe Spots)
def gffs():
    d = get("https://gffs.org/wp-json/wpgmza/v1/markers/", as_json=True) or []
    out = []
    for m in d:
        if not isinstance(m, dict) or not (m.get("title") or m.get("description")):
            continue
        out.append(rec("gffs", "GIG Gluten-Free Food Service (Safe Spots)", "certified", m.get("title") or m.get("description"),
                       address=txt(m.get("address")), lat=m.get("lat"), lng=m.get("lng"), website=m.get("link"),
                       url="https://gffs.org/safe-spots/", note=txt(m.get("description"))))
    return out


# ------------------------------------------------------------ Polonya: Menu Bez Glutenu (Polskie Stowarzyszenie Osób z Celiakią)
def poland_mbg():
    s = get("https://celiakia.pl/menu-bez-glutenu/")
    out = []
    for raw in re.findall(r'"(\[\d+,[^\]]*?\])"', s or ""):
        try:
            a = json.loads(raw.encode().decode("unicode_escape").replace(r"\/", "/"))
        except Exception:  # noqa: BLE001
            try:
                a = json.loads(raw.replace('\\"', '"').replace("\\/", "/"))
            except Exception:  # noqa: BLE001
                continue
        if len(a) < 6:
            continue
        cats = str(a[4])
        if "hotele" not in cats:
            continue
        out.append(rec("poland_mbg", "Menu Bez Glutenu (certyfikat PSOC)", "certified", html.unescape(str(a[3])),
                       lat=a[1], lng=a[2], country="Poland", url=a[5], kind=cats))
    return out


# ------------------------------------------------------------ Portekiz: APC / Biotrab sertifikalı işletmeler
def portugal_apc():
    s = get("https://www.celiacos.org.pt/pontos-de-venda-e-estabelecimentos-certificados-apc-biotrab/") or ""
    out = []
    sec = None
    for m in re.finditer(r'<h2[^>]*>(.*?)</h2>|<li[^>]+data-latlon="([^"]*)"[^>]*data-title="([^"]*)"[^>]*data-subtitle="([^"]*)"[^>]*'
                         r'data-phone="[^"]*"[^>]*data-address="([^"]*)"[^>]*data-url="([^"]*)"', s, re.S):
        if m.group(1) is not None:
            sec = txt(m.group(1))
            continue
        ll = (m.group(2) or "").split(",")
        out.append(rec("portugal_apc", "APC/Biotrab certificação", "certified", m.group(3), address=txt(m.group(5)),
                       lat=ll[0] if len(ll) == 2 else None, lng=ll[1] if len(ll) == 2 else None, website=m.group(6),
                       country="Portugal", kind=sec, note=txt(m.group(4)),
                       url="https://www.celiacos.org.pt/pontos-de-venda-e-estabelecimentos-certificados-apc-biotrab/"))
    return out


# ------------------------------------------------------------ İsviçre/Almanya: Guide Celiac (IG Zöliakie ortağı)
def guideceliac():
    sm = get("https://guideceliac.ch/wp-sitemap-posts-job_listing-1.xml") or ""
    urls = re.findall(r"<loc>([^<]+)</loc>", sm)
    out = []
    for u in urls:
        s = get(u)
        if not s:
            continue
        body = re.sub(r"<script(?! type=\"application/ld\+json\").*?</script>|<style.*?</style>", "", s, flags=re.S)
        t = txt(body)
        m = re.search(r"Kategorien:\s*(.*?)\s+Art\s+(.*?)\s+\d+ Reviews", t)
        cats = (m.group(1) + " " + m.group(2)) if m else ""
        if "Hotel" not in cats:
            continue
        name = re.search(r'<h1[^>]*>(.*?)</h1>', s, re.S)
        geo = re.search(r'"latitude":"([-0-9.]+)","longitude":"([-0-9.]+)"', s)
        addr = re.search(r'"streetAddress":"([^"]*)".*?"postalCode":"([^"]*)".*?"addressLocality":"([^"]*)"', s, re.S)
        web = re.search(r'href="(https?://(?!guideceliac)[^"]+)"[^>]*>\s*(?:www\.|https?://)', s)
        member = "Mitglied IG Z" in cats or "mitglied-ig-zoeliakie" in s
        out.append(rec("guideceliac", "IG Zöliakie Kollektivmitglied (Glutenfrei-Label)" if member else "Guide Celiac Eintrag",
                       "association" if member else "listing_only", txt(name.group(1)) if name else u,
                       address=" ".join(addr.groups()) if addr else "", lat=geo.group(1) if geo else None,
                       lng=geo.group(2) if geo else None, website=web.group(1) if web else None, url=u, kind=cats.strip()))
    return out


# ------------------------------------------------------------ Finlandiya: Gluteenittoman palvelun merkki (Keliakialiitto)
def finland():
    s = get("https://www.keliakialiitto.fi/kuluttajat/gluteeniton-elama/gluteenittoman-palvelun-merkki/") or ""
    out = []
    for h in re.findall(r"<h[2-4][^>]*>(.*?)</h[2-4]>", s, re.S):
        h = txt(h)
        m = re.match(r"(.{3,90}?),\s*([A-ZÅÄÖ][\w\- ]{2,40})$", h)
        if m and re.search(r"(?i)hotel|hotelli|kylpylä|spa|resort|majatalo|lomakeskus", m.group(1)):
            out.append(rec("finland", "Keliakialiitto Gluteenittoman palvelun merkki", "certified", m.group(1), city=m.group(2),
                           country="Finland", url="https://www.keliakialiitto.fi/kuluttajat/gluteeniton-elama/gluteenittoman-palvelun-merkki/"))
    return out


SOURCES = {"coeliac_uk": coeliac_uk, "coeliac_au": coeliac_au, "gffs": gffs, "poland_mbg": poland_mbg,
           "portugal_apc": portugal_apc, "guideceliac": guideceliac, "finland": finland}

if __name__ == "__main__":
    outdir = sys.argv[1]
    os.makedirs(outdir, exist_ok=True)
    names = sys.argv[2:] or list(SOURCES)
    for n in names:
        print("==", n, flush=True)
        try:
            rows = SOURCES[n]()
        except Exception as e:  # noqa: BLE001
            print("  HATA", n, type(e).__name__, str(e)[:200], flush=True)
            continue
        with open(os.path.join(outdir, f"{n}.jsonl"), "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"  {n}: {len(rows)} kayıt", flush=True)
