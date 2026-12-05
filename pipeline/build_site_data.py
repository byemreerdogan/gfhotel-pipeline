"""Siteye hazır veri: site/hotels.json, site/cities.json, site/countries.json
Girdi: val_*.jsonl (kanıt metinleri), out/candidates.parquet + out/hotels.parquet (konum/adres),
       combined.jsonl (combine.py çıktısı: status, scope, quote ...), assoc/assoc_matches.jsonl (dernek kanıtı),
       review.json (Claude'un elle kararları: {uid: "keep"|"drop"})
Sadece status in (listed, guest_review) ve elle "drop" edilmemiş oteller yayınlanır."""
import json, os, re, sys, datetime, unicodedata, collections
from urllib.parse import quote
import pandas as pd, pycountry
from slugify import slugify

W = os.environ.get("GFW", "/home/claude/work")
CHECKED = datetime.date.today().isoformat()
H = pd.read_parquet(f"{W}/out/hotels.parquet", columns=["id", "name", "country", "locality", "region", "address", "lat", "lon", "website"]).set_index("id")
items = {}
for p in ["val_full.jsonl", "val_assoc.jsonl"] + [f for f in os.listdir(W) if f.startswith("val_extra")]:
    if os.path.exists(f"{W}/{p}"):
        for l in open(f"{W}/{p}"):
            r = json.loads(l); items.setdefault(r["uid"], r)
comb = {}
for p in sys.argv[1:] or [f"{W}/combined.jsonl"]:
    for l in open(p):
        x = json.loads(l); comb[x["uid"]] = x
assoc = collections.defaultdict(list)
for l in open(f"{W}/assoc/assoc_matches.jsonl"):
    x = json.loads(l)
    key = x["hotel_id"] or "assoc:" + x["source_url"]
    assoc[key].append(x)
review = json.load(open(f"{W}/review.json")) if os.path.exists(f"{W}/review.json") else {}

EXONYM = {"roma": "Rome", "firenze": "Florence", "milano": "Milan", "venezia": "Venice", "napoli": "Naples", "torino": "Turin",
          "genova": "Genoa", "praha": "Prague", "wien": "Vienna", "munchen": "Munich", "koln": "Cologne", "lisboa": "Lisbon",
          "warszawa": "Warsaw", "krakow": "Krakow", "athina": "Athens", "bruxelles": "Brussels", "brussel": "Brussels",
          "kobenhavn": "Copenhagen", "geneve": "Geneva", "zurich": "Zurich", "sevilla": "Seville", "mallorca": "Mallorca",
          "nurnberg": "Nuremberg", "padova": "Padua", "siracusa": "Syracuse", "mantova": "Mantua", "beograd": "Belgrade",
          "bucuresti": "Bucharest", "sankt peterburg": "Saint Petersburg", "moskva": "Moscow", "istanbul": "Istanbul",
          "den haag": "The Hague", "s-gravenhage": "The Hague", "antwerpen": "Antwerp", "luzern": "Lucerne", "porto": "Porto"}
from unidecode import unidecode
def ckey(c):
    return slugify(latinize(c), separator=" ")
GR = [("ου","ou"),("ού","ou"),("αι","ai"),("ει","ei"),("οι","oi"),("θ","th"),("χ","ch"),("ψ","ps"),("ξ","x"),("φ","f"),("β","v"),
      ("γ","g"),("δ","d"),("ζ","z"),("η","i"),("ή","i"),("ι","i"),("ί","i"),("ϊ","i"),("ΐ","i"),("κ","k"),("λ","l"),("μ","m"),("ν","n"),
      ("ο","o"),("ό","o"),("π","p"),("ρ","r"),("σ","s"),("ς","s"),("τ","t"),("υ","y"),("ύ","y"),("ϋ","y"),("ω","o"),("ώ","o"),
      ("α","a"),("ά","a"),("ε","e"),("έ","e")]
GR_EX = {"athina": "Athens", "irakleio": "Heraklion", "rodos": "Rhodes", "kerkyra": "Corfu", "thira": "Santorini",
         "dimos ko": "Kos", "notia rodos": "South Rhodes", "kos": "Kos"}
def greek(c):
    t = c.lower()
    for a, b in GR: t = t.replace(a, b)
    t = t.strip()
    return GR_EX.get(t, t.title())
def latinize(c):
    if any(0x370 <= ord(ch) <= 0x3FF or 0x1F00 <= ord(ch) <= 0x1FFF for ch in c): return greek(c)
    # Yunanca/Kiril/Asya alfabeleri İngilizce site için Latin harflerine çevrilir; aksanlı Latin isimler korunur
    if any(ord(ch) > 0x24F for ch in c): return unidecode(c).strip().title()
    return c
def cname(cc):
    try: return pycountry.countries.get(alpha_2=cc).name
    except Exception: return cc or ""

