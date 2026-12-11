"""Overture kimliklerinden (id) açık veri: ad, adres, şehir, ülke, koordinat.

Kullanım: python pipeline/overture_ids.py ids.txt cikti.jsonl   (ids.txt: satır başına bir Overture id)
Yalnızca Overture Maps Places açık verisi okunur; çıktı herkese açık olabilir.
"""
import json, os, sys
import duckdb

REL = os.environ.get("OVERTURE_RELEASE", "2026-11-18.0")


def main(inp, outp):
    ids = [l.strip() for l in open(inp) if l.strip()]
    con = duckdb.connect()
    con.sql("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2';")
    con.sql(f"SET memory_limit='{os.environ.get('DUCK_MEM', '1500MB')}'; SET threads=2; SET temp_directory='/tmp/duck_tmp';")
    src = f"read_parquet('s3://overturemaps-us-west-2/release/{REL}/theme=places/type=place/*', hive_partitioning=1)"
    q = f"""SELECT id, names.primary, addresses[1].freeform, addresses[1].locality, addresses[1].region,
                   addresses[1].country, ST_Y(geometry), ST_X(geometry), websites[1]
            FROM {src} WHERE id IN (SELECT unnest(?::VARCHAR[]))"""
    rows = con.execute(q, [ids]).fetchall()
    with open(outp, "w") as f:
        for r in rows:
            f.write(json.dumps(dict(id=r[0], name=r[1], address=r[2], locality=r[3], region=r[4], cc=r[5],
                                    lat=r[6], lon=r[7], website=r[8]), ensure_ascii=False) + "\n")
    print("found", len(rows), "/", len(ids))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
