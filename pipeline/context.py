"""Bağlam tablosu: yayınlanan her otelin kanıt sayfasını yeniden açar, glutensiz ifadeyi
önceki + kendisi + sonraki cümleyle (3 cümle) ve sayfa adresiyle kaydeder.

Kullanım: python pipeline/context.py hotels.json SHARD NSHARD cikti.jsonl
Kanıt sayfası açılmazsa / ifade artık yoksa otelin ana sayfasına bakılır; yine yoksa found=False.
Dernek rozetli otellerde kanıt sayfası dernek listesidir: orada glutensiz kelimesi yerine otel adı aranır.
robots.txt'ye uyulur; giriş/bot engeli aşılmaz.
"""
import asyncio, aiohttp, json, re, sys
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
from selectolax.lexbor import LexborHTMLParser as HP

sys.path.insert(0, "pipeline"); sys.path.insert(0, ".")
from crawl import KW, NEG  # noqa  (aynı çok dilli anahtar kelime listesi)

UA = "Mozilla/5.0 (compatible; GFHotelFinder/0.2; research for coeliac travellers)"
BLOCK = "p,div,li,td,th,h1,h2,h3,h4,h5,h6,br,tr,section,article,dd,dt,blockquote,option,figcaption"
SPLIT = re.compile(r"(?<=[.!?…。！？])\s+|(?<=[。！？])|\n+")
REVIEW_URL = re.compile(r"(review|testimonial|guestbook|gaestebuch|gästebuch|recensioni|opiniones|opinioni|avis|bewertung|"
                        r"tripadvisor|feedback|ospiti-dicono|livre-d-or|libro-de-visitas)", re.I)
REVIEW_TXT = re.compile(r"(\b\d(?:[.,]\d)?\s*/\s*(?:5|10)\b|★|stars?\b|reviewed|stayed\s+(?:here|in)|we\s+stayed|"
                        r"our\s+stay|recensione|ha\s+scritto|wrote\s+a\s+review|tripadvisor)", re.I)
MAXS = 450  # tek "cümle" en fazla bu kadar karakter (menü/liste gibi uzun bloklar kırpılır)


def sentences(html):
    t = HP(html)
    for n in t.css("script,style,noscript,svg,iframe,template"): n.decompose()
    for n in t.css(BLOCK): n.insert_before("\n"); n.insert_after("\n")
    body = t.body.text(separator=" ") if t.body else ""
    out = []
    for s in SPLIT.split(body):
        s = re.sub(r"\s+", " ", s or "").strip()
        if len(s) >= 2: out.append(s if len(s) <= MAXS else s[:MAXS] + "…")
    return out


def contexts(sents, pat, limit=3):
    res, used = [], set()
    for i, s in enumerate(sents):
        if pat.search(s) and i not in used:
            lo, hi = max(0, i - 1), min(len(sents), i + 2)
            used.update(range(lo, hi))
            res.append({"before": sents[i - 1] if i > 0 else "", "match": s,
                        "after": sents[i + 1] if i + 1 < len(sents) else ""})
            if len(res) >= limit: break
    return res


async def get(s, u, robots, timeout=20):
    host = urlparse(u).netloc
    if host not in robots:
        rp = None
        try:
            async with s.get(f"{urlparse(u).scheme or 'https'}://{host}/robots.txt",
                             timeout=aiohttp.ClientTimeout(total=10), ssl=False) as r:
                if r.status == 200:
                    rp = RobotFileParser(); rp.parse((await r.text(errors="ignore")).splitlines())
        except Exception:
            pass
        robots[host] = rp
    rp = robots[host]
    try:
        if rp and not rp.can_fetch(UA, u): return None, u, "robots"
    except Exception:
        pass
    try:
        async with s.get(u, timeout=aiohttp.ClientTimeout(total=timeout), ssl=False, allow_redirects=True) as r:
            if r.status != 200: return None, str(r.url), r.status
            ct = r.headers.get("content-type", "")
            b = bytearray()  # content.read(n) yalnızca ilk parçayı döndürür; sayfanın tamamını oku
            async for ch in r.content.iter_chunked(65536):
                b += ch
                if len(b) > 4_000_000: break
            b = bytes(b)
            h = b.decode(r.charset or "utf-8", "ignore")
            if "html" not in ct and "<html" not in h[:1000].lower(): return None, str(r.url), "not_html"
            return h, str(r.url), 200
    except Exception as e:
        return None, u, type(e).__name__


def norm_url(u):
    u = (u or "").strip()
    return u if not u or u.startswith("http") else "http://" + u


async def one(s, h, sem, robots):
    async with sem:
        assoc = str(h.get("badge", "")).startswith("association")
        name = (h.get("name") or "").strip()
        pat = re.compile(re.escape(name), re.I) if assoc and len(name) >= 4 else KW
        tried, res = [], dict(id=h.get("id"), name=name, city=h.get("city"), country=h.get("country"),
                              website=h.get("website"), badge=h.get("badge"), old_quote=h.get("quote", ""),
                              evidence_url=h.get("evidence_url"), found=False, page="", status="", contexts=[])
        cands = [norm_url(h.get("evidence_url"))]
        if not assoc: cands.append(norm_url(h.get("website")))
        for u in dict.fromkeys(c for c in cands if c):
            html, final, st = await get(s, u, robots)
            tried.append(f"{u} -> {st}")
            if not html: continue
            cx = contexts(sentences(html), pat)
            if cx:
                res.update(found=True, page=final, status=200, contexts=cx)
                break
            res["status"] = "no_match"
        if not res["found"] and not res["status"]:
            res["status"] = tried[-1].split(" -> ")[-1] if tried else "no_url"
        res["tried"] = tried
        joined = " ".join(c["before"] + " " + c["match"] + " " + c["after"] for c in res["contexts"])
        res["review_like"] = bool(REVIEW_URL.search(res["page"] or "") or REVIEW_TXT.search(joined))
        res["negated"] = bool(NEG.search(joined))
        return res


async def main(inp, shard, n, out):
    hs = json.load(open(inp))
    if isinstance(hs, dict): hs = hs.get("hotels", list(hs.values()))
    hs = hs[shard::n]
    sem, robots = asyncio.Semaphore(80), {}
    conn = aiohttp.TCPConnector(limit=120, limit_per_host=2, ttl_dns_cache=600)
    async with aiohttp.ClientSession(connector=conn, headers={
            "User-Agent": UA, "Accept-Language": "en,it;q=0.8,es;q=0.7,de;q=0.6,fr;q=0.5"}) as s:
        async def safe(h):
            try: return await one(s, h, sem, robots)
            except Exception as e: return dict(id=h.get("id"), name=h.get("name"), found=False, status=type(e).__name__, contexts=[])
        k = f_ = 0
        with open(out, "w") as fo:
            for c in asyncio.as_completed([safe(h) for h in hs]):
                r = await c; k += 1; f_ += r["found"]
                fo.write(json.dumps(r, ensure_ascii=False) + "\n")
                if k % 200 == 0: print(f"{k}/{len(hs)} found={f_}", flush=True)
    print(f"DONE shard={shard} hotels={len(hs)} found={f_}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]))
