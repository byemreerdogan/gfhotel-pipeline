"""Stage 5 photo audit module (E1-E8): deterministic checks + resumable Gemini Vision cover audit.

- Deterministic mode (`--deterministic`, ZERO API calls):
  * Preserves all already-audited `c_covers` rows (checks.photos != 'pending').
  * Marks hotels with empty galleries as `hide` (`e_no_photo`).
  * Filters logos/icons/QR/placeholders/OTA-hosted URLs and detects cross-hotel duplicate URLs (E2/E3).
- Vision mode (`--vision`, free-tier Gemini):
  * Reuses `pipeline/c_cover_audit.py` GeminiPoolClient + prompts on remaining `pending` cover URLs.
  * Exits cleanly with rc=0 `quota_wait` on daily quota exhaustion.
"""
from __future__ import annotations

import argparse
import base64
import collections
import io
import json
import os
import re
import sys
import time
from typing import Any

import requests

from gfcore.master import _now_iso, connect_master

BAD_PHOTO_URL_RE = re.compile(
    r"(?:^|[/_\-.?=&])(?:logo|logos|icon|icons|favicon|sprite|sprites|staticmap|gmap|marker|"
    r"avatar|badge|badges|flag|flags|payment|award|awards|placeholder|blank|pixel|tracking|tracker|"
    r"spinner|loader|banner[-_]?ad|qr|qrcode|floorplan|1x1|spacer)(?:$|[/_\-.?=&0-9])|"
    r"(?:staticmap|favicon|sprite|placeholder|tripadvisor|booking\.com|bstatic\.com|expediacdn|maps\.googleapis\.com)",
    re.I,
)
UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"


def backfill_photos_from_raw(conn: Any) -> int:
    """Populate `photos` from `hotels.raw_img_json` (live D1 [[url, w, h, rank?], ...] format)."""
    inserted = 0
    rows = conn.execute(
        "SELECT id, raw_img_json FROM hotels WHERE raw_img_json IS NOT NULL AND raw_img_json NOT IN ('', '[]', 'null')"
    ).fetchall()
    for r in rows:
        hid = str(r["id"])
        try:
            imgs = json.loads(r["raw_img_json"])
        except Exception:
            continue
        if not isinstance(imgs, list):
            continue
        for idx, entry in enumerate(imgs):
            u = ""
            w_val = None
            h_val = None
            rank_val = idx
            if isinstance(entry, str):
                u = entry
            elif isinstance(entry, dict):
                u = str(entry.get("url") or entry.get("u") or "")
                w_val = entry.get("w") or entry.get("width")
                h_val = entry.get("h") or entry.get("height")
            elif isinstance(entry, list) and entry and isinstance(entry[0], str):
                u = entry[0]
                if len(entry) >= 2 and isinstance(entry[1], (int, float)) and not isinstance(entry[1], bool):
                    w_val = int(entry[1])
                if len(entry) >= 3 and isinstance(entry[2], (int, float)) and not isinstance(entry[2], bool):
                    h_val = int(entry[2])
                if len(entry) >= 4 and isinstance(entry[3], (int, float)) and not isinstance(entry[3], bool):
                    rank_val = int(entry[3])
            if u and u.strip():
                cur = conn.execute(
                    """INSERT OR IGNORE INTO photos(hotel_id, url, width, height, status, cover_rank, checked_at)
                       VALUES(?,?,?,?, 'pending', ?, NULL)""",
                    (hid, u.strip(), w_val, h_val, rank_val),
                )
                inserted += cur.rowcount
    return inserted


