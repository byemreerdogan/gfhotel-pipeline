"""Stage 5 photo audit module (E1-E8, G10 dirty bit, G11 raw metadata, G13 3x3 contact sheet).

- Deterministic mode (`--deterministic`, ZERO API calls):
  * Backfills `width`, `height`, `raw_fmt`, `orig_idx`, `raw_rank` from `hotels.raw_img_json`
    via `ON CONFLICT DO UPDATE` so pre-audited `c_cover_audit` rows keep their status/rank while
    gaining exact dimensions & raw tuple metadata for G11 serialization.
  * E3 `dup_url` cover ban: ANY photo URL shared across 2+ distinct hotels is marked
    `status='hide', photo_class='dup_url'` (never chosen as cover!) and sets `DIRTY_IMG`.
  * Marks logos/icons/QR/placeholders/OTA-hosted URLs as `status='hide'` and sets `DIRTY_IMG`.
- Vision mode (`--vision`, free-tier Gemini):
  * G13 evidence-first gate: skips Vision with 0 API calls while `checks.evidence` has `pending > 0`.
  * G13 3x3 contact sheet: reuses `pipeline/b_photos._build_grid_3x3`, `B4_SYS_PROMPT`, `B4_VISION_SCHEMA`,
    and `GOOD_VISION_CATS` to audit 9 covers per 1 Gemini request. Only suspicious covers get a Pass 2
    single-image confirmation (`C_SINGLE_SYS_PROMPT`/`C_SINGLE_SCHEMA`) and up to 4 non-`dup_url`
    fallback slot checks.
  * G9-style transient cooldown (2->5->10 min) so 5xx/RPM 429 never kills a model for the whole run.
  * Sets `DIRTY_IMG` whenever any photo is hidden or reordered; commits after every 3x3 batch of 9.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import importlib
import json
import os
import re
import sys
import threading
import time
from typing import Any

import requests

from gfcore.deepseek import DeepSeekVisionClient
from gfcore.master import DIRTY_IMG, _now_iso, connect_master

BAD_PHOTO_URL_RE = re.compile(
    r"(?:^|[/_\-.?=&])(?:logo|logos|icon|icons|favicon|sprite|sprites|staticmap|gmap|marker|"
    r"avatar|badge|badges|flag|flags|payment|award|awards|placeholder|blank|pixel|tracking|tracker|"
    r"spinner|loader|banner[-_]?ad|qr|qrcode|floorplan|1x1|spacer)(?:$|[/_\-.?=&0-9])|"
    r"(?:staticmap|favicon|sprite|placeholder|tripadvisor|booking\.com|bstatic\.com|expediacdn|maps\.googleapis\.com)",
    re.I,
)
# Verdicts already given by the vision model; the zero-cost pass must not undo them.
KEEP_RULES = ("c_cover_audit", "e_vision", "e_vision_3x3", "e5_own_site", "e5_wikimedia")
UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"


def _parse_img_entry(entry: Any, idx: int) -> tuple[str, int | None, int | None, int, int | None, str] | None:
    u = ""
    w_val: int | None = None
    h_val: int | None = None
    rank_val = idx
    raw_rank: int | None = None
    raw_fmt = "list4"
    if isinstance(entry, str):
        u = entry
        raw_fmt = "str"
    elif isinstance(entry, dict):
        u = str(entry.get("url") or entry.get("u") or "")
        w = entry.get("w") or entry.get("width")
        h = entry.get("h") or entry.get("height")
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            w_val = int(w)
        if isinstance(h, (int, float)) and not isinstance(h, bool):
            h_val = int(h)
        raw_fmt = "dict"
    elif isinstance(entry, list) and entry and isinstance(entry[0], str):
        u = entry[0]
        if len(entry) >= 2 and isinstance(entry[1], (int, float)) and not isinstance(entry[1], bool):
            w_val = int(entry[1])
        if len(entry) >= 3 and isinstance(entry[2], (int, float)) and not isinstance(entry[2], bool):
            h_val = int(entry[2])
        if len(entry) >= 4 and isinstance(entry[3], (int, float)) and not isinstance(entry[3], bool):
            rank_val = int(entry[3])
            raw_rank = int(entry[3])
            raw_fmt = "list4"
        elif len(entry) == 3:
            raw_fmt = "list3"
        elif len(entry) == 2:
            raw_fmt = "list2"
        else:
            raw_fmt = "list1"
    if not u or not u.strip():
        return None
    return (u.strip(), w_val, h_val, rank_val, raw_rank, raw_fmt)


def backfill_photos_from_raw(conn: Any) -> int:
    """Populate `photos` + raw tuple metadata from `hotels.raw_img_json` and remove orphan test-D1 rows."""
    touched = 0
    valid_keys: set[tuple[str, str]] = set()
    rows = conn.execute("SELECT id, raw_img_json FROM hotels").fetchall()
    for r in rows:
        hid = str(r["id"])
        raw = r["raw_img_json"]
        if not raw or raw in ("", "[]", "null"):
            continue
        try:
            imgs = json.loads(raw)
        except Exception:
            continue
        if not isinstance(imgs, list):
            continue
        for idx, entry in enumerate(imgs):
            parsed = _parse_img_entry(entry, idx)
            if not parsed:
                continue
            u, w_val, h_val, rank_val, raw_rank, raw_fmt = parsed
            valid_keys.add((hid, u))
            cur = conn.execute(
                """INSERT INTO photos(hotel_id, url, width, height, status, cover_rank, raw_fmt, orig_idx, raw_rank, checked_at)
                   VALUES(?,?,?,?, 'pending', ?, ?, ?, ?, NULL)
                   ON CONFLICT(hotel_id, url) DO UPDATE SET
                     width = COALESCE(photos.width, excluded.width),
                     height = COALESCE(photos.height, excluded.height),
                     raw_fmt = COALESCE(photos.raw_fmt, excluded.raw_fmt),
                     orig_idx = COALESCE(photos.orig_idx, excluded.orig_idx),
                     raw_rank = COALESCE(photos.raw_rank, excluded.raw_rank)""",
                (hid, u, w_val, h_val, rank_val, raw_fmt, idx, raw_rank),
            )
            touched += cur.rowcount

    # Clean orphan test-D1 overlay rows (source_page IS NULL and not in hotel's raw_img_json)
    orphan_ids: list[int] = []
    orphan_hotels: set[str] = set()
    for pr in conn.execute("SELECT id, hotel_id, url FROM photos WHERE source_page IS NULL"):
        key = (str(pr["hotel_id"]), str(pr["url"] or "").strip())
        if key not in valid_keys:
            orphan_ids.append(int(pr["id"]))
            orphan_hotels.add(key[0])
    if orphan_ids:
        for i in range(0, len(orphan_ids), 500):
            batch = orphan_ids[i : i + 500]
            ph = ",".join("?" for _ in batch)
            conn.execute(f"DELETE FROM photos WHERE id IN ({ph})", batch)
        for hid in orphan_hotels:
            conn.execute(
                """UPDATE checks SET status='pending', rule_no='c_cover_orphan_reset',
                          detail='orphan_removed', checked_at=NULL
                   WHERE hotel_id=? AND field='photos' AND rule_no='c_cover_audit'""",
                (hid,),
            )
    return touched


def run_deterministic_photo_checks(master_path: str, *, run_id: str = "") -> dict[str, Any]:
    """Run deterministic URL/OTA/E3-dup_url checks while preserving non-dup `c_cover_audit` verdicts."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    url_hotels: dict[str, set[str]] = collections.defaultdict(set)
    try:
        backfilled = backfill_photos_from_raw(conn)
        if backfilled:
            counts["backfilled_from_raw"] = backfilled

        for r in conn.execute("SELECT DISTINCT hotel_id, url FROM photos WHERE url IS NOT NULL AND url != ''"):
            u = str(r["url"]).strip()
            if u:
                url_hotels[u].add(str(r["hotel_id"]))
        dup_urls = {u for u, hs in url_hotels.items() if len(hs) > 1}
        counts["dup_url_distinct"] = len(dup_urls)

        hotels = conn.execute("SELECT id, has_img FROM hotels ORDER BY id").fetchall()
        for h in hotels:
            hid = str(h["id"])
            cur = conn.execute(
                "SELECT status, rule_no, detail FROM checks WHERE hotel_id=? AND field='photos'", (hid,)
            ).fetchone()
            prows = conn.execute(
                "SELECT id, url, status, photo_class, cover_rank FROM photos WHERE hotel_id=? ORDER BY COALESCE(cover_rank, 9999) ASC, id ASC",
                (hid,),
            ).fetchall()

            # E3: Ban `dup_url` photos from ever being chosen as cover (even on previously audited rows!)
            dup_hidden_here = 0
            bad_hidden_here = 0
            dirty_here = False
            remaining_non_hidden = 0
            remaining_unique_non_dup = 0
            cover_was_dup = False

            for idx, pr in enumerate(prows):
                u = str(pr["url"] or "").strip()
                if u in dup_urls:
                    if pr["status"] != "hide" or pr["photo_class"] != "dup_url":
                        conn.execute(
                            "UPDATE photos SET status='hide', photo_class='dup_url', checked_at=? WHERE id=?",
                            (now, pr["id"]),
                        )
                    if idx == 0 or int(pr["cover_rank"] or 999) == 0:
                        cover_was_dup = True
                    dup_hidden_here += 1
                    dirty_here = True
                elif not u or not re.match(r"^https?://", u, re.I) or BAD_PHOTO_URL_RE.search(u):
                    if cur and cur["status"] in ("ok", "hide", "blocked") and cur["rule_no"] in KEEP_RULES:
                        if pr["status"] == "hide":
                            dirty_here = True
                            bad_hidden_here += 1
                        else:
                            remaining_non_hidden += 1
                            remaining_unique_non_dup += 1
                    else:
                        conn.execute(
                            "UPDATE photos SET status='hide', photo_class='bad_url', checked_at=? WHERE id=?",
                            (now, pr["id"]),
                        )
                        bad_hidden_here += 1
                        dirty_here = True
                else:
                    if pr["status"] == "hide":
                        dirty_here = True
                    else:
                        remaining_non_hidden += 1
                        remaining_unique_non_dup += 1

            if dirty_here:
                conn.execute("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id=?", (DIRTY_IMG, hid))

            # Preserve existing audited verdict when cover was NOT a banned dup_url
            if cur and cur["status"] in ("ok", "hide", "blocked") and cur["rule_no"] in KEEP_RULES:
                if cur["detail"] in ("reordered", "no_good") or dup_hidden_here > 0:
                    conn.execute("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id=?", (DIRTY_IMG, hid))
                if dup_hidden_here > 0 and remaining_unique_non_dup == 0:
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'photos', 'hide', 'e3_dup_only', ?, ?)""",
                        (hid, f"dup={dup_hidden_here}", now),
                    )
                    counts["hide_dup_only"] += 1
                    continue
                if cover_was_dup and remaining_unique_non_dup > 0:
                    # Demoted previously-ok'd dup cover -> re-check remaining unique photos via Vision
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'photos', 'pending', 'e3_cover_replaced', ?, NULL)""",
                        (hid, f"cand={remaining_unique_non_dup};dup={dup_hidden_here}",),
                    )
                    counts["pending_vision"] += 1
                    continue
                counts[f"kept_{cur['status']}"] += 1
                continue

            if not prows:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'hide', 'e_no_photo', 'empty_gallery', ?)""",
                    (hid, now),
                )
                counts["hide_no_photo"] += 1
            elif remaining_unique_non_dup == 0 and dup_hidden_here > 0:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'hide', 'e3_dup_only', ?, ?)""",
                    (hid, f"dup={dup_hidden_here};bad={bad_hidden_here}", now),
                )
                counts["hide_dup_only"] += 1
            elif remaining_non_hidden == 0:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'hide', 'e_bad_urls_only', ?, ?)""",
                    (hid, f"bad={bad_hidden_here}", now),
                )
                counts["hide_bad_urls"] += 1
            else:
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'photos', 'pending', 'e_det_ready', ?, NULL)""",
                    (hid, f"cand={remaining_unique_non_dup};bad={bad_hidden_here};dup={dup_hidden_here}"),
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


