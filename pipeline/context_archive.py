"""Canlıda bulunamayan oteller için ikinci tur:
 1) bağlantı/zaman aşımı hatalarında canlı sayfayı uzun süreyle yeniden dener,
 2) olmazsa aynı kanıt sayfasının Common Crawl arşiv kopyasını (en yeni taramadan geriye) açar ve 3 cümleyi oradan alır.
Kullanım: python pipeline/context_archive.py ham_klasoru SHARD NSHARD cikti.jsonl
Çıktı satırları context.py ile aynı biçimde (+ source=live_retry|archive, crawl, archived).
"""
import asyncio, aiohttp, glob, gzip, json, os, re, sys, time, unicodedata
from urllib.parse import quote

sys.path.insert(0, "pipeline"); sys.path.insert(0, ".")
from context import sentences, contexts, get, norm_url, REVIEW_URL, REVIEW_TXT, NEG, KW, UA

CDX = "https://index.commoncrawl.org/{c}-index?url={u}&output=json&filter=status:200&limit=3"
DATA = "https://data.commoncrawl.org/"
RETRY_LIVE = re.compile(r"(Timeout|Connector|ClientResponseError|ServerDisconnected|^5\d\d$|429|202)")
pause = [0.0]


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "").lower() if not unicodedata.combining(c))


def name_pat(name):
    """Dernek listesinde otel adı: tam ad ya da adın ayırt edici en uzun kelimesi."""
    words = [w for w in re.findall(r"\w+", fold(name)) if len(w) >= 5 and w not in
             ("hotel", "hostel", "resort", "apartments", "residence", "pension", "guesthouse", "albergo", "hotels")]
    alts = [re.escape(fold(name))] + ([re.escape(max(words, key=len))] if words else [])
    return re.compile("|".join(alts), re.I)


class Folded:
    """contexts() için: aksan/büyük harf farkını yok sayarak arar."""
    def __init__(self, p): self.p = p
    def search(self, s): return self.p.search(fold(s))


def pdf_html(b):
    """PDF metnini cümle bölücünün anlayacağı basit HTML'e çevir (her satır ayrı paragraf)."""
    try:
        import io, html as H, pypdf
        rd = pypdf.PdfReader(io.BytesIO(b))
        txt = "\n".join((pg.extract_text() or "") for pg in rd.pages[:15])
        return "<html><body>" + "".join(f"<p>{H.escape(l)}</p>" for l in txt.splitlines() if l.strip()) + "</body></html>"
    except Exception:
        return None


async def cdx(s, crawl, url):
    for a in range(6):
        w = pause[0] - time.time()
        if w > 0: await asyncio.sleep(w)
        try:
            async with s.get(CDX.format(c=crawl, u=quote(url, safe="")), timeout=aiohttp.ClientTimeout(total=60)) as r:
                if r.status == 200:
                    return [json.loads(l) for l in (await r.text()).splitlines() if l.strip()]
                if r.status == 404: return []
                if r.status in (429, 503, 502, 504):
                    pause[0] = max(pause[0], time.time() + min(60, 3 * 2 ** a)); continue
                return []
        except Exception:
            await asyncio.sleep(3 * (a + 1))
    return None


async def warc(s, rec):
    off, ln = int(rec["offset"]), int(rec["length"])
    for a in range(5):
        try:
            async with s.get(DATA + rec["filename"], headers={"Range": f"bytes={off}-{off + ln - 1}"},
                             timeout=aiohttp.ClientTimeout(total=90)) as r:
                if r.status == 206:
                    data = gzip.decompress(await r.read())
                    p = data.split(b"\r\n\r\n", 2)
                    if len(p) < 3: return None
                    if p[2][:5] == b"%PDF-": return pdf_html(p[2])
                    m = re.search(rb"charset=([\w\-]+)", p[1], re.I)
                    try: return p[2].decode(m.group(1).decode() if m else "utf-8", "ignore")
                    except LookupError: return p[2].decode("utf-8", "ignore")
                if r.status in (403, 429, 500, 502, 503, 504):
                    await asyncio.sleep(min(60, 3 * 2 ** a)); continue
                return None
        except Exception:
            await asyncio.sleep(3 * (a + 1))
    return None


WMAP = json.load(open(os.environ["WARCMAP"])) if os.environ.get("WARCMAP") and os.path.exists(os.environ["WARCMAP"]) else {}
NO_CDX = os.environ.get("NO_CDX") == "1"
CMAP = json.load(open(os.environ["CRAWLMAP"])) if os.environ.get("CRAWLMAP") and os.path.exists(os.environ["CRAWLMAP"]) else {}


