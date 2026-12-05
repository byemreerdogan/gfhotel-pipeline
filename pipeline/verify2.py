"""Son doğrulama (katı mod): 3 cümlelik bağlam + Gemini.
  python pipeline/verify2.py prep  HAM_KLASOR input.jsonl          -> validate.py girdisi (bulunan, dernek dışı oteller)
  python pipeline/verify2.py final SITE_KLASOR HAM_KLASOR labels1.jsonl labels2.jsonl CIKTI_KLASOR
Yayın kuralı: sayfada ifade bulundu + olumsuz/riskli değil + model "evet, bu otelin kendi sunumu, güven ≥4".
İki model de (3.1-flash-lite ve 3.5-flash-lite) ayrı ayrı onaylamalı; biri onaylamazsa yayınlanmaz (models_disagree).
Dernek rozetli oteller: dernek sayfasında otel adı hâlâ geçiyorsa kalır.
"""
import collections, glob, json, os, sys

sys.path.insert(0, os.path.dirname(__file__))
from combine import flags
from risk2 import risk2

GOOD = {"official_statement", "menu_items", "certification", "guest_review"}
STRONG = {"txt_distance", "txt_spam_template", "url_event_catering", "txt_third_party", "name_is_place_or_junk",
          "txt_cannot", "txt_placeholder"}
rd = lambda p: [json.loads(l) for l in open(p)] if p and os.path.exists(p) else []


def ham(d):
    out = {}
    for f in glob.glob(f"{d}/**/*.jsonl", recursive=True):
        for r in rd(f): out[str(r.get("id"))] = r
    return out


def row(r):
    return {"uid": str(r["id"]), "name": r.get("name"), "country": r.get("country"), "locality": r.get("city"),
            "website": r.get("website"),
            "items": [{"url": r.get("page") or "", "snippet": f"{c['before']} [[{c['match']}]] {c['after']}".strip()}
                      for c in r.get("contexts", [])[:3]]}


def ok(l):
    return bool(l) and l.get("gf_offered") == "yes" and l.get("belongs_to_property") == "yes" \
        and l.get("evidence_type") in GOOD and int(l.get("confidence") or 0) >= 4


def labels(p):
    return {x["uid"]: x for x in rd(p)}


cmd = sys.argv[1]
if cmd == "prep":
    H = ham(sys.argv[2]); n = 0
    with open(sys.argv[3], "w") as f:
        for r in H.values():
            if r.get("found") and not str(r.get("badge", "")).startswith("association"):
                f.write(json.dumps(row(r), ensure_ascii=False) + "\n"); n += 1
    print("prep rows:", n, "of", len(H))
elif cmd == "final":
    S, H, L1, L2, O = sys.argv[2], ham(sys.argv[3]), labels(sys.argv[4]), labels(sys.argv[5]), sys.argv[6]
    # Claude'un elle okuyup onayladıkları (bağlamı olan, kural/model yüzünden düşenler): {id: {"by": "claude", "reason": ...}}
    CK = json.load(open(sys.argv[7])) if len(sys.argv) > 7 and os.path.exists(sys.argv[7]) else {}
    print("claude keep:", len(CK))
    hotels = json.load(open(f"{S}/hotels.json"))
    keep, dec, st = [], [], collections.Counter()
    for h in hotels:
        hid = str(h.get("id")); r = H.get(hid)
        assoc = str(h.get("badge", "")).startswith("association")
        why, model = "", ""
        if not r: why = "not_crawled"
        elif not r.get("found"): why = f"not_found_live:{r.get('status')}"
        elif r.get("negated"): why = "negative_statement"
        elif assoc: why = ""
        else:
            x = row(r); rf = set(risk2(x)) & STRONG
            fl = [f for f in flags(x) if f in ("placeholder_text", "distance_mentioned", "generated_listing_text")]
            l1, l2 = L1.get(hid), L2.get(hid)
            if rf or fl: why = "risk:" + ",".join(sorted(rf | set(fl)))
            elif ok(l1) and ok(l2): model = "both"
            elif not l1 or not l2: why = "unlabelled"
            elif ok(l1) or ok(l2): why = "models_disagree"
            else: why = "model_not_confirmed"
        if why and hid in CK and r and r.get("found") and r.get("contexts"):
            model, prev = "claude", why; why = ""
        if why:
            st[why.split(":")[0]] += 1
            dec.append({"id": hid, "name": h.get("name"), "city": h.get("city"), "country": h.get("country"),
                        "decision": "drop", "reason": why, "website": h.get("website"),
                        "page": (r or {}).get("page") or h.get("evidence_url"),
                        "label1": L1.get(hid), "label2": L2.get(hid)})
            continue
        st["keep_" + ("assoc" if assoc else model)] += 1
        l = L1.get(hid)
        if model == "claude":
            l = None
            ls = [x for x in (L1.get(hid), L2.get(hid)) if x]
            if any(x.get("evidence_type") == "guest_review" for x in ls) and h.get("badge") == "official": h["badge"] = "guest_review"
            if prev.startswith("negative") or any(x.get("cross_contamination") == "warning_stated" for x in ls):
                h["cross_contamination"] = "warning_stated"
        c = r["contexts"][0]
        h["evidence_url"] = r.get("page") or h.get("evidence_url")
        h["context"] = {"before": c["before"], "match": c["match"], "after": c["after"]}
        if l:
            if l.get("quote"): h["quote"] = l["quote"]
            if l.get("evidence_type") == "guest_review" and h.get("badge") == "official": h["badge"] = "guest_review"
            if l.get("cross_contamination"): h["cross_contamination"] = l["cross_contamination"]
        if r.get("review_like") and (not l or l.get("evidence_type") != "official_statement") and h.get("badge") == "official":
            h["badge"] = "guest_review"
        h["checked"] = "2026-12-05"
        h["context_source"] = r.get("source") or "live"
        if r.get("archived"): h["archived"] = r["archived"]
        keep.append(h)
        dec.append({"id": hid, "decision": "keep", "by": "assoc" if assoc else model})
    os.makedirs(f"{O}/site", exist_ok=True)
    json.dump(keep, open(f"{O}/site/hotels.json", "w"), ensure_ascii=False)
    cnt = collections.Counter(h.get("city_slug") for h in keep)
    ccnt = collections.Counter(h.get("country_code") for h in keep)
    cities = [c for c in json.load(open(f"{S}/cities.json")) if cnt.get(c.get("slug"))]
    for c in cities: c["hotel_count"] = cnt[c["slug"]]
    ccity = collections.Counter(c.get("country_code") for c in cities)
    countries = []
    for k in json.load(open(f"{S}/countries.json")):
        code = k.get("code") or k.get("country_code")
        if ccnt.get(code):
            if "hotel_count" in k: k["hotel_count"] = ccnt[code]
            if "city_count" in k: k["city_count"] = ccity[code]
            countries.append(k)
    json.dump(cities, open(f"{O}/site/cities.json", "w"), ensure_ascii=False)
    json.dump(countries, open(f"{O}/site/countries.json", "w"), ensure_ascii=False)
    with open(f"{O}/decisions.jsonl", "w") as f:
        for d in dec: f.write(json.dumps(d, ensure_ascii=False) + "\n")
    summ = dict(before=len(hotels), kept=len(keep), cities=len(cities), countries=len(countries), stats=st.most_common(),
                badges=collections.Counter(h.get("badge") for h in keep).most_common())
    json.dump(summ, open(f"{O}/summary.json", "w"), indent=1, ensure_ascii=False)
    print(json.dumps(summ, indent=1, ensure_ascii=False))