class VisionPoolClient:
    """G9-style cooldown-aware wrapper around pipeline/c_cover_audit._gemini_call_strict."""

    def __init__(
        self,
        api_key: str,
        models: list[str],
        cc_mod: Any,
        *,
        call_gap: float = 4.3,
        cooldown_schedule: tuple[float, ...] = (120.0, 300.0, 600.0),
        clock: Any = time.monotonic,
        sleep_fn: Any = time.sleep,
    ) -> None:
        self.api_key = api_key
        self.models = list(models)
        self.cc_mod = cc_mod
        self.dead: set[str] = set()
        self.cooldown_until: dict[str, float] = {}
        self.strikes: dict[str, int] = {}
        self.call_gap = call_gap
        self.cooldown_schedule = cooldown_schedule
        self.clock = clock
        self.sleep_fn = sleep_fn
        self._next_slot: dict[str, float] = {}
        self._bad_json = 0
        self._lock = threading.Lock()

    def _pick(self) -> tuple[str | None, float | None]:
        """Reserve the earliest free slot of any live model: (model, wait) / (None, wait) / (None, None)."""
        with self._lock:
            eligible = [m for m in self.models if m not in self.dead]
            if not eligible:
                return None, None
            now = self.clock()
            ready = [m for m in eligible if self.cooldown_until.get(m, 0.0) <= now]
            if not ready:
                return None, min(max(0.0, self.cooldown_until.get(m, 0.0) - now) for m in eligible)
            model = min(ready, key=lambda m: max(now, self._next_slot.get(m, 0.0)))
            slot = max(now, self._next_slot.get(model, 0.0))
            self._next_slot[model] = slot + self.call_gap
            return model, slot - now

    def call_json(
        self,
        sys_txt: str,
        user_parts: list[dict[str, Any]],
        schema: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> tuple[Any, str]:
        bad_here = 0
        while True:
            model, wait_s = self._pick()
            if model is None:
                if wait_s is None:
                    raise self.cc_mod.DailyQuotaError("All Gemini Vision models exhausted daily quota")
                if deadline is not None and (self.clock() + wait_s) >= deadline:
                    raise TimeoutError("Vision cooldown exceeds deadline")
                if wait_s > 0:
                    self.sleep_fn(wait_s)
                continue

            if wait_s:
                self.sleep_fn(wait_s)
            if deadline is not None and self.clock() >= deadline:
                raise TimeoutError("Vision deadline")
            res, st = self.cc_mod._gemini_call_strict(model, self.api_key, sys_txt, user_parts, schema)
            if st == "ok" and isinstance(res, (list, dict)) and res:
                self.strikes[model] = 0
                self.cooldown_until.pop(model, None)
                return res, model
            if st.startswith("FATAL_HTTP_"):
                raise self.cc_mod.ApiFatalError(f"Vision fatal: {model}:{st}")
            if st == "DAILY_QUOTA" or st.startswith("HTTP_404"):
                self.dead.add(model)
                self.cooldown_until.pop(model, None)
                continue
            if st.startswith("TRANSIENT:"):
                k = self.strikes.get(model, 0) + 1
                self.strikes[model] = k
                delay = self.cooldown_schedule[min(k - 1, len(self.cooldown_schedule) - 1)]
                self.cooldown_until[model] = self.clock() + delay
                continue
            if st.startswith("BAD_JSON") or st == "ok":  # one garbled answer must not throw away the whole run
                self._bad_json += 1
                bad_here += 1
                if self._bad_json > 60:
                    raise self.cc_mod.ApiFatalError(f"Vision keeps answering garbage: {model}:{st}")
                if bad_here >= 3:
                    return [], model
                continue
            raise self.cc_mod.ApiFatalError(f"Vision failure: {model}:{st}")


def _download_cover_thumb(url: str, pv_mod: Any, bp_mod: Any) -> dict[str, Any]:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        if r.status_code != 200 or not r.content:
            return {"ok": False, "dead": r.status_code in (404, 410)}
        px = pv_mod.inspect_pixels(r.content)
        tb64 = bp_mod._make_thumb_b64(r.content, 384, 76)
        fb64 = bp_mod._make_thumb_b64(r.content, 768, 82)
        return {
            "ok": True,
            "w": int(px.get("width") or 0),
            "h": int(px.get("height") or 0),
            "hard_bad": bool(px.get("hard_bad")),
            "thumb_b64": tb64,
            "full_b64": fb64,
        }
    except requests.exceptions.ConnectionError as ex:
        low = str(ex).lower()
        return {"ok": False, "dead": "nameresolution" in low or "name or service" in low}
    except Exception:
        return {"ok": False, "dead": False}


def _first_alive_cover(it: dict[str, Any], pv_mod: Any, bp_mod: Any) -> dict[str, Any]:
    """E1: the cover must open. Photos that are gone (404/410/no such host) are reported in `dead`, the next one is tried."""
    dead: list[int] = []
    refused = 0
    for n, (pid, url) in enumerate(it["cands"]):
        dl = _download_cover_thumb(url, pv_mod, bp_mod)
        if dl["ok"]:
            return {**dl, "dead": dead, "at": n}
        if dl.get("dead"):
            dead.append(pid)
        else:
            refused += 1
            if refused >= 2:
                break
    return {"ok": False, "dead": dead, "at": 0}


OUTDOOR = ("exterior", "pool_garden")
SCENE_SYS = (
    "You check one outdoor photo from a hotel's website. Say what it mainly shows. "
    "hotel_property: any part of an accommodation or its grounds is visible, such as a building or house, entrance, courtyard, terrace, "
    "balcony, garden, pool, sun loungers, tent, cabin, private beach set-up or outdoor restaurant. A person in it does not matter. "
    "scenery: only nature or a view (beach, sea, mountains, park, road, sky, skiing, animals, flowers) with no part of an accommodation in it. "
    "landmark_or_city: a famous sight, church, theatre, monument, bridge, skyline or public street, not the hotel. "
    "drawing: an illustration, painting or computer drawing instead of a photo. "
    "verdict is keep for hotel_property and reject for the others. If a building in the picture could well be the hotel, answer hotel_property."
)
SCENE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["keep", "reject"]},
        "category": {"type": "STRING", "enum": ["hotel_property", "scenery", "landmark_or_city", "drawing"]},
    },
}


