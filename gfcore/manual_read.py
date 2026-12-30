"""Apply manual reading verdicts of blind-pass leftovers (G18e). No quota, no locks.

Input JSONL: {"id": ..., "verdict": "published"|"hold", "note": "..."}.
"published" is still re-checked by code: the quote must be verbatim on the stored page, contain a gluten keyword and
the page must not say "not suitable for coeliacs". Otherwise the hotel stays as it is. Prints numbers only.
Already published hotels are touched only on request: {"verdict": "hold", "force": true} takes a wrong one down,
{"verdict": "published", "force": true, "quote": "..."} brings back a held one (locked decisions never move),
{"verdict": "quote", "quote": "..."} swaps the shown sentence for another one that is verbatim on a stored page.
A verdict may carry "packet": the page text of a newer reading (gfcore.scan_shard or gfcore.evidence_render); it is
checked like a stored one. "unlock": true opens a decision that Claude or the earlier audit model had locked, never one of the user's.
{"verdict": "assoc", "assoc_url", "quote"} publishes a hotel whose coeliac association page a reader matched by eye.
{"verdict": "restore"} undoes a removal that had no firm reason (G19): the hotel goes back as it was on the live site, with the
date it was really last verified; "read_on" is the day its pages were read again; "quote"/"url"/"cc" replace a poor sentence that a reader saw on the hotel's own page.
"place": {"slug","name","address","city","city_slug","country_code","lat","lon","city_lat","city_lon"} moves a hotel that had been filed under
a wrong town; the old address of its page then leads to the new one.
{"verdict": "cover", "hide": [photo urls], "kapak": "hash|#color" or "", "add": [{"url","width","height","rank"}]} hides photos a reader
refused, adds photos that a reader (or the hotel itself) picked and sets the ready-made cover.
"no_kw": true accepts a sentence that names gluten without a usual phrase ("we separate your meals from food with gluten").
One line {"finalize": true, "reasons": {id: text}} closes the list: every hotel that is still not published becomes
"rejected" for good (locked, no daily scan or judge touches it again). The row stays, so its old page can redirect.
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
from typing import Any

from gfcore.adjudicate import _load_packets_zst, packets_or_prior
from gfcore.extract import EvidencePacket
from gfcore.judge import _apply_grounding, _pick_evidence_packet, _prefer_prior_quote
from gfcore.master import DIRTY_CORE, DIRTY_IMG, DIRTY_QT, DIRTY_TC, _now_iso, _safe_json_loads, connect_master, merge_judge_results, quote_sha256
from gfcore.rules import KW, _norm_ws, is_complete_quote, quote_is_messy, tidy_quote, verify_verbatim_quote


ASSOC_LINE = "ACSG lists this property in its gluten-free establishments directory (association listing)."


def build_record(row: dict[str, Any], pkt_rec: dict[str, Any], note: str, quote: str = "", no_kw: bool = False) -> tuple[dict[str, Any] | None, str]:
    raw, used_prior = packets_or_prior(
        pkt_rec, str(row.get("decision_by") or ""), row.get("prior_quote") or "", row.get("prior_url") or "", row.get("name") or ""
    )
    pkts = [p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p) for p in raw]
    if not pkts:
        return None, "no_packets"
    verdict = _safe_json_loads(row.get("blind_verdict_json"), {})
    if quote:  # the reader picked the sentence: the models' reasons for "no" must not be stored on a published row
        verdict = {"quote": quote, "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "offers", "location_match": "yes"}
    g = _apply_grounding(verdict, pkts)
    if not quote:
        g = _prefer_prior_quote(g, {"is_live_hotel": True, "prior_quote": row.get("prior_quote")}, pkts)
    if g["not_suitable_celiac"]:
        return None, "not_suitable"
    if not (g["quote_verbatim"] and (g["quote_has_kw"] or (no_kw and "gluten" in g["quote"].lower()))):
        return None, "quote_not_on_page"
    if quote:  # the sentence a reader chose is shown as it is, without the neighbouring menu text that grounding adds
        g["quote"] = _norm_ws(quote)
    ev = _pick_evidence_packet(pkts, g["quote"])
    return {
        "id": row["id"], "decision": "published", "by": "manual_read", "reject_codes": [], "flags": [], "reason": note,
        "primary_model": row.get("primary_model") or "", "second_model": row.get("blind_model") or "", "primary": verdict,
        "quote": g["quote"], "cc": g["cc"], "warning_quote": g["warning_quote"], "scope": g["scope"],
        "evidence_url": ev.page_url if ev else str(row.get("page_url") or row.get("prior_url") or ""),
        "page_kind": verdict.get("page_kind"), "provider": verdict.get("provider"), "commitment": verdict.get("commitment"),
        "location_match": verdict.get("location_match"), "used_prior_blocked": used_prior,
        "checked": (str(pkt_rec.get("prior_checked") or "") if used_prior else "") or datetime.date.today().isoformat(),
    }, "published"


def _with_new_packets(packs: dict[str, dict[str, Any]], verdicts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Put the page text that came with a verdict in front of the stored packets of that hotel."""
    for v in verdicts:
        if v.get("packet"):
            old = packs.get(str(v["id"])) or {}
            q = str(v["packet"].get("quote") or v.get("quote") or "")
            empty = {k: "" for k in ("page_title", "lang", "zone", "heading_path", "prev_paragraph", "next_paragraph", "faq_question", "faq_answer", "menu_section")}
            new = {**empty, "strength": 0.0, "is_negated": False, "is_pdf": False, **v["packet"], "quote": q, "quote_sha256": quote_sha256(q)}
            packs[str(v["id"])] = {**old, "fetch_status": old.get("fetch_status") or "read_ok", "packets": [new, *(old.get("packets") or [])]}
    return packs


