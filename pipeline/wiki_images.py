"""Şehir ve ülke kapak fotoğrafları: Wikipedia makalesinin serbest lisanslı ana görseli (pageimages, pilicense=free).

Kullanım:
  python pipeline/wiki_images.py cities girdi.jsonl cikti.jsonl     # {slug,name,admin1,cc,country,lat,lon}
  python pipeline/wiki_images.py countries girdi.jsonl cikti.jsonl  # {cc,slug,name}
Şehirde doğru makale seçimi: makalenin koordinatı şehrin koordinatına 30 km'den yakın olmalı (aynı adlı başka yerler elenir).
Önce İngilizce Wikipedia, bulunamazsa ülkenin kendi dilindeki Wikipedia denenir. SVG, bayrak, harita, arma görselleri alınmaz.
"""
import json, math, re, sys, time
import requests

UA = {"User-Agent": "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com; hello@glutenfreehotelindex.com)"}
LANG = {"IT": "it", "ES": "es", "DE": "de", "AT": "de", "CH": "de", "FR": "fr", "BE": "fr", "PT": "pt", "BR": "pt", "NL": "nl",
        "GR": "el", "HR": "hr", "PL": "pl", "SE": "sv", "NO": "no", "DK": "da", "CZ": "cs", "SK": "sk", "SI": "sl", "HU": "hu",
        "RO": "ro", "FI": "fi", "TR": "tr", "MX": "es", "AR": "es", "CL": "es", "CO": "es", "PE": "es", "JP": "ja", "IE": "en"}
BAD = re.compile(r"(\.svg|flag|bandera|bandiera|flagge|drapeau|map|karte|mappa|mapa|carte|locator|location|lage|coat_of_arms|"
                 r"wappen|stemma|escudo|blason|emblem|logo|seal|montage|collage)", re.I)
S = requests.Session(); S.headers.update(UA)


def api(lang, titles):
    for a in range(6):
        try:
            r = S.get(f"https://{lang}.wikipedia.org/w/api.php", timeout=60, params=dict(
                action="query", format="json", redirects=1, titles="|".join(titles), prop="pageimages|coordinates|pageprops",
                piprop="thumbnail|name", pithumbsize=1280, pilicense="free", ppprop="disambiguation", colimit="max"))
            if r.status_code == 200:
                return r.json().get("query", {})
            time.sleep(5 * (a + 1))
        except Exception:
            time.sleep(5 * (a + 1))
    return {}


def resolve(q, title):
    for k in ("normalized", "redirects"):
        for m in q.get(k, []):
            if m["from"] == title: title = m["to"]
    return title


def km(a, b, c, d):
    return 6371 * 2 * math.asin(math.sqrt(math.sin(math.radians(c - a) / 2) ** 2 + math.cos(math.radians(a)) *
                                          math.cos(math.radians(c)) * math.sin(math.radians(d - b) / 2) ** 2))


def lookup(lang, items, cands, check):
    """items: list of (key, [titles]); returns {key: (img, page, title, extra)}"""
    allt = sorted({t for _, ts in items for t in ts})
    pages = {}
    for i in range(0, len(allt), 50):
        chunk = allt[i:i + 50]
        q = api(lang, chunk)
        byt = {p.get("title"): p for p in q.get("pages", {}).values()}
        for t in chunk:
            pages[t] = byt.get(resolve(q, t))
        time.sleep(0.5)
    out = {}
    for key, ts in items:
        for t in ts:
            p = pages.get(t)
            if not p or "missing" in p or "disambiguation" in (p.get("pageprops") or {}): continue
            th, nm = (p.get("thumbnail") or {}).get("source"), p.get("pageimage") or ""
            if not th or BAD.search(nm) or BAD.search(th): continue
            ok, extra = check(key, p)
            if ok:
                out[key] = (th, f"https://{lang}.wikipedia.org/wiki/{p['title'].replace(' ', '_')}", p["title"], extra); break
    return out


def cities(inp, outp):
    rows = {r["slug"]: r for r in (json.loads(l) for l in open(inp))}

    def titles(r):
        n, a, c = r["name"], (r.get("admin1") or "").strip(), r["country"].split(",")[0]
        ts = [n]
        if a: ts.append(f"{n}, {a}")
        ts += [f"{n}, {c}", f"{n} ({c})"]
        return ts

    def check(slug, p):
        r = rows[slug]; co = (p.get("coordinates") or [{}])[0]
        if "lat" not in co: return False, None
        d = km(r["lat"], r["lon"], co["lat"], co["lon"])
        return d <= 30, round(d, 1)

    res = lookup("en", [(s, titles(r)) for s, r in rows.items()], None, check)
    print("en:", len(res), "/", len(rows), flush=True)
    by = {}
    for s, r in rows.items():
        if s not in res and LANG.get(r["cc"], "en") != "en": by.setdefault(LANG[r["cc"]], []).append(s)
    for lang, ss in by.items():
        got = lookup(lang, [(s, [rows[s]["name"]] + ([f"{rows[s]['name']} ({rows[s]['admin1']})"] if rows[s].get("admin1") else []))
                            for s in ss], None, check)
        res.update(got); print(lang, len(got), "/", len(ss), flush=True)
    with open(outp, "w") as f:
        for s, (img, page, title, d) in res.items():
            f.write(json.dumps(dict(slug=s, img=img, page=page, title=title, km=d), ensure_ascii=False) + "\n")
    print("TOTAL", len(res), "/", len(rows))


