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
PER_HOTEL = int(os.environ.get("PER_HOTEL", "4"))
PDF_PER_SITE = int(os.environ.get("PDF_PER_SITE", "3"))
BASE = "https://data.commoncrawl.org/"
UA = "GFHotelFinder/0.2 (open dataset for coeliac travellers)"
PRI = (r"(colazion|breakfast|desayun|esmorzar|petit-d|fruhst|frühst|ontbijt|pequeno-almo|cafe-da-manha|kahvalt|"
       r"ristorant|restaurant|dining|gastronom|servizi|services|serveis|servicios|leistung|faq|domande|preguntas|"
       r"food|cucina|menu|allerg|celiac|coeliac|zoeliak|zöliak|gluten|glutine|amenit|facilit|ausstattung|"
       r"about|info|meal|board|pension|diet|eat|bar|cafe|cuisine|kulinar|essen|speise|polic|service|pranzo|cena|dinner|lunch|"
       r"brunch|buffet|kitchen|kuchni|sniadan|śniadan|reggeli|doru[cč]ak|sn[ií]dan|mic-dejun|zavtrak|restoran|prinogo|"
       r"%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%e9%a4%90|%ec%a1%b0%ec%8b%9d|%d0%b7%d0%b0%d0%b2%d1%82%d1%80%d0%b0%d0%ba|"
       r"朝食|早餐|餐厅|餐廳|조식|завтрак|ресторан|πρωιν|εστιατ)")
PRI0 = (r"(colazion|breakfast|desayun|esmorzar|petit-d|fruhst|frühst|ontbijt|pequeno-almo|cafe-da-manha|kahvalt|"
        r"ristorant|restaurant|dining|gastronom|food|cucina|menu|allerg|celiac|coeliac|zoeliak|zöliak|gluten|glutine|"
        r"meal|diet|cuisine|kulinar|speise|buffet|kitchen|sniadan|śniadan|reggeli|doru[cč]ak|sn[ií]dan|mic-dejun|zavtrak|restoran|"
        r"%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%ec%a1%b0%ec%8b%9d|朝食|早餐|餐厅|餐廳|조식|завтрак|ресторан|πρωιν|εστιατ)")
t0 = time.time()
done = set(open("out/done_hosts.txt").read().split()) if os.path.exists("out/done_hosts.txt") else set()

con = duckdb.connect()
# Zincir oteller: her otelin kendi sayfa anahtarı (yolundaki en uzun parça) ayrı bir "site" gibi ele alınır.
con.execute("CREATE TABLE ch AS SELECT DISTINCT host, key FROM 'state/chain_keys.parquet'")
rows = con.execute(f"""
WITH idx AS (SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY url ORDER BY fetch_time DESC) AS r FROM read_parquet('out/idx_*.parquet', union_by_name=true)) WHERE r = 1),
sc0 AS (SELECT *, coalesce(mime, 'text/html') = 'application/pdf' AS is_pdf FROM idx),
sc AS (SELECT *, CASE WHEN regexp_matches(lower(url), '{PRI0}') THEN 0 WHEN regexp_matches(lower(url), '{PRI}') THEN 1 ELSE 2 END AS score FROM sc0),
k AS (SELECT sc.*, sc.host AS key, CASE WHEN is_pdf THEN {PDF_PER_SITE} ELSE {PER_SITE} END AS lim FROM sc WHERE sc.host NOT IN (SELECT host FROM ch)
      UNION ALL
      SELECT sc.*, ch.key AS key, {PER_HOTEL} AS lim FROM sc JOIN ch ON sc.host = ch.host AND contains(lower(sc.url), '/' || ch.key))
SELECT host, key, url, warc_filename, off, len, crawl FROM (
  SELECT *, row_number() OVER (PARTITION BY host, key, is_pdf ORDER BY score, length(url)) AS rk FROM k)
WHERE rk <= lim AND hash(host || key) % {nparts} = {part}
ORDER BY host, key""").fetchall()
sites = {}
for h, key, *rest in rows:
    if h not in done: sites.setdefault((h, key), []).append(rest)
print(f"part {part}: sites={len(sites)} (chain hotel pages={sum(1 for h, k in sites if h != k)}, skipped done={len(done)}) "
      f"pages={sum(map(len, sites.values()))}", flush=True)

pause_until = 0.0
stats = {"ok": 0, "fail": 0, "slow": 0}
import collections
reasons = collections.Counter()

def pdf_text(b):
    try:
        import io, pypdf
        rd = pypdf.PdfReader(io.BytesIO(b))
        return " ".join((pg.extract_text() or "") for pg in rd.pages[:12])
    except Exception:
        reasons["pdf_unreadable"] += 1
        return ""

def body_of(raw):
    data = gzip.decompress(raw)
    p = data.split(b"\r\n\r\n", 2)
    if len(p) < 3: return ""
    if p[2][:5] == b"%PDF-": return ("PDF", p[2])
    m = re.search(rb"charset=([\w\-]+)", p[1], re.I)
    try: return p[2].decode(m.group(1).decode() if m else "utf-8", "ignore")
    except LookupError: return p[2].decode("utf-8", "ignore")

def text_of(html):
    if isinstance(html, tuple): return pdf_text(html[1])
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

async def do_site(s, site_key, pages, sem, out):
    host, key = site_key
    texts = await asyncio.gather(*(fetch(s, u, wf, off, ln, sem) for u, wf, off, ln, c in pages))
    hits = []
    for (u, wf, off, ln, c), tx in zip(pages, texts):
        if tx: hits += [{"url": u, "crawl": c, "snippet": x, "negated": bool(NEG.search(x))} for x in snippets(tx)]
    rec = {"host": host, **({"key": key} if key != host else {}), "pages": sum(1 for x in texts if x is not None), "failed": sum(1 for x in texts if x is None),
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