def run_deterministic_photo_checks(master_path: str, *, run_id: str = "") -> dict[str, Any]:
    """Run deterministic URL/OTA/duplicate checks WITHOUT touching already-audited c_covers rows."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    url_hotels: dict[str, set[str]] = collections.defaultdict(set)
    try:
        backfilled = backfill_photos_from_raw(conn)
        if backfilled:
            counts["backfilled_from_raw"] = backfilled
        for r in conn.execute("SELECT hotel_id, url FROM photos WHERE status != 'hide'"):
            u = str(r["url"] or "").strip()
            if u:
                url_hotels[u].add(str(r["hotel_id"]))
        dup_urls = {u for u, hs in url_hotels.items() if len(hs) > 1}

        hotels = conn.execute("SELECT id, has_img FROM hotels ORDER BY id").fetchall()
        for h in hotels:
            hid = str(h["id"])
            cur = conn.execute(
                "SELECT status, rule_no FROM checks WHERE hotel_id=? AND field='photos'", (hid,)
            ).fetchone()
            # Preserve existing c_cover_audit or prior vision verdicts (3,274+ already done!)
            if cur and cur["status"] in ("ok", "hide", "blocked") and cur["rule_no"] in ("c_cover_audit", "e_vision"):
                counts[f"kept_{cur['status']}"] += 1
                continue

            prows = conn.execute(
                "SELECT id, url, status, cover_rank FROM photos WHERE hotel_id=? ORDER BY cover_rank ASC, id ASC",
                (hid,),
            ).fetchall()
            if not prows:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'hide', 'e_no_photo', 'empty_gallery', ?)""",
                    (hid, now),
                )
                counts["hide_no_photo"] += 1
                continue

            good_candidates = 0
            bad_hidden = 0
            dup_flagged = 0
            for pr in prows:
                u = str(pr["url"] or "").strip()
                if not u or not re.match(r"^https?://", u, re.I) or BAD_PHOTO_URL_RE.search(u):
                    conn.execute("UPDATE photos SET status='hide', photo_class='bad_url', checked_at=? WHERE id=?", (now, pr["id"]))
                    bad_hidden += 1
                elif u in dup_urls:
                    conn.execute("UPDATE photos SET photo_class='dup_url', checked_at=? WHERE id=?", (now, pr["id"]))
                    dup_flagged += 1
                    good_candidates += 1
                else:
                    good_candidates += 1

            if good_candidates == 0:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'hide', 'e_bad_urls_only', ?, ?)""",
                    (hid, f"bad={bad_hidden}", now),
                )
                counts["hide_bad_urls"] += 1
            else:
                # Remains pending until Vision verifies the actual pixels (unless already audited above)
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'pending', 'e_det_ready', ?, NULL)""",
                    (hid, f"cand={good_candidates};bad={bad_hidden};dup={dup_flagged}"),
                )
                counts["pending_vision"] += 1

        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'photos_deterministic', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(hotels), len(hotels), json.dumps(dict(counts))),
            )
        conn.commit()
        return {"total": len(hotels), **dict(counts)}
    finally:
        conn.close()