def unlock_own_holds(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """{"unlock": true}: remove the lock of a hold that Claude set (actor contains 'claude'); the user's stay."""
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        for v in verdicts:
            if v.get("unlock"):
                cur = conn.execute(
                    """DELETE FROM decisions WHERE hotel_id=? AND field IN ('state','evidence')
                       AND LOWER(decision) IN ('hold','rejected','published') AND (actor LIKE '%claude%' OR actor='gemini_audit')""",
                    (str(v["id"]),),
                )
                stats["unlocked" if cur.rowcount else "refused"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def set_own_badge(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """{"badge": "official"}: the hotel is shown for its own statement now, no longer for a guest review or an old listing."""
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        for v in verdicts:
            if v.get("badge") == "official":
                cur = conn.execute(
                    """UPDATE hotels SET badge='official', certification=NULL, raw_assoc_json='[]', assoc_verified=0,
                              dirty_mask=dirty_mask|?, updated_at=? WHERE id=? AND state='published' AND badge<>'official'""",
                    (DIRTY_CORE, _now_iso(), str(v["id"])),
                )
                stats["changed" if cur.rowcount else "same"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def _move(conn: Any, hid: str, p: dict[str, Any], now: str) -> bool:
    old, old_city = (str(x) for x in conn.execute("SELECT slug, city_slug FROM hotels WHERE id=?", (hid,)).fetchone())
    if conn.execute("SELECT 1 FROM hotels WHERE slug=? AND id<>?", (p["slug"], hid)).fetchone():
        return False
    conn.execute(
        """UPDATE hotels SET slug=?, name=?, address=?, city=?, city_slug=?, admin1='', country_code=?, lat=?, lon=?,
                  dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
        (p["slug"], p["name"], p["address"], p["city"], p["city_slug"], p["country_code"], p["lat"], p["lon"], DIRTY_CORE | DIRTY_IMG, now, hid),
    )
    if old != p["slug"]:
        conn.execute("INSERT OR REPLACE INTO aliases(kind, old, new) VALUES('hotel', ?, ?)", (old, p["slug"]))
    if not conn.execute("SELECT 1 FROM hotels WHERE city_slug=?", (old_city,)).fetchone():  # nobody left there: its page follows the hotel
        conn.execute("INSERT OR REPLACE INTO aliases(kind, old, new) VALUES('city', ?, ?)", (old_city, p["city_slug"]))
    if not conn.execute("SELECT 1 FROM places WHERE place_type IN ('city','city_hold') AND slug=?", (p["city_slug"],)).fetchone():
        conn.execute(
            """INSERT INTO places(place_type, key_id, slug, name, admin1, country_code, hotel_count, lat, lon, img, page)
               VALUES('city', ?, ?, ?, '', ?, 1, ?, ?, '', '')""",
            (p["city_slug"], p["city_slug"], p["city"], p["country_code"], p.get("city_lat", p["lat"]), p.get("city_lon", p["lon"])),
        )
    if p.get("country") and not conn.execute("SELECT 1 FROM places WHERE place_type LIKE 'country%' AND code=?", (p["country_code"],)).fetchone():
        conn.execute(
            """INSERT INTO places(place_type, key_id, code, slug, name, hotel_count, city_count, img) VALUES('country', ?, ?, ?, ?, 1, 1, '')""",
            (p["country_code"], p["country_code"], p["country"]["slug"], p["country"]["name"]),
        )
    for field in ("location", "identity"):
        conn.execute(
            """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
               VALUES(?, ?, 'ok', 'manual_read', 'place_corrected', ?)""", (hid, field, now),
        )
    return True


def add_city_aliases(master_path: str, verdicts: list[dict[str, Any]]) -> int:
    """{"verdict": "city_alias", "old", "new"}: the page of a town without hotels leads to another town."""
    conn = connect_master(master_path)
    n = 0
    try:
        for v in (x for x in verdicts if x.get("verdict") == "city_alias"):
            if conn.execute("SELECT 1 FROM hotels WHERE city_slug=?", (v["old"],)).fetchone() or not conn.execute(
                "SELECT 1 FROM hotels WHERE city_slug=? AND state='published'", (v["new"],)
            ).fetchone():
                continue
            conn.execute("INSERT OR REPLACE INTO aliases(kind, old, new) VALUES('city', ?, ?)", (v["old"], v["new"]))
            n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def restore_live(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """Bring back hotels of the live site that were rejected without a firm reason. Never touches a decision of the user."""
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        for v in (x for x in verdicts if x["verdict"] == "restore"):
            hid = str(v["id"])
            row = conn.execute("SELECT quote, evidence_url FROM hotels WHERE id=? AND state='rejected' AND baseline_state='published'", (hid,)).fetchone()
            base = conn.execute(
                "SELECT id, page_url, checked_at FROM evidence WHERE hotel_id=? AND decision_by='baseline_import' ORDER BY id LIMIT 1", (hid,)
            ).fetchone()
            foreign = conn.execute(
                """SELECT 1 FROM decisions WHERE hotel_id=? AND field IN ('state','evidence') AND actor NOT LIKE '%claude%'
                   AND LOWER(decision) NOT IN ('strip_images','clear_website','set_city','set_cc')""", (hid,)
            ).fetchone()
            if not row or not base or foreign:
                stats["refused"] += 1
                continue
            quote = _norm_ws(str(v.get("quote") or row["quote"] or ""))
            changed = bool(v.get("quote")) and quote != _norm_ws(str(row["quote"] or ""))
            url = str(v.get("url") or row["evidence_url"] or base["page_url"] or "")
            checked = str(v["read_on"]) if v.get("read_on") else str(base["checked_at"] or "")[:10]
            if v.get("place") and not _move(conn, hid, v["place"], now):
                stats["slug_taken"] += 1
                continue
            conn.execute("DELETE FROM decisions WHERE hotel_id=? AND field IN ('state','evidence') AND actor LIKE '%claude%'", (hid,))
            conn.execute(
                """INSERT INTO decisions(hotel_id, field, decision, actor, reason, decided_at, liftable)
                   VALUES(?, 'evidence', 'published', 'claude', ?, ?, 0)
                   ON CONFLICT(hotel_id, field) DO UPDATE SET decision='published', actor='claude', reason=excluded.reason, decided_at=excluded.decided_at""",
                (hid, "restore: " + str(v.get("why") or ""), now),
            )
            conn.execute(
                """UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL, evidence_url=?, checked=?, cc=COALESCE(?, cc),
                          dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                (url, checked, v.get("cc"), DIRTY_CORE, now, hid),
            )
            conn.execute("UPDATE evidence SET is_current=0 WHERE hotel_id=?", (hid,))
            conn.execute(
                """INSERT INTO evidence(hotel_id, page_url, quote, quote_sha256, cc, decision, rule_flags_json, reject_codes_json, decision_by, checked_at, is_current)
                   VALUES(?,?,?,?,?,'published','[]','[]','manual_read',?,1)""",
                (hid, url, quote, quote_sha256(quote) if quote else "", v.get("cc"), checked),
            )
            if changed:
                _set_quote(conn, hid, quote, now)
                conn.execute("UPDATE hotels SET ctx=?, src_url=? WHERE id=?", (quote, url, hid))
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'translations', 'pending', 'f1_quote_changed', 'quote_sha256 changed', ?)""", (hid, now),
                )
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'evidence', 'ok', 'g19_restored', ?, ?)""", (hid, "read" if v.get("read_on") else "unread", now),
            )
            stats["restored"] += 1
            stats["new_quote"] += int(changed)
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def set_covers(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        for v in (x for x in verdicts if x["verdict"] == "cover"):
            hid = str(v["id"])
            for u in v.get("hide") or []:
                stats["photos_hidden"] += conn.execute(
                    "UPDATE photos SET status='hide', photo_class='logo_text_graphic', checked_at=? WHERE hotel_id=? AND url=?", (now, hid, str(u))
                ).rowcount
                conn.execute("UPDATE hotels SET dirty_mask=dirty_mask|?, updated_at=? WHERE id=?", (DIRTY_IMG, now, hid))
            for ph in v.get("add") or []:
                if conn.execute("SELECT 1 FROM photos WHERE hotel_id=? AND url=?", (hid, str(ph["url"]))).fetchone():
                    continue
                rank = int(ph["rank"])
                stats["photos_added"] += conn.execute(
                    """INSERT INTO photos (hotel_id, url, source_page, width, height, photo_class, status, cover_rank, checked_at, raw_fmt, orig_idx)
                       SELECT id, ?, ?, ?, ?, ?, 'ok', ?, ?, 'list4', ? FROM hotels WHERE id=?""",
                    (str(ph["url"]), str(ph.get("source_page") or ""), int(ph["width"]), int(ph["height"]),
                     str(ph.get("photo_class") or "food_closeup"), rank, now, rank, hid),
                ).rowcount
                conn.execute("UPDATE hotels SET dirty_mask=dirty_mask|?, updated_at=? WHERE id=?", (DIRTY_CORE | DIRTY_IMG, now, hid))
            if "kapak" in v:
                stats["covers"] += conn.execute(
                    "UPDATE hotels SET kapak=?, dirty_mask=dirty_mask|?, updated_at=? WHERE id=?", (str(v["kapak"]), DIRTY_CORE, now, hid)
                ).rowcount
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def finalize_rest(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """Nobody stays in waiting: hold / review / candidate rows, and published rows under a hard hold lock, are rejected."""
    order = next((v for v in verdicts if v.get("finalize")), None)
    if not order:
        return {}
    reasons = order.get("reasons") or {}
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        locked = {str(r[0]) for r in conn.execute(
            """SELECT hotel_id FROM decisions WHERE field IN ('state','evidence') AND COALESCE(liftable,0)=0
               AND LOWER(decision) IN ('hold','rejected')"""
        )}
        rows = conn.execute("SELECT id, state, hold_reason, held_at FROM hotels ORDER BY id").fetchall()
        for r in rows:
            hid = str(r["id"])
            if r["state"] == "published" and hid not in locked:
                # an old note about photos or the website had stopped the judge here; the hotel has been read since
                conn.execute("UPDATE checks SET status='ok' WHERE hotel_id=? AND field='evidence' AND rule_no='g3_locked'", (hid,))
                stats["published"] += 1
                continue
            why = str(reasons.get(hid) or r["hold_reason"] or "no_own_gluten_free_offer")
            conn.execute(
                "UPDATE hotels SET state='rejected', hold_reason=?, held_at=COALESCE(held_at, ?), dirty_mask=dirty_mask|?, updated_at=? WHERE id=?",
                (why, now[:10], DIRTY_CORE, now, hid),
            )
            conn.execute("UPDATE checks SET status='hide', checked_at=? WHERE hotel_id=? AND field='evidence'", (now, hid))
            if hid not in locked:
                conn.execute(
                    """INSERT INTO decisions(hotel_id, field, decision, actor, reason, decided_at, liftable)
                       VALUES(?, 'evidence', 'rejected', 'claude', ?, ?, 0)
                       ON CONFLICT(hotel_id, field) DO UPDATE SET decision='rejected', actor='claude', reason=excluded.reason,
                                                                 decided_at=excluded.decided_at, liftable=0""",
                    (hid, f"final_list: {why}", now),
                )
            stats["rejected"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def publish_assoc(master_path: str, verdicts: list[dict[str, Any]], run_id: str = "") -> dict[str, int]:
    """B13 by eye: the association page (its url is already stored for the hotel) names this hotel at this address."""
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        for v in (x for x in verdicts if x["verdict"] == "assoc"):
            hid, url, quote = str(v["id"]), str(v.get("assoc_url") or ""), _norm_ws(str(v.get("quote") or ""))
            row = conn.execute(
                """SELECT h.quote, h.raw_assoc_json, h.state FROM hotels h
                   WHERE h.id=? AND h.badge IN ('association','certified')
                     AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.hotel_id=h.id AND d.field IN ('state','evidence')
                                      AND LOWER(d.decision) NOT IN ('strip_images','clear_website','set_city','set_cc'))""",
                (hid,),
            ).fetchone()
            listed = {str(a.get("url") or "") for a in _safe_json_loads(row["raw_assoc_json"], []) if isinstance(a, dict)} if row else set()
            if not row or not url or url not in listed or (quote and not KW.search(quote)):
                stats["refused"] += 1
                continue
            match = {"method": "read_by_eye", "name_match": True, "city_match": True, "source_url": url,
                     "same_domain": False, "same_address": False, "distance_m": None}
            conn.execute(
                """UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL, assoc_verified=1, assoc_match_json=?,
                          evidence_url=?, checked=?, dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                (json.dumps(match), url, now[:10], DIRTY_CORE, now, hid),
            )
            conn.execute("UPDATE evidence SET is_current=0 WHERE hotel_id=? AND is_current=1", (hid,))
            conn.execute(
                """INSERT INTO evidence(hotel_id, page_url, quote, quote_sha256, decision, rule_flags_json, reject_codes_json,
                                        decision_by, checked_at, is_current) VALUES(?,?,?,?,'published','[]','[]','manual_read',?,1)""",
                (hid, url, quote, quote_sha256(quote) if quote else "", now[:10]),
            )
            if quote and quote != _norm_ws(str(row["quote"] or "")):
                _set_quote(conn, hid, quote, now)
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'translations', 'pending', 'f1_quote_changed', 'quote_sha256 changed', ?)""",
                    (hid, now),
                )
            elif not quote:  # listed without a sentence: show the usual association line (already translated on other hotels)
                tc = conn.execute("SELECT raw_tc_json FROM hotels WHERE ctx=? AND LENGTH(raw_tc_json)>2 LIMIT 1", (ASSOC_LINE,)).fetchone()
                conn.execute(
                    """UPDATE hotels SET quote='', quote_sha256='', raw_qt_json='', ctx=?, src_url=?, raw_tc_json=? WHERE id=?""",
                    (ASSOC_LINE, url, tc[0] if tc else None, hid),
                )
            for field in ("evidence", "identity"):
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, ?, 'ok', 'manual_read', 'assoc_page_read', ?)""",
                    (hid, field, now),
                )
            stats["published"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def run(master_path: str, packets_zst: str, verdicts: list[dict[str, Any]], *, run_id: str = "", apply: bool = True) -> dict[str, Any]:
    want = {str(v["id"]): v for v in verdicts}
    conn = connect_master(master_path)
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT h.id, h.name, h.state, h.quote AS prior_quote, h.evidence_url AS prior_url, e.decision_by, e.page_url,
                      a.primary_model, a.blind_model, a.blind_verdict_json
               FROM hotels h LEFT JOIN adjudications a ON a.hotel_id=h.id
               JOIN evidence e ON e.hotel_id=h.id AND e.is_current=1
               LEFT JOIN decisions d ON d.hotel_id=h.id AND d.field IN ('state','evidence')
                    AND LOWER(d.decision) NOT IN ('strip_images','clear_website','set_city','set_cc')
               WHERE h.state IN ('review','rejected','hold','published') AND d.id IS NULL"""
        )]
    finally:
        conn.close()
    packs = _with_new_packets(_load_packets_zst(packets_zst), verdicts)
    stats: collections.Counter[str] = collections.Counter()
    recs: list[dict[str, Any]] = []
    for r in rows:
        v = want.get(str(r["id"]))
        if not v or v["verdict"] in ("quote", "lift", "assoc", "restore", "cover") or (r["state"] in ("published", "hold") and not v.get("force")):
            continue
        if v["verdict"] == "hold":
            recs.append({"id": r["id"], "decision": "hold", "by": "manual_read", "reject_codes": ["manual_read"],
                         "primary_model": r["primary_model"] or "", "second_model": r["blind_model"] or "",
                         "reason": str(v.get("note") or ""), "quote": ""})
            stats["hold"] += 1
            continue
        rec, why = build_record(r, packs.get(str(r["id"])) or {}, str(v.get("note") or ""), str(v.get("quote") or ""), bool(v.get("no_kw")))
        stats[why] += 1
        if rec:
            recs.append(rec)
    merged = merge_judge_results(master_path, recs, run_id=run_id) if (apply and recs) else {}
    return {"verdicts": len(want), "matched": sum(stats.values()), "by_result": dict(sorted(stats.items())), "merge": merged}


def _set_quote(conn: Any, hid: str, quote: str, now: str) -> None:
    sha = quote_sha256(quote)
    conn.execute(
        """UPDATE hotels SET quote=?, quote_sha256=?, raw_qt_json=NULL, raw_tc_json=NULL,
                  dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
        (quote, sha, DIRTY_CORE | DIRTY_QT | DIRTY_TC, now, hid),
    )
    conn.execute("UPDATE evidence SET quote=?, quote_sha256=? WHERE hotel_id=? AND is_current=1", (quote, sha, hid))


def swap_quotes(master_path: str, packets_zst: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    want = {str(v["id"]): _norm_ws(str(v.get("quote") or "")) for v in verdicts if v["verdict"] == "quote"}
    packs = _load_packets_zst(packets_zst) if want else {}
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        for hid, q in want.items():
            texts = [t for p in (packs.get(hid) or {}).get("packets") or [] for t in (p.get("paragraph"), p.get("faq_answer")) if t]
            live = conn.execute("SELECT 1 FROM hotels WHERE id=? AND state='published'", (hid,)).fetchone()
            if live and KW.search(q) and is_complete_quote(q) and verify_verbatim_quote(q, texts):
                _set_quote(conn, hid, q, now)
                stats["swapped"] += 1
            else:
                stats["refused"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def lift_rescan_holds(master_path: str, verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """{"verdict": "lift"}: an old hold saying "only a guest review, re-check in the next scan" ends once the scan has
    published the hotel on its own statement. Only Claude's own notes can be lifted, never the user's decisions."""
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        for v in verdicts:
            if v["verdict"] != "lift":
                continue
            cur = conn.execute(
                """UPDATE decisions SET liftable=1
                   WHERE hotel_id=? AND actor='claude' AND LOWER(decision)='hold'
                     AND (reason LIKE 'guest_review%' OR reason LIKE 'member_recommendation%')
                     AND EXISTS (SELECT 1 FROM hotels h WHERE h.id=hotel_id AND h.state='published')""",
                (str(v["id"]),),
            )
            stats["lifted" if cur.rowcount else "refused"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def tidy_pending(master_path: str, packets_zst: str) -> dict[str, int]:
    """B32: clean messy quotes of published hotels whose texts are not translated yet (no translation is thrown away)."""
    packs = _load_packets_zst(packets_zst)
    stats: collections.Counter[str] = collections.Counter()
    conn = connect_master(master_path)
    try:
        now = _now_iso()
        rows = conn.execute(
            """SELECT h.id, h.quote FROM hotels h
               JOIN checks k ON k.hotel_id=h.id AND k.field='translations' AND k.status='pending'
               LEFT JOIN decisions d ON d.hotel_id=h.id AND d.field IN ('state','evidence','quote')
               WHERE h.state='published' AND d.id IS NULL"""
        ).fetchall()
        for r in rows:
            quote = str(r["quote"] or "")
            if not quote_is_messy(quote):
                continue
            pkts = [EvidencePacket.from_dict(p) for p in (packs.get(str(r["id"])) or {}).get("packets") or []]
            new = tidy_quote(quote, pkts) if pkts else quote
            if new == quote or quote_is_messy(new):
                stats["left"] += 1
                continue
            _set_quote(conn, str(r["id"]), new, now)
            stats["tidied"] += 1
        conn.commit()
    finally:
        conn.close()
    return dict(stats)


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.manual_read")
    ap.add_argument("--master", required=True)
    ap.add_argument("--packets-zst", required=True)
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    with open(a.inp, encoding="utf-8") as f:
        lines = [json.loads(x) for x in f if x.strip()]
    orders, verdicts = [v for v in lines if v.get("finalize")], [v for v in lines if not v.get("finalize")]
    if not a.dry_run:
        print(json.dumps({"unlock": unlock_own_holds(a.master, verdicts)}), flush=True)
    print(json.dumps(run(a.master, a.packets_zst, verdicts, run_id=a.run_id, apply=not a.dry_run)), flush=True)
    if not a.dry_run:
        print(json.dumps({"assoc": publish_assoc(a.master, verdicts, a.run_id)}), flush=True)
        print(json.dumps({"lift": lift_rescan_holds(a.master, verdicts)}), flush=True)
        print(json.dumps({"restore": restore_live(a.master, verdicts)}), flush=True)
        print(json.dumps({"city_alias": add_city_aliases(a.master, verdicts)}), flush=True)
        print(json.dumps({"covers": set_covers(a.master, verdicts)}), flush=True)
        print(json.dumps({"quotes": swap_quotes(a.master, a.packets_zst, verdicts)}), flush=True)
        print(json.dumps({"badge": set_own_badge(a.master, verdicts)}), flush=True)
        print(json.dumps({"final": finalize_rest(a.master, orders)}), flush=True)
        print(json.dumps({"tidy": tidy_pending(a.master, a.packets_zst)}), flush=True)


if __name__ == "__main__":
    _cli()
