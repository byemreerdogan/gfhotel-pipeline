#!/usr/bin/env python3
"""Section B-ek (items 1-4 & 6) and Section C (reduced cover-only daily audit).

Subcommands:
  b-ek            - Apply B-ek cleanup rules 1, 2, 3, 4 & 6 on Section B overlay
                    and emit TEST D1 SQL (gemini_2026-12-20_b_ek.sql), report JSON,
                    and b_ek_overrides.json.
  build-manifest  - Snapshot live site sitemap + /api/cards?noc=1 and apply the
                    encrypted TEST D1 overlay (olu111 exclusions + B + B-ek).
  run             - Resumable Gemini Vision 3x3 cover audit with 2nd single-image
                    confirmation and fallback slot ranking (NEVER deletes photos).
                    Exits 0 on completion, daily quota wait, or wall-clock budget.
                    Exits 1 loudly on any API/fatal error (NEVER marks DONE).

Privacy & safety rules:
  - User-Agent: GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)
  - Obeys robots.txt; never bypasses 403/WAF/CAPTCHA/login walls.
  - Never scrapes OTAs; never generates AI images.
  - Never modifies hotel-iris-genoa in SQL.
  - Never prints secrets or stores unencrypted hotel data in public repos.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import csv
import datetime
import gzip
import html
import io
import json
import math
import os
import random
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import requests
from PIL import Image

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from audit_aggregate import GEMINI_API  # noqa: E402
from b_photos import (  # noqa: E402
    B4_SYS_PROMPT,
    B4_VISION_SCHEMA,
    BOT_UA,
    CAT_COVER_RANK,
    EXCLUDED_SQL_SLUGS,
    GOOD_VISION_CATS,
    _build_grid_3x3,
    _download_img_polite,
    _extract_b_candidates,
    _extract_gal_from_hotel_html,
    _fetch_hotel_api,
    _fetch_html_polite_b,
    _fetch_site_json,
    _fetch_site_text,
    _is_chain_domain,
    _make_thumb_b64,
    _page_matches_hotel,
    _reg_domain,
    _sql_q,
    _url_variants,
    inspect_pixels,
    is_bad_candidate_url,
    is_ota_host,
)

DAILY_QUOTA_RE = re.compile(
    r"(?:PerDay|per_day|GenerateRequestsPerDay|daily\s+quota|quota\s+exceeded.*day)",
    re.I,
)
PX_OI_RE = re.compile(r"/img/[^/]+/(\d+)(?:\?|$)")
GOOGLE_TMP_HOST_RE = re.compile(r"(?:googleusercontent\.com|gstatic\.com)", re.I)

C_SINGLE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["keep", "reject", "unsure"]},
        "category": {
            "type": "STRING",
            "enum": [
                "exterior",
                "pool_garden",
                "room",
                "lobby",
                "restaurant_dining",
                "food_closeup",
                "logo_text_graphic",
                "map_diagram",
                "poster_menu_flyer",
                "person_portrait",
                "blank_corrupt",
                "irrelevant",
            ],
        },
        "reason": {"type": "STRING"},
    },
    "required": ["verdict", "category", "reason"],
}

C_SINGLE_SYS_PROMPT = (
    "You are a strict cover photo auditor for Gluten Free Hotel Index, a celiac travel hotel directory. "
    "Inspect this SINGLE candidate hotel photograph carefully and decide whether it is suitable as a hotel cover photo. "
    "Accept ('keep') ONLY authentic, clean, crisp hotel photographs: "
    "exterior (hotel building/facade/grounds), pool_garden (pool/terrace/garden/balcony/resort view), "
    "room (guest bedroom/suite/bathroom), lobby (reception/lounge/bar), "
    "restaurant_dining (hotel dining room/breakfast area), or food_closeup (clean plated meal/buffet table). "
    "REJECT ('reject') ANY: logo/wordmark/emblem/crest/badge, promotional banner/overlay text/graphic/collage, "
    "menu/flyer/poster/certificate/brochure/QR code, map/floor plan/diagram/screenshot, "
    "portrait/headshot/staff/chef/couple/people posing as the main subject, "
    "blank/solid/dark/blurry/corrupt image, stock clipart, wedding/conference flyer, or unrelated non-hotel scene "
    "(random church/monument/city street/product/animal photo). "
    "If you have ANY doubt whatsoever, return verdict='unsure'. Never guess 'keep'."
)


class ApiFatalError(RuntimeError):
    """Non-quota API or configuration failure. Must exit non-zero."""


class DailyQuotaError(RuntimeError):
    """All available Gemini models exhausted their quota for today."""


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_oi_from_px(px_url: str, fallback: int = 0) -> int:
    m = PX_OI_RE.search(px_url or "")
    return int(m.group(1)) if m else fallback


def best_imgs(im: list[list[Any]]) -> list[tuple[list[Any], int]]:
    """Exact Python port of web/worker.js bestImgs(im)."""
    if im and all(
        isinstance(x, list)
        and len(x) >= 4
        and isinstance(x[3], (int, float))
        and not isinstance(x[3], bool)
        and math.isfinite(x[3])
        for x in im
    ):
        arr = sorted([(x, i) for i, x in enumerate(im)], key=lambda p: (p[0][3], p[1]))
        if len(arr) > 1 and not (float(arr[0][0][1]) >= 600):
            k = next((idx for idx, p in enumerate(arr) if float(p[0][1]) >= 600), -1)
            if k > 0:
                arr.insert(0, arr.pop(k))
        return arr

    def _sc(x: list[Any]) -> float:
        w = float(x[1]) if len(x) > 1 and x[1] else 0.0
        h = float(x[2]) if len(x) > 2 and x[2] else 0.0
        r = w / h if h else 0.0
        return (1e9 if 1.2 <= r <= 2.1 else 0.0) + min(w * h, 3e6)

    return sorted([(x, i) for i, x in enumerate(im)], key=lambda p: -_sc(p[0]))


def _is_daily_quota_text(txt: str) -> bool:
    if DAILY_QUOTA_RE.search(txt or ""):
        return True
    low = (txt or "").lower()
    return ("per_day" in low) or ("perday" in low) or ("requestsperday" in low)


def _probe_gemini_models_strict(api_key: str) -> tuple[list[str], str]:
    """Return (alive_models, status). Status is 'ok' or 'daily_quota'. Raises ApiFatalError otherwise."""
    if not api_key:
        raise ApiFatalError("GEMINI_API_KEY is missing")

    names: list[str] = []
    tok = ""
    while True:
        u = f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key={api_key}" + (
            f"&pageToken={tok}" if tok else ""
        )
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
                if re.match(r"gemini-[\d.]+-flash", nm) and not re.search(
                    r"preview|exp|image|tts|live|audio|thinking", nm
                ):
                    names.append(nm)
        tok = j.get("nextPageToken", "")
        if not tok:
            break

    if not names:
        raise ApiFatalError("No Gemini Flash/Flash-Lite models listed by API")

    def _ver(n: str) -> float:
        mv = re.search(r"(\d+(?:\.\d+)?)", n)
        return float(mv.group(1)) if mv else 0.0

    lites = sorted([n for n in names if "lite" in n], key=_ver, reverse=True)
    flashes = sorted([n for n in names if "lite" not in n], key=_ver, reverse=True)
    candidates = lites + flashes

    alive_pool: list[str] = []
    quota_exhausted: list[str] = []
    transient_errors: list[str] = []
    fatal_errors: list[str] = []

    for nm in candidates:
        body = {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 4}}
        try:
            rr = requests.post(GEMINI_API.format(m=nm), params={"key": api_key}, json=body, timeout=25)
        except requests.RequestException as ex:
            transient_errors.append(f"{nm}:EXC:{str(ex)[:80]}")
            continue
        except Exception as ex:
            transient_errors.append(f"{nm}:EXC:{str(ex)[:80]}")
            continue
        if rr.status_code == 200:
            alive_pool.append(nm)
        elif rr.status_code == 429:
            if _is_daily_quota_text(rr.text) or "RESOURCE_EXHAUSTED" in rr.text:
                quota_exhausted.append(nm)
            else:
                # Transient RPM limit — keep candidate in pool so strict call can back off
                alive_pool.append(nm)
        elif rr.status_code == 404:
            continue
        elif rr.status_code in (500, 502, 503, 504):
            transient_errors.append(f"{nm}:HTTP_{rr.status_code}")
        elif rr.status_code in (400, 401, 403):
            fatal_errors.append(f"{nm}:HTTP_{rr.status_code}:{rr.text[:120]}")
        else:
            fatal_errors.append(f"{nm}:HTTP_{rr.status_code}:{rr.text[:120]}")

    if alive_pool:
        print(
            f"[gemini] alive_pool={alive_pool} quota_exhausted={quota_exhausted} transient={transient_errors}",
            flush=True,
        )
        return alive_pool, "ok"
    if (quota_exhausted or transient_errors) and not fatal_errors:
        print(
            f"[gemini] All models unavailable (quota/transient): quota={quota_exhausted} transient={transient_errors}",
            flush=True,
        )
        return [], "daily_quota"
    raise ApiFatalError(
        f"No usable Gemini models. quota={quota_exhausted} transient={transient_errors} fatal={fatal_errors}"
    )


def _gemini_call_strict(
    model: str,
    api_key: str,
    sys_txt: str,
    user_parts: list[dict[str, Any]],
    schema: dict[str, Any],
    backoff_base: float = 2.0,
) -> tuple[Any, str]:
    """Strict Gemini JSON call distinguishing daily quota / transient vs fatal API error."""
    body = {
        "systemInstruction": {"parts": [{"text": sys_txt}]},
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    last_status = ""
    for attempt in range(5):
        try:
            r = requests.post(GEMINI_API.format(m=model), params={"key": api_key}, json=body, timeout=120)
        except Exception as ex:
            last_status = f"EXC:{str(ex)[:80]}"
            if attempt < 4:
                time.sleep(min(60.0, backoff_base * (2 ** attempt)))
                continue
            return None, f"TRANSIENT:{last_status}"

        if r.status_code == 200:
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                m = re.search(r"(\[.*\]|\{.*\})", txt, re.S)
                parsed = json.loads(m.group(1) if m else txt)
                return parsed, "ok"
            except Exception as ex:
                return None, f"BAD_JSON:{str(ex)[:100]}"

        if r.status_code == 429:
            if _is_daily_quota_text(r.text):
                return None, "DAILY_QUOTA"
            last_status = f"HTTP_429:{r.text[:140]}"
            if attempt < 4:
                md = re.search(r'"retryDelay":\s*"(\d+)', r.text)
                wait = min(60.0, (float(md.group(1)) + 2.0) if md else backoff_base * (2 ** attempt))
                time.sleep(wait)
                continue
            if "RESOURCE_EXHAUSTED" in r.text or "quota" in r.text.lower():
                return None, "DAILY_QUOTA"
            return None, f"TRANSIENT:{last_status}"

        if r.status_code in (500, 502, 503, 504):
            last_status = f"HTTP_{r.status_code}"
            if attempt < 4:
                time.sleep(min(60.0, backoff_base * (2 ** attempt)))
                continue
            return None, f"TRANSIENT:{last_status}"

        if r.status_code in (400, 401, 403):
            return None, f"FATAL_HTTP_{r.status_code}:{r.text[:140]}"

        if r.status_code == 404:
            return None, f"HTTP_404:{r.text[:140]}"

        return None, f"HTTP_{r.status_code}:{r.text[:140]}"

    return None, f"TRANSIENT:{last_status or 'RETRY_EXHAUSTED'}"


class GeminiPoolClient:
    """Manages model failover and clean daily quota / transient pauses vs fatal API errors."""

    def __init__(self, api_key: str, model_pool: list[str], call_gap: float = 2.5) -> None:
        self.api_key = api_key
        self.model_pool = list(model_pool)
        self.idx = 0
        self.call_gap = call_gap
        self._last_call = 0.0
        self.drop_reasons: list[str] = []

    def call_json(self, sys_txt: str, user_parts: list[dict[str, Any]], schema: dict[str, Any]) -> tuple[Any, str]:
        wait = self.call_gap - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        bad_json_retried: set[str] = set()
        while self.idx < len(self.model_pool):
            model = self.model_pool[self.idx]
            res, st = _gemini_call_strict(model, self.api_key, sys_txt, user_parts, schema)
            self._last_call = time.monotonic()
            if st == "ok" and isinstance(res, (list, dict)) and res:
                return res, model
            if st.startswith("FATAL_HTTP_"):
                raise ApiFatalError(f"Gemini API failure: {model}:{st}")
            if st == "DAILY_QUOTA" or st.startswith("TRANSIENT:") or st.startswith("HTTP_404"):
                print(f"[gemini] model={model} returned {st}; switching to next model", flush=True)
                self.drop_reasons.append(f"{model}:{st}")
                self.idx += 1
                continue
            if st.startswith("BAD_JSON:") and model not in bad_json_retried:
                bad_json_retried.add(model)
                print(f"[gemini] model={model} returned {st}; retrying once", flush=True)
                continue
            raise ApiFatalError(f"Gemini API failure: {model}:{st}")
        raise DailyQuotaError(f"All Gemini models unavailable (quota/transient): {self.drop_reasons}")


def _can_encode_webp(raw: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(raw)) as im0:
            im = im0.convert("RGB")
            im.thumbnail((500, 500), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="WEBP", quality=78)
            return len(buf.getvalue()) > 100
    except Exception:
        return False


def _download_slot_with_proxy(url: str, px: str, base_url: str) -> dict[str, Any]:
    """Download image directly first, falling back to Worker /img/ proxy on failure."""
    base = base_url.rstrip("/")
    is_rel = url.startswith("/")
    dl_u = (base + url) if is_rel else url
    dl = _download_img_polite(dl_u, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.18, is_self=is_rel)
    if not dl["err"] and dl["raw"]:
        return {**dl, "via": "self" if is_rel else "direct"}
    if px and not is_rel:
        px_url = (base + px) if px.startswith("/") else px
        dl2 = _download_img_polite(px_url, timeout=(6.0, 12.0), max_bytes=5_242_880, min_gap=0.04, is_self=True)
        if not dl2["err"] and dl2["raw"]:
            return {**dl2, "via": "worker_px"}
        return {**dl2, "err": f"{dl['err']}|px:{dl2['err']}", "via": "failed"}
    return {**dl, "via": "failed"}


def _write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _load_overlay(path: str) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _dry_run_b_ek_sqlite(sql_text: str, seed_b_photos: dict[str, Any]) -> dict[str, Any]:
    con = sqlite3.connect(":memory:")
    errors: list[str] = []
    try:
        con.execute("CREATE TABLE hotels (slug TEXT PRIMARY KEY, img TEXT, has_img INTEGER, kapak TEXT);")
        for sl, rec in seed_b_photos.items():
            con.execute(
                "INSERT INTO hotels VALUES (?,?,?,?)",
                (sl, json.dumps(rec["img"], ensure_ascii=False), 1, "oldhex|#112233"),
            )
        con.execute("INSERT OR IGNORE INTO hotels VALUES (?,?,?,?)", ("hotel-iris-genoa", "[]", 0, ""))
        con.executescript(sql_text)

        # Verify updated rows
        updated_slugs = re.findall(r"WHERE\s+slug='([^']+)'", sql_text)
        for sl in updated_slugs:
            if sl in EXCLUDED_SQL_SLUGS:
                errors.append(f"excluded_slug_in_sql:{sl}")
                continue
            row = con.execute("SELECT img, has_img, kapak FROM hotels WHERE slug=?", (sl,)).fetchone()
            if not row:
                errors.append(f"missing_row:{sl}")
                continue
            im_s, hi, kp = row
            arr = json.loads(im_s or "[]")
            if kp != "":
                errors.append(f"kapak_not_cleared:{sl}:{kp}")
            if int(hi) == 0 and arr:
                errors.append(f"has_img_0_with_imgs:{sl}")
            if int(hi) == 1 and not arr:
                errors.append(f"has_img_1_empty:{sl}")
            for el in arr:
                u = str(el[0])
                if " " in u:
                    errors.append(f"space_in_url:{sl}:{u}")
                if not u.startswith(("http://", "https://")):
                    errors.append(f"bad_scheme:{sl}:{u}")
                if is_ota_host(u):
                    errors.append(f"ota_url:{sl}:{u}")

        iris = con.execute("SELECT img, has_img, kapak FROM hotels WHERE slug='hotel-iris-genoa'").fetchone()
        if iris != ("[]", 0, ""):
            errors.append(f"iris_modified:{iris}")

        # Verify no spaces remain anywhere in b_photos after SQL
        for sl, im_s in con.execute("SELECT slug, img FROM hotels"):
            for el in json.loads(im_s or "[]"):
                if " " in str(el[0]):
                    errors.append(f"unfixed_space:{sl}:{el[0]}")

        sc_row = con.execute("SELECT img, has_img, kapak FROM hotels WHERE slug='sandycamps-surf-house-peniche'").fetchone()
        if sc_row and sc_row != ("[]", 0, ""):
            errors.append(f"sandycamps_not_cleared:{sc_row}")

        return {"errors": errors, "updated_count": len(set(updated_slugs))}
    except Exception as ex:
        return {"errors": [f"sqlite_err:{ex}"], "updated_count": 0}
    finally:
        con.close()


# ---------------- Subcommand 1: B-EK ----------------

def cmd_b_ek(args: argparse.Namespace) -> None:
    os.makedirs(args.out_dir, exist_ok=True)
    base = args.base_url.rstrip("/")
    overlay = _load_overlay(args.overlay)
    b_photos: dict[str, dict[str, Any]] = overlay["b_photos"]
    http6: list[str] = overlay.get("b_ek_http6", [])
    lh7_6: list[str] = overlay.get("b_ek_lh7_6", [])
    sandycamps_slug: str = overlay.get("b_ek_sandycamps", "sandycamps-surf-house-peniche")

    updates: dict[str, dict[str, Any]] = {}
    report: dict[str, Any] = {
        "generated_at": _utc_now_iso(),
        "rule1_http6": {},
        "rule2_spaces": {"hotels": 0, "urls_fixed": 0, "slugs": []},
        "rule3_lh7_6": {},
        "rule4_sandycamps": {},
        "rule6_kapak_cleared_on_all_updates": True,
    }

    # Rule 4: sandycamps camel photo -> clear img, has_img=0, kapak=''
    if sandycamps_slug in b_photos:
        updates[sandycamps_slug] = {"img": [], "has_img": 0, "rules": ["rule4_sandycamps"]}
        report["rule4_sandycamps"] = {"slug": sandycamps_slug, "action": "cleared_to_empty"}

    # Rule 1: 6 hotels with unopenable http:// photos
    for sl in http6:
        rec = b_photos.get(sl)
        if not rec or sl in EXCLUDED_SQL_SLUGS:
            report["rule1_http6"][sl] = {"action": "missing_in_overlay"}
            continue
        orig_arr = rec["img"]
        working_https: list[list[Any]] = []
        http_probe_info: list[dict[str, Any]] = []
        for el in orig_arr:
            u = str(el[0])
            w0, h0 = int(el[1]), int(el[2])
            if u.startswith("https://"):
                working_https.append([u, w0, h0, len(working_https)])
                http_probe_info.append({"url": u, "result": "already_https"})
            elif u.startswith("http://"):
                u_https = "https://" + u[len("http://"):]
                dl = _download_img_polite(u_https, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.25)
                if not dl["err"] and dl["raw"]:
                    px = inspect_pixels(dl["raw"])
                    if not px["hard_bad"] and px["width"] >= 600:
                        working_https.append([u_https, int(px["width"]), int(px["height"]), len(working_https)])
                        http_probe_info.append({"url": u, "https_url": u_https, "result": "upgraded_https"})
                        continue
                    http_probe_info.append({"url": u, "result": f"https_bad_px:{px['reject_reason'] or px['width']}"})
                else:
                    http_probe_info.append({"url": u, "result": f"https_fail:{dl['err']}"})

        if working_https:
            for rk, item in enumerate(working_https):
                item[3] = rk
            updates[sl] = {"img": working_https, "has_img": 1, "rules": ["rule1_http6_https_kept"]}
            report["rule1_http6"][sl] = {
                "action": "kept_https",
                "before": len(orig_arr),
                "after": len(working_https),
                "probes": http_probe_info,
            }
        else:
            # No https:// worked -> keep ONLY first downloadable cover that converts cleanly to WebP
            kept_cover: list[list[Any]] = []
            dl_checks: list[dict[str, Any]] = []
            for el in orig_arr:
                u = str(el[0])
                dl = _download_img_polite(u, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.25)
                if not dl["err"] and dl["raw"]:
                    px = inspect_pixels(dl["raw"])
                    if not px["hard_bad"] and px["width"] >= 200 and _can_encode_webp(dl["raw"]):
                        kept_cover = [[u, int(px["width"]), int(px["height"]), 0]]
                        dl_checks.append({"url": u, "result": "cover_ok_webp"})
                        break
                    dl_checks.append({"url": u, "result": f"bad_px_or_webp:{px['reject_reason'] or px['width']}"})
                else:
                    dl_checks.append({"url": u, "result": f"http_dl_fail:{dl['err']}"})
            if kept_cover:
                updates[sl] = {"img": kept_cover, "has_img": 1, "rules": ["rule1_http6_cover_only"]}
                report["rule1_http6"][sl] = {
                    "action": "cover_only",
                    "before": len(orig_arr),
                    "after": 1,
                    "probes": http_probe_info,
                    "cover_checks": dl_checks,
                }
            else:
                updates[sl] = {"img": [], "has_img": 0, "rules": ["rule1_http6_cleared"]}
                report["rule1_http6"][sl] = {
                    "action": "cleared_empty",
                    "before": len(orig_arr),
                    "after": 0,
                    "probes": http_probe_info,
                    "cover_checks": dl_checks,
                }

    # Rule 2: encode spaces as %20 in all URLs
    space_hotels = 0
    space_urls = 0
    for sl, rec in sorted(b_photos.items()):
        if sl in EXCLUDED_SQL_SLUGS:
            continue
        cur = updates[sl]["img"] if sl in updates else [list(el) for el in rec["img"]]
        changed_here = 0
        new_arr: list[list[Any]] = []
        for el in cur:
            u = str(el[0])
            if " " in u:
                u2 = u.replace(" ", "%20")
                changed_here += 1
                el2 = list(el)
                el2[0] = u2
                new_arr.append(el2)
            else:
                new_arr.append(list(el))
        if changed_here:
            space_hotels += 1
            space_urls += changed_here
            report["rule2_spaces"]["slugs"].append(sl)
            if sl in updates:
                updates[sl]["img"] = new_arr
                updates[sl]["rules"].append("rule2_spaces")
            else:
                updates[sl] = {"img": new_arr, "has_img": 1, "rules": ["rule2_spaces"]}
    report["rule2_spaces"]["hotels"] = space_hotels
    report["rule2_spaces"]["urls_fixed"] = space_urls

    # Rule 3: 6 hotels using lh7-us.googleusercontent.com -> prefer non-googleusercontent photos if found
    gemini_client: GeminiPoolClient | None = None
    gemini_quota_out = False
    if not args.skip_vision:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if api_key:
            pool, pst = _probe_gemini_models_strict(api_key)
            if pst == "ok" and pool:
                gemini_client = GeminiPoolClient(api_key, pool, call_gap=2.5)
            else:
                gemini_quota_out = True
        else:
            raise ApiFatalError("GEMINI_API_KEY missing in b-ek (pass --skip-vision only for offline unit tests)")

    for sl in lh7_6:
        rec = b_photos.get(sl)
        if not rec or sl in EXCLUDED_SQL_SLUGS:
            report["rule3_lh7_6"][sl] = {"action": "missing_in_overlay"}
            continue
        if gemini_quota_out:
            report["rule3_lh7_6"][sl] = {"action": "lh7_skipped_quota"}
            continue
        meta = _fetch_hotel_api(base, sl)
        web = (meta.get("official_website") or "").strip()
        if not web or is_ota_host(web):
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": "no_official_website"}
            continue

        st, fin_url, home_html, h_status = 0, web, "", ""
        for vu in _url_variants(web):
            st, fin_url, home_html, h_status = _fetch_html_polite_b(vu)
            if st == 200 and home_html:
                break
            if h_status in ("bot_blocked", "robots_disallowed", "cf_challenge", "ota_host"):
                break
            if h_status not in ("dns_err", "tls_err", "conn_err", "timeout"):
                break
        if st != 200 or not home_html:
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": f"site_{h_status}"}
            continue

        rdom_orig = _reg_domain(web)
        rdom_fin = _reg_domain(fin_url)
        dom_changed = bool(rdom_orig and rdom_fin and rdom_orig != rdom_fin)
        is_chain = _is_chain_domain(web) or _is_chain_domain(fin_url)
        ext = _extract_b_candidates(home_html, fin_url, rdom_fin or rdom_orig)
        ok_match, m_why = _page_matches_hotel(
            meta.get("name") or rec.get("name", ""),
            meta.get("city") or rec.get("city", ""),
            meta.get("address", ""),
            ext["title"],
            ext["h1"],
            ext["body"],
            fin_url,
            dom_changed,
            is_chain,
        )
        if not ok_match:
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": m_why}
            continue

        cand_urls = [u for u in ext["cands"] if not GOOGLE_TMP_HOST_RE.search(u) and not is_ota_host(u)]
        for su in ext["subs"][:4]:
            if len(cand_urls) >= 18:
                break
            sst, sfin, shtml, _ = _fetch_html_polite_b(su, timeout=(6.0, 10.0))
            if sst == 200 and shtml:
                sext = _extract_b_candidates(shtml, sfin, rdom_fin or rdom_orig)
                for cu in sext["cands"]:
                    if cu not in cand_urls and not GOOGLE_TMP_HOST_RE.search(cu) and not is_ota_host(cu):
                        cand_urls.append(cu)
        cand_urls = [u.replace(" ", "%20") for u in cand_urls]
        if not cand_urls:
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": "no_non_google_cands"}
            continue

        dls: list[dict[str, Any]] = []
        seen_sha: set[str] = set()
        for cu in cand_urls[:18]:
            if is_bad_candidate_url(cu):
                continue
            dl = _download_img_polite(cu, referer=fin_url, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.20)
            if dl["err"] or not dl["raw"]:
                continue
            px = inspect_pixels(dl["raw"])
            if px["hard_bad"] or px["width"] < 600 or px["height"] < 360:
                continue
            if px["sha256"] in seen_sha:
                continue
            try:
                tb64 = _make_thumb_b64(dl["raw"], 384, 78)
            except Exception:
                continue
            seen_sha.add(px["sha256"])
            dls.append({
                "url": dl["url"].replace(" ", "%20"),
                "w": int(px["width"]),
                "h": int(px["height"]),
                "sha256": px["sha256"],
                "thumb_b64": tb64,
                "hotel_name": meta.get("name") or rec.get("name", ""),
                "city": meta.get("city") or rec.get("city", ""),
                "country_code": meta.get("country_code") or rec.get("country_code", ""),
            })
            if len(dls) >= 9:
                break

        if not dls:
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": "no_valid_downloaded_cands"}
            continue

        if args.skip_vision:
            report["rule3_lh7_6"][sl] = {"action": "lh7_skipped_vision_flag", "downloaded": len(dls)}
            continue

        assert gemini_client is not None
        approved: list[dict[str, Any]] = []
        try:
            grid_bytes = _build_grid_3x3(dls)
            b64 = base64.b64encode(grid_bytes).decode("ascii")
            lines = [f"[{j+1}] hotel={it['hotel_name']} ({it['city']}, {it['country_code']})" for j, it in enumerate(dls)]
            parts = [
                {"text": f"Audit cells 1 to {len(dls)} strictly:\n" + "\n".join(lines)},
                {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
            ]
            res, _ = gemini_client.call_json(B4_SYS_PROMPT, parts, B4_VISION_SCHEMA)
            by_cell = {int(r.get("cell", 0)): r for r in res if isinstance(r, dict)}
            for j, it in enumerate(dls):
                vr = by_cell.get(j + 1) or {}
                if vr.get("verdict") == "keep" and vr.get("category") in GOOD_VISION_CATS:
                    approved.append({**it, "category": vr["category"]})
        except DailyQuotaError:
            gemini_quota_out = True
            report["rule3_lh7_6"][sl] = {"action": "lh7_skipped_quota"}
            continue

        if approved:
            approved.sort(key=lambda p: (
                CAT_COVER_RANK.get(p["category"], 9),
                0 if 1.2 <= (p["w"] / max(1, p["h"])) <= 2.1 else 1,
                -(p["w"] * p["h"]),
            ))
            new_arr = [[p["url"], p["w"], p["h"], rk] for rk, p in enumerate(approved[:5])]
            updates[sl] = {"img": new_arr, "has_img": 1, "rules": ["rule3_lh7_replaced"]}
            report["rule3_lh7_6"][sl] = {
                "action": "replaced",
                "after": len(new_arr),
                "cover_category": approved[0]["category"],
            }
        else:
            report["rule3_lh7_6"][sl] = {"action": "lh7_kept_no_alt", "why": "vision_rejected_all", "checked": len(dls)}

    # Build SQL (Rule 6: every UPDATE sets kapak='', excludes hotel-iris-genoa)
    sql_lines = [
        "-- Section B-ek (items 1, 2, 3, 4, 6) for TEST D1 ONLY (NEVER run on live without approval)",
        f"-- Generated: {_utc_now_iso()}",
        f"-- Updated hotels: {len(updates)} (item 5 olu111 already applied by Claude; hotel-iris-genoa excluded)",
    ]
    overrides: dict[str, dict[str, Any]] = {}
    for sl in sorted(updates.keys()):
        if sl in EXCLUDED_SQL_SLUGS:
            continue
        uobj = updates[sl]
        img_json = json.dumps(uobj["img"], ensure_ascii=False)
        hi = int(uobj["has_img"])
        rules_s = ",".join(uobj["rules"])
        sql_lines.append(f"-- {sl}: {rules_s}")
        sql_lines.append(
            f"UPDATE hotels SET img={_sql_q(img_json)}, has_img={hi}, kapak='' "
            f"WHERE slug={_sql_q(sl)} AND slug<>'hotel-iris-genoa';"
        )
        overrides[sl] = {"img": uobj["img"], "has_img": hi, "rules": uobj["rules"]}
    sql_text = "\n".join(sql_lines) + "\n"

    dry = _dry_run_b_ek_sqlite(sql_text, b_photos)
    report["sqlite_dry_run"] = dry
    report["total_updated_hotels"] = len(overrides)

    sql_path = os.path.join(args.out_dir, "gemini_2026-12-20_b_ek.sql")
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write(sql_text)
    _write_json(os.path.join(args.out_dir, "b_ek_report.json"), report)
    _write_json(os.path.join(args.out_dir, "b_ek_overrides.json"), overrides)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if dry["errors"]:
        print(f"FATAL: b-ek SQLite dry-run failed: {dry['errors']}", file=sys.stderr, flush=True)
        sys.exit(1)


# ---------------- Subcommand 2: BUILD-MANIFEST ----------------

def cmd_build_manifest(args: argparse.Namespace) -> None:
    t0 = time.time()
    base = args.base_url.rstrip("/")
    overlay = _load_overlay(args.overlay)
    olu111 = set(overlay.get("olu111_slugs") or [])
    b_photos: dict[str, dict[str, Any]] = overlay.get("b_photos") or {}

    overrides: dict[str, dict[str, Any]] = {}
    if args.b_ek_overrides and os.path.exists(args.b_ek_overrides):
        with open(args.b_ek_overrides, encoding="utf-8") as f:
            overrides = json.load(f)

    print(f"[manifest] Fetching sitemap from {base}...", flush=True)
    idx_xml = _fetch_site_text(f"{base}/sitemap.xml", timeout=(10.0, 30.0))
    root = ET.fromstring(idx_xml)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    sm_locs = [
        loc.text.strip()
        for loc in root.findall(".//s:sitemap/s:loc", ns)
        if loc.text and "/sitemap-hotels-en-" in loc.text
    ]
    slugs: list[str] = []
    for sm in sm_locs:
        sm_xml = _fetch_site_text(sm, timeout=(10.0, 30.0))
        sroot = ET.fromstring(sm_xml)
        for loc in sroot.findall(".//s:url/s:loc", ns):
            if loc.text and "/hotel/" in loc.text:
                sl = urllib.parse.unquote(loc.text.split("/hotel/", 1)[1].split("?", 1)[0].strip("/"))
                if sl:
                    slugs.append(sl)
    slugs = list(dict.fromkeys(slugs))
    print(f"[manifest] Found {len(slugs)} slugs in {len(sm_locs)} sitemaps.", flush=True)

    items_by_slug: dict[str, dict[str, Any]] = {}
    for i in range(0, len(slugs), 30):
        chunk = slugs[i : i + 30]
        qs = urllib.parse.urlencode({"s": ",".join(chunk), "noc": "1"})
        data = _fetch_site_json(f"{base}/api/cards?{qs}", timeout=(8.0, 25.0))
        for card in data.get("cards") or []:
            sl = str(card.get("slug") or "").strip()
            img = str(card.get("img") or "").strip()
            px = str(card.get("px") or "").strip()
            if not sl or not img:
                continue
            items_by_slug[sl] = {
                "slug": sl,
                "name": str(card.get("name") or sl),
                "city": str(card.get("city") or ""),
                "country": str(card.get("country") or ""),
                "img": img,
                "px": px,
                "oi": _parse_oi_from_px(px, 0),
                "source": "live_card",
            }
        if (i // 30) % 60 == 0:
            print(f"[manifest] /api/cards {min(i + 30, len(slugs))}/{len(slugs)} with_img={len(items_by_slug)}", flush=True)
        time.sleep(0.03)

    # Apply TEST D1 overlay: remove olu111 + Iris; overlay B + B-ek
    removed_olu = 0
    for sl in olu111 | EXCLUDED_SQL_SLUGS:
        if sl in items_by_slug:
            items_by_slug.pop(sl, None)
            removed_olu += 1

    overlay_applied = 0
    overlay_cleared = 0
    for sl, brec in b_photos.items():
        if sl in EXCLUDED_SQL_SLUGS or sl in olu111:
            continue
        ov = overrides.get(sl)
        if ov is not None:
            hi = int(ov.get("has_img", 1))
            arr = ov.get("img") or []
        else:
            hi = 1
            arr = brec.get("img") or []
        if hi == 0 or not arr:
            items_by_slug.pop(sl, None)
            overlay_cleared += 1
            continue
        ranked = best_imgs(arr)
        cov, cov_oi = ranked[0]
        cov_u = str(cov[0])
        items_by_slug[sl] = {
            "slug": sl,
            "name": brec.get("name") or sl,
            "city": brec.get("city") or "",
            "country": brec.get("country_code") or "",
            "img": cov_u,
            "px": "",
            "oi": int(cov_oi),
            "source": "b_overlay",
            "imgs": arr,
        }
        overlay_applied += 1

    items = [items_by_slug[s] for s in sorted(items_by_slug.keys())]
    manifest = {
        "generated_at": _utc_now_iso(),
        "base_url": base,
        "total_sitemap_slugs": len(slugs),
        "total_items": len(items),
        "removed_olu111": removed_olu,
        "overlay_applied": overlay_applied,
        "overlay_cleared": overlay_cleared,
        "items": items,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False)
    print(
        f"[manifest] Done in {time.time() - t0:.1f}s total={len(items)} "
        f"removed_olu={removed_olu} overlay={overlay_applied} cleared={overlay_cleared} -> {args.out}",
        flush=True,
    )


# ---------------- Subcommand 3: RUN + FINALIZE ----------------

def _build_reorder_sql_stmt(rec: dict[str, Any]) -> str:
    slug = rec["slug"]
    new_oi = int(rec["new_oi"])
    old_oi = int(rec["old_oi"])
    sorted_ois = [int(x) for x in (rec.get("sorted_ois") or [])]
    bad_ois = [int(x) for x in (rec.get("checked_bad_ois") or [])]
    if old_oi not in bad_ois:
        bad_ois = [old_oi] + bad_ois

    rank_map: dict[int, int] = {new_oi: 0}
    next_rk = 1
    for oi in sorted_ois:
        if oi not in rank_map and oi not in bad_ois:
            rank_map[oi] = next_rk
            next_rk += 1
    demote_rk = 900
    for oi in bad_ois:
        if oi not in rank_map:
            rank_map[oi] = demote_rk
            demote_rk += 1

    whens = " ".join(f"WHEN {oi} THEN {rk}" for oi, rk in sorted(rank_map.items()))
    max_oi = max(rank_map.keys()) if rank_map else max(new_oi, old_oi)
    extra_guard = ""
    new_url = str(rec.get("new_url") or "")
    if new_url.startswith("https://"):
        extra_guard = f" AND json_extract(img, '$[{new_oi}][0]')={_sql_q(new_url)}"

    return (
        f"UPDATE hotels SET img=("
        f"SELECT json_group_array(json(elem)) FROM ("
        f"SELECT json_set(json(je.value), '$[3]', "
        f"CASE CAST(je.key AS INTEGER) {whens} ELSE 100 + CAST(je.key AS INTEGER) END"
        f") AS elem FROM json_each(img) AS je ORDER BY CAST(je.key AS INTEGER)"
        f")), kapak='' "
        f"WHERE slug={_sql_q(slug)} AND slug<>'hotel-iris-genoa' "
        f"AND has_img=1 AND json_valid(img)=1 AND json_array_length(img) > {max_oi}{extra_guard};"
    )


def _dry_run_c_sqlite(sql_text: str, reordered: list[dict[str, Any]]) -> dict[str, Any]:
    con = sqlite3.connect(":memory:")
    errors: list[str] = []
    before_map: dict[str, list[list[Any]]] = {}
    try:
        con.execute("CREATE TABLE hotels (slug TEXT PRIMARY KEY, img TEXT, has_img INTEGER, kapak TEXT);")
        con.execute("INSERT INTO hotels VALUES (?,?,?,?)", ("hotel-iris-genoa", "[]", 0, ""))
        for idx, rec in enumerate(reordered):
            sl = rec["slug"]
            new_oi = int(rec["new_oi"])
            old_oi = int(rec["old_oi"])
            sorted_ois = [int(x) for x in (rec.get("sorted_ois") or [])]
            bad_ois = [int(x) for x in (rec.get("checked_bad_ois") or [])]
            max_idx = max([new_oi, old_oi] + sorted_ois + bad_ois)
            arr: list[list[Any]] = []
            # Mix 3-element [u,w,h] and 4-element [u,w,h,rk] shapes across rows
            include_rk = (idx % 2 == 1)
            for i in range(max_idx + 1):
                u = rec["new_url"] if i == new_oi else (rec["old_url"] if i == old_oi else f"https://example.com/{i}.jpg")
                if not u.startswith("https://"):
                    u = f"http://example.com/{i}.jpg"
                nw = int(rec.get("new_w") or 800)
                w = nw if i == new_oi else (800 if nw >= 600 else min(500, nw))
                h = int(rec.get("new_h") or 600) if i == new_oi else 600
                if include_rk:
                    arr.append([u, w, h, 0 if i == old_oi else i + 1])
                else:
                    arr.append([u, w, h])
            before_map[sl] = arr
            con.execute(
                "INSERT INTO hotels VALUES (?,?,?,?)",
                (sl, json.dumps(arr, ensure_ascii=False), 1, "abc123|#223344"),
            )

        con.executescript(sql_text)

        for rec in reordered:
            sl = rec["slug"]
            if sl in EXCLUDED_SQL_SLUGS:
                errors.append(f"excluded_slug:{sl}")
                continue
            row = con.execute("SELECT img, has_img, kapak FROM hotels WHERE slug=?", (sl,)).fetchone()
            if not row:
                errors.append(f"missing_row:{sl}")
                continue
            im_s, hi, kp = row
            after = json.loads(im_s or "[]")
            before = before_map[sl]
            if len(after) != len(before):
                errors.append(f"len_changed:{sl}:{len(before)}->{len(after)}")
                continue
            if int(hi) != 1 or kp != "":
                errors.append(f"bad_hi_or_kp:{sl}:{hi}:{kp}")
            for i in range(len(before)):
                if after[i][0] != before[i][0]:
                    errors.append(f"url_shifted:{sl}:slot_{i}")
            bi = best_imgs(after)
            if not bi or bi[0][1] != int(rec["new_oi"]):
                errors.append(f"wrong_cover_after_bestImgs:{sl}:got={bi[0][1] if bi else None}:want={rec['new_oi']}")

        iris = con.execute("SELECT img, has_img, kapak FROM hotels WHERE slug='hotel-iris-genoa'").fetchone()
        if iris != ("[]", 0, ""):
            errors.append(f"iris_modified:{iris}")

        return {"errors": errors, "verified_rows": len(reordered)}
    except Exception as ex:
        return {"errors": [f"sqlite_err:{ex}"], "verified_rows": 0}
    finally:
        con.close()


def _render_c_kontrol50_html(samples: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    cards: list[str] = []
    for idx, r in enumerate(samples, 1):
        old_img = (
            f'<img src="data:image/jpeg;base64,{r["old_thumb_b64"]}" alt="Eski kapak" loading="lazy">'
            if r.get("old_thumb_b64")
            else '<div class="empty">Görsel yok</div>'
        )
        new_img = (
            f'<img src="data:image/jpeg;base64,{r["new_thumb_b64"]}" alt="Yeni kapak" loading="lazy">'
            if r.get("new_thumb_b64")
            else '<div class="empty">Görsel yok</div>'
        )
        gf_url = f'https://glutenfreehotelindex.com/hotel/{urllib.parse.quote(r["slug"])}'
        cards.append(
            f'<article class="card">'
            f'<div class="hd"><span class="num">#{idx}</span>'
            f'<div><h2>{html.escape(r.get("name") or r["slug"])}</h2>'
            f'<p>{html.escape(r.get("city") or "")}, {html.escape(r.get("country") or "")} · '
            f'<a href="{gf_url}" target="_blank" rel="noopener noreferrer">Otel sayfası ↗</a></p></div></div>'
            f'<div class="pair">'
            f'<figure class="ph bad"><div class="tag">ÖNCE (slot {r.get("old_oi")})</div>{old_img}'
            f'<figcaption>{html.escape(str(r.get("old_cat") or ""))} — {html.escape(str(r.get("old_reason") or ""))}</figcaption></figure>'
            f'<figure class="ph ok"><div class="tag">SONRA (slot {r.get("new_oi")})</div>{new_img}'
            f'<figcaption>{html.escape(str(r.get("new_cat") or ""))} · {r.get("new_w")}×{r.get("new_h")}</figcaption></figure>'
            f'</div></article>'
        )
    body_html = "".join(cards) if cards else '<div class="card"><p>Bu koşuda kapağı değişen otel olmadı.</p></div>'
    return f"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bölüm C Kontrol — Önce / Sonra</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;background:#f4f6f9;color:#14213d;font:14px/1.4 system-ui,-apple-system,sans-serif;padding:12px}}
  .top{{background:#0c2340;color:#fff;padding:14px 16px;border-radius:14px;margin-bottom:14px}}
  .top h1{{margin:0 0 6px;font-size:18px}}
  .top p{{margin:0;font-size:12px;color:#dfe7f3}}
  .grid{{display:grid;grid-template-columns:1fr;gap:12px;max-width:980px;margin:0 auto}}
  .card{{min-width:0;background:#fff;border:1px solid #cfd7e3;border-radius:14px;padding:12px;box-shadow:0 2px 10px #0c23400f}}
  .hd{{display:flex;gap:10px;align-items:flex-start;margin-bottom:10px}}
  .num{{flex:none;background:#e7f6ef;color:#0b6b48;font-weight:800;font-size:12px;padding:4px 8px;border-radius:8px}}
  .hd h2{{margin:0;font-size:15px;line-height:1.25;color:#0c2340}}
  .hd p{{margin:3px 0 0;font-size:12px;color:#5b6b82}}
  .hd a{{color:#0b8159;text-decoration:none;font-weight:700}}
  .pair{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
  .ph{{margin:0;min-width:0;background:#eef2f6;border-radius:10px;overflow:hidden;border:2px solid #dbe2ec}}
  .ph.bad{{border-color:#d9534f}}
  .ph.ok{{border-color:#1b6b45}}
  .tag{{padding:3px 6px;font-size:11px;font-weight:800;color:#fff}}
  .ph.bad .tag{{background:#c9302c}}
  .ph.ok .tag{{background:#1b6b45}}
  .ph img{{display:block;width:100%;aspect-ratio:4/3;object-fit:cover}}
  .empty{{width:100%;aspect-ratio:4/3;display:flex;align-items:center;justify-content:center;color:#64748b;font-size:12px}}
  .ph figcaption{{padding:5px 7px;font-size:11px;color:#334155;font-weight:600;word-break:break-word}}
  @media(min-width:780px){{.grid{{grid-template-columns:1fr 1fr}}}}
</style>
</head>
<body>
<div class="top">
  <h1>Bölüm C — Kapak Denetimi Önce / Sonra (Rastgele {len(samples)} Değişiklik)</h1>
  <p>Taranan: <b>{summary["total_audited"]}</b> · İlk kontrolde iyi: <b>{summary["ok_pass1"]}</b> · 2. kontrolde korunan: <b>{summary["kept_pass2"]}</b> · Sırası değişen: <b>{summary["reordered"]}</b> · İyi fotoğraf yok: <b>{summary["no_good"]}</b> · Ulaşılamayan: <b>{summary["cover_unreachable"]}</b></p>
</div>
<div class="grid">{body_html}</div>
</body>
</html>
"""


