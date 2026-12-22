"""Local open-weights LLM second-opinion judge via llama.cpp OpenAI-compatible server (G14 Path B).

- ZERO API quota; calls `http://127.0.0.1:8080/v1/chat/completions` (configurable via `LLM_URL`).
- Uses the EXACT same `JUDGE_SYS_PROMPT`, `JUDGE_SCHEMA`, and `format_batch_prompt` rules as Gemini.
- Strictly 1 hotel per call (`enable_thinking: False`, `cache_prompt: True`, `temperature: 0`).
- Prints strictly numeric progress (ZERO hotel names/URLs/quotes in public logs).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import os
import re
import time
from typing import Any

import requests

from gfcore.judge import (
    JUDGE_SCHEMA,
    JUDGE_SYS_PROMPT,
    _strip_thought_blocks,
    format_batch_prompt,
)

DEFAULT_URL = "http://127.0.0.1:8080/v1/chat/completions"

SINGLE_SYSTEM_PROMPT = JUDGE_SYS_PROMPT.replace(
    "Return a JSON array with EXACTLY one object per input item and EXACTLY the same `id` values.",
    "You get ONE item. Return ONE JSON object (no array wrapper) with EXACTLY the same `id` value and all required fields.",
)


def _to_std_json_schema(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _to_std_json_schema(v)
        return out
    if isinstance(node, list):
        return [_to_std_json_schema(x) for x in node]
    return node


SINGLE_JSON_SCHEMA: dict[str, Any] = _to_std_json_schema(JUDGE_SCHEMA["items"])


def _read_jsonl(path: str) -> list[dict[str, Any]]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def call_local_one(
    item: dict[str, Any],
    model: str,
    *,
    url: str = DEFAULT_URL,
    timeout: int = 300,
    max_attempts: int = 3,
) -> tuple[dict[str, Any] | None, str]:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SINGLE_SYSTEM_PROMPT},
            {"role": "user", "content": format_batch_prompt([item])},
        ],
        "temperature": 0,
        "max_tokens": 450,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "verdict", "schema": SINGLE_JSON_SCHEMA},
        },
        "chat_template_kwargs": {"enable_thinking": False},
        "cache_prompt": True,
    }
    last_err = ""
    for attempt in range(max_attempts):
        try:
            r = requests.post(url, json=body, timeout=timeout)
            if r.status_code == 200:
                txt = r.json()["choices"][0]["message"]["content"]
                txt = _strip_thought_blocks(str(txt or ""))
                m = re.search(r"(\{.*\})", txt, re.S)
                obj = json.loads(m.group(1) if m else txt)
                if not isinstance(obj, dict):
                    last_err = "NOT_DICT"
                    continue
                obj["id"] = str(item["id"])
                return obj, "ok"
            last_err = f"HTTP_{r.status_code}"
        except Exception as ex:
            last_err = f"EXC:{type(ex).__name__}"
        if attempt + 1 < max_attempts:
            time.sleep(2.0 * (attempt + 1))
    return None, last_err or "ERROR"


def run_local_shard(
    in_path: str,
    out_path: str,
    model: str,
    *,
    parallel: int = 4,
    budget_min: float = 25.0,
    shard: int = 0,
    shards: int = 1,
    url: str = "",
) -> dict[str, Any]:
    t0 = time.monotonic()
    deadline = t0 + max(1.0, budget_min) * 60.0
    llm_url = (url or os.environ.get("LLM_URL") or DEFAULT_URL).strip()

    all_items = _read_jsonl(in_path)
    todo = [it for i, it in enumerate(all_items) if i % max(1, shards) == shard]
    done_ids: set[str] = set()
    if os.path.exists(out_path):
        for r in _read_jsonl(out_path):
            done_ids.add(str(r.get("id") or ""))
    todo = [it for it in todo if str(it["id"]) not in done_ids]

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    ok_n = 0
    fail_n = 0

    def _work(it: dict[str, Any]) -> dict[str, Any]:
        if time.monotonic() >= deadline:
            return {"id": str(it["id"]), "model": model, "verdict": None, "status": "budget"}
        v, st = call_local_one(it, model, url=llm_url)
        return {"id": str(it["id"]), "model": model, "verdict": v, "status": st}

    with open(out_path, "a", encoding="utf-8") as fo:
        if todo:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
                for rec in ex.map(_work, todo):
                    if rec["status"] == "budget":
                        continue
                    fo.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fo.flush()
                    if rec["status"] == "ok" and isinstance(rec["verdict"], dict):
                        ok_n += 1
                    else:
                        fail_n += 1
                    done_now = ok_n + fail_n
                    if done_now % 5 == 0 or done_now == len(todo):
                        el = max(0.1, time.monotonic() - t0)
                        print(
                            json.dumps({
                                "shard": shard,
                                "processed": done_now,
                                "total_shard": len(todo),
                                "ok": ok_n,
                                "failed": fail_n,
                                "elapsed_sec": round(el, 1),
                                "items_per_min": round(done_now * 60.0 / el, 2),
                            }),
                            flush=True,
                        )

    elapsed = max(0.1, time.monotonic() - t0)
    summary = {
        "shard": shard,
        "shards": shards,
        "model": model,
        "total_shard": len(todo),
        "processed": ok_n + fail_n,
        "ok": ok_n,
        "failed": fail_n,
        "elapsed_sec": round(elapsed, 1),
        "items_per_min": round((ok_n + fail_n) * 60.0 / elapsed, 2),
    }
    print(json.dumps(summary), flush=True)
    return summary


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.local_judge")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--budget-min", type=float, default=25.0)
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--url", default="")
    args = ap.parse_args()
    run_local_shard(
        args.inp,
        args.out,
        args.model,
        parallel=args.parallel,
        budget_min=args.budget_min,
        shard=args.shard,
        shards=args.shards,
        url=args.url,
    )


if __name__ == "__main__":
    _cli()
