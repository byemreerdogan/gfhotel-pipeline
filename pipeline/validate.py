"""Doğrulama — her aday metni bir dil modeline okutup yapılandırılmış etiket çıkarır (Gemini API, ücretsiz katman).

Kullanım: python pipeline/validate.py INPUT.jsonl OUTPUT.jsonl MODEL [BATCH] [BUDGET_MIN] [SHARD] [SHARDS]
INPUT satırları: {"uid", "name", "country", "locality", "website", "items": [{"url", "snippet"}, ...]}
OUTPUT satırları: {"uid", "model", ...etiketler}
Ortam: GEMINI_API_KEY
"""
import json, os, re, sys, time, hashlib
import requests

API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
KEY = os.environ.get("GEMINI_API_KEY", "")
MISTRAL_API = "https://api.mistral.ai/v1/chat/completions"
MISTRAL_KEY = os.environ.get("MISTRAL_API_KEY", "")
_last_mistral = [0.0]


def _lower(t):
    """Gemini şemasını JSON Schema'ya çevir (OBJECT -> object ...)."""
    if isinstance(t, dict):
        return {k: (v.lower() if k == "type" else _lower(v)) for k, v in t.items()}
    if isinstance(t, list):
        return [_lower(x) for x in t]
    return t

INSTRUCTIONS = """You verify a database of hotels for travellers with coeliac disease.
For each item you get a hotel (name, place, website) and 1-3 text snippets found on web pages of that hotel's own website
(the URL of each page is given). Decide what the snippets actually say. Be strict: a wrong "yes" can make a coeliac person ill.

Rules:
- gf_offered = "yes" only if the text states that THIS property (its breakfast, restaurant, kitchen, room service, shop) offers
  gluten-free / coeliac-safe food or products, including "on request" / "please let us know in advance".
- gf_offered = "no" if the text says they do NOT offer it, cannot guarantee it at all, or the mention is unrelated to food
  offered by the property (e.g. a menu allergen legend "contains gluten", "glutine" as an allergen list, a gluten-free beer
  brand only, a recipe blog, a list of nearby restaurants, a coeliac event, an SEO keyword list, a job ad).
- gf_offered = "unclear" if it is only a question without answer, a template/placeholder, too short, or ambiguous.
- belongs_to_property = "yes" only if the offer is the hotel's own (not a nearby restaurant, not another hotel of a group in a
  different city, not a guest review of another place). Guest reviews quoted on the hotel's site saying the hotel served
  gluten-free food count as evidence_type "guest_review".
- evidence_type: official_statement | menu_items (menu lists gluten-free dishes) | guest_review | certification |
  allergen_contains (only "contains gluten" type labels) | faq_unanswered | template_or_seo | nearby_or_other_place | other
- scope: any of breakfast, restaurant, room_service, packaged_products, dedicated_gf_kitchen, on_request, other
- certification: name of a coeliac association / certificate mentioned for this property (e.g. "AIC", "Coeliac UK",
  "FACE", "DZG", "SMAP"), else "".
- cross_contamination: "precautions_stated" (separate preparation, dedicated toaster/kitchen, certified),
  "warning_stated" (cannot guarantee no traces), or "not_mentioned".
Common traps (answer belongs_to_property="no" or gf_offered="unclear", and pick the matching evidence_type):
- The page is about ANOTHER named property (different hotel name or town than the hotel given), e.g. a sister hotel of a group.
- Listing / aggregator / tourism board / tour operator / ski-area pages that describe many places or say "most hotels can..."
  -> nearby_or_other_place.
- Restaurant guides, "best restaurants in town", distances like "4 miles", "5 km away", "walking distance" -> nearby_or_other_place.
- Blog articles with generic advice or recipes, not stating what this property serves -> template_or_seo.
- Placeholder or theme text (e.g. "Lorem ipsum", "Please ask your server for additional Gluten free options" next to
  placeholder text), SEO keyword lists, auto-generated booking-site style blurbs ("Dining Experience The on-site restaurant
  serves ... See details") -> template_or_seo, gf_offered="unclear".
- Dietary labels shown only on drinks, or a "gluten-free" filter tag with no dish -> gf_offered="unclear".
- confidence: 1-5 for your overall judgement of gf_offered + belongs_to_property. Use 5 only when the snippet clearly states
  the property's own gluten-free offer.
- quote: the shortest exact phrase (max 25 words, original language) that supports your decision, copied from a snippet.
Return one result per item, same ids, as a JSON array."""
INSTRUCTIONS += os.environ.get("EXTRA_INSTRUCTIONS", "")

SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "id": {"type": "STRING"},
            "gf_offered": {"type": "STRING", "enum": ["yes", "no", "unclear"]},
            "belongs_to_property": {"type": "STRING", "enum": ["yes", "no", "unclear"]},
            "evidence_type": {"type": "STRING", "enum": ["official_statement", "menu_items", "guest_review", "certification",
                                                          "allergen_contains", "faq_unanswered", "template_or_seo",
                                                          "nearby_or_other_place", "other"]},
            "scope": {"type": "ARRAY", "items": {"type": "STRING"}},
            "certification": {"type": "STRING"},
            "cross_contamination": {"type": "STRING", "enum": ["precautions_stated", "warning_stated", "not_mentioned"]},
            "confidence": {"type": "INTEGER"},
            "quote": {"type": "STRING"},
        },
        "required": ["id", "gf_offered", "belongs_to_property", "evidence_type", "scope", "certification",
                     "cross_contamination", "confidence", "quote"],
    },
}


def item_text(i, r):
    lines = [f"### id={i}", f"hotel: {r.get('name') or '?'} | {r.get('locality') or ''}, {r.get('country') or ''}",
             f"website: {r.get('website') or ''}"]
    for k, it in enumerate(r["items"][:3], 1):
        s = re.sub(r"\s+", " ", it["snippet"]).strip()[:900]
        lines.append(f"[snippet {k}] page: {it['url'][:200]}\n{s}")
    return "\n".join(lines)


GEMMA_FORMAT = """
Output format: ONLY a JSON array, no prose, no markdown fences. Each element:
{"id": "...", "gf_offered": "yes|no|unclear", "belongs_to_property": "yes|no|unclear", "evidence_type": "...",
 "scope": [...], "certification": "", "cross_contamination": "precautions_stated|warning_stated|not_mentioned",
 "confidence": 1-5, "quote": "..."}"""


def parse_array(txt):
    txt = txt.strip()
    m = re.search(r"\[.*\]", txt, re.S)
    return json.loads(m.group(0) if m else txt)


def call_mistral(model, items):
    schema = {"type": "object", "properties": {"results": _lower(SCHEMA)}, "required": ["results"]}
    body = {"model": model, "temperature": 0,
            "messages": [{"role": "system", "content": INSTRUCTIONS + "\nReturn an object {\"results\": [...]}."},
                         {"role": "user", "content": items}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "labels", "schema": schema, "strict": True}}}
    for attempt in range(12):
        wait = 1.2 - (time.time() - _last_mistral[0])
        if wait > 0: time.sleep(wait)
        _last_mistral[0] = time.time()
        try:
            resp = requests.post(MISTRAL_API, headers={"Authorization": f"Bearer {MISTRAL_KEY}"}, json=body, timeout=300)
        except requests.RequestException as e:
            print("net error", e, flush=True); time.sleep(10 * (attempt + 1)); continue
        if resp.status_code == 200:
            j = resp.json()
            try:
                txt = j["choices"][0]["message"]["content"]
                x = json.loads(txt)
                return (x.get("results") if isinstance(x, dict) else x), {"totalTokenCount": j.get("usage", {}).get("total_tokens", 0)}
            except Exception as e:
                print("parse error", e, str(j)[:300], flush=True); return None, {}
        if resp.status_code in (429, 500, 502, 503, 504):
            if resp.status_code == 429 and "month" in resp.text.lower():
                print("MONTHLY QUOTA", resp.text[:300], flush=True); return "DAILY", {}
            print(resp.status_code, resp.text[:200], flush=True); time.sleep(min(10 * (attempt + 1), 90)); continue
        if resp.status_code in (401, 402, 403):
            print("MISTRAL ACCESS DENIED", resp.status_code, resp.text[:300], flush=True); return "DAILY", {}
        if resp.status_code in (400, 422) and body["response_format"]["type"] == "json_schema":
            print("schema rejected, falling back to json_object:", resp.text[:300], flush=True)
            body["response_format"] = {"type": "json_object"}
            body["messages"][0]["content"] += "\n" + GEMMA_FORMAT.replace("ONLY a JSON array", 'ONLY {"results": [...]} where results is an array')
            continue
        print("HTTP", resp.status_code, resp.text[:500], flush=True); return None, {}
    return None, {}


