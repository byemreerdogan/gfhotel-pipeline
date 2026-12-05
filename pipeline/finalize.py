"""Gece otomatik birleştirme: tüm model etiketlerini topla, 200 altın örnekte en iyi model kombinasyonunu seç,
kalan + ek adaylara uygula, risk kuralları, site/ dosyalarını üret.
Kullanım: python pipeline/finalize.py BUNDLE_DIR LABEL_DIR
BUNDLE_DIR: val_*.jsonl, combined.jsonl (önceki kararlar + Claude incelemesi), combined_assoc.jsonl, review.json,
            gold_sample.json, risk_all.json, local/ (altın örnek yerel etiketleri), out/hotels.parquet, build_site_data.py
LABEL_DIR : çözülmüş yeni etiket dosyaları (labels_<model>_<shard>.jsonl)
"""
import json, os, sys, glob, itertools, collections, subprocess, re

sys.path.insert(0, os.path.dirname(__file__))
from combine import flags, decide
from risk2 import risk2

B, L = sys.argv[1], sys.argv[2]
rd = lambda p: [json.loads(l) for l in open(p)] if os.path.exists(p) else []

labels = collections.defaultdict(dict)          # uid -> model -> label
for f in glob.glob(f"{L}/*.jsonl") + glob.glob(f"{B}/local/*.jsonl"):
    for x in rd(f):
        if x.get("gf_offered") in ("yes", "no", "unclear"):
            labels[x["uid"]].setdefault(x["model"], x)
models = sorted({m for d in labels.values() for m in d})
print("models:", models)

gold = json.load(open(f"{B}/gold_sample.json"))
sample = {r["uid"]: r for r in rd(f"{B}/val_sample.jsonl")}
n_true = sum(gold.values())


def status(r, ms):
    ls = [labels[r["uid"]][m] for m in ms if m in labels[r["uid"]]]
    return decide(ls, flags(r))


best, report = None, []
for k in range(1, min(4, len(models)) + 1):
    for ms in itertools.combinations(models, k):
        cov = sum(1 for u in sample if all(m in labels[u] for m in ms))
        if cov < 180: continue
        pub = tp = 0
        for u, r in sample.items():
            if status(r, ms) in ("listed", "guest_review"):
                pub += 1; tp += bool(gold[u])
        prec, rec = tp / max(pub, 1), tp / n_true
        report.append({"models": ms, "precision": round(prec, 4), "recall": round(rec, 4), "coverage": cov})
        if prec >= 0.95 and (best is None or (rec, prec) > (best["recall"], best["precision"])):
            best = report[-1]
report.sort(key=lambda x: (-x["recall"], -x["precision"]))
for x in report[:12]: print(x)
if best is None:
    best = max(report, key=lambda x: (x["precision"], x["recall"]))
print("CHOSEN:", best)
chosen = list(best["models"])
fallback = [m for m in models if m.startswith("local-")]

old = {x["uid"]: x for x in rd(f"{B}/combined.jsonl")}
# Claude incelemesi (5 Aralık): needs_check + riskli listed satırları elle okundu -> {uid: listed|guest_review|rejected|needs_check}
overrides = json.load(open(f"{B}/review_overrides.json")) if os.path.exists(f"{B}/review_overrides.json") else {}
print("review overrides:", len(overrides))
STRONG = {"txt_distance", "txt_spam_template", "url_event_catering", "txt_third_party", "name_is_place_or_junk", "txt_cannot", "txt_placeholder"}
risk = json.load(open(f"{B}/risk_all.json"))
new_rows = {}
for p in ("val_full.jsonl", "val_extra.jsonl"):
    for r in rd(f"{B}/{p}"):
        if r["uid"] not in old: new_rows[r["uid"]] = r
stats = collections.Counter()
with open(f"{B}/combined_new.jsonl", "w") as fo:
    for u, r in new_rows.items():
        ms = [m for m in chosen if m in labels[u]] or [m for m in fallback if m in labels[u]]
        ls = [labels[u][m] for m in ms]
        fl = flags(r)
        st = decide(ls, fl)
        rf = risk.get(u, [])
        if st in ("listed", "guest_review") and ("evidence_other_domain" in rf or ("shared_site" in rf and "name_domain_mismatch" in rf)):
            st = "needs_check"
        r2 = risk2(r)
        if st in ("listed", "guest_review") and STRONG & set(r2):
            st = "needs_check"
        if u in overrides:
            st = overrides[u]; stats["claude_review"] += 1
        stats[st] += 1
        bestl = next((l for l in ls if l["gf_offered"] == "yes"), ls[0] if ls else {})
        fo.write(json.dumps({"uid": u, "status": st, "rule_flags": fl + rf + r2, "models": {l["model"]: {k: l.get(k) for k in (
            "gf_offered", "belongs_to_property", "evidence_type", "confidence")} for l in ls},
            "scope": bestl.get("scope", []), "certification": bestl.get("certification", ""),
            "cross_contamination": bestl.get("cross_contamination", ""), "quote": bestl.get("quote", "")},
            ensure_ascii=False) + "\n")
print("new rows:", len(new_rows), dict(stats))

env = dict(os.environ, GFW=os.path.abspath(B))
bsd = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_site_data.py")
if not os.path.exists(bsd): bsd = f"{B}/build_site_data.py"
subprocess.run([sys.executable, bsd, f"{B}/combined.jsonl", f"{B}/combined_new.jsonl",
                f"{B}/combined_assoc.jsonl"], check=True, env=env)
h = json.load(open(f"{B}/site/hotels.json")); c = json.load(open(f"{B}/site/cities.json")); k = json.load(open(f"{B}/site/countries.json"))
summary = {"chosen_models": chosen, "gold_report_top": report[:12], "new_rows": len(new_rows), "new_status": dict(stats), "claude_overrides": len(overrides),
           "hotels": len(h), "cities": len(c), "countries": len(k),
           "badges": dict(collections.Counter(x.get("badge") for x in h))}
json.dump(summary, open(f"{B}/site/summary.json", "w"), indent=1, ensure_ascii=False, default=list)
print(json.dumps(summary, indent=1, ensure_ascii=False, default=list)[:3000])