def run_vision_pending(
    master_path: str,
    *,
    api_key: str = "",
    max_minutes: float = 45.0,
    max_hotels: int = 400,
    run_id: str = "",
) -> dict[str, Any]:
    """Resumable free-tier Gemini Vision cover audit reusing pipeline/c_cover_audit.py."""
    t0 = time.monotonic()
    conn = connect_master(master_path)
    started = _now_iso()
    try:
        rows = conn.execute(
            """SELECT h.id, h.name, h.city, h.country_code FROM hotels h
               JOIN checks c ON c.hotel_id=h.id AND c.field='photos'
               WHERE c.status='pending' AND h.state='published'
               ORDER BY h.id LIMIT ?""",
            (max_hotels,),
        ).fetchall()
        if not rows:
            return {"status": "done", "checked": 0, "remaining": 0}
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY missing")

        # Lazy import legacy working helpers (§5)
        import importlib
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline"))
        cc_mod = importlib.import_module("c_cover_audit")
        pv_mod = importlib.import_module("photo_vision")
        models, pst = cc_mod._probe_gemini_models_strict(api_key)
        if pst == "daily_quota":
            return {"status": "quota_wait", "checked": 0, "remaining": len(rows)}

        client = cc_mod.GeminiPoolClient(api_key, models)
        sess = requests.Session()
        sess.headers.update({"User-Agent": UA})
        counts: collections.Counter[str] = collections.Counter()
        status = "done"

        for h in rows:
            if (time.monotonic() - t0) >= max_minutes * 60.0:
                status = "time_budget"
                break
            hid = str(h["id"])
            cands = conn.execute(
                "SELECT id, url FROM photos WHERE hotel_id=? AND status!='hide' ORDER BY cover_rank ASC, id ASC LIMIT 3",
                (hid,),
            ).fetchall()
            if not cands:
                conn.execute(
                    "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'hide', 'e_vision', 'no_cand', ?)",
                    (hid, _now_iso()),
                )
                counts["hide"] += 1
                continue

            verdict_st = "blocked"
            detail = "unreachable"
            for cr in cands:
                try:
                    r = sess.get(str(cr["url"]), timeout=15)
                    if r.status_code != 200 or not r.content:
                        continue
                    px = pv_mod.inspect_pixels(r.content)
                    if px.get("hard_bad") or int(px.get("width") or 0) < 200:
                        conn.execute("UPDATE photos SET status='hide', width=?, height=?, photo_class='pixel_bad', checked_at=? WHERE id=?", (px.get("width"), px.get("height"), _now_iso(), cr["id"]))
                        continue
                    b64 = pv_mod._make_thumb_b64(r.content, 768, 82)
                    parts = [
                        {"text": f"Audit this cover photo for hotel={h['name']} ({h['city']}, {h['country_code']})."},
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
                    ]
                    vr, _ = client.call_json(cc_mod.C_SINGLE_SYS_PROMPT, parts, cc_mod.C_SINGLE_SCHEMA)
                    v = str(vr.get("verdict") or "unsure")
                    cat = str(vr.get("category") or "irrelevant")
                    if v == "keep" and cat in cc_mod.GOOD_VISION_CATS:
                        conn.execute("UPDATE photos SET status='ok', width=?, height=?, photo_class=?, checked_at=? WHERE id=?", (px.get("width"), px.get("height"), cat, _now_iso(), cr["id"]))
                        verdict_st, detail = "ok", cat
                        break
                    conn.execute("UPDATE photos SET status='hide', width=?, height=?, photo_class=?, checked_at=? WHERE id=?", (px.get("width"), px.get("height"), cat, _now_iso(), cr["id"]))
                    verdict_st, detail = "hide", f"bad:{cat}"
                except cc_mod.DailyQuotaError:
                    status = "quota_wait"
                    break
                except cc_mod.ApiFatalError:
                    raise
                except Exception:
                    continue
            if status == "quota_wait":
                break
            conn.execute(
                "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', ?, 'e_vision', ?, ?)",
                (hid, verdict_st, detail, _now_iso()),
            )
            counts[verdict_st] += 1
            if sum(counts.values()) % 20 == 0:
                conn.commit()

        conn.commit()
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'photos_vision', ?, ?, ?, ?, ?, ?)""",
                (run_id, started, _now_iso(), len(rows), sum(counts.values()), status, json.dumps(dict(counts))),
            )
            conn.commit()
        rem = int(conn.execute("SELECT COUNT(*) FROM checks WHERE field='photos' AND status='pending'").fetchone()[0])
        return {"status": status, "checked": sum(counts.values()), "counts": dict(counts), "remaining_pending": rem}
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.photos")
    ap.add_argument("--master", required=True)
    ap.add_argument("--deterministic", action="store_true")
    ap.add_argument("--vision", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=45.0)
    ap.add_argument("--max-hotels", type=int, default=400)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    out: dict[str, Any] = {}
    if args.deterministic:
        out["deterministic"] = run_deterministic_photo_checks(args.master, run_id=f"{args.run_id}-det" if args.run_id else "")
    if args.vision:
        out["vision"] = run_vision_pending(
            args.master,
            api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            max_minutes=args.max_minutes,
            max_hotels=args.max_hotels,
            run_id=f"{args.run_id}-vis" if args.run_id else "",
        )
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    _cli()
