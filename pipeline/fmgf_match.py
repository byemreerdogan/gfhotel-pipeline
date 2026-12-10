"""Dış otel listesi (ad + adres + ülke + şehir) -> Overture eşleştirmesi.

Kullanım: python pipeline/fmgf_match.py girdi.json cikti.jsonl
Girdi: [{"i", "name", "address", "cc", "city"}]  (şifreli gelir, iş içinde çözülür; depoya yazılmaz)
Çıktı (yalnızca satır numarası + Overture'un açık verisi): {"i", "status", "score", "id", "ov_name", "locality",
       "country", "website", "lat", "lon", "why", "alts"}
status: match | uncertain | none
"""
import json, os, re, sys, collections
import duckdb
from rapidfuzz import fuzz, process
from unidecode import unidecode

REL = os.environ.get("OVERTURE_RELEASE", "2026-11-18.0")
LODGING = ('hotel', 'bed_and_breakfast', 'resort', 'inn', 'motel', 'hostel', 'guest_house', 'accommodation')
GENERIC = set("""hotel hotels hotell hôtel hotelito resort resorts spa the a an and by boutique suites suite
 apartments apartment aparthotel residence collection autograph curio tribute marriott hilton ihg
 albergo hostal hotelli hostel b&b bnb guesthouse guest house bed breakfast de del la le les el il da di do dos das
 du des et y e und am an der die das zum zur at on in of""".split())


def norm(s):
    s = unidecode(s or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def core(s):
    t = [w for w in norm(s).split() if w not in GENERIC]
    return " ".join(t) or norm(s)


def name_score(a, b, drop=()):
    """İki otel adının benzerliği (0-100). Şehir adları ve genel kelimeler atılır; 'X Mykonos' ~ 'Mykonos' gibi
    alt küme eşleşmeleri token_set yüzünden 100 çıkmasın diye token_sort ile ortalanır."""
    drop = set(drop)
    ca = [w for w in core(a).split() if w not in drop] or core(a).split()
    cb = [w for w in core(b).split() if w not in drop] or core(b).split()
    ja, jb = " ".join(ca), " ".join(cb)
    return max(fuzz.ratio(norm(a), norm(b)), fuzz.token_sort_ratio(ja, jb),
               0.5 * fuzz.token_set_ratio(ja, jb) + 0.5 * fuzz.token_sort_ratio(ja, jb))


def addr_tokens(s):
    n = norm(s)
    nums = set(re.findall(r"\b\d{1,6}[a-z]?\b", n))
    words = {w for w in n.split() if len(w) >= 4 and not w.isdigit()}
    return nums, words


def main(inp, outp):
    rows = json.load(open(inp))
    con = duckdb.connect()
    con.sql("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2';")
    con.sql(f"SET memory_limit='{os.environ.get('DUCK_MEM', '1500MB')}'; SET threads={os.environ.get('DUCK_THREADS', '2')}; "
            "SET preserve_insertion_order=false; SET temp_directory='/tmp/duck_tmp';")
    con.execute("CREATE TABLE nm(n VARCHAR)")
    con.executemany("INSERT INTO nm VALUES (?)", [(r["name"].lower(),) for r in rows])
    src = f"read_parquet('s3://overturemaps-us-west-2/release/{REL}/theme=places/type=place/*', hive_partitioning=1)"
    q = f"""
      SELECT id, names.primary AS name, basic_category AS cat, websites[1] AS website,
             addresses[1].freeform AS addr, addresses[1].locality AS loc, addresses[1].postcode AS pc,
             addresses[1].country AS cc, ST_Y(geometry) AS lat, ST_X(geometry) AS lon
      FROM {src}
      WHERE coalesce(operating_status,'open') <> 'permanently_closed'
        AND (basic_category IN {LODGING} OR lower(names.primary) IN (SELECT n FROM nm))"""
    cache = os.environ.get("OV_CACHE", "/tmp/fmgf_overture.parquet")
    if not os.path.exists(cache):
        con.sql(f"COPY ({q}) TO '{cache}' (FORMAT parquet)")
    ov = con.execute(f"SELECT * FROM '{cache}'").fetchall()
    print("overture rows:", len(ov), flush=True)
    by_cc = collections.defaultdict(list)
    for o in ov:
        if o[1]: by_cc[(o[7] or "").upper()].append(o)
    keys = {cc: [core(o[1]) for o in lst] for cc, lst in by_cc.items()}
    st = collections.Counter()
    with open(outp, "w", encoding="utf-8") as f:
        for r in rows:
            cc = (r.get("cc") or "").upper()
            lst, ks = by_cc.get(cc, []), keys.get(cc, [])
            fn, fc = norm(r["name"]), core(r["name"])
            nums, words = addr_tokens(r.get("address", ""))
            city = norm(r.get("city", ""))
            cands = process.extract(fc, ks, scorer=fuzz.token_set_ratio, limit=25, score_cutoff=70) if ks else []
            scored = []
            for _, s1, j in cands:
                o = lst[j]
                s = name_score(r["name"], o[1], city.split() + norm(o[5] or "").split())
                oa = norm(" ".join(x for x in (o[4], o[5], o[6]) if x))
                onums, owords = addr_tokens(oa)
                street = bool(nums & onums) and bool(words & owords)
                loc = bool(bool(city) and (city in oa or (o[5] and norm(o[5]) in norm(r.get("address", "")))))
                pc = bool(o[6]) and norm(o[6]).replace(" ", "") in norm(r.get("address", "")).replace(" ", "")
                bonus = 8 * street + 5 * pc + 4 * loc
                scored.append((s + bonus, s, street, pc, loc, o))
            scored.sort(key=lambda x: -x[0])
            out = {"i": r["i"], "status": "none", "score": 0}
            if scored:
                tot, s, street, pc, loc, o = scored[0]
                second = scored[1][0] if len(scored) > 1 else 0
                place = street or pc or loc
                if (s >= 90 and place) or (s >= 80 and street) or (s >= 85 and street and pc):
                    status = "match"
                elif s >= 97 and tot - second >= 8:
                    status = "match"  # adı birebir, ülkede başka benzeri yok
                elif s >= 75 and (place or s >= 90):
                    status = "uncertain"
                else:
                    status = "none"
                if status == "match" and second >= tot - 1 and len(scored) > 1 and scored[1][5][0] != o[0]:
                    status = "uncertain"  # iki aday eşit güçte
                out.update(status=status, score=round(s, 1), id=o[0], ov_name=o[1], locality=o[5], country=o[7],
                           website=o[3], lat=o[8], lon=o[9], cat=o[2],
                           why=",".join(k for k, v in (("street", street), ("postcode", pc), ("city", loc)) if v),
                           alts=[{"id": x[5][0], "name": x[5][1], "score": round(x[1], 1), "website": x[5][3],
                                  "lat": x[5][8], "lon": x[5][9]} for x in scored[1:4]])
            st[out["status"]] += 1
            f.write(json.dumps(out, ensure_ascii=False) + "\n")
    print(dict(st))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