def geo(lang, r):
    """Şehrin 10 km yakınındaki, serbest lisanslı fotoğrafı olan en yakın Wikipedia makalesi (ör. kasabanın kilisesi, sahili)."""
    for a in range(5):
        try:
            x = S.get(f"https://{lang}.wikipedia.org/w/api.php", timeout=60, params=dict(
                action="query", format="json", generator="geosearch", ggscoord=f"{r['lat']}|{r['lon']}", ggsradius=10000,
                ggslimit=30, prop="pageimages|coordinates", piprop="thumbnail|name", pithumbsize=1280, pilicense="free"))
            if x.status_code == 200: break
        except Exception:
            pass
        time.sleep(5 * (a + 1))
    else:
        return None
    best = None
    for p in (x.json().get("query", {}).get("pages", {}) or {}).values():
        th, nm, co = (p.get("thumbnail") or {}).get("source"), p.get("pageimage") or "", (p.get("coordinates") or [{}])[0]
        if not th or BAD.search(nm) or "lat" not in co: continue
        if (p.get("thumbnail") or {}).get("width", 0) < 640: continue
        d = km(r["lat"], r["lon"], co["lat"], co["lon"])
        named = r["name"].split()[0].lower() in p["title"].lower()
        key = (not named, d)
        if best is None or key < best[0]:
            best = (key, th, f"https://{lang}.wikipedia.org/wiki/{p['title'].replace(' ', '_')}", p["title"], round(d, 1))
    return best[1:] if best else None


def cities_geo(inp, done, outp):
    have = {json.loads(l)["slug"] for l in open(done)} if done != "-" else set()
    rows = [json.loads(l) for l in open(inp)]
    n = 0
    with open(outp, "w") as f:
        for r in rows:
            if r["slug"] in have: continue
            res = None
            for lang in dict.fromkeys([LANG.get(r["cc"], "en"), "en"]):
                res = geo(lang, r)
                if res: break
                time.sleep(0.3)
            if res:
                n += 1
                f.write(json.dumps(dict(slug=r["slug"], img=res[0], page=res[1], title=res[2], km=res[3], how="nearby"), ensure_ascii=False) + "\n")
            time.sleep(0.3)
    print("GEO", n, "/", len(rows) - len(have))


def titles_mode(inp, outp):
    """Elle seçilmiş makale adları: {key, kind, titles:[...]} -> ilk serbest lisanslı uygun görsel."""
    rows = [json.loads(l) for l in open(inp)]
    res = lookup("en", [(r["key"], r["titles"]) for r in rows], None, lambda k, p: (True, None))
    kind = {r["key"]: r["kind"] for r in rows}
    with open(outp, "w") as f:
        for k, (img, page, title, _) in res.items():
            f.write(json.dumps(dict(key=k, kind=kind[k], img=img, page=page, title=title), ensure_ascii=False) + "\n")
    print("TITLES", len(res), "/", len(rows))


FIX = {"Bonaire, Sint Eustatius and Saba": "Caribbean Netherlands", "Sint Maarten (Dutch part)": "Sint Maarten",
       "Taiwan, Province of China": "Taiwan", "Bolivia, Plurinational State of": "Bolivia"}


def countries(inp, outp):
    rows = {r["cc"]: r for r in (json.loads(l) for l in open(inp))}
    nm = {cc: FIX.get(r["name"], r["name"]) for cc, r in rows.items()}
    res = lookup("en", [(cc, [f"Tourism in {n}", f"Tourism in the {n}", n]) for cc, n in nm.items()], None, lambda k, p: (True, None))
    with open(outp, "w") as f:
        for cc, (img, page, title, _) in res.items():
            f.write(json.dumps(dict(cc=cc, slug=rows[cc]["slug"], img=img, page=page, title=title), ensure_ascii=False) + "\n")
    print("TOTAL", len(res), "/", len(rows))


if __name__ == "__main__":
    if sys.argv[1] == "titles": titles_mode(sys.argv[2], sys.argv[3])
    elif sys.argv[1] == "cities_geo": cities_geo(sys.argv[2], sys.argv[3], sys.argv[4])
    else: {"cities": cities, "countries": countries}[sys.argv[1]](sys.argv[2], sys.argv[3])
