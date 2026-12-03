"""Adım 3 (nazik + kaldığı yerden devam eden sürüm) — seçilen arşiv sayfalarını byte-aralığıyla çek, glutensiz ara.
Kullanım: python pipeline/fetch_shard.py PART NPARTS PER_SITE BUDGET_MIN CONCURRENCY
Girdi: out/idx_*.parquet, (varsa) out/done_hosts.txt
Çıktı: out/hits_PART.jsonl — her site bittikçe satır eklenir (iş yarıda kesilse de sonuçlar kalır)
Common Crawl 503/429 dönerse herkes için ortak bir bekleme süresi başlatılır ve hız düşürülür.
"""
import asyncio, aiohttp, gzip, json, os, re, sys, time, zlib
import duckdb
from selectolax.lexbor import LexborHTMLParser as HP
sys.path.insert(0, "pipeline")
from crawl import NEG, snippets

part, nparts, PER_SITE, BUDGET, CONC = (int(x) for x in sys.argv[1:6])
BASE = "https://data.commoncrawl.org/"
UA = "GFHotelFinder/0.2 (open dataset for coeliac travellers)"
PRI = (r"(colazion|breakfast|desayun|esmorzar|petit-d|fruhst|frühst|ontbijt|pequeno-almo|cafe-da-manha|kahvalt|"
       r"ristorant|restaurant|dining|gastronom|servizi|services|serveis|servicios|leistung|faq|domande|preguntas|"
       r"food|cucina|menu|allerg|celiac|coeliac|zoeliak|zöliak|gluten|glutine|amenit|facilit|ausstattung)")
t0 = time.time()
done = set(open("out/done_hosts.txt").read().split()) if os.path.exists("out/done_hosts.txt") else set()

con = duckdb.connect()
rows = con.execute(f"""
SELECT host, url, warc_filename, off, len, crawl FROM (
  SELECT *, row_number() OVER (PARTITION BY host ORDER BY score, length(url)) AS rk FROM (
    SELECT *, CASE WHEN regexp_matches(lower(url), '{PRI}') THEN 0 ELSE 1 END AS score FROM (
      SELECT *, row_number() OVER (PARTITION BY url ORDER BY fetch_time DESC) AS r FROM 'out/idx_*.parquet') WHERE r = 1))
WHERE rk <= {PER_SITE} AND hash(host) % {nparts} = {part}
ORDER BY host""").fetchall()
sites = {}
for h, *rest in rows:
    if h not in done: sites.setdefault(h, []).append(rest)
print(f"part {part}: sites={len(sites)} (skipped done={len(done)}) pages={sum(map(len, sites.values()))}", flush=True)

pause_until = 0.0
stats = {"ok": 0, "fail": 0, "slow": 0}
import collections
reasons = collections.Counter()

def body_of(raw):
    data = gzip.decompress(raw)
    p = data.split(b"\r\n\r\n", 2)
    if len(p) < 3: return ""
    m = re.search(rb"charset=([\w\-]+)", p[1], re.I)
    try: return p[2].decode(m.group(1).decode() if m else "utf-8", "ignore")
    except LookupError: return p[2].decode("utf-8", "ignore")

def text_of(html):
    tr = HP(html)
    for n in tr.css("script,style,noscript"): n.decompose()
    return tr.body.text(separator=" ") if tr.body else ""

async def fetch(s, url, wf, off, ln, sem):
    global pause_until
    async with sem:
        for a in range(10):
            wait = pause_until - time.time()
            if wait > 0: await asyncio.sleep(wait)
            try:
                async with s.get(BASE + wf, headers={"Range": f"bytes={off}-{off + ln - 1}"},
                                 timeout=aiohttp.ClientTimeout(total=60)) as r:
                    if r.status == 206:
                        stats["ok"] += 1
                        return text_of(body_of(await r.read()))
                    if r.status in (403, 429, 500, 502, 503, 504):
                        stats["slow"] += 1
                        pause_until = max(pause_until, time.time() + min(60, 2 ** a))   # herkes yavaşlar
                        continue
                    reasons[f"http{r.status}"] += 1
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError, zlib.error, OSError) as e:
                reasons[type(e).__name__] += 1
                await asyncio.sleep(min(30, 2 ** a))
        stats["fail"] += 1
        return None

async def do_site(s, host, pages, sem, out):
    texts = await asyncio.gather(*(fetch(s, u, wf, off, ln, sem) for u, wf, off, ln, c in pages))
    hits = []
    for (u, wf, off, ln, c), tx in zip(pages, texts):
        if tx: hits += [{"url": u, "crawl": c, "snippet": x, "negated": bool(NEG.search(x))} for x in snippets(tx)]
    rec = {"host": host, "pages": sum(1 for x in texts if x is not None), "failed": sum(1 for x in texts if x is None),
           "hits": hits[:8]}
    out.write(json.dumps(rec, ensure_ascii=False) + "\n"); out.flush()

async def main():
    sem = asyncio.Semaphore(CONC)
    items = list(sites.items())
    async with aiohttp.ClientSession(headers={"User-Agent": UA}, connector=aiohttp.TCPConnector(limit=CONC + 8)) as s:
        with open(f"out/hits_{part}.jsonl", "a") as out:
            for i in range(0, len(items), 100):
                if time.time() - t0 > BUDGET * 60:
                    print(f"time budget reached at site {i}/{len(items)}", flush=True); break
                await asyncio.gather(*(do_site(s, h, p, sem, out) for h, p in items[i:i + 100]))
                if (i // 100) % 20 == 0:
                    el = time.time() - t0
                    print(f"{i+100}/{len(items)} sites ok={stats['ok']} fail={stats['fail']} slowdowns={stats['slow']} "
                          f"{el:.0f}s ({stats['ok']/max(el,1):.1f} pages/s)", flush=True)
    print("REASONS", dict(reasons.most_common(10)), flush=True)
    print("DONE", stats, f"{time.time()-t0:.0f}s", flush=True)

asyncio.run(main())
