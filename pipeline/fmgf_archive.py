"""Canlıda okunamayan (bot engeli 403, bağlantı hatası vb.) otel siteleri için Common Crawl arşiv kopyası.

Kullanım: python pipeline/fmgf_archive.py girdi.jsonl canli_sonuc.jsonl cikti.jsonl [SAYFA=12]
Canlı sonucu found=False ve durumu hata olan otellerin sitesini Common Crawl'ın en yeni 3 taramasında arar
(CDX dizini), glutensiz ile ilgili olabilecek sayfaları (yemek/kahvaltı/restoran/SSS/hizmetler ve ana sayfa) arşivden açar.
Common Crawl robots.txt'ye uyan açık bir arşivdir; otel sitesine istek gönderilmez.
Çıktı satırı fmgf_check.py ile aynı biçimde (+ source=archive, crawl, archived=fetch zamanı).
"""
import asyncio, aiohttp, gzip, json, os, re, sys
from urllib.parse import urlparse, quote

sys.path.insert(0, os.path.dirname(__file__))
from crawl import KW, NEG  # noqa
from context import sentences, contexts, REVIEW_URL, REVIEW_TXT, UA  # noqa
from fmgf_check import PRI, SKIP, PLATFORM, norm_url  # noqa

CDX = "https://index.commoncrawl.org/{c}-index?url={u}&output=json&filter=status:200&filter=mime:text/html&limit=600"
FAIL = re.compile(r"^(403|401|429|5\d\d|robots|Client|Server|Timeout|TimeoutError|platform_redirect)")


def warc_html(raw):
    try: b = gzip.decompress(raw)
    except Exception: return None
    parts = b.split(b"\r\n\r\n", 2)
    if len(parts) < 3: return None
    head, body = parts[1], parts[2]
    m = re.search(rb"charset=([\w\-]+)", head, re.I) or re.search(rb'<meta[^>]+charset=["\']?([\w\-]+)', body[:3000], re.I)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try: return body.decode(enc, "replace")
    except LookupError: return body.decode("utf-8", "replace")


async def cdx(s, c, pat, sem):
    async with sem:
        for a in range(int(os.environ.get('CDX_TRIES', '5'))):
            try:
                async with s.get(CDX.format(c=c, u=quote(pat, safe="/*:.")), timeout=aiohttp.ClientTimeout(total=90)) as r:
                    if r.status == 404: return []
                    if r.status == 200:
                        return [json.loads(l) for l in (await r.text()).splitlines() if l.strip()]
                    await asyncio.sleep(3 * (a + 1))
            except Exception:
                await asyncio.sleep(3 * (a + 1))
        return None


async def warc(s, rec, sem):
    async with sem:
        off, ln = int(rec["offset"]), int(rec["length"])
        for a in range(5):
            try:
                async with s.get("https://data.commoncrawl.org/" + rec["filename"], timeout=aiohttp.ClientTimeout(total=60),
                                 headers={"Range": f"bytes={off}-{off + ln - 1}"}) as r:
                    if r.status in (200, 206): return await r.read()
                    await asyncio.sleep(2 ** a)
            except Exception:
                await asyncio.sleep(2 ** a)
        return None


async def one(s, h, crawls, maxp, sem_cdx, sem_w):
    url = norm_url(h["website"]); u = urlparse(url)
    host = u.netloc.lower()
    res = dict(id=h["id"], name=h.get("name"), city=h.get("city"), country=h.get("country"), website=url,
               found=False, page="", contexts=[], status="archive_none", source="archive", pages=0)
    if not host or PLATFORM.search(host + "."): res["status"] = "platform_or_empty"; return res
    prefix = u.path.rsplit("/", 1)[0] if u.path.count("/") > 1 else ""
    bare = host.removeprefix("www.")
    recs, used = {}, []
    for c in crawls:
        got = await cdx(s, c, f"{bare}{prefix}/*" if prefix else f"*.{bare}", sem_cdx)
        if got is None: res["status"] = "cdx_error"; continue
        for r in got:
            ru = r.get("url", "")
            if SKIP.search(ru) or (prefix and prefix not in urlparse(ru).path): continue
            if ru not in recs or r.get("timestamp", "") > recs[ru].get("timestamp", ""): recs[ru] = r
        if got: used.append(c)
        if len(used) >= 2 and len(recs) >= 40: break
    if not recs: return res
    home = lambda x: re.match(r"^https?://[^/]+/?([a-z]{2}(-[a-z]{2})?/?)?$", x.lower()) is not None
    order = sorted(recs, key=lambda x: (not PRI.search(x), not home(x), len(x)))
    found, page = [], ""
    for ru in order[:maxp]:
        raw = await warc(s, recs[ru], sem_w)
        html = warc_html(raw) if raw else None
        if not html: continue
        res["pages"] += 1
        cx = contexts(sentences(html), KW)
        if cx:
            if not page: page, res["crawl"], res["archived"] = ru, recs[ru].get("filename", "").split("/")[1], recs[ru].get("timestamp")
            found += cx
            if len(found) >= 3: break
    if found:
        joined = " ".join(c["before"] + " " + c["match"] + " " + c["after"] for c in found)
        res.update(found=True, page=page, contexts=found[:3], status=200, negated=bool(NEG.search(joined)),
                   review_like=bool(REVIEW_URL.search(page) or REVIEW_TXT.search(joined)))
    else:
        res["status"] = "archive_no_match"
    return res


async def main(inp, live, out, maxp):
    hs = [json.loads(l) for l in open(inp)]
    if live != "-":  # "-" = girdideki tüm oteller (önceden süzülmüş)
        L = {}
        for l in open(live):
            x = json.loads(l); L[x["id"]] = x
        hs = [h for h in hs if h["id"] in L and not L[h["id"]].get("found") and FAIL.search(str(L[h["id"]].get("status")))]
    if os.environ.get("SHARDS"):
        k, n = int(os.environ["SHARD"]), int(os.environ["SHARDS"])
        hs = [h for i, h in enumerate(sorted(hs, key=lambda x: x["id"])) if i % n == k]
    done = {json.loads(l)["id"] for l in open(out)} if os.path.exists(out) else set()
    hs = [h for h in hs if h["id"] not in done]
    print("archive todo:", len(hs), flush=True)
    async with aiohttp.ClientSession(headers={"User-Agent": UA}, trust_env=True) as s:
        async with s.get("https://index.commoncrawl.org/collinfo.json", timeout=aiohttp.ClientTimeout(total=60)) as r:
            crawls = [c["id"] for c in await r.json()][:3]
        sem_cdx, sem_w, sem_site = asyncio.Semaphore(int(os.environ.get('CDX_CONC', '2'))), asyncio.Semaphore(8), asyncio.Semaphore(4)
        k = f_ = 0
        with open(out, "a") as fo:
            async def safe(h):
                try:
                    async with sem_site: return await asyncio.wait_for(one(s, h, crawls, maxp, sem_cdx, sem_w), int(os.environ.get('SITE_TIMEOUT', '600')))
                except Exception as e: return dict(id=h["id"], name=h.get("name"), found=False, status="err:" + type(e).__name__, contexts=[])
            for c in asyncio.as_completed([safe(h) for h in hs]):
                r = await c; k += 1; f_ += bool(r.get("found"))
                fo.write(json.dumps(r, ensure_ascii=False) + "\n"); fo.flush()
                if k % 50 == 0: print(f"{k}/{len(hs)} found={f_}", flush=True)
    print(f"DONE archive={len(hs)} found={f_}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else 12))
