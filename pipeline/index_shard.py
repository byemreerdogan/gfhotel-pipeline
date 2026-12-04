"""Adım 2 (nazik sürüm) — Common Crawl URL dizin dosyalarını BÜTÜN olarak indir (dosya başına tek istek),
yerelde otel sitelerinin sayfalarını süz, dosyayı sil.
Kullanım: python pipeline/index_shard.py SHARD NSHARDS CRAWLS(virgüllü)
Girdi: state/domains.parquet, state/done_hosts.txt.gz (zaten okunmuş siteler atlanır)   Çıktı: out/idx_SHARD.parquet
"""
import sys, time, gzip, os, subprocess, urllib.request
import duckdb

shard, nshards, crawls = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3].split(",")
BASE = "https://data.commoncrawl.org/"
UA = "GFHotelFinder/0.2 (open dataset for coeliac travellers)"
PRI = (r"(colazion|breakfast|desayun|esmorzar|petit-d|fruhst|frühst|ontbijt|pequeno-almo|cafe-da-manha|kahvalt|"
       r"ristorant|restaurant|dining|gastronom|servizi|services|serveis|servicios|leistung|faq|domande|preguntas|"
       r"food|cucina|menu|allerg|celiac|coeliac|zoeliak|zöliak|gluten|glutine|amenit|facilit|ausstattung|"
       r"about|info|meal|board|pension|diet|eat|bar|cafe|cuisine|kulinar|essen|speise|polic|service|pranzo|cena|dinner|lunch|"
       r"brunch|buffet|kitchen|kuchni|sniadan|śniadan|reggeli|doru[cč]ak|sn[ií]dan|mic-dejun|zavtrak|restoran|prinogo|"
       r"%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%e9%a4%90|%ec%a1%b0%ec%8b%9d|%d0%b7%d0%b0%d0%b2%d1%82%d1%80%d0%b0%d0%ba|"
       r"朝食|早餐|餐厅|餐廳|조식|завтрак|ресторан|πρωιν|εστιατ)")

def get(url, dest=None):
    """curl ile, Common Crawl'ın önerdiği gibi 1 sn aralıklı yeniden deneme."""
    cmd = ["curl", "-sS", "-f", "-A", UA, "--retry", "200", "--retry-all-errors", "--retry-delay", "2",
           "--retry-max-time", "1800", "-o", dest or "-", url]
    r = subprocess.run(cmd, capture_output=dest is None, timeout=2400)
    if r.returncode != 0: raise RuntimeError(f"curl failed {r.returncode} {url}")
    return r.stdout

# Ek mod (EXTRA_HOSTS=dosya): HTML sadece listedeki (okunamamış ama alan adı yaşayan) siteler için,
# PDF ise tüm otel siteleri için (menü/kahvaltı/alerjen PDF'leri) aranır.
PDFPRI = (r"(menu|men%c3%b9|carta|karte|speise|colazion|breakfast|desayun|fruhst|fr%c3%bchst|petit|dejeuner|d%c3%a9jeuner|"
          r"ristorant|restaurant|dining|food|cucina|allerg|celiac|coeliac|zoeliak|z%c3%b6liak|gluten|glutine|diet|buffet|"
          r"kitchen|bar|wine|lunch|dinner|pranzo|cena|brunch|faq|info|servizi|services|kahvalt|sniadan|reggeli|ontbijt|"
          r"%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%ec%a1%b0%ec%8b%9d)")
EXTRA = os.environ.get("EXTRA_HOSTS", "")
os.makedirs('out', exist_ok=True)
con = duckdb.connect()
if EXTRA:
    con.execute(f"""CREATE TABLE doms AS SELECT d.host, d.reg_domain, (e.column0 IS NOT NULL) AS html_ok, d.kind = 'chain' AS is_chain
      FROM 'state/domains.parquet' d LEFT JOIN read_csv('{EXTRA}', header=false, columns={{'column0':'VARCHAR'}}) e ON d.host = e.column0
      WHERE d.kind <> 'platform'""")
else:
    con.execute("""CREATE TABLE doms AS SELECT host, reg_domain, true AS html_ok, false AS is_chain FROM 'state/domains.parquet'
      WHERE kind <> 'platform' AND (os_skip_done = 0 OR host NOT IN (SELECT column0 FROM read_csv('state/done_hosts.txt.gz', header=false, columns={'column0':'VARCHAR'})))""".replace("os_skip_done", os.environ.get("SKIP_DONE", "1")))
# zincirlerde her otelin sayfası anahtarla seçilir; burada adres süzgeci uygulanmaz (otelin ana sayfası da gerekli)
PDFCOND = (f"OR (i.content_mime_detected = 'application/pdf' AND regexp_matches(lower(i.url), '{PDFPRI}')) "
           f"OR (d.is_chain AND i.content_mime_detected LIKE '%html%' AND regexp_matches(lower(i.url), '{PRI}|overview|hotel-?detail|property|hotel-information|amenities'))") if EXTRA else ""
print("hosts to look for:", con.execute("SELECT count(*) FROM doms").fetchall()[0][0], flush=True)
con.execute("CREATE TABLE res (crawl VARCHAR, url VARCHAR, host VARCHAR, fetch_time TIMESTAMP, warc_filename VARCHAR, off BIGINT, len BIGINT, mime VARCHAR)")
t = time.time()
for c in crawls:
    paths = sorted(p for p in gzip.decompress(get(f"{BASE}crawl-data/{c}/cc-index-table.paths.gz")).decode().split()
                   if "/subset=warc/" in p)
    mine = [p for i, p in enumerate(paths) if i % nshards == shard]
    for k, p in enumerate(mine):
        local = "/tmp/idx.parquet"
        for attempt in range(3):
            try:
                get(BASE + p, local)
                con.execute(f"""INSERT INTO res
                  SELECT '{c}', i.url, d.host, i.fetch_time, i.warc_filename, i.warc_record_offset, i.warc_record_length, i.content_mime_detected
                  FROM read_parquet('{local}') i
                  JOIN doms d ON i.url_host_registered_domain = d.reg_domain
                             AND (i.url_host_name = d.host OR i.url_host_name = 'www.' || d.host)
                  WHERE i.fetch_status = 200 AND (
                    (d.html_ok AND i.content_mime_detected LIKE '%html%'
                     AND (regexp_matches(lower(i.url), '{PRI}') OR regexp_matches(i.url, '^https?://[^/]+/?([a-z]{{2}}/?)?$')))
                    {PDFCOND})""")
                break
            except Exception as e:
                print("retry", p[-50:], str(e)[:150], flush=True); time.sleep(30 * (attempt + 1))
        else:
            print("FAILED", p, flush=True)
        if os.path.exists(local): os.remove(local)
        n = con.execute("SELECT count(*) FROM res").fetchall()[0][0]
        print(f"{c} {k+1}/{len(mine)} rows={n} {time.time()-t:.0f}s", flush=True)
con.execute(f"COPY res TO 'out/idx_{shard}.parquet' (FORMAT parquet)")
print("done", con.execute("SELECT count(*), count(DISTINCT host) FROM res").fetchall()[0], f"{time.time()-t:.0f}s")
