"""G14 Gemma 4 API discovery & 20-request probe (strictly numeric public-safe output).

- Discovers all `gemma-4*` models with `generateContent`, picking the largest parameter size (-it preferred).
- Sends `n_requests` real `batch_size`-hotel batches from an encrypted-then-decrypted packet JSONL.
- Enforces strict B9 1-to-1 ID integrity and automatic Gemma plain-text JSON fallback when HTTP 400 rejects
  systemInstruction/responseSchema.
- Prints strictly numeric + model name + sanitized error codes (NEVER hotel names/URLs/quotes).
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import re
import sys
import time
from typing import Any

import requests

from gfcore.judge import (
    ApiFatalError,
    _call_model_json,
    format_batch_prompt,
)

MODELS_LIST_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200"


def _gemma4_sort_key(name: str) -> tuple[float, int, float, str]:
    nm = name.lower()
    # Parameter size (e.g., 31b, 27b, 26b, 12b, 4b, 2b); larger first
    mp = re.search(r"(\d+(?:\.\d+)?)b\b", nm)
    params = float(mp.group(1)) if mp else 0.0
    is_it = 1 if ("-it" in nm or nm.endswith("it")) else 0
    # Prefer non-nano/non-lite/higher-version ties
    mv = re.search(r"gemma-(\d+(?:\.\d+)?)", nm)
    ver = float(mv.group(1)) if mv else 0.0
    return (params, is_it, ver, nm)


def discover_gemma4_models(api_key: str) -> list[str]:
    if not api_key:
        raise ApiFatalError("GEMINI_API_KEY is missing")
    names: list[str] = []
    tok = ""
    while True:
        u = f"{MODELS_LIST_URL}&key={api_key}" + (f"&pageToken={tok}" if tok else "")
        try:
            r = requests.get(u, timeout=30)
        except Exception as ex:
            raise ApiFatalError(f"Model list request failed: {ex}") from ex
        if r.status_code != 200:
            raise ApiFatalError(f"Model list returned HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        for m in j.get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                nm = m["name"].split("/")[-1]
                if re.match(r"gemma-4", nm, re.I):
                    names.append(nm)
        tok = j.get("nextPageToken", "")
        if not tok:
            break
    names.sort(key=_gemma4_sort_key, reverse=True)
    return names


def _sanitize_code(st: str) -> str:
    if not st:
        return "UNKNOWN"
    s = st.strip()
    m = re.match(r"^(DAILY_QUOTA|BAD_JSON|TRANSIENT:HTTP_\d{3}(?:_RPM)?|TRANSIENT:EXC|FATAL_HTTP_\d{3}|HTTP_\d{3})", s)
    return m.group(1) if m else re.sub(r"[^A-Za-z0-9_:]", "", s)[:32] or "OTHER"


def _read_jsonl(path: str) -> list[dict[str, Any]]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def run_probe(
    api_key: str,
    items: list[dict[str, Any]],
    *,
    model_override: str = "",
    n_requests: int = 20,
    batch_size: int = 5,
    gap_sec: float = 2.2,
) -> dict[str, Any]:
    if model_override.strip():
        models = [model_override.strip()]
    else:
        models = discover_gemma4_models(api_key)
    if not models:
        return {
            "found": False,
            "passed": False,
            "models": [],
            "model": "",
            "ok": 0,
            "failed": 0,
            "total": n_requests,
            "success_rate_pct": 0.0,
            "error_codes": {"NO_GEMMA4_MODEL": n_requests},
        }

    chosen = models[0]
    usable = [it for it in items if (it.get("packets") or [])]
    if not usable:
        return {
            "found": True,
            "passed": False,
            "models": models,
            "model": chosen,
            "ok": 0,
            "failed": 0,
            "total": 0,
            "success_rate_pct": 0.0,
            "error_codes": {"NO_USABLE_PACKETS": 1},
        }

    ok_n = 0
    fail_n = 0
    total_latency = 0.0
    hotels_ok = 0
    err_counts: collections.Counter[str] = collections.Counter()
    t_wall0 = time.monotonic()
    last_call = 0.0
    cursor = 0

    for req_i in range(n_requests):
        chunk: list[dict[str, Any]] = []
        for _ in range(batch_size):
            chunk.append(usable[cursor % len(usable)])
            cursor += 1
        expected_ids = {str(it["id"]) for it in chunk}
        prompt = format_batch_prompt(chunk)

        wait = gap_sec - (time.monotonic() - last_call)
        if last_call > 0 and wait > 0:
            time.sleep(wait)

        t0 = time.monotonic()
        parsed, st = _call_model_json(chosen, api_key, prompt, backoff_base=1.5)
        dt = time.monotonic() - t0
        last_call = time.monotonic()
        total_latency += dt

        if st != "ok" or not isinstance(parsed, list):
            fail_n += 1
            err_counts[_sanitize_code(st if st != "ok" else "NOT_LIST")] += 1
            if st == "DAILY_QUOTA":
                break
            continue

        got_ids: set[str] = set()
        dup = False
        valid = True
        for obj in parsed:
            if not isinstance(obj, dict) or "id" not in obj:
                valid = False
                break
            oid = str(obj["id"])
            if oid in got_ids:
                dup = True
                break
            got_ids.add(oid)
        if not valid or dup or got_ids != expected_ids:
            fail_n += 1
            err_counts["ID_MISMATCH" if not dup else "DUP_ID"] += 1
            continue

        ok_n += 1
        hotels_ok += len(chunk)

    attempted = ok_n + fail_n
    wall_sec = max(1.0, time.monotonic() - t_wall0)
    rate_pct = (ok_n / n_requests * 100.0) if n_requests > 0 else 0.0
    avg_sec = (total_latency / attempted) if attempted > 0 else 0.0
    est_hph = (hotels_ok * 3600.0 / wall_sec) if hotels_ok > 0 else 0.0
    return {
        "found": True,
        "passed": rate_pct >= 80.0,
        "models": models,
        "model": chosen,
        "n_requested": n_requests,
        "attempted": attempted,
        "ok": ok_n,
        "failed": fail_n,
        "batch_size": batch_size,
        "success_rate_pct": round(rate_pct, 1),
        "avg_req_sec": round(avg_sec, 2),
        "wall_sec": round(wall_sec, 1),
        "est_hotels_per_hour": round(est_hph, 1),
        "error_codes": dict(err_counts),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.g14_probe")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--n-requests", type=int, default=20)
    ap.add_argument("--batch-size", type=int, default=5)
    ap.add_argument("--model", default="")
    ap.add_argument("--gap-sec", type=float, default=2.2)
    args = ap.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    items = _read_jsonl(args.inp)
    res = run_probe(
        api_key,
        items,
        model_override=args.model,
        n_requests=args.n_requests,
        batch_size=args.batch_size,
        gap_sec=args.gap_sec,
    )
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
        f.write("\n")
    print(json.dumps(res), flush=True)


if __name__ == "__main__":
    _cli()
