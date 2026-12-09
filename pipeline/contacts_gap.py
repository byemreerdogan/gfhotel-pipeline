"""İletişim toplayıcı — İKİNCİ TUR: ilk turda gönderilebilir e-postası çıkmayan oteller.

Kullanım (sırayla; her adım kaldığı yerden devam eder):
  python pipeline/contacts_gap.py gaplist  BASE.jsonl PREV_DIR GAP.jsonl
  python pipeline/contacts_gap.py verify   GAP.jsonl OUT.jsonl      # başka alan adlı adaylar: o alan adının sitesi bu otelin mi?
  python pipeline/contacts_gap.py alt      GAP.jsonl OUT.jsonl      # Overture'daki ikinci siteler + ulaşılamayanları uzun süreyle tekrar
  python pipeline/contacts_gap.py ccindex  GAP.jsonl OUT.parquet --crawls A,B,..  [--workers 4]
  python pipeline/contacts_gap.py archive  GAP.jsonl IDX.parquet OUT.jsonl
  python pipeline/contacts_gap.py final    BASE.jsonl GAP_OUT_DIR OUT_DIR

Doğruluk kuralları:
  - Başka alan adlı adres ancak o alan adının kendi sitesinin BAŞLIĞINDA / site adında otelin ayırt edici adı geçiyorsa
    kabul edilir (web ajansının portföy sayfası bu testi geçemez). Gövdede geçmesi yetmez.
  - Arşiv/ikinci site adresleri ilk turdaki aynı puanlama ve MX kontrolünden geçer.
  - Farklı sitelerdeki birden çok otelde görünen (ajans tipi) adres gönderim listesine girmez.
"""
import argparse, asyncio, csv, glob, json, os, re, sys, time, unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import contacts as C

GENERIC = set("""hotel hotels hôtel hostel hostal hotell otel resort resorts spa apartments apartment apartamentos appartamenti
residence residenza residencia pension pensione pensión guesthouse guest house inn lodge suites suite rooms room camere
albergo locanda agriturismo masseria villa villas casa castle castello schloss gasthof gasthaus landhaus boutique palace
palazzo grand park plaza garden gardens beach mare sea view bay club golf country house manor b&b bed breakfast the and
del della delle dei di da la le les el los las das der die und et y de du au aux zum zur am im an by on of at""".split())

def fold(s):
    return "".join(ch for ch in unicodedata.normalize("NFKD", (s or "").lower()) if not unicodedata.combining(ch))

def name_tokens(name):
    return [w for w in re.findall(r"[a-z0-9]+", fold(name)) if len(w) >= 4 and w not in GENERIC]

def jl(path):
    for l in open(path, encoding="utf-8"):
        if l.strip(): yield json.loads(l)

def write_jl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False) + "\n")

# ------------------------------------------------------------------ gaplist
def gaplist(a):
    base = {r["id"]: r for r in jl(a.base)}
    inp = {r["id"]: r for r in jl(glob.glob(os.path.join(a.prev, "**", "input.jsonl"), recursive=True)[0])}
    low = defaultdict(set)   # ilk turdaki tüm adaylar (düşük güvenliler dahil)
    for p in glob.glob(os.path.join(a.prev, "**", "contacts_*.jsonl"), recursive=True):
        for r in jl(p):
            for e in r.get("emails", []): low[r["id"]].add(e["email"])
    for p in glob.glob(os.path.join(a.prev, "**", "archive_*.jsonl"), recursive=True):
        for r in jl(p):
            for e in r.get("archive_emails", []): low[r["id"]].add(e["email"])
    for p in glob.glob(os.path.join(a.prev, "**", "overture.jsonl"), recursive=True):
        for r in jl(p):
            for e in r.get("emails", []):
                c = C.clean_email(e or "")
                if c: low[r["id"]].add(c)
    out = []
    for hid, r in base.items():
        if r["contact_status"] == "email": continue
        h = inp.get(hid, {})
        out.append(dict(id=hid, name=r["name"], city=r["city"], country_code=r["country_code"], badge=r.get("badge"),
                        website=r["website"], final_url=r.get("final_url", ""), evidence_url=h.get("evidence_url") or "",
                        site_status=r["site_status"], chain_domain=r.get("chain_domain", False),
                        overture_websites=[w for w in (r.get("overture_websites") or "").split("; ") if w],
                        candidates=sorted(low.get(hid, []))))
    write_jl(a.out, out)
    print("eksik otel:", len(out), dict(Counter(x["site_status"] for x in out).most_common()))