def _finalize_outputs(
    target_items: list[dict[str, Any]],
    done_map: dict[str, dict[str, Any]],
    out_dir: str,
    b_ek_dir: str = "",
    is_trial: bool = False,
) -> dict[str, Any]:
    os.makedirs(out_dir, exist_ok=True)
    counts: collections.Counter[str] = collections.Counter()
    reordered: list[dict[str, Any]] = []
    no_good_rows: list[dict[str, Any]] = []

    for h in target_items:
        rec = done_map[h["slug"]]
        st = rec["status"]
        counts[st] += 1
        if st == "reordered" and h["slug"] not in EXCLUDED_SQL_SLUGS:
            reordered.append(rec)
        elif st in ("no_good", "cover_unreachable"):
            no_good_rows.append(rec)

    sql_lines = [
        f"-- Section C Cover Reorder SQL ({'TRIAL' if is_trial else 'TEST D1 ONLY'})",
        f"-- Generated: {_utc_now_iso()}",
        f"-- Reordered hotels: {len(reordered)} (ZERO photos deleted; only 4th-field rank updated + kapak='')",
    ]
    for rec in sorted(reordered, key=lambda x: x["slug"]):
        sql_lines.append(_build_reorder_sql_stmt(rec))
    sql_text = "\n".join(sql_lines) + "\n"

    dry = _dry_run_c_sqlite(sql_text, reordered)
    if dry["errors"]:
        print(f"FATAL: Section C SQLite dry-run failed: {dry['errors'][:10]}", file=sys.stderr, flush=True)
        sys.exit(1)

    with open(os.path.join(out_dir, "gemini_2026-12-20_c_covers.sql"), "w", encoding="utf-8") as f:
        f.write(sql_text)

    with open(os.path.join(out_dir, "gemini_2026-12-20_c_no_good.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slug", "name", "city", "country_code", "status", "cover_url", "cover_category", "cover_reason", "slot_count"])
        for rec in sorted(no_good_rows, key=lambda x: x["slug"]):
            w.writerow([
                rec["slug"],
                rec.get("name", ""),
                rec.get("city", ""),
                rec.get("country", ""),
                rec["status"],
                rec.get("old_url", ""),
                rec.get("old_cat", ""),
                rec.get("old_reason", ""),
                rec.get("slot_count", 0),
            ])

    b_ek_summary: dict[str, Any] = {}
    if b_ek_dir and os.path.isdir(b_ek_dir):
        for fn in ("gemini_2026-12-20_b_ek.sql", "b_ek_report.json"):
            src = os.path.join(b_ek_dir, fn)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(out_dir, fn))
        rep_p = os.path.join(b_ek_dir, "b_ek_report.json")
        if os.path.exists(rep_p):
            try:
                with open(rep_p, encoding="utf-8") as f:
                    b_ek_summary = json.load(f)
            except Exception:
                b_ek_summary = {}

    summary = {
        "status": "done",
        "is_trial": is_trial,
        "generated_at": _utc_now_iso(),
        "total_audited": len(target_items),
        "ok_pass1": counts["ok"],
        "kept_pass2": counts["kept_on_second_check"],
        "reordered": len(reordered),
        "no_good": counts["no_good"],
        "cover_unreachable": counts["cover_unreachable"],
        "sqlite_dry_run": dry,
        "b_ek_updated_hotels": b_ek_summary.get("total_updated_hotels", 0),
    }
    _write_json(os.path.join(out_dir, "c_summary.json"), summary)

    rng = random.Random(20261220)
    sample50 = list(reordered)
    rng.shuffle(sample50)
    sample50 = sample50[:50]
    with open(os.path.join(out_dir, "gemini_2026-12-20_c_kontrol50.html"), "w", encoding="utf-8") as f:
        f.write(_render_c_kontrol50_html(sample50, summary))

    durum_line = (
        f"- **{datetime.datetime.now(datetime.timezone.utc).strftime('%d %b %H:%M UTC')} (Otomatik C):** "
        f"**Bölüm C kapak denetimi tamamlandı** ({'DENEME' if is_trial else 'TAM KOŞU'}). "
        f"Taranan: `{summary['total_audited']}` · 1. kontrolde iyi: `{summary['ok_pass1']}` · "
        f"2. kontrolde korunan: `{summary['kept_pass2']}` · Kapağı yeniden sıralanan (fotoğraf silinmedi, `kapak=''`): `{summary['reordered']}` · "
        f"İyi fotoğrafı bulunamayan: `{summary['no_good']}` · Kapağına ulaşılamayan: `{summary['cover_unreachable']}` · "
        f"B-ek güncellenen otel: `{summary['b_ek_updated_hotels']}` · "
        f"SQLite testi: `0` hata (`{dry['verified_rows']}` satır). "
        f"Dosyalar: `gemini_2026-12-20_c_covers.sql`, `gemini_2026-12-20_c_no_good.csv`, "
        f"`gemini_2026-12-20_c_kontrol50.html`, `gemini_2026-12-20_b_ek.sql` (YALNIZ TEST D1; canlıya dokunulmadı).\n"
    )
    with open(os.path.join(out_dir, "gemini_2026-12-20_c_durum_satiri.md"), "w", encoding="utf-8") as f:
        f.write(durum_line)

    return summary


