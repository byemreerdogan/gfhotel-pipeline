"""Bağlam parçalarını tek tabloda birleştirir + yapay zeka doğrulaması için parçalara böler.
Kullanım: python pipeline/context_table.py PARCA_KLASORU CIKTI_KLASORU [parca_boyu=400]
Çıktı: tablo.csv (tüm oteller), bulunamayan.csv, parcalar/parca_XX.csv (yalnız bulunanlar), ozet.json
"""
import csv, glob, json, os, sys, collections

src, out = sys.argv[1], sys.argv[2]
size = int(sys.argv[3]) if len(sys.argv) > 3 else 400
rows = []
for f in sorted(glob.glob(f"{src}/**/*.jsonl", recursive=True)):
    rows += [json.loads(l) for l in open(f)]
rows.sort(key=lambda r: (str(r.get("country") or ""), str(r.get("city") or ""), str(r.get("name") or "")))
os.makedirs(f"{out}/parcalar", exist_ok=True)


def ctx(r):
    return " || ".join(f"{c['before']} [[{c['match']}]] {c['after']}".strip() for c in r.get("contexts", []))


cols = ["id", "otel", "sehir", "ulke", "website", "sayfa", "baglam", "durum", "yorum_suphesi", "olumsuz_ifade", "rozet"]


def rec(r):
    return [r.get("id"), r.get("name"), r.get("city"), r.get("country"), r.get("website"), r.get("page") or r.get("evidence_url"),
            ctx(r), "bulundu" if r.get("found") else f"bulunamadi:{r.get('status')}", int(bool(r.get("review_like"))),
            int(bool(r.get("negated"))), r.get("badge")]


with open(f"{out}/tablo.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f); w.writerow(cols); [w.writerow(rec(r)) for r in rows]
miss = [r for r in rows if not r.get("found")]
with open(f"{out}/bulunamayan.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f); w.writerow(cols + ["eski_alinti", "denenen"])
    for r in miss: w.writerow(rec(r) + [r.get("old_quote", ""), " ; ".join(r.get("tried", []))])
found = [r for r in rows if r.get("found")]
for i in range(0, len(found), size):
    with open(f"{out}/parcalar/parca_{i // size + 1:02d}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["id", "hotel", "city", "country", "website", "page", "context"])
        for r in found[i:i + size]:
            w.writerow([r.get("id"), r.get("name"), r.get("city"), r.get("country"), r.get("website"), r.get("page"), ctx(r)])
summary = dict(total=len(rows), found=len(found), not_found=len(miss),
               review_like=sum(bool(r.get("review_like")) for r in found), negated=sum(bool(r.get("negated")) for r in found),
               parts=(len(found) + size - 1) // size,
               not_found_reasons=collections.Counter(str(r.get("status")) for r in miss).most_common(15))
json.dump(summary, open(f"{out}/ozet.json", "w"), indent=1, ensure_ascii=False)
print(json.dumps(summary, ensure_ascii=False, indent=1))
