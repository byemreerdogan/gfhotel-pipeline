"""Derin tarama: robots.txt'ye uyar, sitemap + öncelikli iç linkler, en fazla N sayfa.
Kullanım: python crawl_deep.py girdi.jsonl cikti.jsonl 25   (girdi satırı: {"website": "..."} )
"""
import asyncio, aiohttp, json, re, sys
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from selectolax.lexbor import LexborHTMLParser as HP
sys.path.insert(0, "pipeline"); sys.path.insert(0, ".")
from crawl import NEG, snippets  # noqa

UA = "Mozilla/5.0 (compatible; GFHotelFinder/0.1; research for coeliac travellers)"
PRI = re.compile(r"(colazion|breakfast|desayun|esmorzar|ristorant|restaurant|dining|servizi|services|serveis|servicios|faq|domande|"
                 r"food|cucina|menu|allerg|celiac|gluten|info|about|chi-siamo|amenit|facilit)", re.I)
SKIP = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|zip|mp4|css|js)(\?|$)|/(wp-json|feed|tag|author|cart|booking|book-now|prenota)", re.I)

async def get(s, u):
    try:
        async with s.get(u, timeout=aiohttp.ClientTimeout(total=15), ssl=False) as r:
            if r.status != 200: return None, str(r.url), r.status
            b = await r.content.read(3_000_000)
            return b.decode(r.charset or "utf-8", "ignore"), str(r.url), r.headers.get("content-type", "")
    except Exception as e:
        return None, u, type(e).__name__

def links_text(html, base):
    t = HP(html)
    for n in t.css("script,style,noscript"): n.decompose()
    text = t.body.text(separator=" ") if t.body else ""
    host = urlparse(base).netloc
    ls = []
    for a in t.css("a[href]"):
        h = urljoin(base, a.attributes.get("href") or "").split("#")[0]
        if urlparse(h).netloc == host and not SKIP.search(h): ls.append((h, a.text() or ""))
    return text, ls

async def site(s, url, maxp, sem):
    async with sem:
        html, final, st = await get(s, url)
        res = dict(website=url, final_url=final, status=st, pages=0, hits=[], robots_blocked=0)
        if not html: return res
        root = f"{urlparse(final).scheme}://{urlparse(final).netloc}"
        rp = RobotFileParser(); rt, _, _ = await get(s, root + "/robots.txt")
        rp.parse((rt or "").splitlines())
        def allowed(u):
            try: return rp.can_fetch(UA, u) if rt else True
            except Exception: return False
        queue, seen = [], {final}
        sm, _, _ = await get(s, root + "/sitemap.xml") if allowed(root + "/sitemap.xml") else (None, 0, 0)
        if sm:
            locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sm)
            for sub in [l for l in locs if l.endswith(".xml")][:3]:
                x, _, _ = await get(s, sub)
                if x: locs += re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", x)
            queue += [l for l in locs if not l.endswith(".xml") and not SKIP.search(l)]
        text, ls = links_text(html, final)
        queue += [h for h, _ in sorted(ls, key=lambda x: not (PRI.search(x[0]) or PRI.search(x[1])))]
        queue = sorted(dict.fromkeys(queue), key=lambda u: not PRI.search(u))
        hits = [(final, x) for x in snippets(text)]
        for u in queue:
            if res["pages"] + 1 >= maxp or len(hits) >= 3: break
            if u in seen: continue
            seen.add(u)
            if not allowed(u): res["robots_blocked"] += 1; continue
            h, f, ct = await get(s, u)
            if not h or ("html" not in str(ct) and "<html" not in h[:500].lower()): continue
            res["pages"] += 1
            t, _ = links_text(h, f)
            hits += [(f, x) for x in snippets(t)]
        res["pages"] += 1
        res["hits"] = [{"url": u, "snippet": x, "negated": bool(NEG.search(x))} for u, x in hits[:6]]
        return res

async def main(inp, out, maxp):
    urls = [json.loads(l) for l in open(inp)]
    sem = asyncio.Semaphore(50)
    async with aiohttp.ClientSession(headers={"User-Agent": UA, "Accept-Language": "en;q=0.9,*;q=0.5"},
                                     connector=aiohttp.TCPConnector(limit=70, limit_per_host=3)) as s:
        async def safe(u):
            try: return await site(s, u, maxp, sem)
            except Exception as e: return dict(website=u, final_url=u, status=type(e).__name__, pages=0, hits=[])
        tasks = [safe(u["website"]) for u in urls]
        n = hit = ok = 0
        with open(out, "w") as f:
            for c in asyncio.as_completed(tasks):
                r = await c; n += 1; ok += r["pages"] > 0
                hit += bool([h for h in r["hits"] if not h["negated"]])
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
                if n % 100 == 0: print(f"{n}/{len(urls)} ok={ok} hit={hit}", flush=True)
        print(f"DONE sites={n} reachable={ok} with_GF={hit}")

if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3])))
