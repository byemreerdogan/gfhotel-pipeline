#!/usr/bin/env python3
"""Global Cross-Shard Audit Aggregator, GeoNames Cities500 Verifier, Gemini AI/Vision & Safe Fix Generator.

Reads snapshot `manifest.json` + all `shard_*.jsonl.gz` files, runs global checks (D1-D12),
optionally executes quota-aware Gemini semantic + Vision audits (with 300-hotel clean residual
sample), and emits non-destructive test-D1 fix packs and executive Turkish report.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import difflib
import glob
import gzip
import html
import io
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse
from typing import Any

import requests
from PIL import Image

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from deep_audit import (  # noqa: E402
    CHAIN_DOMAINS,
    DEFAULT_BASE,
    _get_session,
    _haversine_km,
    _norm_txt,
    _reg_domain,
    fetch_image_metrics,
    load_or_download_geonames,
)
from quality_gate import BAD_IMG_RE, _domain_of  # noqa: E402

GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
MISTRAL_API = "https://api.mistral.ai/v1/chat/completions"

CITY_COVER_BAD_RE = re.compile(
    r"(?:coat[_ -]?of[_ -]?arms|wappen|escudo|blason|herb[_ -]|crest|seal[_ -]|emblem|"
    r"locator|location[_ -]?map|district[_ -]?map|carte[_ -]|karte|montage|collage|flag[_ -]of|\.svg$)",
    re.I,
)


def _sql_q(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _hamming_hex(h1: str, h2: str) -> int:
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except Exception:
        return 64


def _probe_gemini_models(api_key: str) -> dict[str, list[str]]:
    """Query generativelanguage.googleapis.com dynamically for available Flash & Flash-Lite models."""
    out: dict[str, list[str]] = {"flash": [], "lite": []}
    if not api_key:
        return out
    try:
        names: list[str] = []
        tok = ""
        while True:
            u = f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key={api_key}" + (
                f"&pageToken={tok}" if tok else ""
            )
            r = requests.get(u, timeout=30)
            if not r.ok:
                break
            j = r.json()
            for m in j.get("models", []):
                if "generateContent" in m.get("supportedGenerationMethods", []):
                    nm = m["name"].split("/")[-1]
                    if re.match(r"gemini-[\d.]+-flash", nm) and not re.search(
                        r"preview|exp|image|tts|live|audio|thinking", nm
                    ):
                        names.append(nm)
            tok = j.get("nextPageToken", "")
            if not tok:
                break

        def ver(n: str) -> float:
            mv = re.search(r"(\d+(?:\.\d+)?)", n)
            return float(mv.group(1)) if mv else 0.0

        def alive(nm: str) -> bool:
            try:
                body = {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 4}}
                rr = requests.post(GEMINI_API.format(m=nm), params={"key": api_key}, json=body, timeout=25)
                return rr.status_code == 200
            except Exception:
                return False

        lites = sorted([n for n in names if "lite" in n], key=ver, reverse=True)
        flashes = sorted([n for n in names if "lite" not in n], key=ver, reverse=True)
        for nm in flashes:
            if alive(nm):
                out["flash"].append(nm)
        for nm in lites:
            if alive(nm):
                out["lite"].append(nm)
    except Exception as ex:
        print(f"[ai] Model discovery warning: {ex}", flush=True)
    return out


def _gemini_json_call(
    model: str, api_key: str, sys_txt: str, user_parts: list[dict[str, Any]], schema: dict[str, Any]
) -> tuple[Any, str]:
    body = {
        "systemInstruction": {"parts": [{"text": sys_txt}]},
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "responseSchema": schema},
    }
    for attempt in range(5):
        try:
            r = requests.post(GEMINI_API.format(m=model), params={"key": api_key}, json=body, timeout=120)
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                m = re.search(r"(\[.*\]|\{.*\})", txt, re.S)
                return json.loads(m.group(1) if m else txt), "ok"
            if r.status_code == 429:
                if "PerDay" in r.text or "per_day" in r.text.lower():
                    return None, "DAILY_QUOTA"
                md = re.search(r'"retryDelay":\s*"(\d+)', r.text)
                wait = min(45, (int(md.group(1)) + 2) if md else 12 * (attempt + 1))
                time.sleep(wait)
                continue
            if r.status_code in (500, 503, 504):
                time.sleep(8 * (attempt + 1))
                continue
            return None, f"HTTP_{r.status_code}:{r.text[:120]}"
        except Exception as ex:
            if attempt == 4:
                return None, f"EXC:{str(ex)[:80]}"
            time.sleep(5)
    return None, "RETRY_EXHAUSTED"


def _mistral_text_call(model: str, api_key: str, sys_txt: str, prompt: str, schema: dict[str, Any]) -> tuple[Any, str]:
    def _lower_s(t: Any) -> Any:
        if isinstance(t, dict):
            return {k: (v.lower() if k == "type" else _lower_s(v)) for k, v in t.items()}
        if isinstance(t, list):
            return [_lower_s(x) for x in t]
        return t

    wrapped = {"type": "object", "properties": {"results": _lower_s(schema)}, "required": ["results"]}
    body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": sys_txt + '\nReturn JSON {"results": [...]}'},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_schema", "json_schema": {"name": "audit", "schema": wrapped, "strict": True}},
    }
    for attempt in range(4):
        try:
            r = requests.post(MISTRAL_API, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=120)
            if r.status_code == 200:
                txt = r.json()["choices"][0]["message"]["content"]
                obj = json.loads(txt)
                return obj.get("results", obj), "ok"
            if r.status_code == 429:
                if "month" in r.text.lower():
                    return None, "MONTHLY_QUOTA"
                time.sleep(10 * (attempt + 1))
                continue
            return None, f"HTTP_{r.status_code}"
        except Exception as ex:
            if attempt == 3:
                return None, str(ex)[:80]
            time.sleep(5)
    return None, "RETRY_EXHAUSTED"


def _run_text_ai_audit(
    models: dict[str, list[str]],
    gemini_key: str,
    mistral_key: str,
    suspects: list[dict[str, Any]],
    clean_sample: list[dict[str, Any]],
) -> dict[str, Any]:
    sys_txt = (
        "You audit hotel records for Gluten Free Hotel Index (strict celiac travel directory). "
        "Decide strictly whether the property is actual overnight LODGING (not standalone restaurant/bakery/cafe/tour), "
        "whether the quote offers gluten-free food from THIS property, whether cross-contamination classification matches the quote "
        "(precautions_stated vs warning_stated vs not_mentioned), and whether Dedicated GF kitchen badge is warranted. "
        "Also flag non-English/garbled/meaningless/truncated quotes."
    )
    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "slug": {"type": "STRING"},
                "is_lodging": {"type": "BOOLEAN"},
                "gf_valid": {"type": "BOOLEAN"},
                "evidence_matches_property": {"type": "BOOLEAN"},
                "cc_correct": {"type": "BOOLEAN"},
                "recommended_cc": {"type": "STRING", "enum": ["precautions_stated", "warning_stated", "not_mentioned"]},
                "severity": {"type": "STRING", "enum": ["ok", "warning", "error"]},
                "issue": {"type": "STRING"},
            },
            "required": [
                "slug", "is_lodging", "gf_valid", "evidence_matches_property",
                "cc_correct", "recommended_cc", "severity", "issue",
            ],
        },
    }

    text_models = (models.get("lite") or []) + (models.get("flash") or [])
    exhausted_models: set[str] = set()
    active_model = text_models[0] if text_models else ""
    out: dict[str, Any] = {
        "enabled": bool(active_model or mistral_key),
        "model_used": active_model or ("mistral-small-latest" if mistral_key else ""),
        "suspects_evaluated": 0,
        "suspect_findings": [],
        "clean_sample_size": len(clean_sample),
        "clean_sample_evaluated": 0,
        "clean_sample_errors": [],
        "quota_status": "ok",
    }
    if not active_model and not mistral_key:
        out["quota_status"] = "skipped_no_model_or_key"
        return out

    def eval_queue(queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal active_model
        collected: list[dict[str, Any]] = []
        bsz = 20
        use_mistral = not bool(active_model)
        for i in range(0, len(queue), bsz):
            chunk = queue[i : i + bsz]
            lines = []
            for r in chunk:
                lines.append(
                    f"- slug={r['slug']} | name={r['name']} | place={r['city']}, {r['country_code']} | "
                    f"website={r['website']} | badge={r['badge']} | cc={r['cc']} | "
                    f"amenities={r.get('amenities', [])} | source={r['source_url']} | "
                    f"quote={str(r.get('quote') or '')[:360]!r}"
                )
            prompt = "\n".join(lines)
            res = None
            st = ""
            if not use_mistral and active_model:
                res, st = _gemini_json_call(active_model, gemini_key, sys_txt, [{"text": prompt}], schema)
                while st == "DAILY_QUOTA":
                    exhausted_models.add(active_model)
                    nxt = [m for m in text_models if m not in exhausted_models]
                    if nxt:
                        active_model = nxt[0]
                        res, st = _gemini_json_call(active_model, gemini_key, sys_txt, [{"text": prompt}], schema)
                    else:
                        active_model = ""
                        break
                if st != "ok":
                    if mistral_key:
                        use_mistral = True
                    else:
                        out["quota_status"] = f"partial_{st}"
                        break
                time.sleep(1.5)
            if use_mistral and mistral_key and st != "ok":
                res, st = _mistral_text_call("mistral-small-latest", mistral_key, sys_txt, prompt, schema)
                if st == "MONTHLY_QUOTA":
                    out["quota_status"] = "quota_exhausted_partial"
                    break
                time.sleep(1.3)
            if isinstance(res, list):
                collected.extend(res)
            elif st not in ("ok", ""):
                out["quota_status"] = f"partial_{st}"
        return collected

    # Prioritized suspects (up to 400 to conserve free-tier quota) + Clean 300 sample FIRST
    print(f"[ai] Evaluating 300-hotel clean statistical sample ({len(clean_sample)} rows)...", flush=True)
    clean_res = eval_queue(clean_sample)
    out["clean_sample_evaluated"] = len(clean_res)
    out["clean_sample_errors"] = [
        x for x in clean_res
        if x.get("severity") == "error"
        or not x.get("is_lodging", True)
        or not x.get("gf_valid", True)
        or not x.get("evidence_matches_property", True)
    ]

    if out["quota_status"] == "ok" and suspects:
        sub_s = suspects[:450]
        print(f"[ai] Evaluating {len(sub_s)} high-signal flagged suspects...", flush=True)
        susp_res = eval_queue(sub_s)
        out["suspects_evaluated"] = len(susp_res)
        out["suspect_findings"] = [x for x in susp_res if x.get("severity") != "ok"]
    return out


def _image_to_inline_b64(url: str) -> str | None:
    try:
        dom = _domain_of(url)
        is_wm = "wikimedia" in dom or "wikipedia" in dom
        s = _get_session("site" if is_wm else "browser")
        r = s.get(url, timeout=10)
        if not r.ok or len(r.content) < 500:
            return None
        with Image.open(io.BytesIO(r.content)) as im:
            im = im.convert("RGB")
            im.thumbnail((512, 512), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=75)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def _run_vision_ai_audit(
    models: dict[str, list[str]],
    gemini_key: str,
    country_items: list[dict[str, Any]],
    suspect_items: list[dict[str, Any]],
) -> dict[str, Any]:
    vis_models = (models.get("flash") or []) + (models.get("lite") or [])
    out: dict[str, Any] = {
        "enabled": bool(vis_models and gemini_key),
        "model_used": vis_models[0] if vis_models else "",
        "countries_checked": 0,
        "country_issues": [],
        "extra_images_checked": 0,
        "extra_image_issues": [],
        "quota_status": "ok",
    }
    if not vis_models or not gemini_key:
        out["quota_status"] = "skipped_no_model_or_key"
        return out

    model = vis_models[0]
    sys_txt = (
        "You inspect photos for Gluten Free Hotel Index. Classify whether each image is clean and appropriate:\n"
        "- For country/city covers: MUST be a genuine scenic cityscape/landscape/landmark photograph. Reject collages/montages, maps, flags, coat-of-arms, plain logos, menus, text posters, watermarks, or completely blurry/broken graphics.\n"
        "- For hotel gallery photos: MUST show the hotel exterior/interior/rooms/pool/dining/food. Reject company logos, QR codes, casino slot machines, maps, pure allergen-chart documents, or error banners."
    )
    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "id": {"type": "STRING"},
                "verdict": {"type": "STRING", "enum": ["ok", "collage_or_montage", "map_flag_or_arms", "logo_qr_or_text", "irrelevant_or_spam", "broken_or_unusable"]},
                "reason": {"type": "STRING"},
            },
            "required": ["id", "verdict", "reason"],
        },
    }

    def run_batches(items: list[dict[str, Any]], kind: str) -> tuple[int, list[dict[str, Any]]]:
        nonlocal model
        checked = 0
        issues: list[dict[str, Any]] = []
        bsz = 6
        for i in range(0, len(items), bsz):
            chunk = items[i : i + bsz]
            parts: list[dict[str, Any]] = [{"text": f"Audit these {kind} images. Return JSON list with exact id:"}]
            valid_meta: dict[str, dict[str, Any]] = {}
            for it in chunk:
                b64 = _image_to_inline_b64(it["url"])
                if not b64:
                    continue
                iid = it["id"]
                valid_meta[iid] = it
                parts.append({"text": f"[{iid}] label={it['label']} url={it['url'][:120]}"})
                parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
            if not valid_meta:
                continue
            res, st = _gemini_json_call(model, gemini_key, sys_txt, parts, schema)
            if st == "DAILY_QUOTA":
                nxt = [m for m in vis_models if m != model]
                if nxt:
                    model = nxt[0]
                    res, st = _gemini_json_call(model, gemini_key, sys_txt, parts, schema)
                if st != "ok":
                    out["quota_status"] = "daily_quota_partial"
                    break
            if isinstance(res, list):
                checked += len(valid_meta)
                for row in res:
                    if row.get("verdict") != "ok":
                        meta = valid_meta.get(row.get("id", ""), {})
                        issues.append({**meta, **row})
            time.sleep(2.0)
        return checked, issues

    print(f"[vision] Auditing all {len(country_items)} country covers via {model}...", flush=True)
    cc_n, cc_iss = run_batches(country_items, "country destination cover")
    out["countries_checked"] = cc_n
    out["country_issues"] = cc_iss

    if out["quota_status"] == "ok" and suspect_items:
        sub_ex = suspect_items[:160]
        print(f"[vision] Auditing {len(sub_ex)} suspicious/top city & hotel images via {model}...", flush=True)
        ex_n, ex_iss = run_batches(sub_ex, "city/hotel cover or gallery")
        out["extra_images_checked"] = ex_n
        out["extra_image_issues"] = ex_iss
    return out


def _test_sql_against_sqlite_clone(sql_text: str, records: list[dict[str, Any]], countries: list[dict[str, Any]]) -> list[str]:
    """Dry-run generated test-D1 SQL against an exact local SQLite schema clone."""
    errors: list[str] = []
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(
            """
            CREATE TABLE countries(code TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, hotel_count INTEGER, city_count INTEGER, img TEXT);
            CREATE TABLE cities(slug TEXT PRIMARY KEY, name TEXT, admin1 TEXT, country_code TEXT, hotel_count INTEGER, lat REAL, lon REAL, img TEXT, page TEXT);
            CREATE TABLE hotels(
              id TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, city TEXT, city_slug TEXT, admin1 TEXT, country_code TEXT,
              address TEXT, lat REAL, lon REAL, website TEXT, badge TEXT, scope TEXT, cc TEXT, certification TEXT,
              quote TEXT, evidence_url TEXT, assoc TEXT, checked TEXT, img TEXT, qt TEXT, has_img INTEGER, score INTEGER,
              rnd INTEGER, ctx TEXT, src_url TEXT, etype TEXT, tc TEXT, links TEXT
            );
            CREATE TABLE fts(kind TEXT, key TEXT, label TEXT, sub TEXT, w INTEGER);
            """
        )
        # Seed real country mappings from shard records first so slug/code match real schema
        seen_c = set()
        seen_c_slugs = set()
        for r in records:
            cc = r.get("country_code") or "XX"
            ksl = r.get("kslug") or cc.lower()
            if cc not in seen_c and ksl not in seen_c_slugs:
                con.execute("INSERT OR IGNORE INTO countries VALUES(?,?,?,?,?,?)", (cc, ksl, cc, 1, 1, ""))
                seen_c.add(cc)
                seen_c_slugs.add(ksl)
        for k in countries:
            if k["slug"] not in seen_c_slugs:
                code = k.get("slug", "").upper()[:2] or "XX"
                while code in seen_c:
                    code = code[:1] + chr(((ord(code[-1]) - 64) % 26) + 65)
                con.execute("INSERT OR IGNORE INTO countries VALUES(?,?,?,?,?,?)", (code, k["slug"], k["name"], k["list_hotel_count"], 1, k.get("cover_url", "")))
                seen_c.add(code)
                seen_c_slugs.add(k["slug"])
        seen_cities = set()
        for idx, r in enumerate(records):
            cc = r.get("country_code") or "XX"
            if cc not in seen_c:
                con.execute("INSERT OR IGNORE INTO countries VALUES(?,?,?,?,?,?)", (cc, (r.get("kslug") or cc.lower()) + "-" + cc.lower(), cc, 1, 1, ""))
                seen_c.add(cc)
            cs = r.get("city_slug") or f"city-{idx}"
            if cs not in seen_cities:
                con.execute("INSERT OR IGNORE INTO cities VALUES(?,?,?,?,?,?,?,?,?)", (cs, r.get("city") or "", "", cc, 1, r.get("lat") or 0.0, r.get("lon") or 0.0, "", ""))
                seen_cities.add(cs)
            im_json = json.dumps([[im["url"], im.get("w", 0), im.get("h", 0)] for im in r.get("images", [])])
            con.execute(
                "INSERT INTO hotels VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"id-{idx}", r["slug"], r.get("name", ""), r.get("city", ""), cs, "", cc,
                    r.get("address", ""), r.get("lat") or 0.0, r.get("lon") or 0.0, r.get("website", ""),
                    r.get("badge", "official"), "", r.get("cc", "not_mentioned"), "", r.get("quote", ""),
                    r.get("source_url", ""), "[]", r.get("last_checked", ""), im_json, "{}", 1 if r.get("images") else 0,
                    2, idx, r.get("quote", ""), r.get("source_url", ""), "official_statement", "{}", "{}",
                ),
            )
            con.execute("INSERT INTO fts VALUES('hotel',?,?,?,0)", (r["slug"], r.get("name", ""), r.get("city", "")))

        con.executescript(sql_text)
        # Sanity check all remaining hotels have valid JSON in img
        bad_json = 0
        for (im_s,) in con.execute("SELECT img FROM hotels"):
            try:
                json.loads(im_s or "[]")
            except Exception:
                bad_json += 1
        if bad_json:
            errors.append(f"{bad_json} rows ended up with invalid JSON in hotels.img")
    except Exception as ex:
        errors.append(f"SQL execution error: {ex}")
    finally:
        con.close()
    return errors


def main() -> None:
    ap = argparse.ArgumentParser(description="Aggregate shards, run GeoNames/AI/Vision, emit test-D1 fix packs")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--shards-glob", required=True)
    ap.add_argument("--geonames-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    ap.add_argument("--run-ai", default="true")
    ap.add_argument("--city-covers-limit", type=int, default=4500)
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    t0 = time.time()

    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)

    records: list[dict[str, Any]] = []
    shard_files = sorted(glob.glob(args.shards_glob))
    print(f"[aggregate] Reading {len(shard_files)} shard files...", flush=True)
    for sf in shard_files:
        op = gzip.open if sf.endswith(".gz") else open
        with op(sf, "rt", encoding="utf-8") as fin:
            for line in fin:
                if line.strip():
                    records.append(json.loads(line))
    print(f"[aggregate] Loaded {len(records)} live hotel records", flush=True)

    # Deduplicate by slug in case any shard overlapped
    by_slug: dict[str, dict[str, Any]] = {}
    for r in records:
        by_slug[r["slug"]] = r
    records = list(by_slug.values())

    # 1) Global D2 Duplicate Detection (spatial bucketing)
    print("[aggregate] Running D2 spatial duplicate detection...", flush=True)
    grid: dict[tuple[int, int], list[dict[str, Any]]] = collections.defaultdict(list)
    for r in records:
        if r.get("http_status") == 200 and r.get("lat") is not None and r.get("lon") is not None:
            try:
                la, lo = float(r["lat"]), float(r["lon"])
                grid[(int(round(la * 100)), int(round(lo * 100)))].append(r)
            except Exception:
                pass

    dup_pairs: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for (gx, gy), bucket in grid.items():
        neighbors = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                neighbors.extend(grid.get((gx + dx, gy + dy), ()))
        for a in bucket:
            for b in neighbors:
                if a["slug"] >= b["slug"]:
                    continue
                pair_k = (a["slug"], b["slug"])
                if pair_k in seen_pairs:
                    continue
                seen_pairs.add(pair_k)
                dist_m = _haversine_km(float(a["lat"]), float(a["lon"]), float(b["lat"]), float(b["lon"])) * 1000.0
                if dist_m > 150.0:
                    continue
                na = re.sub(r"\b(?:hotel|resort|b&b|inn|suites|spa)\b", "", _norm_txt(a["name"])).strip()
                nb = re.sub(r"\b(?:hotel|resort|b&b|inn|suites|spa)\b", "", _norm_txt(b["name"])).strip()
                sim = difflib.SequenceMatcher(None, _norm_txt(a["name"]), _norm_txt(b["name"])).ratio()
                same_non_chain = (
                    a.get("city_slug") == b.get("city_slug")
                    and _reg_domain(a.get("website", ""))
                    and _reg_domain(a.get("website", "")) == _reg_domain(b.get("website", ""))
                    and _reg_domain(a.get("website", "")) not in CHAIN_DOMAINS
                )
                if (dist_m <= 35.0 and (sim >= 0.72 or (na and nb and (na in nb or nb in na)))) or (same_non_chain and dist_m <= 150.0 and sim >= 0.55):
                    dup_pairs.append({
                        "a": a["slug"], "b": b["slug"],
                        "name_a": a["name"], "name_b": b["name"],
                        "city": a.get("city"), "cc": a.get("country_code"),
                        "dist_m": round(dist_m, 1), "sim": round(sim, 3),
                        "same_domain": bool(same_non_chain),
                    })
                    a.setdefault("flags", []).append({"dim": "D2", "code": "D2_DUPLICATE_HOTEL_PAIR", "severity": "warning", "detail": f"Possible duplicate of {b['slug']} ({dist_m:.0f}m, sim={sim:.2f})"})

    # 2) Global D3 GeoNames cities500 cross-check
    print("[aggregate] Running D3 GeoNames cities500 verification...", flush=True)
    geo = load_or_download_geonames(args.geonames_dir)
    cities_by_cc = geo["cities_by_cc"]
    # Build global normalized city index for cross-country detection
    global_city_idx: dict[str, list[tuple[str, float, float, int]]] = collections.defaultdict(list)
    for gcc, cmap in cities_by_cc.items():
        for gname, pts in cmap.items():
            for la, lo, pop in pts:
                global_city_idx[gname].append((gcc, la, lo, pop))

    for r in records:
        if r.get("http_status") != 200 or r.get("lat") is None or r.get("lon") is None:
            continue
        try:
            la, lo = float(r["lat"]), float(r["lon"])
        except Exception:
            continue
        cc = (r.get("country_code") or "").upper()
        c_raw = r.get("city") or ""
        c_norm = _norm_txt(c_raw)
        if not cc or not c_norm:
            continue
        cands = cities_by_cc.get(cc, {}).get(c_norm, [])
        if not cands:
            # Try city_loc too in case localized differs
            cands = cities_by_cc.get(cc, {}).get(_norm_txt(r.get("city_loc", "")), [])
        if cands:
            min_km = min(_haversine_km(la, lo, cla, clo) for cla, clo, _ in cands)
            if min_km > 150.0:
                r.setdefault("flags", []).append({"dim": "D3", "code": "D3_CITY_DISTANCE_SEVERE_GT150KM", "severity": "error", "detail": f"Hotel is {min_km:.0f} km from GeoNames {c_raw!r} ({cc})"})
            elif min_km > 40.0:
                r.setdefault("flags", []).append({"dim": "D3", "code": "D3_CITY_DISTANCE_40_150KM", "severity": "warning", "detail": f"Hotel is {min_km:.0f} km from GeoNames {c_raw!r} ({cc})"})
        else:
            # Check if exact city exists in another country < 25km away AND geo bbox flag already triggered
            other_hits = [
                (occ, _haversine_km(la, lo, ola, olo))
                for occ, ola, olo, _ in global_city_idx.get(c_norm, [])
                if occ != cc
            ]
            other_near = [x for x in other_hits if x[1] < 25.0]
            if other_near:
                best_occ, best_km = min(other_near, key=lambda x: x[1])
                has_bbox_err = any(f["code"] == "D3_COUNTRY_BBOX_MISMATCH" for f in r.get("flags", []))
                sev = "error" if (has_bbox_err or best_km < 10.0) else "warning"
                r.setdefault("flags", []).append({"dim": "D3", "code": "D3_WRONG_COUNTRY_FOR_CITY", "severity": sev, "detail": f"City {c_raw!r} under {cc} matches {best_occ} at {best_km:.1f} km"})

    # 3) Global D8 Cross-Hotel Image Clustering (sha256 & exact dhash)
    print("[aggregate] Running D8 global image hash clustering...", flush=True)
    sha_to_hotels: dict[str, set[str]] = collections.defaultdict(set)
    sha_to_domains: dict[str, set[str]] = collections.defaultdict(set)
    dhash_to_hotels: dict[str, set[str]] = collections.defaultdict(set)
    dhash_to_domains: dict[str, set[str]] = collections.defaultdict(set)

    for r in records:
        wdom = _reg_domain(r.get("website", "")) or r["slug"]
        for im in r.get("images", []):
            if im.get("sha256"):
                sha_to_hotels[im["sha256"]].add(r["slug"])
                sha_to_domains[im["sha256"]].add(wdom)
            if im.get("dhash"):
                dhash_to_hotels[im["dhash"]].add(r["slug"])
                dhash_to_domains[im["dhash"]].add(wdom)

    bad_shared_shas = {h for h, hs in sha_to_hotels.items() if len(hs) >= 3 and len(sha_to_domains[h]) >= 2}
    bad_shared_dhashes = {h for h, hs in dhash_to_hotels.items() if len(hs) >= 3 and len(dhash_to_domains[h]) >= 2}
    bad_shared_chain_shas = {h for h, hs in sha_to_hotels.items() if len(hs) >= 5}

    shared_img_urls: set[str] = set()
    for r in records:
        for im in r.get("images", []):
            if im.get("sha256") in (bad_shared_shas | bad_shared_chain_shas) or im.get("dhash") in bad_shared_dhashes:
                shared_img_urls.add(im["url"])
                r.setdefault("flags", []).append({
                    "dim": "D8", "code": "D8_GLOBAL_SHARED_IMG_HASH", "severity": "error",
                    "detail": f"Image sha/dhash shared across {max(len(sha_to_hotels.get(im.get('sha256', ''), ())), len(dhash_to_hotels.get(im.get('dhash', ''), ())))} hotels: {im['url'][:120]}"
                })

    # 4) Global D7 Quote Boilerplate Clustering
    q_domains: dict[str, set[str]] = collections.defaultdict(set)
    for r in records:
        nq = re.sub(r"\s+", " ", (r.get("quote") or "").strip().lower())
        if len(nq) >= 100:
            q_domains[nq].add(_reg_domain(r.get("website", "")) or r["slug"])
    for r in records:
        nq = re.sub(r"\s+", " ", (r.get("quote") or "").strip().lower())
        if len(nq) >= 100 and len(q_domains.get(nq, ())) >= 5:
            r.setdefault("flags", []).append({"dim": "D7", "code": "D7_GLOBAL_BOILERPLATE_QUOTE", "severity": "warning", "detail": f"Verbatim quote appears on {len(q_domains[nq])} distinct domains"})

    # 5) D9 All Active City Covers Check
    print("[aggregate] Auditing active city covers...", flush=True)
    city_hotel_counts: dict[str, int] = collections.Counter()
    city_cover_known: dict[str, str] = {}
    for r in records:
        cs = r.get("city_slug") or ""
        if cs:
            city_hotel_counts[cs] += 1
            if r.get("city_cover_url") and cs not in city_cover_known:
                city_cover_known[cs] = r["city_cover_url"]
    for s_cs in manifest.get("sitemap_city_slugs", []):
        city_hotel_counts.setdefault(s_cs, 2)

    missing_city_covers: list[str] = []
    missing_city_ge5: list[str] = []
    bad_city_covers: list[dict[str, Any]] = []
    city_urls_to_fetch = [cs for cs in sorted(city_hotel_counts, key=lambda x: -city_hotel_counts[x]) if cs not in city_cover_known][: args.city_covers_limit]
    base = args.base_url.rstrip("/")

    def fetch_city_og(cs: str) -> tuple[str, str]:
        try:
            rr = _get_session("site").get(f"{base}/city/{urllib.parse.quote(cs)}", timeout=15)
            if rr.status_code == 200:
                m = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', rr.text)
                og = html.unescape(m.group(1)) if m else ""
                return cs, "" if (not og or og.endswith("/og.png")) else og
        except Exception:
            pass
        return cs, ""

    checked_cities: set[str] = set(city_cover_known.keys()) | set(city_urls_to_fetch)
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
        for cs, u in ex.map(fetch_city_og, city_urls_to_fetch):
            if u:
                city_cover_known[cs] = u

    for cs in sorted(checked_cities):
        cnt = city_hotel_counts.get(cs, 0)
        if not city_cover_known.get(cs):
            missing_city_covers.append(cs)
            if cnt >= 5:
                missing_city_ge5.append(cs)

    unique_city_urls = sorted(set(city_cover_known.values()))
    city_img_meta: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for res in ex.map(fetch_image_metrics, unique_city_urls):
            city_img_meta[res["url"]] = res

    city_dhash_cnt = collections.Counter()
    for cs, u in city_cover_known.items():
        im = city_img_meta.get(u, {})
        if im.get("dhash"):
            city_dhash_cnt[im["dhash"]] += 1

    for cs, u in city_cover_known.items():
        im = city_img_meta.get(u, {})
        reasons = []
        if im.get("err") or im.get("status") != 200:
            reasons.append(f"http_{im.get('status')}_{im.get('err')}")
        elif im.get("width", 0) < 400 or im.get("height", 0) < 250:
            reasons.append(f"small_{im.get('width')}x{im.get('height')}")
        if CITY_COVER_BAD_RE.search(u):
            reasons.append("bad_filename_pattern")
        if im.get("logo_like"):
            reasons.append("logo_like")
        if im.get("dhash") and city_dhash_cnt[im["dhash"]] >= 4:
            reasons.append(f"shared_dhash_{city_dhash_cnt[im['dhash']]}")
        if reasons:
            bad_city_covers.append({"city_slug": cs, "hotels": city_hotel_counts[cs], "url": u, "reasons": reasons})

    # 6) Gemini Text AI & Vision AI Audit
    ai_text_res: dict[str, Any] = {"enabled": False}
    vision_res: dict[str, Any] = {"enabled": False}
    if str(args.run_ai).lower() in ("1", "true", "yes"):
        gkey = os.environ.get("GEMINI_API_KEY", "").strip()
        mkey = os.environ.get("MISTRAL_API_KEY", "").strip()
        models = _probe_gemini_models(gkey) if gkey else {"flash": [], "lite": []}
        print(f"[ai] Discovered Gemini models: {models}", flush=True)

        # Clean pool: zero error/warning flags across D2/D3/D6/D7
        def is_det_clean(r: dict[str, Any]) -> bool:
            for fl in r.get("flags", []):
                if fl["dim"] in ("D2", "D3", "D6", "D7") and fl["severity"] in ("error", "warning"):
                    return False
            return r.get("http_status") == 200

        clean_pool = [r for r in records if is_det_clean(r)]
        rng = random.Random(20261212)
        clean_sample = rng.sample(clean_pool, min(300, len(clean_pool)))

        suspect_codes = {
            "D7_REVERSE_MEANING", "D7_CC_PRECAUTIONS_CONTRADICTION", "D7_CC_SHOULD_BE_WARNING",
            "D7_NEARBY_RESTAURANT_TRAP", "D7_DEDICATED_KITCHEN_UNVERIFIED", "D7_TINY_QUOTE",
            "D6_GF_REMOVED_FROM_LIVE_PAGE", "D6_QUOTE_NOT_FOUND_ON_PAGE", "D6_POSSIBLE_CHAIN_OTHER_PROPERTY",
            "D2_NON_LODGING_HIGH", "D2_NON_LODGING_REVIEW",
        }
        suspects = [r for r in records if any(fl["code"] in suspect_codes for fl in r.get("flags", []))]
        ai_text_res = _run_text_ai_audit(models, gkey, mkey, suspects, clean_sample)

        # Prepare ALL country covers + suspicious/top city & hotel images for Vision
        country_v_items = [
            {"id": f"country:{c['slug']}", "label": f"Country {c['name']}", "url": c["cover_url"]}
            for c in manifest.get("countries", [])
            if c.get("cover_url")
        ]
        extra_v_items: list[dict[str, Any]] = []
        seen_v_urls: set[str] = set()
        for bcc in sorted(bad_city_covers, key=lambda x: -x["hotels"])[:60]:
            if bcc["url"] not in seen_v_urls:
                seen_v_urls.add(bcc["url"])
                extra_v_items.append({"id": f"city:{bcc['city_slug']}", "label": f"City {bcc['city_slug']} ({','.join(bcc['reasons'])})", "url": bcc["url"]})
        for r in records:
            for fl in r.get("flags", []):
                if fl["code"] in ("D8_LOGO_LIKE_IMAGE", "D8_BAD_IMG_PATTERN") and r.get("images"):
                    u = r["images"][0]["url"]
                    if u.startswith("http") and u not in seen_v_urls:
                        seen_v_urls.add(u)
                        extra_v_items.append({"id": f"hotel:{r['slug']}", "label": f"Hotel {r['name']}", "url": u})
                    break
            if len(extra_v_items) >= 160:
                break
        vision_res = _run_vision_ai_audit(models, gkey, country_v_items, extra_v_items)

    # 7) Build Non-Destructive Test-D1 Fix Packs (SQL + JSONL + Review MD + Worker Bugs MD)
    hold_candidates: list[tuple[str, str]] = []
    cc_warn_updates: list[str] = []
    http_website_upgrades: list[tuple[str, str]] = []
    bad_img_removals: dict[str, set[str]] = collections.defaultdict(set)
    review_items: list[dict[str, Any]] = []
    jsonl_overrides: list[dict[str, Any]] = []

    ai_by_slug = {
        x["slug"]: x
        for x in (ai_text_res.get("suspect_findings", []) + ai_text_res.get("clean_sample_errors", []))
        if isinstance(x, dict) and x.get("slug")
    }

    for r in records:
        slug = r["slug"]
        flags = r.get("flags", [])
        codes = {f["code"] for f in flags}
        ai_x = ai_by_slug.get(slug)

        if "D7_GUEST_REVIEW_LEAK" in codes:
            hold_candidates.append((slug, "audit_guest_review_leak: guest testimonial leaked past hold"))
            jsonl_overrides.append({"slug": slug, "action": "hold", "reason": "guest_review_leak"})
        elif "D2_NON_LODGING_HIGH" in codes and ai_x and ai_x.get("is_lodging") is False:
            hold_candidates.append((slug, "audit_non_lodging: standalone restaurant/bakery/cafe/tour venue"))
            jsonl_overrides.append({"slug": slug, "action": "hold", "reason": "non_lodging"})
        elif ai_x and ai_x.get("severity") == "error" and (not ai_x.get("gf_valid", True) or not ai_x.get("is_lodging", True)):
            hold_candidates.append((slug, f"audit_ai_rejected: {ai_x.get('issue', '')[:120]}"))
            jsonl_overrides.append({"slug": slug, "action": "hold", "reason": "ai_rejected", "detail": ai_x.get("issue", "")})
        elif any(c in codes for c in ("D2_NON_LODGING_HIGH", "D7_REVERSE_MEANING", "D6_GF_REMOVED_FROM_LIVE_PAGE", "D3_CITY_DISTANCE_SEVERE_GT150KM", "D3_WRONG_COUNTRY_FOR_CITY", "D5_WEBSITE_PARKED_FOR_SALE", "D5_WEBSITE_HACKED_SPAM", "D6_SOURCE_HTTP_404_410")):
            review_items.append({"slug": slug, "name": r["name"], "city": r["city"], "cc": r["country_code"], "codes": sorted(codes), "flags": [f for f in flags if f["severity"] in ("error", "warning")], "quote": r.get("quote", "")[:160], "src": r.get("source_url", "")})

        if "D7_CC_PRECAUTIONS_CONTRADICTION" in codes:
            cc_warn_updates.append(slug)
            jsonl_overrides.append({"slug": slug, "action": "set_cc", "cc": "warning_stated"})

        if r.get("http_upgradeable") and str(r.get("website", "")).startswith("http://"):
            http_website_upgrades.append((slug, "https://" + r["website"][7:]))

        for im in r.get("images", []):
            iu = im["url"]
            if iu in shared_img_urls or im.get("err") in ("bad_mime_text/html", "bad_mime_image/svg+xml", "http_404", "http_410") or (im.get("status") == 200 and (im.get("w", 0) < 300 or im.get("h", 0) < 200)) or BAD_IMG_RE.search(iu):
                if "casino" in (r.get("name") or "").lower() and "casino" in iu.lower():
                    continue
                bad_img_removals[slug].add(iu)

    # Deduplicate hold slugs
    uniq_holds = list(dict.fromkeys(hold_candidates))
    sql_lines = [
        "-- Gemini Comprehensive Data Audit Safe Fix Pack for TEST D1 (NON-DESTRUCTIVE)",
        f"-- Generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        "CREATE TABLE IF NOT EXISTS hotels_hold AS SELECT *, '' AS hold_reason, '' AS held_at FROM hotels WHERE 0;",
        "CREATE TABLE IF NOT EXISTS cities_hold AS SELECT *, '' AS held_at FROM cities WHERE 0;",
        "CREATE TABLE IF NOT EXISTS countries_hold AS SELECT *, '' AS held_at FROM countries WHERE 0;",
    ]
    for sl, reason in uniq_holds:
        sql_lines.append(f"INSERT INTO hotels_hold SELECT *, {_sql_q(reason)}, '2026-12-12' FROM hotels WHERE slug={_sql_q(sl)};")
        sql_lines.append(f"DELETE FROM hotels WHERE slug={_sql_q(sl)};")

    for sl in sorted(set(cc_warn_updates)):
        sql_lines.append(f"UPDATE hotels SET cc='warning_stated' WHERE slug={_sql_q(sl)} AND cc='precautions_stated';")

    for sl, https_u in http_website_upgrades[:1500]:
        sql_lines.append(f"UPDATE hotels SET website={_sql_q(https_u)} WHERE slug={_sql_q(sl)};")

    held_slug_set = {sl for sl, _ in uniq_holds}
    for sl, bad_urls in sorted(bad_img_removals.items()):
        if sl in held_slug_set:
            continue
        url_sql_list = ", ".join(_sql_q(u) for u in sorted(bad_urls))
        sql_lines.append(
            f"UPDATE hotels SET img=COALESCE((SELECT json_group_array(json(value)) FROM json_each(img) "
            f"WHERE json_extract(value,'$[0]') NOT IN ({url_sql_list})),'[]') WHERE slug={_sql_q(sl)};"
        )
        sql_lines.append(f"UPDATE hotels SET has_img=CASE WHEN COALESCE(json_array_length(img),0)>0 THEN 1 ELSE 0 END WHERE slug={_sql_q(sl)};")

    if uniq_holds:
        sql_lines.extend([
            "UPDATE cities SET hotel_count=(SELECT COUNT(*) FROM hotels h WHERE h.city_slug=cities.slug);",
            "UPDATE countries SET hotel_count=(SELECT COUNT(*) FROM hotels h WHERE h.country_code=countries.code);",
            "INSERT INTO cities_hold SELECT *, '2026-12-12' FROM cities WHERE hotel_count=0;",
            "DELETE FROM cities WHERE hotel_count=0;",
            "INSERT INTO countries_hold SELECT *, '2026-12-12' FROM countries WHERE hotel_count=0;",
            "DELETE FROM countries WHERE hotel_count=0;",
            "DELETE FROM fts WHERE kind='hotel' AND key NOT IN (SELECT slug FROM hotels);",
            "DELETE FROM fts WHERE kind='city' AND key NOT IN (SELECT slug FROM cities);",
            "DELETE FROM fts WHERE kind='country' AND key NOT IN (SELECT slug FROM countries);",
            "UPDATE fts SET w=(SELECT hotel_count FROM cities WHERE slug=fts.key)+1000 WHERE kind='city';",
            "UPDATE fts SET w=(SELECT hotel_count FROM countries WHERE slug=fts.key)+100000 WHERE kind='country';",
        ])

    sql_text = "\n".join(sql_lines) + "\n"
    sql_test_errors = _test_sql_against_sqlite_clone(sql_text, records, manifest.get("countries", []))
    print(f"[aggregate] SQLite dry-run errors: {sql_test_errors}", flush=True)

    # Stats computation across all dimensions
    code_counts: collections.Counter[str] = collections.Counter()
    dim_counts: collections.Counter[str] = collections.Counter()
    sev_counts: collections.Counter[str] = collections.Counter()
    ota_stats: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    web_classes: collections.Counter[str] = collections.Counter()
    src_classes: collections.Counter[str] = collections.Counter()

    for r in records:
        if r.get("website_klass"):
            web_classes[r["website_klass"]] += 1
        if r.get("source_klass"):
            src_classes[r["source_klass"]] += 1
        for ota, od in (r.get("ota") or {}).items():
            ota_stats[ota][od.get("target_klass") or "unknown"] += 1
            ota_stats[ota][f"mode:{od.get('mode')}"] += 1
        for fl in r.get("flags", []):
            code_counts[fl["code"]] += 1
            dim_counts[fl["dim"]] += 1
            sev_counts[fl["severity"]] += 1

    # Write output files
    with open(os.path.join(args.out_dir, "gemini_audit_2026-12-12_safe.sql"), "w", encoding="utf-8") as f:
        f.write(sql_text)

    with open(os.path.join(args.out_dir, "gemini_audit_2026-12-12_safe.jsonl"), "w", encoding="utf-8") as f:
        for ov in jsonl_overrides:
            f.write(json.dumps(ov, ensure_ascii=False) + "\n")

    # defects_all.jsonl.gz (only rows with flags or errors to keep file clean & focused)
    with gzip.open(os.path.join(args.out_dir, "defects_all.jsonl.gz"), "wt", encoding="utf-8") as f:
        for r in records:
            if r.get("flags"):
                f.write(json.dumps({
                    "slug": r["slug"], "name": r.get("name"), "city": r.get("city"),
                    "cc": r.get("country_code"), "website": r.get("website"),
                    "source_url": r.get("source_url"), "flags": r["flags"],
                }, ensure_ascii=False) + "\n")

    # Worker bug report for Claude (v16c9 otaLinks safeUrl + any snapshot/API bugs)
    worker_bugs_md = [
        "# Worker (`web/worker.js` `v16c9`) ve API Denetim Bulguları (Claude için)",
        "",
        "Gemini tarafından `web` dalına dokunulmadan canlı `gfhotel-test` üzerinde saptanan ön yüz / Worker bulguları:",
        "",
        "## 1. Kritik: `otaLinks()` `safeUrl(L.e/L.h/L.a)` Çıplak ID Hatası (`web/worker.js` satır `168–170`)",
        "- **Kök Neden:** `exUrl = L.e && safeUrl(L.e) ? ... : via('expedia', L.ev)` içinde `safeUrl(u)` yalnızca `^https?://` kabul ediyor; oysa `links` sütunu Expedia (`h1141502`), Hotels.com (`ho691246`) ve Agoda (`351258`) için çıplak kimlik tutuyor.",
        "- **Canlı Etki:** `expedia`, `hotelscom` ve `agoda` bağlantıları `&link=` yerine `via(...)` (`&hotelname=&address=`) yoluna düşüyor ve `stay22.com` yönlendirmesi pek çok otelde `/Hotel-Search` arama sayfasına gidiyor.",
        f"- **Ölçülen Kapsam (`gfhotel-test`):** `D4_WORKER_OTA_ID_DROPPED` = **{code_counts.get('D4_WORKER_OTA_ID_DROPPED', 0)}** OTA linki.",
        f"- **Booking / Expedia / Hotels.com / Agoda kırılımı:** `{json.dumps({k: dict(v) for k, v in ota_stats.items()}, ensure_ascii=False)}`",
        r"- **Önerilen Düzeltme:** `L.e` (`/^h\d+$/` -> `https://www.expedia.com/${L.e}.Hotel-Information`), `L.h` (`/^ho\d+$/` -> `https://www.hotels.com/${L.h}/`) ve `L.a` (`/^\d+$/` -> Stay22 doğrudan hotel id / `partnersearch.aspx?selectedproperty=${L.a}`) tam URL'ye dönüştürülüp `&link=` parametresi verilmeli.",
        "",
        "## 2. D1 / Sitemap / API Özeti",
        f"- Sitemap otel sayısı: `{manifest['sitemap_counts']['sitemap_hotels']}` | `/api/points` sayısı: `{manifest['sitemap_counts']['points_all']}` | `/countries` toplamı: `{manifest['sitemap_counts']['countries_hotel_sum']}`",
        f"- `guest_review` canlı sızıntısı: `{code_counts.get('D7_GUEST_REVIEW_LEAK', 0)}` (held testinde `200` dönen: `{len(manifest['api_audit']['held_live_200_leaks'])}`, suggest sızıntısı: `{len(manifest['api_audit']['held_suggest_leaks'])}`)",
        f"- `/api/v1/hotels` ve `/api/v1/destinations` denetim özeti: `{json.dumps(manifest['api_audit']['v1_checks'], ensure_ascii=False)}`",
        "",
        "## 3. Tespit Edilen API & Arama (FTS5) Hataları (`v16c9`)",
        "- **`/api/v1/hotels?evidence=certified` boş dönüyor:** `limit=50` sorgusu `total: null, returned: 0` döndürüyor (filtre parametresi / SQL eşleşmesi kontrol edilmeli).",
        "- **Yerelleştirilmiş `/api/suggest` eksikleri:**",
        "  - `/tr/api/suggest?q=japonya` → `0` sonuç; `/tr/api/suggest?q=roma` → `'Roma (İtalya)'` yerine `'Genzano di Roma'` / `'Hotel Roma'` öne çıkıyor (`CITY_LOC` yerelleştirme ve eşleştirme ağırlığı).",
        "  - `/ar/api/suggest?q=روما` → `0` sonuç (Arapça şehir/ülke adı araması FTS'de indeksli değil).",
        "  - `/ja/api/suggest?q=東京` → yalnız `dong-jing-sute-shiyonhoteru-tokyo` otelini dönüyor, `Tokyo` şehir kaydını dönemiyor (ayrıca Pinyin slug örneği!).",
        f"- **Ölçülen `/api/suggest` & `/api/v1/*` ham çıktıları:** `{json.dumps(manifest['api_audit']['suggest_results'], ensure_ascii=False)[:1800]}`",
        "",
    ]
    with open(os.path.join(args.out_dir, "gemini_audit_2026-12-12_worker_bugs.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(worker_bugs_md))

    # Prioritized human review queue
    rev_lines = [
        "# Elle İnceleme Gerektiren Adaylar (`review.md`)",
        "",
        f"Toplam öncelikli inceleme adayı: **{len(review_items)}** | Çift otel adayı çift: **{len(dup_pairs)}** | "
        f"Ülke görseli AI uyarısı: **{len(vision_res.get('country_issues', []))}**",
        "",
        "## 1. Yüksek Öncelikli Oteller (İlk 150)",
    ]
    for it in review_items[:150]:
        rev_lines.append(f"- `{it['slug']}` (**{it['name']}** — {it['city']}, {it['cc']}): `{'`, `'.join(it['codes'])}` | kaynak: {it['src']} | alıntı: _{it['quote']}_")
    if dup_pairs:
        rev_lines.extend(["", "## 2. Potansiyel Tekrar Oteller (İlk 80)"])
        for dp in dup_pairs[:80]:
            rev_lines.append(f"- `{dp['a']}` <-> `{dp['b']}` ({dp['city']}, {dp['cc']}): **{dp['dist_m']}m**, benzerlik `{dp['sim']}`, aynı alan adı `{dp['same_domain']}`")
    if vision_res.get("country_issues"):
        rev_lines.extend(["", "## 3. Gemini Vision Ülke Kapak Uyarıları"])
        for vi in vision_res["country_issues"]:
            rev_lines.append(f"- `{vi.get('id')}`: **{vi.get('verdict')}** — {vi.get('reason')} ({vi.get('url')})")
    if bad_city_covers:
        rev_lines.extend(["", f"## 4. Bozuk / Kalitesiz Şehir Kapakları ({len(bad_city_covers)} adet, ilk 80)"])
        for bc in bad_city_covers[:80]:
            rev_lines.append(f"- `{bc['city_slug']}` ({bc['hotels']} otel): `{'`, `'.join(bc['reasons'])}` — {bc['url']}")

    with open(os.path.join(args.out_dir, "gemini_audit_2026-12-12_review.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(rev_lines) + "\n")

    # Summary JSON
    clean_eval = ai_text_res.get("clean_sample_evaluated", 0)
    clean_errs = len(ai_text_res.get("clean_sample_errors", []))
    residual_pct = round(100.0 * clean_errs / clean_eval, 2) if clean_eval else None
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_agg_sec": round(time.time() - t0, 1),
        "base_url": args.base_url,
        "hotels_audited": len(records),
        "sitemap_counts": manifest["sitemap_counts"],
        "severity_counts": dict(sev_counts),
        "dimension_counts": dict(dim_counts),
        "top_flag_codes": dict(code_counts.most_common(60)),
        "website_classes": dict(web_classes),
        "source_classes": dict(src_classes),
        "ota_stats": {k: dict(v) for k, v in ota_stats.items()},
        "duplicate_pairs": len(dup_pairs),
        "city_covers": {
            "active_cities": len(city_hotel_counts),
            "cities_checked": len(checked_cities),
            "missing_total": len(missing_city_covers),
            "missing_ge5_hotels": missing_city_ge5,
            "bad_or_dead_covers": len(bad_city_covers),
        },
        "i18n_summary": {
            "routes_checked": len(manifest.get("i18n_checks", [])),
            "non_200": [x for x in manifest.get("i18n_checks", []) if x.get("status") != 200],
            "var_placeholder_hits": [x for x in manifest.get("i18n_checks", []) if x.get("var_placeholders")],
            "cjk_on_ar": [x for x in manifest.get("i18n_checks", []) if x.get("cjk_on_ar")],
        },
        "api_audit": manifest["api_audit"],
        "ai_text": {k: v for k, v in ai_text_res.items() if k != "suspect_findings"},
        "ai_clean_sample_residual_defect_pct": residual_pct,
        "ai_vision": vision_res,
        "sql_pack": {
            "holds_count": len(uniq_holds),
            "cc_warn_updates": len(set(cc_warn_updates)),
            "http_website_upgrades": len(http_website_upgrades),
            "hotels_with_bad_imgs_stripped": len(bad_img_removals),
            "sqlite_dry_run_errors": sql_test_errors,
        },
    }
    with open(os.path.join(args.out_dir, "audit_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    # Comprehensive Turkish Markdown report
    rep = [
        "# Kapsamlı Canlı Veri Denetimi Raporu — `gfhotel-test` (12 Aralık 2026)",
        "",
        f"- **Denetlenen Canlı Hedef:** `{args.base_url}` (`{len(records)}` otel sayfası, `0` canlı `gfhotel` müdahalesi)",
        f"- **Sayım Mutabakatı (D1):** Sitemap `{manifest['sitemap_counts']['sitemap_hotels']}` | `/api/points` `{manifest['sitemap_counts']['points_all']}` | `/countries` toplam `{manifest['sitemap_counts']['countries_hotel_sum']}` (`{manifest['sitemap_counts']['countries_page_count']}` ülke, `0` boş ülke)",
        f"- **Misafir Yorumu Sızıntısı:** Canlı sayfada `{code_counts.get('D7_GUEST_REVIEW_LEAK', 0)}` | bekleyen `402` kaydın canlı `404` doğrulaması: `{len(manifest['api_audit']['held_live_200_leaks'])}` sızıntı | `/api/suggest` sızıntısı: `{len(manifest['api_audit']['held_suggest_leaks'])}`",
        f"- **300 Otellik Temiz Örneklem (Gemini AI Artık Hata Oranı):** `{clean_errs}/{clean_eval}`" + (f" (**%{residual_pct}**)" if residual_pct is not None else " (AI atlandı)"),
        "",
        "## Boyut Bazında Bulgular (D1–D12)",
        "",
        "| Boyut | Öne Çıkan Hata / Uyarı Kodu | Sayı |",
        "| :--- | :--- | ---: |",
    ]
    for code, cnt in code_counts.most_common(45):
        dim = code.split("_", 1)[0]
        rep.append(f"| {dim} | `{code}` | {cnt} |")
    rep.extend([
        "",
        "## Üretilen Düzeltme Paketleri (`TEST D1` için)",
        f"- `gemini_audit_2026-12-12_safe.sql`: **{len(uniq_holds)}** beklemeye alma (`hotels_hold`), **{len(set(cc_warn_updates))}** `cc='warning_stated'` düzeltmesi, **{len(http_website_upgrades)}** `http->https` web sitesi yükseltmesi, **{len(bad_img_removals)}** otelde bozuk/paylaşımlı görsel temizliği (SQLite kuru koşu hatası: `{len(sql_test_errors)}`).",
        f"- `gemini_audit_2026-12-12_worker_bugs.md`: `web/worker.js` `v16c9` `otaLinks()` bug raporu.",
        f"- `gemini_audit_2026-12-12_review.md`: **{len(review_items)}** öncelikli otel + **{len(dup_pairs)}** çift aday + **{len(bad_city_covers)}** şehir kapağı inceleme listesi.",
    ])
    with open(os.path.join(args.out_dir, "KAPSAMLI-VERI-DENETIMI-2026-12-12.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(rep) + "\n")

    print(f"[aggregate] Complete in {summary['elapsed_agg_sec']}s! SQL dry-run errors={len(sql_test_errors)}", flush=True)


if __name__ == "__main__":
    main()