def call(model, batch):
    items = "\n\n".join(item_text(i, r) for i, r in batch)
    if re.match(r"(mistral|magistral|ministral|open-mistral)", model):
        return call_mistral(model, items)
    if model.startswith("gemma"):
        body = {"contents": [{"role": "user", "parts": [{"text": INSTRUCTIONS + GEMMA_FORMAT + "\n\nITEMS:\n\n" + items}]}],
                "generationConfig": {"temperature": 0}}
    else:
        body = {
            "systemInstruction": {"parts": [{"text": INSTRUCTIONS}]},
            "contents": [{"role": "user", "parts": [{"text": items}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "responseSchema": SCHEMA},
        }
    for attempt in range(12):
        try:
            resp = requests.post(API.format(m=model), params={"key": KEY}, json=body, timeout=180)
        except requests.RequestException as e:
            print("net error", e, flush=True); time.sleep(10 * (attempt + 1)); continue
        if resp.status_code == 200:
            j = resp.json()
            try:
                parts = j["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                return parse_array(txt), j.get("usageMetadata", {})
            except Exception as e:
                print("parse error", e, str(j)[:300], flush=True); return None, {}
        if resp.status_code in (429, 500, 503, 504):
            m = re.search(r'"retryDelay":\s*"(\d+)', resp.text)
            wait = int(m.group(1)) + 2 if m else min(15 * (attempt + 1), 120)
            if resp.status_code == 429 and "PerDay" in resp.text:
                print("DAILY QUOTA reached", resp.text[:300], flush=True); return "DAILY", {}
            print(f"{resp.status_code} wait {wait}s", flush=True); time.sleep(wait); continue
        print("HTTP", resp.status_code, resp.text[:500], flush=True); return None, {}
    return None, {}


def main():
    inp, out, model = sys.argv[1], sys.argv[2], sys.argv[3]
    batch_n = int(sys.argv[4]) if len(sys.argv) > 4 else 30
    budget = float(sys.argv[5]) * 60 if len(sys.argv) > 5 else 330 * 60
    shard, shards = (int(sys.argv[6]), int(sys.argv[7])) if len(sys.argv) > 7 else (0, 1)
    rows = [json.loads(l) for l in open(inp)]
    rows = [r for r in rows if int(hashlib.md5(r["uid"].encode()).hexdigest(), 16) % shards == shard]
    done = set()
    if os.path.exists(out):
        done = {json.loads(l)["uid"] for l in open(out)}
    todo = [r for r in rows if r["uid"] not in done]
    print(f"{model}: {len(rows)} rows, {len(todo)} to do", flush=True)
    t0, n_ok, tok = time.time(), 0, 0
    with open(out, "a") as f:
        for b in range(0, len(todo), batch_n):
            if time.time() - t0 > budget:
                print("time budget reached", flush=True); break
            chunk = todo[b:b + batch_n]
            batch = [(str(k), r) for k, r in enumerate(chunk)]
            res, usage = call(model, batch)
            if res == "DAILY": break
            if not res:
                # tek tek dene (bozuk çıktıyı izole et)
                if len(chunk) > 1 and os.environ.get("SPLIT_RETRY"):
                    # kotayı korumak için tek tek değil, iki yarım parti olarak dene
                    h = len(batch) // 2
                    a, _ = call(model, batch[:h])
                    b2, _ = call(model, batch[h:]) if a != "DAILY" else ("DAILY", {})
                    if a == "DAILY" or b2 == "DAILY": break
                    res = (a or []) + (b2 or [])
                elif len(chunk) > 1:
                    res = []
                    for k, r in batch:
                        one, _ = call(model, [(k, r)])
                        if one == "DAILY": break
                        res += one or []
                else:
                    continue
            byid = {str(x.get("id")): x for x in res if isinstance(x, dict)}
            for k, r in batch:
                x = byid.get(k)
                if not x: continue
                x.pop("id", None)
                f.write(json.dumps({"uid": r["uid"], "model": model, **x}, ensure_ascii=False) + "\n")
                n_ok += 1
            f.flush()
            tok += usage.get("totalTokenCount", 0)
            if (b // batch_n) % 10 == 0:
                el = time.time() - t0
                print(f"{n_ok}/{len(todo)} done, {el/60:.1f} min, tokens {tok}", flush=True)
    print(f"finished: {n_ok} labelled in {(time.time()-t0)/60:.1f} min, tokens {tok}", flush=True)


if __name__ == "__main__":
    main()