def badge(c, a):
    if any(x["assoc_kind"] == "accredited" for x in a) or c.get("certification"): return "certified"
    if any(x["assoc_kind"] == "association_listing" for x in a): return "association"
    if c.get("status") == "guest_review": return "guest_review"
    if any(x["assoc_kind"] == "member_recommendation" for x in a): return "association_member"
    return "official"

try:
    import reverse_geocoder as _rg
except Exception:
    _rg = None
def geo(lat, lon):
    """Eksik ülke/şehir için çevrimdışı ters coğrafi kodlama (GeoNames)."""
    if _rg is None: return {}
    try: return _rg.search([(float(lat), float(lon))], mode=1, verbose=False)[0]
    except Exception: return {}
# Otel adı yerine zincir/marka adı gelen kayıtlar: doğru ad bilinmediği için yayınlanmaz (sonra düzeltilecek)
BRAND_ONLY = {"relais & châteaux", "relais & chateaux", "autograph collection", "meliá hotels & resorts", "melia hotels & resorts",
              "hotels and more gmbh", "my hotel", "marriott", "hilton", "ihg", "radisson", "accor", "best western", "leonardo hotels",
              "nh hotels", "premier inn", "hyatt", "sheraton", "westin"}

_SMALL = {"and", "of", "the", "at", "by", "on", "de", "la", "del", "di", "le", "les", "du", "da", "in"}
def name_from_url(web, brand):
    """Marka adlı kayıtta otelin gerçek adını zincir sitesinin URL'sinden çıkar (relaischateaux /hotel/<ad>/, marriott /hotels/<kod>-<ad>/ ...)."""
    path = re.sub(r"[?#].*", "", web or "").rstrip("/")
    m = (re.search(r"relaischateaux\.com/.*/hotel/([a-z0-9-]+)$", path) or re.search(r"marriott\.com/.*/hotels/[a-z]{5}-([a-z0-9-]+)(?:/overview)?$", path)
         or re.search(r"melia\.com/.*/hotels/[a-z-]+/[a-z-]+/([a-z0-9-]+)$", path) or re.search(r"premierinn\.com/.*/([a-z0-9-]+)\.html$", path))
    if not m: return ""
    words = m.group(1).split("-")
    t = " ".join(w if w in _SMALL and i else (w.upper() if re.fullmatch(r"[a-z]\d+|j\d+", w) else w.capitalize()) for i, w in enumerate(words))
    if "premierinn" in path: t = "Premier Inn " + t
    return t

hotels, used = [], set()
for uid, c in comb.items():
    if c["status"] not in ("listed", "guest_review") or review.get(uid) == "drop": continue
    r = items.get(uid, {}); a = assoc.get(uid, [])
    if uid in H.index:
        o = H.loc[uid]; name, cc, city, region, addr, lat, lon, web = (o["name"], o["country"], o["locality"], o["region"],
                                                                      o["address"], o["lat"], o["lon"], o["website"])
    elif a:
        x = a[0]; name, cc, city, region, addr, web = x["assoc_name"], "", "", "", x.get("assoc_address", ""), (x.get("assoc_web") or [""])[0]
        lat, lon = float(x["assoc_lat"]), float(x["assoc_lon"])
        m = re.search(r"\d{4,5}\s+([^,]+)", addr or ""); city = m.group(1).strip() if m else ""
    else:
        continue
    clean = lambda v: "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()
    city, region, addr, web, cc = clean(city), clean(region), clean(addr), clean(web), clean(cc)
    if str(name).strip().lower() in BRAND_ONLY:
        name = name_from_url(web, str(name))
        if not name: continue
    city = city or ("" if re.match(r"^[A-Z]{2}-\w+$", region or "") else region)
    if not cc or not city:
        g = geo(lat, lon)
        cc = cc or g.get("cc", "")
        city = city or g.get("name", "")
    if city:
        k0 = ckey(city)
        city = EXONYM.get(k0, latinize(city.title() if city.isupper() or city.islower() else city))
    name = re.sub(r"\*+\+?", "", str(name)).strip()
    base = slugify(f"{name} {city}")[:80] or slugify(uid)
    slug, k = base, 2
    while slug in used: slug, k = f"{base}-{k}", k + 1
    used.add(slug)
    ev = r.get("items", [{}])[0] if r else {}
    hotels.append(dict(
        id=uid, slug=slug, name=name, city=city, city_slug=slugify(f"{ckey(city)}-{cc}") if city else "", country_code=cc,
        country=cname(cc), region=region or "", address=addr or "", lat=round(float(lat), 6), lon=round(float(lon), 6),
        website=web or "", badge=badge(c, a), scope=c.get("scope", []), cross_contamination=c.get("cross_contamination", ""),
        certification=c.get("certification", "") or "; ".join(sorted({x["source"] for x in a if x["assoc_kind"] == "accredited"})),
        quote=c.get("quote", ""), evidence_url=ev.get("url", ""),
        associations=[dict(name=x["source"], url=x["source_url"], kind=x["assoc_kind"]) for x in a],
        checked=CHECKED,
        stay22=dict(hotelname=name, address=", ".join(p for p in [city, cname(cc)] if p),
                    link_template="https://www.stay22.com/allez/roam?aid={AID}&hotelname=" + quote(name) +
                                  "&address=" + quote(", ".join(p for p in [city, cname(cc)] if p)))))

