"""Otel sitelerini glutensiz ifadeler için tarar. Kullanım: python crawl.py overture_rome.csv out.jsonl [limit]"""
import asyncio, aiohttp, csv, json, re, sys, random
from urllib.parse import urljoin, urlparse
from selectolax.lexbor import LexborHTMLParser as HTMLParser

KW = re.compile(r"(gluten[\s\-‐]?free|glutenfree|glutenfrei|senza\s+glutine|sin\s+gluten|sense\s+gluten|sans\s+gluten|"
                r"sem\s+gl[uú]ten|glutensiz|glutenvrij|glutenfri|gluteeniton|bez\s+lepku|bezglutenow|без\s+глютена|"
                r"c[o]?eliac|celiac[io]|celiach|cel[ií]ac[oa]s?|z[öo]liak|coeliaki|keliak|çölyak|\bAIC\b|spiga\s+barrata|"
                # v2: daha fazla dil
                r"libre\s+de\s+gluten|sin\s+t\.?a\.?c\.?c|ohne\s+gluten|isento\s+de\s+gl[uú]ten|sen\s+glute|glutenik\s+gabe|"
                r"c(?:œ|oe)liaqu|c[ée]liaqu|c[øo]liaki|celiaki|celiakij|celijakij|cöliák|coeliak|"
                r"glut[ée]n\s?mentes|bez\s+glutena|brez\s+glutena|f[aă]r[aă]\s+gluten|bezlepkov|gluteenivaba|bez\s+glut[eē]na|"
                r"be\s+glitimo|gl[uú]tenlaus|glutenvry|bebas\s+gluten|tanpa\s+gluten|kh[oô]ng\s+(?:ch[ứu]a\s+)?gluten|"
                r"χωρίς\s+γλουτένη|γλουτένη|κοιλιοκ|безглютен|без\s+глютену|без\s+глутен|безглутен|целиак|целіак|"
                r"ללא\s*גלוטן|צליאק|خال[يٍ]?\s+من\s+(?:ال)?[غج]لوتين|بدون\s+(?:ال)?[غج]لوتين|بدون\s+گلوتن|"
                r"グルテンフリー|グルテン不使用|グルテンを含まない|セリアック|无麸质|無麩質|不含麸质|不含麩質|免麩質|去麩質|无谷蛋白|乳糜泻|"
                r"글루텐\s?프리|무글루텐|글루텐이\s?없는|셀리악|ปราศจากกลูเตน|ไม่มีกลูเตน|กลูเตนฟรี|ग्लूटेन[\s\-]?(?:मुक्त|फ्री))", re.I)
NEG = re.compile(r"(non\s+(?:offriamo|disponiamo|garantiamo|possiamo\s+garantire)|we\s+(?:do\s+not|don't|cannot)\s+(?:offer|guarantee|cater)|no\s+(?:podemos|ofrecemos))", re.I)
SUB = re.compile(r"(colazion|breakfast|desayun|esmorzar|ristorant|restaurant|dining|servizi|services|serveis|servicios|faq|food|cucina|menu|allerg)", re.I)
UA = "Mozilla/5.0 (compatible; GFHotelFinder/0.1; research for coeliac travellers)"

def snippets(text):
    out = []
    for m in KW.finditer(text):
        s = text[max(0, m.start()-110): m.end()+110].replace("\n", " ")
        s = re.sub(r"\s+", " ", s).strip()
        if not any(s[:60] in o for o in out):
            out.append(s)
        if len(out) >= 4: break
    return out

async def fetch(sess, url):
    try:
        async with sess.get(url, timeout=aiohttp.ClientTimeout(total=15), allow_redirects=True, ssl=False) as r:
            if r.status != 200 or "html" not in r.headers.get("content-type", ""): return None, str(r.url), r.status
            b = await r.content.read(2_000_000)
            return b.decode(r.charset or "utf-8", "ignore"), str(r.url), 200
    except Exception as e:
        return None, url, type(e).__name__

def parse(html, base):
    t = HTMLParser(html)
    for n in t.css("script,style,noscript"): n.decompose()
    text = t.body.text(separator=" ") if t.body else ""
    links = []
    host = urlparse(base).netloc
    for a in t.css("a[href]"):
        h = urljoin(base, a.attributes.get("href") or "")
        if urlparse(h).netloc == host and (SUB.search(h) or SUB.search(a.text() or "")):
            links.append(h.split("#")[0])
    return text, list(dict.fromkeys(links))[:6]

async def one(sess, row, sem):
    url = row["website"].strip()
    if not url.startswith("http"): url = "http://" + url
    async with sem:
        html, final, st = await fetch(sess, url)
        res = dict(id=row["id"], name=row["name"], website=url, final_url=final, status=st, hits=[], pages=0)
        if not html: return res
        text, links = parse(html, final); res["pages"] = 1
        hits = [(final, s) for s in snippets(text)]
        for l in links:
            h2, f2, st2 = await fetch(sess, l)
            if h2:
                t2, _ = parse(h2, f2); res["pages"] += 1
                hits += [(f2, s) for s in snippets(t2)]
        res["hits"] = [{"url": u, "snippet": s, "negated": bool(NEG.search(s))} for u, s in hits[:8]]
        return res

async def main(inp, out, limit):
    rows = [r for r in csv.DictReader(open(inp)) if r["website"] and r.get("operating_status") != "permanently_closed"]
    seen = set(); uniq = []
    for r in rows:  # aynı siteyi bir kez tara
        k = urlparse(r["website"] if r["website"].startswith("http") else "http://"+r["website"]).netloc.lower().removeprefix("www.")
        if k and k not in seen: seen.add(k); uniq.append(r)
    random.seed(1); random.shuffle(uniq)
    if limit: uniq = uniq[:limit]
    sem = asyncio.Semaphore(60)
    conn = aiohttp.TCPConnector(limit=80, limit_per_host=2)
    async with aiohttp.ClientSession(connector=conn, headers={"User-Agent": UA, "Accept-Language": "it,en;q=0.8"}) as sess:
        tasks = [one(sess, r, sem) for r in uniq]
        n = ok = hit = 0
        with open(out, "w") as f:
            for c in asyncio.as_completed(tasks):
                r = await c; n += 1; ok += r["pages"] > 0; hit += bool(r["hits"])
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
                if n % 200 == 0: print(f"{n}/{len(uniq)} ok={ok} hit={hit}", flush=True)
    print(f"DONE {n} sites, reachable={ok}, with GF mention={hit}")

if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 0))