# ------------------------------------------------------------------ ortak: oturum
def session(timeout=25):
    import aiohttp
    return aiohttp.ClientSession(
        headers={"User-Agent": C.UA, "Accept-Language": "en;q=0.9,*;q=0.5"}, trust_env=C.TRUST_ENV,
        connector=aiohttp.TCPConnector(limit=80, limit_per_host=2, ttl_dns_cache=600))

# ------------------------------------------------------------------ verify
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
SITE_NAME_RE = re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:site_name|og:title|application-name)["\'][^>]*content=["\']([^"\']+)', re.I)

def head_names(html):
    t = " ".join(TITLE_RE.findall(html[:200000])[:1] + SITE_NAME_RE.findall(html[:200000])[:3])
    return fold(re.sub(r"\s+", " ", t))

def title_matches(hotel_name, head, city=""):
    city_toks = set(re.findall(r"[a-z0-9]+", fold(city)))
    toks = [t for t in name_tokens(hotel_name) if t not in city_toks]   # şehir adı kanıt sayılmaz
    full = re.sub(r"\s+", " ", fold(hotel_name)).strip()
    if full and len(full) >= 6 and full in head and toks: return True
    if not toks: return False
    hit = [t for t in toks if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", head)]
    return len(hit) >= 2 or (hit and max(len(t) for t in hit) >= 6) or (len(toks) == 1 and hit)

async def verify(a):
    gap = list(jl(a.gap))
    work = defaultdict(list)    # e-posta alan adı -> [(otel, email)]
    for g in gap:
        sregs = {C.regdom(C.norm_url(u)) for u in [g["website"], g["final_url"]] + g["overture_websites"] if C.norm_url(u)}
        for e in g["candidates"]:
            dom = e.split("@")[1]; dreg = C.regdom(dom)
            if dreg in sregs or dom in C.FREEMAIL or dreg in C.FREEMAIL or dreg in C.PLATFORM: continue
            if C.role_score(e.split("@")[0]) == 0: continue
            work[dreg].append((g, e))
    print("doğrulanacak alan adı:", len(work), "aday:", sum(len(v) for v in work.values()), flush=True)
    robots = {}
    sem = asyncio.Semaphore(40)
    res = []
    async with session() as s:
        net = C.Net(s)
        async def one(dreg):
            async with sem:
                head = ""
                for u in (f"https://{dreg}/", f"https://www.{dreg}/", f"http://{dreg}/"):
                    p = urlparse(u)
                    rp, _ = await C.robots_for(net, f"{p.scheme}://{p.netloc}", robots)
                    if not rp.can_fetch(C.UA, u): continue
                    html, final, st = await net.get(u)
                    if html:
                        if C.regdom(final) != dreg and C.regdom(final) not in (C.regdom(C.norm_url(g["website"]) or "x.invalid") for g, _ in work[dreg]):
                            head = ""   # başka bir siteye yönlendi: kanıt sayılmaz
                        else:
                            head = head_names(html)
                        break
                out = []
                for g, e in work[dreg]:
                    ok = bool(head and title_matches(g["name"], head, g.get("city") or ""))
                    out.append(dict(id=g["id"], email=e, verified=ok, email_domain_title=head[:160]))
                return out
        try:
            for i, c in enumerate(asyncio.as_completed([asyncio.wait_for(one(d), 90) for d in work]), 1):
                try: res += await c
                except Exception: pass
                if i % 200 == 0: print(f"{i}/{len(work)}", flush=True)
        finally:
            pass
    write_jl(a.out, res)
    print("doğrulandı:", sum(r["verified"] for r in res), "/", len(res))

# ------------------------------------------------------------------ alt (ikinci siteler + uzun süreli tekrar)
async def alt(a):
    gap = list(jl(a.gap))
    rows = []
    for g in gap:
        base_reg = C.regdom(C.norm_url(g["website"])) if C.norm_url(g["website"]) else ""
        seen = {base_reg}
        k = 0
        for w in g["overture_websites"]:
            u = C.norm_url(w)
            if not u: continue
            r = C.regdom(u)
            if r in seen or r in C.PLATFORM: continue
            seen.add(r); k += 1
            rows.append(dict(id=f"{g['id']}#o{k}", name=g["name"], website=u, evidence_url=""))
        if g["site_status"] in ("unreachable", "site_timeout") and C.norm_url(g["website"]):
            rows.append(dict(id=f"{g['id']}#r", name=g["name"], website=g["website"], evidence_url=g["evidence_url"]))
    tmp = a.out + ".input.jsonl"
    write_jl(tmp, rows)
    print("tekrar taranacak site:", len(rows), flush=True)
    C.SITE_DEADLINE = 150; C.REQ_TIMEOUT = 40
    ns = argparse.Namespace(input=tmp, output=a.out, shard=0, shards=1, max_pages=10, concurrency=50, no_mx=False)
    await C.crawl(ns)

# ------------------------------------------------------------------ Common Crawl: eksik alan adlarının tüm html sayfaları
def ccindex(a):
    import duckdb, gzip, subprocess
    gap = list(jl(a.gap))
    doms, keys = set(), set()
    for g in gap:
        for u in [g["website"], g["final_url"]] + g["overture_websites"]:
            u = C.norm_url(u)
            if not u: continue
            r = C.regdom(u)
            if not r or r in C.PLATFORM: continue
            if g["chain_domain"]:
                slug = [x for x in urlparse(u).path.lower().split("/") if x]
                if slug and len(slug[-1]) >= 8: keys.add((r, slug[-1]))
            else:
                doms.add(r)
    print(f"alan adı={len(doms)} zincir otel anahtarı={len(keys)}", flush=True)
    def get(url, dest):
        r = subprocess.run(["curl", "-sS", "-f", "-A", C.UA, "--retry", "30", "--retry-all-errors", "--retry-delay", "3",
                            "-o", dest, url], timeout=1800)
        if r.returncode != 0: raise RuntimeError(f"curl {r.returncode}")
    BASE = "https://data.commoncrawl.org/"
    jobs = []
    for c in a.crawls.split(","):
        r = subprocess.run(["curl", "-sS", "-f", BASE + f"crawl-data/{c}/cc-index-table.paths.gz"], capture_output=True)
        paths = [p for p in gzip.decompress(r.stdout).decode().split() if "/subset=warc/" in p]
        jobs += [(c, p) for p in paths]
    os.makedirs(a.out + ".parts", exist_ok=True)
    done = {os.path.basename(x) for x in glob.glob(a.out + ".parts/*.parquet")}
    jobs = [(c, p) for c, p in jobs if f"{c}_{os.path.basename(p)}" not in done]
    print("okunacak dizin dosyası:", len(jobs), flush=True)
    dl = "','".join(sorted(doms).__iter__()) if doms else ""
    def work(job):
        c, p = job
        local = f"/tmp/ccg_{c}_{os.path.basename(p)}"
        outp = f"{a.out}.parts/{c}_{os.path.basename(p)}"
        for attempt in range(3):
            try:
                get(BASE + p, local)
                con = duckdb.connect(); con.execute("SET threads=1")
                con.execute("CREATE TABLE doms(reg VARCHAR)"); con.executemany("INSERT INTO doms VALUES (?)", [(d,) for d in doms])
                con.execute("CREATE TABLE keys(reg VARCHAR, k VARCHAR)"); con.executemany("INSERT INTO keys VALUES (?,?)", list(keys))
                con.execute(f"""COPY (
                  SELECT '{c}' crawl, i.url_host_registered_domain reg, i.url, i.fetch_time, i.warc_filename warc,
                         i.warc_record_offset off, i.warc_record_length len, NULL::VARCHAR k
                  FROM read_parquet('{local}') i WHERE i.fetch_status = 200 AND i.content_mime_detected LIKE '%html%'
                    AND i.url_host_registered_domain IN (SELECT reg FROM doms)
                  UNION ALL
                  SELECT '{c}', i.url_host_registered_domain, i.url, i.fetch_time, i.warc_filename, i.warc_record_offset,
                         i.warc_record_length, k.k
                  FROM read_parquet('{local}') i JOIN keys k ON i.url_host_registered_domain = k.reg AND contains(lower(i.url), k.k)
                  WHERE i.fetch_status = 200 AND i.content_mime_detected LIKE '%html%'
                ) TO '{outp}.tmp' (FORMAT parquet)""")
                con.close(); os.replace(outp + ".tmp", outp)
                return True
            except Exception as e:
                print("tekrar", p[-40:], str(e)[:100], flush=True); time.sleep(10 * (attempt + 1))
            finally:
                if os.path.exists(local): os.remove(local)
        return False
    t = time.time(); ok = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for i, r in enumerate(ex.map(work, jobs), 1):
            ok += r
            if i % 20 == 0 or i == len(jobs): print(f"{i}/{len(jobs)} başarılı={ok} {time.time()-t:.0f}sn", flush=True)
    con = duckdb.connect()
    con.execute(f"COPY (SELECT * FROM read_parquet('{a.out}.parts/*.parquet')) TO '{a.out}' (FORMAT parquet)")
    print("BİTTİ", con.execute(f"SELECT count(*), count(DISTINCT reg) FROM '{a.out}'").fetchall()[0], "başarısız:", len(jobs) - ok)

# ------------------------------------------------------------------ archive (eski taramalardan e-posta)
async def archive(a):
    import aiohttp, duckdb
    gap = list(jl(a.gap))
    con = duckdb.connect()
    rows = con.execute(f"""SELECT reg, url, warc, off, len, k FROM (
        SELECT *, row_number() OVER (PARTITION BY url ORDER BY fetch_time DESC) rn FROM '{a.idx}') WHERE rn = 1""").fetchall()
    by_reg, by_key = defaultdict(list), defaultdict(list)
    for reg, url, warc, off, ln, k in rows:
        item = (C.cc_rank(url), len(url), url, warc, off, ln)
        if k: by_key[(reg, k)].append(item)
        else: by_reg[reg].append(item)
    targets = []   # (otel, kayıtlar, site alan adları)
    for g in gap:
        recs, regs = [], set()
        for u in [g["website"], g["final_url"]] + g["overture_websites"]:
            u = C.norm_url(u)
            if not u: continue
            r = C.regdom(u); regs.add(r)
            if g["chain_domain"]:
                slug = [x for x in urlparse(u).path.lower().split("/") if x]
                if slug and len(slug[-1]) >= 8: recs += sorted(by_key.get((r, slug[-1]), []))[:6]
            else:
                recs += sorted(by_reg.get(r, []))[:a.per_site]
        if recs: targets.append((g, recs, regs))
    print("arşivde kaydı olan eksik otel:", len(targets), flush=True)
    mx = C.MX(enabled=False)   # MX kontrolü sadece seçilen adrese, final adımında yapılır
    sem = asyncio.Semaphore(24)
    out = []
    async with aiohttp.ClientSession(headers={"User-Agent": C.UA}, trust_env=C.TRUST_ENV) as s:
        cache = {}
        async def fetch(warc, off, ln):
            key = (warc, off)
            if key in cache: return cache[key]
            async with sem:
                for attempt in range(6):
                    try:
                        async with s.get("https://data.commoncrawl.org/" + warc, ssl=C.ssl_opt(),
                                         headers={"Range": f"bytes={off}-{off + ln - 1}"},
                                         timeout=aiohttp.ClientTimeout(total=60)) as r:
                            if r.status in (200, 206):
                                cache[key] = await r.read(); return cache[key]
                            if r.status in (429, 500, 502, 503, 504): await asyncio.sleep(2 ** attempt); continue
                            return None
                    except Exception:
                        await asyncio.sleep(2 ** attempt)
                return None
        async def one(g, recs, regs):
            found = defaultdict(lambda: {"methods": set(), "pages": set(), "contact_page": False})
            for rk, _, url, warc, off, ln in recs:
                raw = await fetch(warc, off, ln)
                html = C.warc_html(raw) if raw else None
                if not html: continue
                for e, how in C.extract_emails(html):
                    f = found[e]; f["methods"].add(how); f["pages"].add(url); f["contact_page"] |= rk <= 1
            cands = await C.rank(found, regs, mx)
            return dict(id=g["id"], archive_emails=[{k: x[k] for k in ("email", "confidence", "mx", "role", "methods", "source")} for x in cands[:8]])
        for i, c in enumerate(asyncio.as_completed([one(*t) for t in targets]), 1):
            out.append(await c)
            if i % 50 == 0: print(f"{i}/{len(targets)}", flush=True)
    write_jl(a.out, out)
    print("arşivden e-postası çıkan:", sum(1 for r in out if any(e["confidence"] in ("high", "medium") and e["mx"] in ("mx", "a_only") for e in r["archive_emails"])))

# ------------------------------------------------------------------ final: temiz liste
CONF = {"high": 3, "medium": 2, "low": 1}
async def final(a):
    base = {r["id"]: r for r in jl(a.base)}
    gap = {g["id"]: g for g in jl(a.gap)}
    new = defaultdict(list)   # id -> [(email, confidence, source, source_url, role, mx)]
    vp = os.path.join(a.indir, "verify.jsonl")
    if os.path.exists(vp):
        for r in jl(vp):
            g = gap.get(r["id"], {})
            if r["verified"] and title_matches(g.get("name", ""), r["email_domain_title"], g.get("city") or "") and C.clean_email(r["email"]):
                new[r["id"]].append((r["email"], "medium", "verified_other_domain", r["email_domain_title"][:120]))
    ap = os.path.join(a.indir, "alt.jsonl")
    if os.path.exists(ap):
        for r in jl(ap):
            hid, kind = r["id"].split("#")
            src = "overture_website" if kind.startswith("o") else "site_retry"
            for e in r.get("emails", []):
                new[hid].append((e["email"], e["confidence"], src, e.get("source", "")))
    arp = os.path.join(a.indir, "archive2.jsonl")
    if os.path.exists(arp):
        for r in jl(arp):
            for e in r.get("archive_emails", []):
                new[r["id"]].append((e["email"], e["confidence"], "archive_old", e.get("source", "")))
    mx = C.MX(enabled=True)
    upgraded = Counter()
    for hid, items in new.items():
        r = base.get(hid)
        if not r or r["contact_status"] == "email": continue
        best = None
        for e, conf, src, url in items:
            if conf not in ("high", "medium") or not C.clean_email(e): continue
            local = e.split("@")[0]
            if C.role_score(local) < 2: continue                       # iş başvurusu / gizlilik vb. adresler alınmaz
            if r.get("chain_domain") and C.role_score(local) < 6: continue   # zincirde sadece rezervasyon/bilgi/resepsiyon/F&B/müdür
            m = await mx.check(e.split("@")[1])
            if m not in ("mx", "a_only"): continue
            key = (CONF[conf], C.role_score(local), src != "verified_other_domain")
            if best is None or key > best[0]: best = (key, e, conf, src, url, m)
        if best:
            _, e, conf, src, url, m = best
            r.update(email=e, email_confidence=conf, email_sources=src, email_source_url=url, mx=m, email_to_check="")
            upgraded[src] += 1
        extra = sorted({e for e, *_ in items if e != r.get("email")})
        if extra:
            r["other_emails"] = "; ".join(sorted(set(filter(None, (r.get("other_emails") or "").split("; "))) | set(extra)))[:500]
    rows = list(base.values())
    # ajans tipi paylaşılan adresler
    by_email = defaultdict(list)
    for r in rows:
        if r.get("email"): by_email[r["email"]].append(r)
    for e, rs in by_email.items():
        regs = {C.regdom(C.norm_url(x.get("final_url") or x.get("website")) or "x.invalid") for x in rs}
        cities = {(fold(x.get("city") or ""), x.get("country_code")) for x in rs}
        for x in rs:
            x["shared_email_count"] = len(rs)
            # (a) farklı sitelerde görülen ajans tipi adres, (b) farklı şehirlerdeki 3+ otelde görülen merkezi/bölgesel adres
            x["shared_email_conflict"] = ((len(rs) > 1 and len(regs) > 1 and x["email_confidence"] != "high")
                                          or (len(rs) >= 3 and len(cities) > 1))
    NUMERIC_OK = {"qq.com", "163.com", "126.com", "yeah.net", "sina.com", "139.com"}
    for r in rows:
        if not r.get("email"): r["shared_email_count"] = 0; r["shared_email_conflict"] = False
        e = r.get("email") or ""
        suspicious = bool(e) and ((e.split("@")[0].isdigit() and e.split("@")[1] not in NUMERIC_OK)
                                  or C.role_score(e.split("@")[0]) < 2
                                  or (r.get("chain_domain") and C.role_score(e.split("@")[0]) < 6 and r.get("email_sources") in ("archive_old",)))
        r["sendable"] = bool(e and not r["shared_email_conflict"] and not suspicious)
        if e and not r["sendable"] and not r.get("email_to_check"):
            r["email_to_check"] = e + (" (merkezi/paylaşılan adres)" if r["shared_email_conflict"] else " (şüpheli)")
        r["contact_status"] = ("email" if r["sendable"] else "email_to_check" if (r.get("email") or r.get("email_to_check"))
                               else "phone_or_social_only" if (r.get("phone") or r.get("socials_all")) else "none")
    rows.sort(key=lambda r: (r.get("country_code") or "", r.get("city") or "", r.get("name") or ""))
    os.makedirs(a.outdir, exist_ok=True)
    write_jl(os.path.join(a.outdir, "hotel_contacts_full.jsonl"), rows)
    full_cols = ["id", "name", "city", "country", "country_code", "badge", "website", "email", "email_confidence",
                 "email_sources", "email_source_url", "other_emails", "email_to_check", "phone", "phones_all", "facebook",
                 "socials_all", "contact_status", "sendable", "shared_email_count", "site_status", "evidence_url", "checked_at"]
    def wcsv(name, rs, cols):
        with open(os.path.join(a.outdir, name), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore"); w.writeheader(); w.writerows(rs)
    wcsv("tum_oteller_iletisim.csv", rows, full_cols)
    # gönderim listesi: e-posta başına tek satır
    send = defaultdict(list)
    for r in rows:
        if r["sendable"]: send[r["email"]].append(r)
    srows = []
    for e, rs in sorted(send.items(), key=lambda kv: (kv[1][0].get("country_code") or "", kv[1][0].get("city") or "")):
        srows.append(dict(email=e, hotel_count=len(rs), hotel_ids="; ".join(x["id"] for x in rs),
                          hotel_names="; ".join(x["name"] or "" for x in rs), city=rs[0].get("city"),
                          country=rs[0].get("country"), country_code=rs[0].get("country_code"),
                          website=rs[0].get("website"), email_confidence=rs[0]["email_confidence"],
                          email_sources=rs[0].get("email_sources")))
    wcsv("gonderim_listesi.csv", srows, list(srows[0].keys()) if srows else ["email"])
    manual = [r for r in rows if not r["sendable"]]
    wcsv("elle_bakilacak.csv", manual, ["id", "name", "city", "country", "website", "email_to_check", "other_emails", "phone",
                                         "facebook", "socials_all", "contact_status", "site_status"])
    summ = dict(hotels=len(rows), contact_status=dict(Counter(r["contact_status"] for r in rows).most_common()),
                sendable_hotels=sum(r["sendable"] for r in rows), unique_send_emails=len(srows),
                confidence=dict(Counter(r.get("email_confidence") or "-" for r in rows if r["sendable"])),
                second_round_upgrades=dict(upgraded), with_phone=sum(bool(r.get("phone")) for r in rows))
    json.dump(summ, open(os.path.join(a.outdir, "summary.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("gaplist"); p.add_argument("base"); p.add_argument("prev"); p.add_argument("out")
    p = sub.add_parser("verify"); p.add_argument("gap"); p.add_argument("out")
    p = sub.add_parser("alt"); p.add_argument("gap"); p.add_argument("out")
    p = sub.add_parser("ccindex"); p.add_argument("gap"); p.add_argument("out")
    p.add_argument("--crawls", default="CC-MAIN-2026-39,CC-MAIN-2026-34,CC-MAIN-2026-30,CC-MAIN-2026-25"); p.add_argument("--workers", type=int, default=4)
    p = sub.add_parser("archive"); p.add_argument("gap"); p.add_argument("idx"); p.add_argument("out"); p.add_argument("--per-site", type=int, default=12)
    p = sub.add_parser("final"); p.add_argument("base"); p.add_argument("gap"); p.add_argument("indir"); p.add_argument("outdir")
    a = ap.parse_args()
    if a.cmd == "gaplist": gaplist(a)
    elif a.cmd == "verify": asyncio.run(verify(a))
    elif a.cmd == "alt": asyncio.run(alt(a))
    elif a.cmd == "ccindex": ccindex(a)
    elif a.cmd == "archive": asyncio.run(archive(a))
    else: asyncio.run(final(a))