def _get_hotel_slots(h: dict[str, Any], base_url: str) -> list[tuple[int, str, str]]:
    """Return [(oi, url, px)] in worker.js bestImgs order."""
    if h.get("source") == "b_overlay" and h.get("imgs"):
        ranked = best_imgs(h["imgs"])
        return [(int(oi), str(el[0]), "") for el, oi in ranked]
    base = base_url.rstrip("/")
    try:
        page_html = _fetch_site_text(f"{base}/hotel/{urllib.parse.quote(h['slug'])}", timeout=(8.0, 15.0), retries=2)
        raw_slots = _extract_gal_from_hotel_html(page_html)
        out: list[tuple[int, str, str]] = []
        for idx, s in enumerate(raw_slots[:5]):
            oi = _parse_oi_from_px(s.get("px", ""), idx)
            out.append((oi, s["url"], s.get("px", "")))
        return out
    except Exception:
        return []


def _load_progress(path: str) -> dict[str, dict[str, Any]]:
    done: dict[str, dict[str, Any]] = {}
    if not path or not os.path.exists(path):
        return done
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                sl = rec.get("slug")
                if sl and rec.get("status"):
                    done[sl] = rec
            except Exception:
                continue
    return done


def _append_progress(path: str, recs: list[dict[str, Any]]) -> None:
    if not path or not recs:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        f.flush()