async def one(s, r, crawls, sem_live, sem_cc, robots):
    assoc = str(r.get("badge", "")).startswith("association")
    pat = Folded(name_pat(r.get("name"))) if assoc else KW
    ev = norm_url(r.get("evidence_url"))
    tried = list(r.get("tried", []))
    # 1) canlı yeniden deneme (uzun bekleme) — dernek sayfasında ad eşleşmesi gevşetildiği için onlarda da
    if ev and (RETRY_LIVE.search(str(r.get("status"))) or assoc):
        async with sem_live:
            html, final, st = await get(s, ev, robots, timeout=45)
        tried.append(f"retry {ev} -> {st}")
        if html:
            cx = contexts(sentences(html), pat)
            if cx: return dict(r, found=True, page=final, status=200, contexts=cx, source="live_retry", tried=tried)
    # 2a) ilk taramanın dizin kaydı varsa doğrudan arşivden çek (dizin sunucusuna sormadan)
    for rec in WMAP.get(ev, []) + ([] if ev == r.get("evidence_url") else WMAP.get(r.get("evidence_url") or "", [])):
        async with sem_cc:
            html = await warc(s, {"filename": rec["f"], "offset": rec["o"], "length": rec["l"]})
        if not html: tried.append(f"warc {rec['c']} -> fail"); continue
        cx = contexts(sentences(html), pat)
        if cx:
            tried.append(f"warc {rec['c']} {rec.get('t')} -> found")
            return dict(r, found=True, page=rec.get("u") or ev, status=200, contexts=cx, source="archive",
                        crawl=rec["c"], archived=rec.get("t"), tried=tried)
        tried.append(f"warc {rec['c']} -> no_match")
    # 2b) arşiv dizin sunucusu (yavaş; NO_CDX=1 ise atlanır)
    if ev and not NO_CDX:
        # ilk taramada sayfanın bulunduğu arşiv dönemi biliniyorsa yalnızca ona bak (otel başına 1 sorgu)
        known = CMAP.get(ev) or CMAP.get(r.get("evidence_url") or "")
        for c in (known[:2] if known else crawls[:4]):
            async with sem_cc:
                recs = await cdx(s, c, ev)
            if recs is None: tried.append(f"cdx {c} -> error"); continue
            for rec in recs[-2:][::-1]:
                async with sem_cc:
                    html = await warc(s, rec)
                if not html: continue
                cx = contexts(sentences(html), pat)
                if cx:
                    tried.append(f"archive {c} {rec.get('timestamp')} -> found")
                    return dict(r, found=True, page=rec.get("url") or ev, status=200, contexts=cx, source="archive",
                                crawl=c, archived=rec.get("timestamp"), tried=tried)
            if recs: tried.append(f"archive {c} -> no_match")
    return dict(r, tried=tried)


async def main(src, shard, n, out):
    rows = [json.loads(l) for f in sorted(glob.glob(f"{src}/**/*.jsonl", recursive=True)) for l in open(f)]
    rows = [x for x in rows if not x.get("found")]
    rows = sorted(rows, key=lambda x: str(x.get("id")))[shard::n]
    conn = aiohttp.TCPConnector(limit=60, limit_per_host=4)
    async with aiohttp.ClientSession(connector=conn, headers={"User-Agent": UA}) as s:
        crawls = []
        for a in range(8):
            try:
                async with s.get("https://index.commoncrawl.org/collinfo.json", timeout=aiohttp.ClientTimeout(total=60)) as r:
                    crawls = [c["id"] for c in await r.json()][:14]; break
            except Exception:
                await asyncio.sleep(5 * (a + 1))
        if not crawls:  # yedek: bilinen son taramalar
            crawls = ["CC-MAIN-2026-47", "CC-MAIN-2026-43", "CC-MAIN-2026-39", "CC-MAIN-2026-34"]
        print("crawls:", crawls[:3], "...", len(crawls), "rows:", len(rows), "warc map:", sum(1 for x in rows if WMAP.get(x.get("evidence_url") or "")), flush=True)
        sem_live, sem_cc, robots = asyncio.Semaphore(30), asyncio.Semaphore(12), {}

        async def safe(x):
            try: return await one(s, x, crawls, sem_live, sem_cc, robots)
            except Exception as e: return dict(x, tried=x.get("tried", []) + [f"error {type(e).__name__}"])
        k = f_ = 0
        with open(out, "w") as fo:
            for c in asyncio.as_completed([safe(x) for x in rows]):
                x = await c; k += 1; f_ += bool(x.get("found"))
                if x.get("found"):
                    j = " ".join(cc["before"] + " " + cc["match"] + " " + cc["after"] for cc in x["contexts"])
                    x["review_like"] = bool(REVIEW_URL.search(x.get("page") or "") or REVIEW_TXT.search(j))
                    x["negated"] = bool(NEG.search(j))
                fo.write(json.dumps(x, ensure_ascii=False) + "\n"); fo.flush()
                if k % 25 == 0: print(f"{k}/{len(rows)} found={f_}", flush=True)
    print(f"DONE shard={shard} rows={len(rows)} found={f_}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]))
