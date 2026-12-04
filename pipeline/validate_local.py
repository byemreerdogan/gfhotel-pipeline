"""Yerel (açık ağırlıklı) dil modeliyle doğrulama — llama.cpp sunucusu (OpenAI uyumlu uç) üzerinden, API kotası yok.

Kullanım: python pipeline/validate_local.py INPUT.jsonl OUTPUT.jsonl MODEL_NAME [PARALLEL] [BUDGET_MIN] [SHARD] [SHARDS]
Sunucu: http://127.0.0.1:8080 (llama-server --parallel PARALLEL)
Çıktı satırları validate.py ile aynı biçimde: {"uid", "model", gf_offered, belongs_to_property, evidence_type, ...}
"""
import json, os, sys, time, hashlib, re
from concurrent.futures import ThreadPoolExecutor
import requests

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("GEMINI_API_KEY", "")
from validate import INSTRUCTIONS, item_text  # aynı kurallar, aynı girdi metni

URL = os.environ.get("LLM_URL", "http://127.0.0.1:8080/v1/chat/completions")

SCHEMA = {
    "type": "object",
    "properties": {
        "gf_offered": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "belongs_to_property": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "evidence_type": {"type": "string", "enum": ["official_statement", "menu_items", "guest_review", "certification",
                                                     "allergen_contains", "faq_unanswered", "template_or_seo",
                                                     "nearby_or_other_place", "other"]},
        "cross_contamination": {"type": "string", "enum": ["precautions_stated", "warning_stated", "not_mentioned"]},
        "certification": {"type": "string", "maxLength": 40},
        "confidence": {"type": "integer", "minimum": 1, "maximum": 5},
        "quote": {"type": "string", "maxLength": 160},
    },
    "required": ["gf_offered", "belongs_to_property", "evidence_type", "cross_contamination", "certification",
                 "confidence", "quote"],
}

SYSTEM = INSTRUCTIONS.replace("Return one result per item, same ids, as a JSON array.",
                              "You get ONE item. Return ONE JSON object (no id field). Keep quote under 15 words.")


def label(model, r):
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": item_text("0", r)}],
        "temperature": 0,
        "max_tokens": 200,
        "response_format": {"type": "json_schema", "json_schema": {"name": "label", "schema": SCHEMA}},
        "chat_template_kwargs": {"enable_thinking": False},
        "cache_prompt": True,
    }
    for attempt in range(4):
        try:
            resp = requests.post(URL, json=body, timeout=600)
            if resp.status_code == 200:
                txt = resp.json()["choices"][0]["message"]["content"]
                m = re.search(r"\{.*\}", txt, re.S)
                x = json.loads(m.group(0) if m else txt)
                x.setdefault("scope", [])
                return {"uid": r["uid"], "model": model, **x}
            print("HTTP", resp.status_code, resp.text[:200], flush=True)
        except Exception as e:
            print("error", e, flush=True)
        time.sleep(5 * (attempt + 1))
    return None


def main():
    inp, out, model = sys.argv[1], sys.argv[2], sys.argv[3]
    par = int(sys.argv[4]) if len(sys.argv) > 4 else 4
    budget = float(sys.argv[5]) * 60 if len(sys.argv) > 5 else 330 * 60
    shard, shards = (int(sys.argv[6]), int(sys.argv[7])) if len(sys.argv) > 7 else (0, 1)
    rows = [json.loads(l) for l in open(inp)]
    rows = [r for r in rows if int(hashlib.md5(r["uid"].encode()).hexdigest(), 16) % shards == shard]
    done = {json.loads(l)["uid"] for l in open(out)} if os.path.exists(out) else set()
    todo = [r for r in rows if r["uid"] not in done]
    print(f"{model}: {len(rows)} rows, {len(todo)} to do", flush=True)
    t0, n = time.time(), 0
    with open(out, "a") as f, ThreadPoolExecutor(par) as ex:
        for i in range(0, len(todo), par * 4):
            if time.time() - t0 > budget:
                print("time budget reached", flush=True); break
            for x in ex.map(lambda r: label(model, r), todo[i:i + par * 4]):
                if x:
                    f.write(json.dumps(x, ensure_ascii=False) + "\n"); n += 1
            f.flush()
            el = time.time() - t0
            print(f"{n}/{len(todo)} done, {el/60:.1f} min, {n/max(el,1)*60:.1f} rows/min", flush=True)
    print(f"finished: {n} labelled in {(time.time()-t0)/60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
