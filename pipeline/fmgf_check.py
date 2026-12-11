"""Bizde olmayan otellerin kendi sitelerinde glutensiz ifadesi var mı?

Kullanım: python pipeline/fmgf_check.py girdi.jsonl cikti.jsonl [MAX_SAYFA=20]
Girdi satırı: {"id", "name", "city", "country", "website"}   (Overture'un açık verisi)
Çıktı satırı verify2.row() ile uyumlu: {"id", "name", "city", "country", "website", "found", "page", "contexts",
                                        "negated", "review_like", "status", "pages", "robots_blocked"}
- robots.txt'ye uyulur, bot engeli/giriş aşılmaz, kendini açıkça tanıtır.
- Site kökü otel adresiyse (ör. zincir sitesinde /hotels/rome/...) yalnızca o yolun altındaki sayfalar okunur,
  sitemap kullanılmaz: zincirin başka otellerinin sayfaları karışmasın.
"""
import asyncio, aiohttp, json, os, re, sys
from urllib.parse import urljoin, urlparse

sys.path.insert(0, os.path.dirname(__file__))
from crawl import KW, NEG  # noqa
from context import get, sentences, contexts, REVIEW_URL, REVIEW_TXT, UA  # noqa

PRI = re.compile(r"(colazion|breakfast|desayun|esmorzar|frühst|fruhst|petit-dej|ontbijt|ristorant|restaurant|dining|gastronom|"
                 r"servizi|services|serveis|servicios|leistung|faq|domande|preguntas|food|cucina|cocina|kueche|küche|menu|"
                 r"allerg|celiac|coeliac|celiach|gluten|zoeliak|zöliak|info|about|chi-siamo|amenit|facilit|ausstattung|"
                 r"diet|special|room-service|spa-and|bar)", re.I)
SKIP = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|zip|mp4|mp3|css|js|ico|xml|json)(\?|$)|/(wp-json|feed|tag|author|cart|"
                  r"checkout|login|account|booking|book-now|prenota|reservation|reserv|gallery|galerie|galleria|blog/page)", re.I)
PLATFORM = re.compile(r"(^|\.)(booking|airbnb|expedia|tripadvisor|hotels|agoda|trivago|kayak|hostelworld|vrbo|facebook|"
                      r"instagram|google|goo|linktr|wa|whatsapp|tiktok|twitter|x|linkedin|youtube|yelp)\.", re.I)


def norm_url(u):
    u = (u or "").strip()
    return u if not u or u.startswith("http") else "http://" + u


def links(html, base):
    from selectolax.lexbor import LexborHTMLParser as HP
    out = []
    for a in HP(html).css("a[href]"):
        h = urljoin(base, a.attributes.get("href") or "").split("#")[0]
        if h.startswith("http"): out.append((h, (a.text() or "")[:80]))
    return out


async def site(s, h, robots, maxp):
    url = norm_url(h.get("website"))
    res = dict(id=h["id"], name=h.get("name"), city=h.get("city"), country=h.get("country"), website=url,
               found=False, page="", contexts=[], status="", pages=0, robots_blocked=0)
    host = urlparse(url).netloc.lower()
    if not url or PLATFORM.search(host + "."):
        res["status"] = "platform_or_empty"; return res
    html, final, st = await get(s, url, robots)
    if not html and url.startswith("http://"):
        html, final, st = await get(s, "https://" + url[7:], robots)
    if not html:
        res["status"] = str(st); return res
    fu = urlparse(final); fhost = fu.netloc.lower()
    prefix = fu.path.rsplit("/", 1)[0] if fu.path.count("/") > 1 else ""
    if PLATFORM.search(fhost + "."):
        res["status"] = "platform_redirect"; return res
    found, pages_hit = [], []

    def scan(page_html, page_url):
        cx = contexts(sentences(page_html), KW)
        if cx:
            found.extend(cx); pages_hit.append(page_url)

    scan(html, final); res["pages"] = 1
    queue = []
    if not prefix:
        sm, _, _ = await get(s, f"{fu.scheme}://{fhost}/sitemap.xml", robots, timeout=15)
        if sm and "<loc>" in sm:
            locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sm)
            for sub in [l for l in locs if l.endswith(".xml")][:4]:
                x, _, _ = await get(s, sub, robots, timeout=15)
                if x and "<loc>" in x: locs += re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", x)
            queue += [l for l in locs if not l.endswith(".xml")]
    queue += [u for u, t in sorted(links(html, final), key=lambda x: not (PRI.search(x[0]) or PRI.search(x[1])))]
    ok = lambda u: urlparse(u).netloc.lower() == fhost and not SKIP.search(u) and urlparse(u).path.startswith(prefix)
    queue = sorted(dict.fromkeys(u for u in queue if ok(u)), key=lambda u: not PRI.search(u))
    seen = {final, url}
    for u in queue:
        if res["pages"] >= maxp or len(found) >= 3: break
        if u in seen: continue
        seen.add(u)
        ph, pf, pst = await get(s, u, robots, timeout=15)
        if pst == "robots": res["robots_blocked"] += 1; continue
        if not ph: continue
        res["pages"] += 1
        scan(ph, pf)
    if found:
        joined = " ".join(c["before"] + " " + c["match"] + " " + c["after"] for c in found)
        res.update(found=True, page=pages_hit[0], contexts=found[:3], status=200,
                   negated=bool(NEG.search(joined)),
                   review_like=bool(REVIEW_URL.search(pages_hit[0]) or REVIEW_TXT.search(joined)))
    else:
        res["status"] = "no_match"
    return res


async def main(inp, out, maxp):
    hs = [json.loads(l) for l in open(inp)]
    done = set()
    if os.path.exists(out):
        done = {json.loads(l)["id"] for l in open(out) if l.strip()}
    hs = [h for h in hs if h["id"] not in done]
    if os.environ.get("SHARDS"):
        k, n = int(os.environ["SHARD"]), int(os.environ["SHARDS"])
        hs = [h for i, h in enumerate(sorted(hs, key=lambda x: x["id"])) if i % n == k]
    sem, robots = asyncio.Semaphore(int(os.environ.get("CONC", "40"))), {}
    conn = aiohttp.TCPConnector(limit=80, limit_per_host=2, ttl_dns_cache=600)
    async with aiohttp.ClientSession(connector=conn, trust_env=True, headers={
            "User-Agent": UA, "Accept-Language": "en,it;q=0.8,es;q=0.7,de;q=0.6,fr;q=0.5"}) as s:
        async def safe(h):
            async with sem:
                try: return await asyncio.wait_for(site(s, h, robots, maxp), 240)
                except Exception as e:
                    return dict(id=h["id"], name=h.get("name"), website=h.get("website"), found=False,
                                status=type(e).__name__, contexts=[])
        k = f_ = 0
        with open(out, "a") as fo:
            for c in asyncio.as_completed([safe(h) for h in hs]):
                r = await c; k += 1; f_ += bool(r.get("found"))
                fo.write(json.dumps(r, ensure_ascii=False) + "\n"); fo.flush()
                if k % 100 == 0: print(f"{k}/{len(hs)} found={f_}", flush=True)
    print(f"DONE sites={len(hs)} found={f_}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 20))