# Aynı ad + aynı şehirde iki kayıt: biri başka bir sitenin (aracı/rehber) alan adını kullanıyorsa onu at
def _dom(u):
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", u or "").split("/")[0].lower())
_GEN = {"hotel", "hotels", "house", "lodge", "resort", "guest", "guesthouse", "apartments", "suites", "villa", "casa", "park",
        "pension", "albergo", "hostel", "motel", "garni", "residence", "locanda", "camping", "farm", "cottage", "manor", "the"}
_grp = collections.defaultdict(list)
for h in hotels:
    if h["city_slug"]: _grp[(h["name"].lower().strip(), h["city_slug"])].append(h)
_drop = set()
for g in _grp.values():
    if len(g) < 2 or len({_dom(h["website"]) for h in g}) < 2: continue
    toks = lambda h: [t for t in re.findall(r"[a-z]{4,}", unidecode(h["name"].lower())) if t not in _GEN and t not in h["city_slug"]]
    own = [h for h in g if any(t in _dom(h["website"]) for t in toks(h))]
    if own:
        _drop |= {h["id"] for h in g if h not in own}
if _drop:
    print("duplicates dropped:", len(_drop))
    hotels = [h for h in hotels if h["id"] not in _drop]

# Aynı adlı farklı şehirler (Ashland OR / Ashland NH, Valencia / Valencia de Alcántara): grup 60 km'den fazla yayılıyorsa
# ve farklı eyaletlere düşüyorsa şehir anahtarına eyalet (admin1) eklenir.
import math, statistics
def _km(a, b, c, d):
    p = math.radians
    return 12742 * math.asin(math.sqrt(math.sin(p(c - a) / 2) ** 2 + math.cos(p(a)) * math.cos(p(c)) * math.sin(p(d - b) / 2) ** 2))
_bys = collections.defaultdict(list)
for h in hotels:
    h["admin1"] = ""
    if h["city_slug"]: _bys[h["city_slug"]].append(h)
_split = 0
for s, v in _bys.items():
    if len(v) < 2 or _rg is None: continue
    mla, mlo = statistics.median(x["lat"] for x in v), statistics.median(x["lon"] for x in v)
    if max(_km(x["lat"], x["lon"], mla, mlo) for x in v) <= 60: continue
    a1 = {x["id"]: latinize(geo(x["lat"], x["lon"]).get("admin1", "")) for x in v}
    if len(set(a1.values())) < 2: continue
    _split += 1
    for x in v:
        x["admin1"] = a1[x["id"]]
        x["city_slug"] = slugify(f"{ckey(x['city'])}-{a1[x['id']]}-{x['country_code']}")
        addr = ", ".join(p for p in [x["city"], x["admin1"], x["country"]] if p)
        x["stay22"] = dict(hotelname=x["name"], address=addr,
                           link_template="https://www.stay22.com/allez/roam?aid={AID}&hotelname=" + quote(x["name"]) + "&address=" + quote(addr))
print("same-name city groups split by region:", _split)

cities = collections.defaultdict(list)
for h in hotels:
    if h["city"]: cities[(h["city_slug"], h["country_code"], h["country"])].append(h)
city_rows = [dict(slug=k[0], name=collections.Counter(x["city"] for x in v).most_common(1)[0][0], admin1=collections.Counter(x["admin1"] for x in v).most_common(1)[0][0], country_code=k[1], country=k[2], hotel_count=len(v),
                  lat=round(sum(x["lat"] for x in v) / len(v), 5), lon=round(sum(x["lon"] for x in v) / len(v), 5),
                  stay22_map="https://www.stay22.com/embed/gm?aid={AID}" + f"&lat={sum(x['lat'] for x in v)/len(v):.5f}&lng={sum(x['lon'] for x in v)/len(v):.5f}")
             for k, v in cities.items()]
city_rows.sort(key=lambda x: -x["hotel_count"])
countries = collections.Counter((h["country_code"], h["country"]) for h in hotels if h["country_code"])
os.makedirs(f"{W}/site", exist_ok=True)
json.dump(hotels, open(f"{W}/site/hotels.json", "w"), ensure_ascii=False)
json.dump(city_rows, open(f"{W}/site/cities.json", "w"), ensure_ascii=False)
json.dump([dict(code=k[0], name=k[1], hotel_count=v) for k, v in countries.most_common()], open(f"{W}/site/countries.json", "w"), ensure_ascii=False)
print(f"hotels={len(hotels)} cities={len(city_rows)} countries={len(countries)}", collections.Counter(h["badge"] for h in hotels))
print("top cities:", [(c["name"], c["country_code"], c["hotel_count"]) for c in city_rows[:12]])