def shows_hotel(client: Any, it: dict[str, Any], cat: str, b64: str, deadline: float | None = None) -> bool:
    """DeepSeek calls a view or a city sight 'exterior' too easily: outdoor photos get one more question. Gemini does not need it."""
    if cat not in OUTDOOR or not getattr(client, "scene_check", False):
        return True
    parts = [
        {"text": f"Hotel: {it['name']} ({it['city']}, {it['country_code']})."},
        {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
    ]
    r, _ = client.call_json(SCENE_SYS, parts, SCENE_SCHEMA, deadline=deadline)
    return str(r.get("category") or "hotel_property") == "hotel_property"


def _judge_covers(
    grid_items: list[dict[str, Any]], client: Any, pv_mod: Any, bp_mod: Any, cc_mod: Any, deadline: float
) -> tuple[list[tuple[str, tuple[Any, ...]]], collections.Counter[str], int, str]:
    """One 3x3 sheet (runs in a worker thread): returns DB writes, counts, number of calls and a stop reason."""
    ops: list[tuple[str, tuple[Any, ...]]] = []
    cnt: collections.Counter[str] = collections.Counter()
    calls = 0
    try:
        grid_bytes = bp_mod._build_grid_3x3(grid_items)
        b64 = base64.b64encode(grid_bytes).decode("ascii")
        lines = [f"[{j+1}] hotel={it['name']} ({it['city']}, {it['country_code']})" for j, it in enumerate(grid_items)]
        parts = [
            {"text": f"Audit cells 1 to {len(grid_items)} strictly:\n" + "\n".join(lines)},
            {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
        ]
        res, _ = client.call_json(bp_mod.B4_SYS_PROMPT, parts, bp_mod.B4_VISION_SCHEMA, deadline=deadline)
        calls += 1
        if not isinstance(res, list) or not res:  # unreadable answer: these hotels stay pending for the next run
            return ops, cnt, calls, ""
        by_cell = {int(r.get("cell", 0)): r for r in res if isinstance(r, dict)}

        for j, it in enumerate(grid_items):
            hid = it["id"]
            cov_pid, _cov_url = it["cands"][0]
            vr1 = by_cell.get(j + 1) or {}
            p1_v = str(vr1.get("verdict") or "unsure")
            p1_cat = str(vr1.get("category") or "irrelevant")

            p1_ok = p1_v == "keep" and p1_cat in bp_mod.GOOD_VISION_CATS and not it["hard_bad"] and it["w"] >= 200
            scene_bad = p1_ok and not shows_hotel(client, it, p1_cat, it["full_b64"], deadline)
            if p1_ok and not scene_bad:
                ops.append((
                    "UPDATE photos SET status='ok', width=?, height=?, photo_class=?, cover_rank=0, checked_at=? WHERE id=?",
                    (it["w"], it["h"], p1_cat, _now_iso(), cov_pid),
                ))
                ops.append((
                    "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'ok', 'e_vision_3x3', ?, ?)",
                    (hid, p1_cat, _now_iso()),
                ))
                cnt["ok"] += 1
                continue

            # Pass 2: single-image confirmation ONLY for suspicious covers (G13)
            p2_parts = [
                {"text": f"Audit this single cover photo for hotel={it['name']} ({it['city']}, {it['country_code']})."},
                {"inlineData": {"mimeType": "image/jpeg", "data": it["full_b64"]}},
            ]
            if scene_bad:
                vr2 = {"verdict": "reject", "category": "irrelevant"}
            else:
                vr2, _ = client.call_json(cc_mod.C_SINGLE_SYS_PROMPT, p2_parts, cc_mod.C_SINGLE_SCHEMA, deadline=deadline)
                calls += 1
            p2_v = str(vr2.get("verdict") or "unsure") if isinstance(vr2, dict) else "unsure"
            p2_cat = str(vr2.get("category") or "irrelevant") if isinstance(vr2, dict) else "irrelevant"

            p2_ok = p2_v == "keep" and p2_cat in bp_mod.GOOD_VISION_CATS and not it["hard_bad"] and it["w"] >= 200
            if p2_ok and shows_hotel(client, it, p2_cat, it["full_b64"], deadline):
                ops.append((
                    "UPDATE photos SET status='ok', width=?, height=?, photo_class=?, cover_rank=0, checked_at=? WHERE id=?",
                    (it["w"], it["h"], p2_cat, _now_iso(), cov_pid),
                ))
                ops.append((
                    "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'ok', 'e_vision_3x3', ?, ?)",
                    (hid, f"kept_p2:{p2_cat}", _now_iso()),
                ))
                cnt["ok"] += 1
                continue

            # Both failed -> hide bad cover (DIRTY_IMG) and check up to 4 non-dup fallbacks
            ops.append((
                "UPDATE photos SET status='hide', width=?, height=?, photo_class=?, checked_at=? WHERE id=?",
                (it["w"], it["h"], p2_cat, _now_iso(), cov_pid),
            ))
            ops.append(("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id=?", (DIRTY_IMG, hid)))

            promoted = False
            for fb_pid, fb_url in it["cands"][1:5]:
                fdl = _download_cover_thumb(fb_url, pv_mod, bp_mod)
                if not fdl["ok"] or fdl["hard_bad"] or fdl["w"] < 200:
                    ops.append((
                        "UPDATE photos SET status='hide', photo_class='pixel_bad', checked_at=? WHERE id=?",
                        (_now_iso(), fb_pid),
                    ))
                    continue
                f_parts = [
                    {"text": f"Audit this alternative photo for hotel={it['name']} ({it['city']}, {it['country_code']})."},
                    {"inlineData": {"mimeType": "image/jpeg", "data": fdl["full_b64"]}},
                ]
                fvr, _ = client.call_json(cc_mod.C_SINGLE_SYS_PROMPT, f_parts, cc_mod.C_SINGLE_SCHEMA, deadline=deadline)
                calls += 1
                fv = str(fvr.get("verdict") or "unsure") if isinstance(fvr, dict) else "unsure"
                fc = str(fvr.get("category") or "irrelevant") if isinstance(fvr, dict) else "irrelevant"
                if fv == "keep" and fc in bp_mod.GOOD_VISION_CATS and shows_hotel(client, it, fc, fdl["full_b64"], deadline):
                    ops.append((
                        "UPDATE photos SET status='ok', width=?, height=?, photo_class=?, cover_rank=0, checked_at=? WHERE id=?",
                        (fdl["w"], fdl["h"], fc, _now_iso(), fb_pid),
                    ))
                    ops.append((
                        "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'ok', 'e_vision_3x3', ?, ?)",
                        (hid, f"reordered:{fc}", _now_iso()),
                    ))
                    cnt["reordered"] += 1
                    promoted = True
                    break
                ops.append((
                    "UPDATE photos SET status='hide', width=?, height=?, photo_class=?, checked_at=? WHERE id=?",
                    (fdl["w"], fdl["h"], fc, _now_iso(), fb_pid),
                ))

            if not promoted:
                ops.append((
                    "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'hide', 'e_vision_no_good', ?, ?)",
                    (hid, f"bad:{p2_cat}", _now_iso()),
                ))
                cnt["hide"] += 1
    except TimeoutError:
        return ops, cnt, calls, "time_budget"
    except cc_mod.DailyQuotaError:
        return ops, cnt, calls, "quota_wait"
    return ops, cnt, calls, ""


def run_vision_pending(
    master_path: str,
    *,
    api_key: str = "",
    max_minutes: float = 45.0,
    max_hotels: int = 900,
    run_id: str = "",
    require_evidence_done: bool = True,
    deepseek_key: str = "",
    budget_usd: float = 0.0,
) -> dict[str, Any]:
    """Resumable G13 3x3 contact-sheet Vision cover audit gated behind evidence completion."""
    t0 = time.monotonic()
    deadline = t0 + max_minutes * 60.0
    conn = connect_master(master_path)
    started = _now_iso()
    try:
        # G13: Evidence judging ALWAYS runs first so free Gemini quota isn't spent on photos early!
        if require_evidence_done:
            ev_pending = int(
                conn.execute("SELECT COUNT(*) FROM checks WHERE field='evidence' AND status IN ('pending','retry')").fetchone()[0]
            )
            if ev_pending > 0:
                ph_rem = int(
                    conn.execute("SELECT COUNT(*) FROM checks WHERE field='photos' AND status='pending'").fetchone()[0]
                )
                return {
                    "status": "waiting_for_evidence",
                    "evidence_pending": ev_pending,
                    "checked": 0,
                    "remaining_pending": ph_rem,
                }

        # Covers that did not open before the dead/refused difference existed are looked at once more.
        conn.execute(
            """UPDATE checks SET status='pending', rule_no='e1_recheck', checked_at=NULL
               WHERE field='photos' AND status='blocked' AND COALESCE(detail,'')!='host_refuses_bot'"""
        )
        rows = conn.execute(
            """SELECT h.id, h.name, h.city, h.country_code FROM hotels h
               JOIN checks c ON c.hotel_id=h.id AND c.field='photos'
               WHERE c.status='pending' AND h.state='published'
               ORDER BY h.id LIMIT ?""",
            (max_hotels,),
        ).fetchall()
        if not rows:
            return {"status": "done", "checked": 0, "remaining_pending": 0}
        if not api_key and not deepseek_key:
            raise RuntimeError("GEMINI_API_KEY missing")

        pipe_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline")
        if pipe_dir not in sys.path:
            sys.path.insert(0, pipe_dir)
        cc_mod = importlib.import_module("c_cover_audit")
        pv_mod = importlib.import_module("photo_vision")
        bp_mod = importlib.import_module("b_photos")

        n_judges, n_ahead, n_dl = 6, 8, 24
        client: Any
        if deepseek_key:
            client = DeepSeekVisionClient(deepseek_key, cc_mod, budget_usd=budget_usd)
            n_judges, n_ahead, n_dl = 16, 24, 96
        else:
            models, pst = cc_mod._probe_gemini_models_strict(api_key)
            if pst == "daily_quota":
                return {"status": "quota_wait", "checked": 0, "remaining_pending": len(rows)}
            client = VisionPoolClient(api_key, models, cc_mod)
        counts: collections.Counter[str] = collections.Counter()
        status = "done"
        vision_calls = 0

        # Prepare candidate cover per hotel (STRICTLY excluding hidden & dup_url per E3/G13!)
        ready_items: list[dict[str, Any]] = []
        for h in rows:
            hid = str(h["id"])
            cands = conn.execute(
                """SELECT id, url FROM photos
                   WHERE hotel_id=? AND status!='hide' AND COALESCE(photo_class,'')!='dup_url'
                   ORDER BY COALESCE(cover_rank, 9999) ASC, id ASC LIMIT 5""",
                (hid,),
            ).fetchall()
            if not cands:
                conn.execute(
                    "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'hide', 'e_vision_no_good', 'no_cand', ?)",
                    (hid, _now_iso()),
                )
                counts["hide"] += 1
                continue
            ready_items.append({
                "id": hid,
                "name": str(h["name"] or ""),
                "city": str(h["city"] or ""),
                "country_code": str(h["country_code"] or ""),
                "cands": [(int(c["id"]), str(c["url"])) for c in cands],
            })
        conn.commit()

        # Process in 3x3 contact sheets (9 hotels per 1 Gemini request!)
        # Covers of the next sheets are downloaded while the model answers (different hotels = different hosts).
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=n_dl)
        ahead: dict[int, list[concurrent.futures.Future[dict[str, Any]]]] = {}
        judges = concurrent.futures.ThreadPoolExecutor(max_workers=n_judges)
        running: collections.deque[concurrent.futures.Future[Any]] = collections.deque()
        status_stop = ""

        def collect(fut: concurrent.futures.Future[Any]) -> str:
            nonlocal vision_calls
            ops, cnt, calls, stop = fut.result()
            for sql, params in ops:
                conn.execute(sql, params)
            conn.commit()
            counts.update(cnt)
            vision_calls += calls
            return str(stop)

        for start in range(0, len(ready_items), 9):
            if time.monotonic() >= deadline:
                status = "time_budget"
                break
            chunk = ready_items[start : start + 9]
            for s2 in range(start, min(start + 9 * n_ahead, len(ready_items)), 9):
                if s2 not in ahead:
                    ahead[s2] = [
                        pool.submit(_first_alive_cover, it, pv_mod, bp_mod) for it in ready_items[s2 : s2 + 9]
                    ]
            dls = [f.result() for f in ahead.pop(start)]

            grid_items: list[dict[str, Any]] = []
            for it, dl in zip(chunk, dls):
                if dl["dead"]:
                    conn.executemany(
                        "UPDATE photos SET status='hide', photo_class='dead_url', checked_at=? WHERE id=?",
                        [(_now_iso(), pid) for pid in dl["dead"]],
                    )
                    conn.execute("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id=?", (DIRTY_IMG, it["id"]))
                    counts["dead_photos"] += len(dl["dead"])
                if not dl["ok"]:
                    alive = [c for c in it["cands"] if c[0] not in dl["dead"]]
                    st, rule, det = ("blocked", "e_vision_3x3", "host_refuses_bot") if alive else ("hide", "e1_all_dead", "dead")
                    conn.execute(
                        "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', ?, ?, ?, ?)",
                        (it["id"], st, rule, det, _now_iso()),
                    )
                    counts["blocked" if alive else "all_dead"] += 1
                    continue
                rest = [c for n, c in enumerate(it["cands"]) if n != dl["at"] and c[0] not in dl["dead"]]
                grid_items.append({**it, **dl, "cands": [it["cands"][dl["at"]], *rest]})

            conn.commit()
            if grid_items:
                running.append(judges.submit(_judge_covers, grid_items, client, pv_mod, bp_mod, cc_mod, deadline))
            while len(running) >= n_judges and not status_stop:
                status_stop = collect(running.popleft())
            if status_stop:
                break
        while running:
            status_stop = collect(running.popleft()) or status_stop
        if status_stop:
            status = status_stop
        judges.shutdown(wait=True)
        pool.shutdown(wait=False, cancel_futures=True)
        conn.commit()
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'photos_vision', ?, ?, ?, ?, ?, ?)""",
                (run_id, started, _now_iso(), len(rows), sum(counts.values()), status, json.dumps({"counts": dict(counts), "vision_calls": vision_calls, **({"deepseek": client.report()} if deepseek_key else {})})),
            )
            conn.commit()
        rem = int(conn.execute("SELECT COUNT(*) FROM checks WHERE field='photos' AND status='pending'").fetchone()[0])
        return {
            "status": status,
            "checked": sum(v for k, v in counts.items() if k != "dead_photos"),
            "vision_calls": vision_calls,
            "counts": dict(counts),
            "remaining_pending": rem,
            **({"deepseek": client.report()} if deepseek_key else {}),
        }
    finally:
        conn.close()


def deepseek_key_from_env() -> str:
    """The key may sit under either secret name; a Google key must never be sent to DeepSeek."""
    for name in ("DEEPSEEK_API_KEY", "GEMINI_PAID_KEY"):
        k = os.environ.get(name, "").strip()
        if k.startswith("sk-"):
            return k
    raise RuntimeError("DeepSeek key missing")


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.photos")
    ap.add_argument("--master", required=True)
    ap.add_argument("--deterministic", action="store_true")
    ap.add_argument("--vision", action="store_true")
    ap.add_argument("--force-vision", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=45.0)
    ap.add_argument("--max-hotels", type=int, default=5000)
    ap.add_argument("--provider", choices=("gemini", "deepseek"), default="gemini")
    ap.add_argument("--budget-usd", type=float, default=1.9)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    out: dict[str, Any] = {}
    ds_key = deepseek_key_from_env() if args.provider == "deepseek" else ""
    if args.deterministic:
        out["deterministic"] = run_deterministic_photo_checks(args.master, run_id=f"{args.run_id}-det" if args.run_id else "")
    if args.vision:
        out["vision"] = run_vision_pending(
            args.master,
            api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            max_minutes=args.max_minutes,
            max_hotels=args.max_hotels,
            run_id=f"{args.run_id}-vis" if args.run_id else "",
            require_evidence_done=not args.force_vision,
            deepseek_key=ds_key,
            budget_usd=args.budget_usd,
        )
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    _cli()
