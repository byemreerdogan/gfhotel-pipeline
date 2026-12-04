"""Doğrulama etiketlerini birleştirir: iki model + kural işaretleri -> son durum.
Kullanım: python pipeline/combine.py INPUT.jsonl OUT.jsonl LABELS_A.jsonl LABELS_B.jsonl [...]
Durumlar:
  listed       : tüm modeller "evet + bu otele ait", kanıt resmi/menü/sertifika, güven >= 4, kural işareti yok
  guest_review : modeller "evet" diyor ama kanıt misafir yorumu (ayrı, daha zayıf rozet)
  needs_check  : modeller anlaşamıyor, güven düşük ya da kural işareti var
  rejected     : modellerden en az biri "hayır" ya da "bu otele ait değil" diyor ve hiçbiri güçlü "evet" demiyor
"""
import json, re, sys, collections

LOREM = re.compile(r"lorem ipsum|consectetuer adipiscing", re.I)
DIST = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:miles?|mi|km|kilometers?|kilometres?)\b(?!\s*(?:from the|to the) (?:airport|station|beach|centre|center))", re.I)
URLBAD = re.compile(r"/(?:blog|post|posts|news|article|articles|recipe|recipes|area-guide|guide|things-to-do)(?:/|-)|best-.*restaurant|restaurants?-(?:in|near)|/restaurantes?-", re.I)
GENERATED = re.compile(r"Dining Experience|See details|Nearby Attractions|Convenient Location|Breakfast Options A variety", re.I)
GOOD_EVID = {"official_statement", "menu_items", "certification"}


def flags(row):
    f = []
    text = " ".join(i["snippet"] for i in row["items"])
    urls = " ".join(i["url"] for i in row["items"])
    if LOREM.search(text): f.append("placeholder_text")
    if DIST.search(text): f.append("distance_mentioned")
    if URLBAD.search(urls): f.append("blog_or_guide_page")
    if GENERATED.search(text): f.append("generated_listing_text")
    return f


def decide(labels, fl):
    if not labels: return "unlabelled"
    yes = [l for l in labels if l["gf_offered"] == "yes" and l["belongs_to_property"] == "yes"]
    if len(yes) == len(labels):
        ev = {l["evidence_type"] for l in yes}
        if ev <= {"guest_review"}: return "guest_review"
        if "placeholder_text" in fl: return "rejected"
        if ev <= GOOD_EVID and min(l["confidence"] for l in yes) >= 4 and not fl: return "listed"
        return "needs_check"
    if not yes: return "rejected"
    return "needs_check"


def main():
    inp, out, lab_files = sys.argv[1], sys.argv[2], sys.argv[3:]
    labels = collections.defaultdict(list)
    for f in lab_files:
        for line in open(f):
            x = json.loads(line); labels[x["uid"]].append(x)
    stats = collections.Counter()
    with open(out, "w") as fo:
        for line in open(inp):
            r = json.loads(line)
            ls = labels.get(r["uid"], [])
            fl = flags(r)
            st = decide(ls, fl)
            stats[st] += 1
            best = next((l for l in ls if l["gf_offered"] == "yes"), ls[0] if ls else {})
            fo.write(json.dumps({"uid": r["uid"], "status": st, "rule_flags": fl,
                                 "models": {l["model"]: {k: l[k] for k in ("gf_offered", "belongs_to_property", "evidence_type",
                                                                          "confidence")} for l in ls},
                                 "scope": best.get("scope", []), "certification": best.get("certification", ""),
                                 "cross_contamination": best.get("cross_contamination", ""), "quote": best.get("quote", "")},
                                ensure_ascii=False) + "\n")
    print(dict(stats))


if __name__ == "__main__":
    main()