def cmd_run(args: argparse.Namespace) -> None:
    t0 = time.time()
    base = args.base_url.rstrip("/")
    os.makedirs(args.out_dir, exist_ok=True)
    status_path = os.path.join(args.out_dir, "status.json")

    with gzip.open(args.manifest, "rt", encoding="utf-8") as f:
        manifest = json.load(f)
    all_items: list[dict[str, Any]] = manifest.get("items") or []

    is_trial = bool(args.trial_size and args.trial_size > 0)
    if is_trial:
        rng = random.Random(20261220)
        target_items = rng.sample(all_items, min(args.trial_size, len(all_items)))
    else:
        target_items = all_items

    done_map = _load_progress(args.progress)
    pending = [h for h in target_items if h["slug"] not in done_map]
    print(f"[c-run] total={len(target_items)} done={len(target_items) - len(pending)} pending={len(pending)} trial={is_trial}", flush=True)

    def _save_status(st: str, extra: dict[str, Any] | None = None) -> None:
        counts = collections.Counter(done_map[h["slug"]]["status"] for h in target_items if h["slug"] in done_map)
        obj = {
            "status": st,
            "is_trial": is_trial,
            "updated_at": _utc_now_iso(),
            "total": len(target_items),
            "done": sum(counts.values()),
            "remaining": len(target_items) - sum(counts.values()),
            "counts": dict(counts),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        if extra:
            obj.update(extra)
        _write_json(status_path, obj)

    if not pending:
        summary = _finalize_outputs(target_items, done_map, args.out_dir, b_ek_dir=args.b_ek_dir, is_trial=is_trial)
        _save_status("done", {"reordered": summary["reordered"]})
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    try:
        model_pool, pst = _probe_gemini_models_strict(api_key)
    except ApiFatalError as ex:
        print(f"FATAL: {ex}", file=sys.stderr, flush=True)
        _save_status("api_error", {"error": str(ex)[:200]})
        sys.exit(1)

    if pst == "daily_quota":
        _save_status("quota_wait")
        print("[c-run] Exiting cleanly with status=quota_wait (cron will resume tomorrow).", flush=True)
        return

    client = GeminiPoolClient(api_key, model_pool, call_gap=2.5)
    budget_sec = max(1.0, float(args.max_minutes)) * 60.0

    def _dl_cover(h: dict[str, Any]) -> dict[str, Any]:
        dl = _download_slot_with_proxy(h["img"], h.get("px", ""), base)
        if dl["err"] or not dl["raw"]:
            return {"hotel": h, "ok": False, "err": dl["err"]}
        px = inspect_pixels(dl["raw"])
        try:
            tb64 = _make_thumb_b64(dl["raw"], 384, 76)
            fb64 = _make_thumb_b64(dl["raw"], 768, 82)
        except Exception as ex:
            return {"hotel": h, "ok": False, "err": f"decode_err:{str(ex)[:40]}"}
        return {
            "hotel": h,
            "ok": True,
            "slug": h["slug"],
            "hotel_name": h.get("name", ""),
            "city": h.get("city", ""),
            "country_code": h.get("country", ""),
            "w": int(px["width"]),
            "h": int(px["height"]),
            "sha256": px["sha256"],
            "thumb_b64": tb64,
            "full_b64": fb64,
            "hard_bad": bool(px["hard_bad"]),
            "via": dl["via"],
        }

    def _audit_chunk(chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Run Pass 1 (3x3 grid), Pass 2 (single check), and slot reordering. May raise DailyQuotaError / ApiFatalError."""
        grid_bytes = _build_grid_3x3(chunk)
        b64 = base64.b64encode(grid_bytes).decode("ascii")
        lines = [f"[{j+1}] hotel={it['hotel_name']} ({it['city']}, {it['country_code']})" for j, it in enumerate(chunk)]
        parts = [
            {"text": f"Audit cells 1 to {len(chunk)} strictly:\n" + "\n".join(lines)},
            {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
        ]
        res, model_used = client.call_json(B4_SYS_PROMPT, parts, B4_VISION_SCHEMA)
        if not isinstance(res, list):
            raise ApiFatalError(f"Expected JSON array from 3x3 grid, got {type(res).__name__}")
        by_cell = {int(r.get("cell", 0)): r for r in res if isinstance(r, dict)}

        completed: list[dict[str, Any]] = []
        for j, it in enumerate(chunk):
            h = it["hotel"]
            sl = h["slug"]
            old_oi = int(h.get("oi", 0))
            vr1 = by_cell.get(j + 1)
            if not vr1:
                p1_v, p1_cat, p1_rsn = "unsure", "irrelevant", "missing_in_vision_reply"
            else:
                p1_v = str(vr1.get("verdict") or "unsure")
                p1_cat = str(vr1.get("category") or "irrelevant")
                p1_rsn = str(vr1.get("reason") or "")[:120]

            if p1_v == "keep" and p1_cat in GOOD_VISION_CATS and not it["hard_bad"]:
                completed.append({
                    "slug": sl,
                    "status": "ok",
                    "old_oi": old_oi,
                    "old_url": h["img"],
                    "cat": p1_cat,
                    "reason": p1_rsn,
                    "model": model_used,
                })
                continue

            # Pass 2: ask single image again
            p2_prompt = (
                f"Audit this single cover photo for hotel={it['hotel_name']} "
                f"({it['city']}, {it['country_code']}). Is it a clean, authentic hotel photo?"
            )
            p2_parts = [
                {"text": p2_prompt},
                {"inlineData": {"mimeType": "image/jpeg", "data": it["full_b64"]}},
            ]
            vr2, model2 = client.call_json(C_SINGLE_SYS_PROMPT, p2_parts, C_SINGLE_SCHEMA)
            if not isinstance(vr2, dict):
                raise ApiFatalError(f"Expected JSON object from single check, got {type(vr2).__name__}")
            p2_v = str(vr2.get("verdict") or "unsure")
            p2_cat = str(vr2.get("category") or "irrelevant")
            p2_rsn = str(vr2.get("reason") or "")[:120]

            if p2_v == "keep" and p2_cat in GOOD_VISION_CATS and not it["hard_bad"]:
                completed.append({
                    "slug": sl,
                    "status": "kept_on_second_check",
                    "old_oi": old_oi,
                    "old_url": h["img"],
                    "p1_cat": p1_cat,
                    "p2_cat": p2_cat,
                    "reason": p2_rsn,
                    "model": model2,
                })
                continue

            # BOTH BAD -> inspect subsequent gallery photos in bestImgs order
            slots = _get_hotel_slots(h, base)
            sorted_ois = [s[0] for s in slots] if slots else [old_oi]
            checked_bad_ois: list[int] = [old_oi]
            chosen: dict[str, Any] | None = None
            small_good_fallback: dict[str, Any] | None = None
            any_ge600_seen = False

            for s_oi, s_url, s_px in slots:
                if s_oi == old_oi:
                    continue
                sdl = _download_slot_with_proxy(s_url, s_px, base)
                if sdl["err"] or not sdl["raw"]:
                    checked_bad_ois.append(s_oi)
                    continue
                spx = inspect_pixels(sdl["raw"])
                if spx["hard_bad"] or spx["width"] < 200:
                    checked_bad_ois.append(s_oi)
                    continue
                if spx["width"] >= 600:
                    any_ge600_seen = True
                try:
                    s_fb64 = _make_thumb_b64(sdl["raw"], 768, 82)
                    s_tb64 = _make_thumb_b64(sdl["raw"], 384, 76)
                except Exception:
                    checked_bad_ois.append(s_oi)
                    continue
                s_parts = [
                    {"text": f"Audit this alternative photo for hotel={it['hotel_name']} ({it['city']}, {it['country_code']})."},
                    {"inlineData": {"mimeType": "image/jpeg", "data": s_fb64}},
                ]
                svr, _ = client.call_json(C_SINGLE_SYS_PROMPT, s_parts, C_SINGLE_SCHEMA)
                if not isinstance(svr, dict):
                    raise ApiFatalError(f"Expected JSON object from alt-slot check, got {type(svr).__name__}")
                sv = str(svr.get("verdict") or "unsure")
                sc = str(svr.get("category") or "irrelevant")
                sr = str(svr.get("reason") or "")[:120]
                if sv == "keep" and sc in GOOD_VISION_CATS:
                    cand_info = {
                        "new_oi": s_oi,
                        "new_url": s_url,
                        "new_cat": sc,
                        "new_reason": sr,
                        "new_w": int(spx["width"]),
                        "new_h": int(spx["height"]),
                        "new_thumb_b64": s_tb64,
                    }
                    if spx["width"] >= 600:
                        chosen = cand_info
                        break
                    if small_good_fallback is None:
                        small_good_fallback = cand_info
                else:
                    checked_bad_ois.append(s_oi)

            if chosen is None and small_good_fallback is not None and not any_ge600_seen:
                chosen = small_good_fallback

            if chosen is not None:
                completed.append({
                    "slug": sl,
                    "name": it["hotel_name"],
                    "city": it["city"],
                    "country": it["country_code"],
                    "status": "reordered",
                    "old_oi": old_oi,
                    "old_url": h["img"],
                    "old_cat": p2_cat,
                    "old_reason": p2_rsn,
                    "old_thumb_b64": it["thumb_b64"],
                    "sorted_ois": sorted_ois,
                    "checked_bad_ois": checked_bad_ois,
                    **chosen,
                })
            else:
                completed.append({
                    "slug": sl,
                    "name": it["hotel_name"],
                    "city": it["city"],
                    "country": it["country_code"],
                    "status": "no_good",
                    "old_oi": old_oi,
                    "old_url": h["img"],
                    "old_cat": p2_cat,
                    "old_reason": p2_rsn,
                    "slot_count": len(slots),
                })

        return completed

    carry: list[dict[str, Any]] = []
    batch_num = 0
    try:
        for start in range(0, len(pending), 9):
            if (time.time() - t0) >= budget_sec:
                print(f"[c-run] Wall-clock budget ({args.max_minutes}m) reached; exiting cleanly.", flush=True)
                _save_status("time_budget")
                return
            sub = pending[start : start + 9]
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                dl_results = list(ex.map(_dl_cover, sub))
            unreach_recs: list[dict[str, Any]] = []
            for dr in dl_results:
                if not dr["ok"]:
                    h = dr["hotel"]
                    unreach_recs.append({
                        "slug": h["slug"],
                        "name": h.get("name", ""),
                        "city": h.get("city", ""),
                        "country": h.get("country", ""),
                        "status": "cover_unreachable",
                        "old_oi": int(h.get("oi", 0)),
                        "old_url": h["img"],
                        "old_cat": "unreachable",
                        "old_reason": str(dr["err"])[:100],
                        "slot_count": 0,
                    })
                else:
                    carry.append(dr)

            if unreach_recs:
                _append_progress(args.progress, unreach_recs)
                for r in unreach_recs:
                    done_map[r["slug"]] = r

            while len(carry) >= 9:
                if (time.time() - t0) >= budget_sec:
                    print(f"[c-run] Wall-clock budget ({args.max_minutes}m) reached; exiting cleanly.", flush=True)
                    _save_status("time_budget")
                    return
                chunk = carry[:9]
                carry = carry[9:]
                batch_num += 1
                recs = _audit_chunk(chunk)
                _append_progress(args.progress, recs)
                for r in recs:
                    done_map[r["slug"]] = r
                if batch_num % 10 == 0 or is_trial:
                    print(f"[c-run] batch={batch_num} done={len(done_map)}/{len(target_items)} elapsed={time.time()-t0:.1f}s", flush=True)

        # Flush final <9 remainder
        if carry:
            if (time.time() - t0) >= budget_sec:
                print(f"[c-run] Wall-clock budget reached before final chunk; exiting cleanly.", flush=True)
                _save_status("time_budget")
                return
            recs = _audit_chunk(carry)
            _append_progress(args.progress, recs)
            for r in recs:
                done_map[r["slug"]] = r

    except DailyQuotaError as ex:
        print(f"[c-run] Daily quota hit ({ex}); progress saved, exiting cleanly for tomorrow's cron.", flush=True)
        _save_status("quota_wait")
        return
    except ApiFatalError as ex:
        print(f"FATAL: {ex}", file=sys.stderr, flush=True)
        _save_status("api_error", {"error": str(ex)[:200]})
        sys.exit(1)

    remaining = sum(1 for h in target_items if h["slug"] not in done_map)
    if remaining == 0:
        summary = _finalize_outputs(target_items, done_map, args.out_dir, b_ek_dir=args.b_ek_dir, is_trial=is_trial)
        _save_status("done", {"reordered": summary["reordered"]})
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    else:
        _save_status("partial")
        print(f"[c-run] Partial completion remaining={remaining}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)

    pb = sp.add_parser("b-ek")
    pb.add_argument("--overlay", required=True)
    pb.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    pb.add_argument("--out-dir", required=True)
    pb.add_argument("--skip-vision", action="store_true")

    pm = sp.add_parser("build-manifest")
    pm.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    pm.add_argument("--overlay", required=True)
    pm.add_argument("--b-ek-overrides", default="")
    pm.add_argument("--out", required=True)

    pr = sp.add_parser("run")
    pr.add_argument("--manifest", required=True)
    pr.add_argument("--progress", required=True)
    pr.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    pr.add_argument("--out-dir", required=True)
    pr.add_argument("--b-ek-dir", default="")
    pr.add_argument("--max-minutes", type=float, default=150.0)
    pr.add_argument("--trial-size", type=int, default=0)

    args = ap.parse_args()
    {
        "b-ek": cmd_b_ek,
        "build-manifest": cmd_build_manifest,
        "run": cmd_run,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
