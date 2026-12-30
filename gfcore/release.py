"""Site SQLite builder, strict 0-diff round-trip verifier, G10/G11 serialization, and G7 safety gates (§3, §7, G7, G10, G11).

- Never touches `subscribers`, `msg`, `_src`, `assets`, or `i18n` in live swap SQL (§7).
- Untouched fields keep raw imported D1 values byte-for-byte; field dirty bits (`DIRTY_IMG`, `DIRTY_LINKS`,
  `DIRTY_QT`, `DIRTY_TC`, `DIRTY_CORE`) regenerate ONLY that modified field from normalized tables (G10).
- Normalized serialization emits exact live D1 shapes: `[url, w, h, rank]` / `[url, w, h]` for `img`
  and preserves integer flags (`hv`, `av`, `ev`, `bmis`, `bok`) + int/str ID types for `links` (G11).
- Safety gate G7 aborts when published hotels drop >5% overall or >20% in any country (>=10 hotels).
- Logs contain numeric counts ONLY (public repo hygiene).
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import Any

from gfcore.master import (
    DIRTY_CORE,
    DIRTY_IMG,
    DIRTY_LINKS,
    DIRTY_QT,
    DIRTY_TC,
    LINK_FLAG_KEYS,
    SITE_TABLES,
    _compute_table_col_bytes,
    _compute_table_col_bytes_py,
    _safe_json_loads,
    connect_master,
)

EXCLUDED_LIVE_TABLES = frozenset({"subscribers", "msg", "_src", "assets", "i18n", "i18n_src"})
SWAP_TABLES = ("hotels", "hotels_hold", "cities", "cities_hold", "countries", "countries_hold", "hotel_alias", "city_alias")


def _serialize_qt_tc(conn: sqlite3.Connection, qsha: str | None, kind: str) -> str | None:
    if not qsha:
        return None
    rows = conn.execute(
        "SELECT lang, text FROM translations WHERE quote_sha256=? AND kind=? ORDER BY lang",
        (qsha, kind),
    ).fetchall()
    if not rows:
        return None
    return json.dumps({r[0]: r[1] for r in rows}, ensure_ascii=False, separators=(",", ":"))


def _format_photo_entry(row: sqlite3.Row, pos: int, *, include_hidden: bool = False) -> Any:
    url = str(row["url"])
    raw_fmt = str(row["raw_fmt"] or "list4")
    w = row["width"]
    h = row["height"]
    raw_rank = row["raw_rank"]
    cover_rank = row["cover_rank"]

    if raw_fmt == "str":
        return url
    if raw_fmt == "list1":
        return [url]
    if raw_fmt == "list2":
        return [url, int(w or 0)]
    if raw_fmt == "list3":
        return [url, int(w or 0), int(h or 0)]
    rank_val = raw_rank if (include_hidden and raw_rank is not None) else (cover_rank if cover_rank is not None else pos)
    return [url, int(w or 0), int(h or 0), int(rank_val)]


def _site_score(r: sqlite3.Row) -> float:
    """Same rule as bestImgs() in the site's worker for photos without a rank."""
    w, h = int(r["width"] or 0), int(r["height"] or 0)
    return (1e9 if h and 1.2 <= w / h <= 2.1 else 0.0) + min(w * h, 3e6)


def _serialize_img(
    conn: sqlite3.Connection,
    hotel_id: str,
    raw_img_json: str | None,
    *,
    include_hidden: bool = False,
) -> tuple[str | None, int]:
    """Serialize `photos` rows into exact live D1 JSON format (G11)."""
    if include_hidden:
        rows = conn.execute(
            """SELECT url, width, height, cover_rank, raw_fmt, orig_idx, raw_rank
               FROM photos WHERE hotel_id=?
               ORDER BY COALESCE(orig_idx, id) ASC, id ASC""",
            (hotel_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT url, width, height, cover_rank, raw_fmt, orig_idx, raw_rank, status
               FROM photos WHERE hotel_id=? AND status!='hide'
               ORDER BY COALESCE(cover_rank, 9999) ASC, COALESCE(orig_idx, id) ASC, id ASC""",
            (hotel_id,),
        ).fetchall()

    if not rows:
        total_any = int(conn.execute("SELECT COUNT(*) FROM photos WHERE hotel_id=?", (hotel_id,)).fetchone()[0])
        if total_any == 0:
            if raw_img_json is None:
                return None, 0
            if raw_img_json == "":
                return "", 0
            if raw_img_json == "null":
                return "null", 0
        return "[]", 0

    if not include_hidden and any(r["status"] == "ok" for r in rows):
        # The site sorts entries without a rank by size, which can put an unchecked photo before the checked cover:
        # give every photo an explicit place, checked cover first, the rest in the order the site already shows.
        has_rank = all(str(r["raw_fmt"] or "list4") == "list4" for r in rows)
        ranked = sorted(rows, key=lambda r: (r["status"] != "ok" or r["cover_rank"] != 0, 0.0 if has_rank else -_site_score(r)))
        arr = [[str(r["url"]), int(r["width"] or 0), int(r["height"] or 0), i] for i, r in enumerate(ranked)]
        return json.dumps(arr, ensure_ascii=False, separators=(",", ":")), 1

    arr = [_format_photo_entry(r, idx, include_hidden=include_hidden) for idx, r in enumerate(rows)]
    return json.dumps(arr, ensure_ascii=False, separators=(",", ":")), 1


def _serialize_links(
    conn: sqlite3.Connection,
    hotel_id: str,
    raw_links_json: str | None,
    links_flags_json: str | None,
    *,
    include_hidden: bool = False,
) -> str | None:
    """Serialize `links` rows merged with preserved metadata flags (`hv/av/ev/bmis/bok`) (G11)."""
    if include_hidden:
        rows = conn.execute(
            "SELECT provider, url, raw_is_int FROM links WHERE hotel_id=? ORDER BY id ASC",
            (hotel_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT provider, url, raw_is_int FROM links WHERE hotel_id=? AND status!='hide' ORDER BY id ASC",
            (hotel_id,),
        ).fetchall()

    out: dict[str, Any] = {}
    for r in rows:
        prov = str(r["provider"])
        val = r["url"]
        if val is None:
            continue
        if int(r["raw_is_int"] or 0) == 1:
            try:
                out[prov] = int(val)
            except ValueError:
                out[prov] = str(val)
        else:
            out[prov] = str(val)

    flags_obj = _safe_json_loads(links_flags_json, None)
    if not isinstance(flags_obj, dict) and raw_links_json:
        raw_obj = _safe_json_loads(raw_links_json, None)
        if isinstance(raw_obj, dict):
            flags_obj = {str(k): v for k, v in raw_obj.items() if str(k) in LINK_FLAG_KEYS}
    if isinstance(flags_obj, dict):
        for fk, fv in flags_obj.items():
            if str(fk) in LINK_FLAG_KEYS:
                out[str(fk)] = fv

    if not out:
        total_any = int(conn.execute("SELECT COUNT(*) FROM links WHERE hotel_id=?", (hotel_id,)).fetchone()[0])
        if total_any == 0 and not flags_obj:
            if raw_links_json is None:
                return None
            if raw_links_json == "":
                return ""
            if raw_links_json == "null":
                return "null"
        return "{}"
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


_SCOPE_WORDS = (
    ("breakfast", re.compile(r"\bbreakfasts?\b|\bin the morning\b|\bevery morning\b|\bbread rolls?\b", re.I)),
    ("restaurant", re.compile(r"\brestaurants?\b|\bmenus?\b|\bkitchen\b|\bcuisine\b|\bdish(?:es)?\b|\bmeals?\b|\bdinner\b|\blunch\b|\bpizzas?\b|\bpasta\b|\bchefs?\b", re.I)),
    ("on_request", re.compile(r"\b(?:on|upon|by) request\b|\bin advance\b|\b(?:advance|prior) notice\b|\blet us know\b|\b(?:when|time of) booking\b|\bbeforehand\b", re.I)),
)


def fill_scope(conn: sqlite3.Connection, hotel_id: str, quote: str, qt_json: Any) -> str:
    """A hotel without a scope drops out of the breakfast / restaurant lists. Same sentence as on the live site: its old
    scope stays. Another sentence: only what the sentence itself says."""
    base = conn.execute(
        "SELECT quote, scope_json FROM evidence WHERE hotel_id=? AND decision_by='baseline_import' ORDER BY id LIMIT 1", (hotel_id,)
    ).fetchone()
    if base and base["scope_json"] and quote and str(base["quote"] or "").split() == quote.split():
        old = site_scope(base["scope_json"])
        if old not in ("", "other", None):
            return str(old)
    en = (_safe_json_loads(qt_json, {}) or {}).get("en") if qt_json else ""
    return ",".join(k for k, rx in _SCOPE_WORDS if rx.search(str(en or quote)))


def site_scope(scope: Any) -> Any:
    """The site reads `scope` as "breakfast,restaurant"; judge results are stored as a JSON list."""
    s = str(scope or "")
    if not s.startswith("["):
        return scope
    val = _safe_json_loads(s, [])
    return ",".join(dict.fromkeys(str(x) for x in val)) if isinstance(val, list) else ""


def _links_reviewed(conn: sqlite3.Connection, hotel_id: str) -> bool:
    """A link that was reviewed after the import must reach the site: the imported list is stale then."""
    try:
        return conn.execute("SELECT 1 FROM link_reviews WHERE hotel_id=? LIMIT 1", (hotel_id,)).fetchone() is not None
    except sqlite3.OperationalError:  # table not created yet
        return False


def cover_photo(img_json: Any) -> str:
    """The photo the site shows first; same rule as bestImgs() of the site."""
    arr = _safe_json_loads(img_json, []) if img_json else []
    arr = [x for x in arr if isinstance(x, list) and len(x) >= 3] if isinstance(arr, list) else []
    if not arr:
        return ""
    if all(len(x) > 3 and isinstance(x[3], (int, float)) for x in arr):
        a = sorted(arr, key=lambda x: x[3])
        if len(a) > 1 and not (a[0][1] or 0) >= 600:
            a = [x for x in a if (x[1] or 0) >= 600][:1] + a
        return str(a[0][0])
    return str(max(arr, key=lambda x: (1.2 <= (x[1] or 0) / (x[2] or 1) <= 2.1, min((x[1] or 0) * (x[2] or 0), 3e6)))[0])


def ready_cover(kapak: Any, img_json: Any) -> Any:
    """A ready-made small cover ("hash|#color") belongs to one photo: it is dropped when another photo comes first."""
    if "|" not in str(kapak or ""):
        return kapak
    h = 2166136261
    for ch in cover_photo(img_json):
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return kapak if str(kapak).split("|")[0].lower() == f"{h:08x}"[:6] else ""


def _hotel_row_dict(
    conn: sqlite3.Connection,
    r: sqlite3.Row,
    *,
    force_from_tables: bool = False,
    include_hidden: bool = False,
) -> dict[str, Any]:
    d = dict(r)
    dirty = int(d.get("dirty_mask") or 0)

    # A cover checked after the import changes the order of the photos, so the old list may not be copied then.
    checked = not include_hidden and conn.execute(
        "SELECT 1 FROM photos WHERE hotel_id=? AND status='ok' AND (checked_at>? OR ?) LIMIT 1", (d["id"], str(d.get("imported_at") or ""), dirty)
    ).fetchone()
    if force_from_tables or (dirty & DIRTY_IMG) or checked:
        img_val, has_img = _serialize_img(conn, d["id"], d["raw_img_json"], include_hidden=include_hidden)
    else:
        img_val, has_img = d["raw_img_json"], d["has_img"]

    if force_from_tables or (dirty & DIRTY_LINKS) or (not include_hidden and _links_reviewed(conn, d["id"])):
        links_val = _serialize_links(
            conn, d["id"], d["raw_links_json"], d.get("links_flags_json"), include_hidden=include_hidden
        )
    else:
        links_val = d["raw_links_json"]

    if (dirty & DIRTY_QT) or ((dirty & DIRTY_CORE) and d["raw_qt_json"] is None):
        qt_val = _serialize_qt_tc(conn, d["quote_sha256"], "qt")
    else:
        qt_val = d["raw_qt_json"]

    if (dirty & DIRTY_TC) or ((dirty & DIRTY_CORE) and d["raw_tc_json"] is None):
        tc_val = _serialize_qt_tc(conn, d["quote_sha256"], "tc")
    else:
        tc_val = d["raw_tc_json"]

    # A new sentence brings its own context, page and type: the old ones belong to the replaced sentence.
    ctx, src_url, etype = d["ctx"], d["src_url"], d["etype"]
    if d["quote"] and d["quote_sha256"] and d["quote_sha256"] != d["raw_quote_sha256"]:
        ctx, src_url = d["quote"], d["evidence_url"]
        ev = conn.execute("SELECT ev_type FROM evidence WHERE hotel_id=? AND is_current=1", (d["id"],)).fetchone()
        etype = str((ev and ev[0]) or "official_statement")

    return {
        "id": d["id"],
        "slug": d["slug"],
        "name": d["name"],
        "city": d["city"],
        "city_slug": d["city_slug"],
        "admin1": d["admin1"],
        "country_code": d["country_code"],
        "address": d["address"],
        "lat": d["lat"],
        "lon": d["lon"],
        "website": d["website"],
        "badge": d["badge"],
        "scope": (site_scope(d["scope"]) or fill_scope(conn, d["id"], str(d["quote"] or ""), qt_val)) if dirty & DIRTY_CORE else d["scope"],
        "cc": d["cc"],
        "certification": d["certification"],
        "quote": d["quote"],
        "evidence_url": d["evidence_url"],
        "assoc": d["raw_assoc_json"],
        "checked": d["checked"],
        "img": img_val,
        "qt": qt_val,
        "has_img": has_img,
        "score": d["score"],
        "rnd": d["rnd"],
        "ctx": ctx,
        "src_url": src_url,
        "etype": etype,
        "tc": tc_val,
        "links": links_val,
        "kapak": d["kapak"] if include_hidden else ready_cover(d["kapak"], img_val),
        "hold_reason": d["hold_reason"],
        "held_at": d["held_at"],
    }


def _get_hard_locked_holds(master_conn: sqlite3.Connection) -> set[str]:
    """G16: Hotel IDs with non-liftable hold/rejected decisions (never publishable by automated code)."""
    try:
        rows = master_conn.execute(
            """SELECT DISTINCT hotel_id FROM decisions
               WHERE field IN ('state', 'evidence')
                 AND LOWER(decision) IN ('hold', 'rejected')
                 AND COALESCE(liftable, 0) = 0"""
        ).fetchall()
        return {str(r[0]) for r in rows}
    except sqlite3.OperationalError:
        return set()


def _check_safety_gates(
    master_conn: sqlite3.Connection,
    baseline_sqlite_path: str,
    *,
    allow_drop: bool = False,
    enforce_locked_holds: bool = True,
) -> dict[str, Any]:
    """G7: Abort if published hotels drop >5% total or >20% in any country with >=10 baseline hotels."""
    hard_locked = _get_hard_locked_holds(master_conn) if enforce_locked_holds else set()
    new_by_cc = collections.Counter(
        r[1]
        for r in master_conn.execute("SELECT id, country_code FROM hotels WHERE state='published'")
        if str(r[0]) not in hard_locked
    )
    new_total = sum(new_by_cc.values())

    if baseline_sqlite_path and os.path.exists(baseline_sqlite_path):
        bconn = sqlite3.connect(baseline_sqlite_path)
        try:
            old_by_cc = collections.Counter(r[0] for r in bconn.execute("SELECT country_code FROM hotels"))
        finally:
            bconn.close()
    else:
        old_by_cc = collections.Counter(
            r[0] for r in master_conn.execute("SELECT country_code FROM hotels WHERE baseline_state='published'")
        )
    old_total = sum(old_by_cc.values())

    drop_pct = ((old_total - new_total) / old_total * 100.0) if old_total else 0.0
    country_alerts: list[dict[str, Any]] = []
    for cc, old_n in sorted(old_by_cc.items()):
        if old_n < 10:
            continue
        new_n = new_by_cc.get(cc, 0)
        c_drop = (old_n - new_n) / old_n * 100.0
        if c_drop > 20.0:
            country_alerts.append({"country_code": cc, "old": old_n, "new": new_n, "drop_pct": round(c_drop, 2)})

    passed = (drop_pct <= 5.0) and (not country_alerts)
    res = {
        "ok": passed or allow_drop,
        "passed": passed,
        "allow_drop": allow_drop,
        "old_total": old_total,
        "new_total": new_total,
        "total_drop_pct": round(drop_pct, 2),
        "country_alerts": country_alerts,
    }
    if not passed and not allow_drop:
        raise RuntimeError(f"G7 safety gate failed: {json.dumps(res)}")
    return res


def _write_swap_sql(out_path: str) -> None:
    lines = ["-- Generated __new atomic swap SQL (§7). Excludes subscribers, msg, _src, assets, i18n."]
    for tbl in SWAP_TABLES:
        if tbl in EXCLUDED_LIVE_TABLES:
            continue
        lines.append(f'DROP TABLE IF EXISTS "{tbl}__old";')
        lines.append(f'ALTER TABLE "{tbl}" RENAME TO "{tbl}__old";')
        lines.append(f'ALTER TABLE "{tbl}__new" RENAME TO "{tbl}";')
        lines.append(f'DROP TABLE IF EXISTS "{tbl}__old";')
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def build_site_sqlite(
    master_path: str,
    out_sqlite_path: str,
    *,
    include_i18n: bool = True,
    baseline_sqlite_path: str = "",
    enforce_safety_gates: bool = True,
    allow_drop: bool = False,
    swap_sql_path: str = "",
    force_from_tables: bool = False,
    enforce_locked_holds: bool | None = None,
) -> dict[str, Any]:
    """Rebuild all 10 site tables from master.sqlite into out_sqlite_path."""
    mconn = connect_master(master_path)
    if os.path.exists(out_sqlite_path):
        os.remove(out_sqlite_path)
    os.makedirs(os.path.dirname(os.path.abspath(out_sqlite_path)), exist_ok=True)
    oconn = sqlite3.connect(out_sqlite_path)
    try:
        # G10: Only recompute place counts when DIRTY_CORE changed (photo/link hides keep places byte-identical)
        any_core_dirty = (
            int(mconn.execute("SELECT COUNT(*) FROM hotels WHERE (dirty_mask & ?) != 0", (DIRTY_CORE,)).fetchone()[0]) > 0
        )
        apply_locks = (any_core_dirty or force_from_tables) if enforce_locked_holds is None else bool(enforce_locked_holds)

        gate_info = (
            _check_safety_gates(
                mconn,
                baseline_sqlite_path,
                allow_drop=allow_drop,
                enforce_locked_holds=apply_locks,
            )
            if enforce_safety_gates
            else {"ok": True, "skipped": True}
        )

        meta_rows = mconn.execute("SELECT tbl, ddl, col_order_json FROM schema_meta").fetchall()
        meta = {r["tbl"]: (r["ddl"], json.loads(r["col_order_json"])) for r in meta_rows}
        for tbl in SITE_TABLES:
            if tbl not in meta:
                raise RuntimeError(f"schema_meta missing table {tbl}")
            oconn.execute(meta[tbl][0])

        h_cols = meta["hotels"][1]
        hh_cols = meta["hotels_hold"][1]
        h_sql = f'INSERT INTO "hotels"({",".join(f"{chr(34)}{c}{chr(34)}" for c in h_cols)}) VALUES({",".join("?" for _ in h_cols)})'
        hh_sql = f'INSERT INTO "hotels_hold"({",".join(f"{chr(34)}{c}{chr(34)}" for c in hh_cols)}) VALUES({",".join("?" for _ in hh_cols)})'

        pub_count = 0
        hold_count = 0
        city_pub_counts: collections.Counter[str] = collections.Counter()
        city_hold_counts: collections.Counter[str] = collections.Counter()
        cc_pub_cities: dict[str, set[str]] = collections.defaultdict(set)
        cc_pub_counts: collections.Counter[str] = collections.Counter()
        cc_hold_cities: dict[str, set[str]] = collections.defaultdict(set)
        cc_hold_counts: collections.Counter[str] = collections.Counter()
        today_str = datetime.date.today().isoformat()
        hard_locked_holds = _get_hard_locked_holds(mconn) if apply_locks else set()

        for r in mconn.execute("SELECT * FROM hotels ORDER BY id"):
            state = r["state"]
            if state == "published" and str(r["id"]) in hard_locked_holds:
                state = "hold"
            if state == "published":
                rd = _hotel_row_dict(mconn, r, force_from_tables=force_from_tables)
                oconn.execute(h_sql, tuple(rd.get(c) for c in h_cols))
                pub_count += 1
                cs = str(rd.get("city_slug") or "")
                cc = str(rd.get("country_code") or "")
                if cs:
                    city_pub_counts[cs] += 1
                    if cc:
                        cc_pub_cities[cc].add(cs)
                if cc:
                    cc_pub_counts[cc] += 1
            elif state == "hold" or (state in ("review", "rejected") and r["baseline_state"] in ("published", "hold")):
                # every page that ever existed stays in hotels_hold: the site then sends visitors to the city page, not a 404
                rd = _hotel_row_dict(mconn, r, force_from_tables=force_from_tables)
                if not rd.get("held_at"):
                    rd["held_at"] = today_str
                if rd.get("hold_reason") is None:
                    rd["hold_reason"] = ""
                oconn.execute(hh_sql, tuple(rd.get(c) for c in hh_cols))
                hold_count += 1
                cs = str(rd.get("city_slug") or "")
                cc = str(rd.get("country_code") or "")
                if cs:
                    city_hold_counts[cs] += 1
                    if cc:
                        cc_hold_cities[cc].add(cs)
                if cc:
                    cc_hold_counts[cc] += 1

        def _insert_places(tbl: str, place_types: tuple[str, ...], row_fn: Any) -> None:
            cols = meta[tbl][1]
            ins = f'INSERT INTO "{tbl}"({",".join(f"{chr(34)}{c}{chr(34)}" for c in cols)}) VALUES({",".join("?" for _ in cols)})'
            seen: set[str] = set()
            rows = [dict(p) for pt in place_types for p in mconn.execute("SELECT * FROM places WHERE place_type=? ORDER BY key_id", (pt,))]
            for p in rows:
                key = str(p["key_id"])
                pd = row_fn(p) if key not in seen else None
                if pd is not None:
                    seen.add(key)
                    oconn.execute(ins, tuple(pd.get(c) for c in cols))

        if not any_core_dirty:
            _insert_places("cities", ("city",), lambda d: d)
            _insert_places("cities_hold", ("city_hold",), lambda d: d)
            _insert_places("countries", ("country",), lambda d: d)
            _insert_places("countries_hold", ("country_hold",), lambda d: d)
        else:
            def _city_live(d: dict[str, Any]) -> dict[str, Any] | None:
                c = city_pub_counts.get(str(d.get("slug") or ""), 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                return d

            def _city_hold(d: dict[str, Any]) -> dict[str, Any] | None:
                c = city_hold_counts.get(str(d.get("slug") or ""), 0)
                if c <= 0 or city_pub_counts.get(str(d.get("slug") or ""), 0) > 0:
                    return None
                d["hotel_count"] = c
                return d

            def _cc_live(d: dict[str, Any]) -> dict[str, Any] | None:
                cc = str(d.get("code") or "")
                c = cc_pub_counts.get(cc, 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                d["city_count"] = len(cc_pub_cities.get(cc, set()))
                return d

            def _cc_hold(d: dict[str, Any]) -> dict[str, Any] | None:
                cc = str(d.get("code") or "")
                c = cc_hold_counts.get(cc, 0)
                if c <= 0 or cc_pub_counts.get(cc, 0) > 0:
                    return None
                d["hotel_count"] = c
                d["city_count"] = len(cc_hold_cities.get(cc, set()))
                return d

            # a town moves between the live and the held table together with its hotels
            _insert_places("cities", ("city", "city_hold"), _city_live)
            _insert_places("cities_hold", ("city_hold", "city"), _city_hold)
            _insert_places("countries", ("country", "country_hold"), _cc_live)
            _insert_places("countries_hold", ("country_hold", "country"), _cc_hold)

        for r in mconn.execute("SELECT old, new FROM aliases WHERE kind='hotel' ORDER BY old"):
            oconn.execute("INSERT INTO hotel_alias(old, new) VALUES(?,?)", (r[0], r[1]))
        for r in mconn.execute("SELECT old, new FROM aliases WHERE kind='city' ORDER BY old"):
            oconn.execute("INSERT INTO city_alias(old, new) VALUES(?,?)", (r[0], r[1]))

        if include_i18n:
            for r in mconn.execute("SELECT k, json FROM i18n_store WHERE tbl='i18n' ORDER BY k"):
                oconn.execute("INSERT INTO i18n(lang, json) VALUES(?,?)", (r[0], r[1]))
            for r in mconn.execute("SELECT k, json FROM i18n_store WHERE tbl='i18n_src' ORDER BY k"):
                oconn.execute("INSERT INTO i18n_src(k, json) VALUES(?,?)", (r[0], r[1]))

        oconn.commit()
        if swap_sql_path:
            _write_swap_sql(swap_sql_path)

        return {
            "published": pub_count,
            "hold": hold_count,
            "any_core_dirty": any_core_dirty,
            "safety_gate": gate_info,
        }
    finally:
        mconn.close()
        oconn.close()


def _dedup_img_list(val: Any) -> tuple[Any, bool]:
    """Deduplicate intra-hotel identical photo URLs (mirrors UNIQUE(hotel_id, url) in normalized table)."""
    if not isinstance(val, list):
        return val, False
    seen: set[str] = set()
    out: list[Any] = []
    had_dup = False
    for el in val:
        u = el if isinstance(el, str) else (el[0] if isinstance(el, list) and el else None)
        if isinstance(u, str):
            us = u.strip()
            if us in seen:
                had_dup = True
                continue
            seen.add(us)
            if isinstance(el, list):
                norm_el = [us] + list(el[1:])
                out.append(norm_el)
            else:
                out.append(us)
        else:
            out.append(el)
    return out, had_dup


def _exact_json_eq(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_exact_json_eq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_exact_json_eq(x, y) for x, y in zip(a, b))
    return a == b


def verify_g11_roundtrip(
    master_path: str,
    live_sqlite_path: str,
    *,
    prep_temp_copy: bool = False,
) -> dict[str, Any]:
    """G11 dry-run verifier: force-serialize `img` & `links` from tables for ALL hotels and semantically diff vs live D1."""
    tmp_dir = ""
    work_master = master_path
    if prep_temp_copy:
        tmp_dir = tempfile.mkdtemp(prefix="g11_dry_")
        work_master = os.path.join(tmp_dir, "master_copy.sqlite")
        shutil.copy2(master_path, work_master)
        from gfcore.links import run_links_checks
        from gfcore.photos import run_deterministic_photo_checks

        run_links_checks(work_master)
        run_deterministic_photo_checks(work_master)

    mconn = connect_master(work_master)
    lconn = sqlite3.connect(live_sqlite_path)
    lconn.row_factory = sqlite3.Row
    try:
        live_map: dict[str, dict[str, Any]] = {}
        for tbl in ("hotels", "hotels_hold"):
            for r in lconn.execute(f"SELECT id, img, links FROM {tbl}"):
                live_map[str(r["id"])] = {"img": r["img"], "links": r["links"]}

        total_checked = 0
        p1_img_diffs = 0
        p1_links_diffs = 0
        p1_img_shape_notes: collections.Counter[str] = collections.Counter()
        p1_img_diff_reasons: collections.Counter[str] = collections.Counter()
        p1_links_key_notes: collections.Counter[str] = collections.Counter()
        p1_intra_dup_img_hotels = 0

        p2_hidden_links_removed = 0
        p2_unexpected_links_diffs = 0
        p2_flag_diffs = 0
        p2_hidden_img_removed = 0
        p2_unexpected_img_diffs = 0
        p2_bad_img_shapes = 0

        for r in mconn.execute("SELECT * FROM hotels ORDER BY id"):
            hid = str(r["id"])
            if hid not in live_map:
                continue
            total_checked += 1
            live_img_raw = live_map[hid]["img"]
            live_links_raw = live_map[hid]["links"]
            live_img_obj = _safe_json_loads(live_img_raw, None) if live_img_raw not in (None, "") else live_img_raw
            live_links_obj = _safe_json_loads(live_links_raw, None) if live_links_raw not in (None, "") else live_links_raw

            # Pass 1: include_hidden=True (must match live D1 semantically!)
            p1_img_s, _ = _serialize_img(mconn, hid, live_img_raw, include_hidden=True)
            p1_links_s = _serialize_links(mconn, hid, live_links_raw, r["links_flags_json"], include_hidden=True)
            p1_img_obj = _safe_json_loads(p1_img_s, None) if p1_img_s not in (None, "") else p1_img_s
            p1_links_obj = _safe_json_loads(p1_links_s, None) if p1_links_s not in (None, "") else p1_links_s

            exp_img_obj, had_dup = _dedup_img_list(live_img_obj)
            if had_dup:
                p1_intra_dup_img_hotels += 1
            if not _exact_json_eq(exp_img_obj, p1_img_obj):
                p1_img_diffs += 1
                if isinstance(exp_img_obj, list) and isinstance(p1_img_obj, list):
                    def _eu(el: Any) -> str:
                        return str(el[0]).strip() if isinstance(el, list) and el else str(el).strip()

                    e_map = {_eu(el): el for el in exp_img_obj}
                    p_map = {_eu(el): el for el in p1_img_obj}
                    if set(p_map.keys()) - set(e_map.keys()):
                        p1_img_diff_reasons["extra_url"] += 1
                    if set(e_map.keys()) - set(p_map.keys()):
                        p1_img_diff_reasons["missing_url"] += 1
                    if [_eu(el) for el in exp_img_obj] != [_eu(el) for el in p1_img_obj] and set(e_map.keys()) == set(p_map.keys()):
                        p1_img_diff_reasons["order_mismatch"] += 1
                    for u in set(e_map.keys()) & set(p_map.keys()):
                        el, pl = e_map[u], p_map[u]
                        if type(el) is not type(pl) or (isinstance(el, list) and isinstance(pl, list) and len(el) != len(pl)):
                            p1_img_diff_reasons["fmt_mismatch"] += 1
                        elif isinstance(el, list) and isinstance(pl, list):
                            if len(el) >= 3 and (el[1] != pl[1] or el[2] != pl[2]):
                                p1_img_diff_reasons["dim_mismatch"] += 1
                            if len(el) >= 4 and el[3] != pl[3]:
                                p1_img_diff_reasons["rank_mismatch"] += 1
                else:
                    p1_img_diff_reasons["type_mismatch"] += 1
                if isinstance(exp_img_obj, list) and exp_img_obj:
                    e0 = exp_img_obj[0]
                    p1_img_shape_notes[f"live_{type(e0).__name__}_{len(e0) if isinstance(e0, list) else 0}"] += 1
                else:
                    p1_img_shape_notes[f"live_{type(exp_img_obj).__name__}"] += 1

            if not _exact_json_eq(live_links_obj, p1_links_obj):
                p1_links_diffs += 1
                if isinstance(live_links_obj, dict) and isinstance(p1_links_obj, dict):
                    for k in set(live_links_obj.keys()) - set(p1_links_obj.keys()):
                        p1_links_key_notes[f"missing:{k}:{type(live_links_obj[k]).__name__}"] += 1
                    for k in set(p1_links_obj.keys()) - set(live_links_obj.keys()):
                        p1_links_key_notes[f"extra:{k}:{type(p1_links_obj[k]).__name__}"] += 1
                    for k in set(live_links_obj.keys()) & set(p1_links_obj.keys()):
                        if not _exact_json_eq(live_links_obj[k], p1_links_obj[k]):
                            p1_links_key_notes[f"mismatch:{k}:{type(live_links_obj[k]).__name__}->{type(p1_links_obj[k]).__name__}"] += 1
                else:
                    p1_links_key_notes[f"type:{type(live_links_obj).__name__}->{type(p1_links_obj).__name__}"] += 1

            # Pass 2: include_hidden=False (only hidden rows may disappear; flags preserved 100%)
            p2_img_s, _ = _serialize_img(mconn, hid, live_img_raw, include_hidden=False)
            p2_links_s = _serialize_links(mconn, hid, live_links_raw, r["links_flags_json"], include_hidden=False)
            p2_img_obj = _safe_json_loads(p2_img_s, None) if p2_img_s not in (None, "") else p2_img_s
            p2_links_obj = _safe_json_loads(p2_links_s, None) if p2_links_s not in (None, "") else p2_links_s

            hidden_links = {
                str(x[0]) for x in mconn.execute("SELECT provider FROM links WHERE hotel_id=? AND status='hide'", (hid,))
            }
            if isinstance(live_links_obj, dict) and isinstance(p2_links_obj, dict):
                for fk in LINK_FLAG_KEYS:
                    if fk in live_links_obj:
                        if fk not in p2_links_obj or not _exact_json_eq(live_links_obj[fk], p2_links_obj[fk]):
                            p2_flag_diffs += 1
                for k, v in live_links_obj.items():
                    if k in LINK_FLAG_KEYS:
                        continue
                    if k not in p2_links_obj:
                        if k in hidden_links:
                            p2_hidden_links_removed += 1
                        else:
                            p2_unexpected_links_diffs += 1
                    elif not _exact_json_eq(v, p2_links_obj[k]):
                        p2_unexpected_links_diffs += 1
                for k in set(p2_links_obj.keys()) - set(live_links_obj.keys()):
                    p2_unexpected_links_diffs += 1
            elif not _exact_json_eq(live_links_obj, p2_links_obj):
                p2_unexpected_links_diffs += 1

            hidden_urls = {
                str(x[0]).strip() for x in mconn.execute("SELECT url FROM photos WHERE hotel_id=? AND status='hide'", (hid,))
            }
            if isinstance(exp_img_obj, list) and isinstance(p2_img_obj, list):
                def _url_of(el: Any) -> str:
                    return str(el[0]).strip() if isinstance(el, list) and el else str(el).strip()

                p2_by_u = {_url_of(el): el for el in p2_img_obj}
                for el in exp_img_obj:
                    u = _url_of(el)
                    if u not in p2_by_u:
                        if u in hidden_urls:
                            p2_hidden_img_removed += 1
                        else:
                            p2_unexpected_img_diffs += 1
                    else:
                        pel = p2_by_u[u]
                        if isinstance(el, list) and isinstance(pel, list):
                            if len(el) != len(pel):
                                p2_bad_img_shapes += 1
                            elif len(el) >= 3 and (el[1] != pel[1] or el[2] != pel[2]):
                                # Allow dimension fill when original live width/height was 0 or None
                                if (el[1] not in (0, None) and el[1] != pel[1]) or (el[2] not in (0, None) and el[2] != pel[2]):
                                    p2_unexpected_img_diffs += 1
                for u in p2_by_u:
                    if u not in {_url_of(el) for el in exp_img_obj}:
                        p2_unexpected_img_diffs += 1
            elif not _exact_json_eq(exp_img_obj, p2_img_obj):
                p2_unexpected_img_diffs += 1

        ok = (
            p1_img_diffs == 0
            and p1_links_diffs == 0
            and p2_unexpected_links_diffs == 0
            and p2_flag_diffs == 0
            and p2_unexpected_img_diffs == 0
            and p2_bad_img_shapes == 0
        )
        return {
            "ok": ok,
            "hotels_checked": total_checked,
            "pass1_include_hidden": {
                "img_diffs": p1_img_diffs,
                "links_diffs": p1_links_diffs,
                "intra_hotel_dup_img_hotels": p1_intra_dup_img_hotels,
                "img_shape_notes": dict(p1_img_shape_notes),
                "img_diff_reasons": dict(p1_img_diff_reasons),
                "links_key_notes": dict(p1_links_key_notes),
            },
            "pass2_exclude_hidden": {
                "hidden_links_removed": p2_hidden_links_removed,
                "unexpected_links_diffs": p2_unexpected_links_diffs,
                "flag_diffs": p2_flag_diffs,
                "hidden_img_removed": p2_hidden_img_removed,
                "unexpected_img_diffs": p2_unexpected_img_diffs,
                "bad_img_shapes": p2_bad_img_shapes,
            },
        }
    finally:
        mconn.close()
        lconn.close()
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _pk_cols(conn: sqlite3.Connection, table: str) -> list[str]:
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    pks = sorted([r for r in info if r[5] > 0], key=lambda r: r[5])
    if pks:
        return [r[1] for r in pks]
    return [r[1] for r in info]


def diff_site_dbs(expected_sqlite: str, actual_sqlite: str, manifest_path: str = "") -> dict[str, Any]:
    """Compare all 10 site tables row-by-row & column-by-column (strict value + type equality)."""
    econn = sqlite3.connect(expected_sqlite)
    aconn = sqlite3.connect(actual_sqlite)
    total_diffs = 0
    tbl_report: dict[str, Any] = {}
    manifest_ok = True
    try:
        manifest: dict[str, Any] = {}
        if manifest_path and os.path.exists(manifest_path):
            manifest = json.load(open(manifest_path, encoding="utf-8"))

        for tbl in SITE_TABLES:
            ecols = [r[1] for r in econn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            acols = [r[1] for r in aconn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            if ecols != acols:
                tbl_report[tbl] = {"ok": False, "issue": "column_mismatch", "expected_cols": len(ecols), "actual_cols": len(acols)}
                total_diffs += 1
                continue
            pks = _pk_cols(econn, tbl)
            order_by = ", ".join(f'"{c}"' for c in pks)
            erows = econn.execute(f'SELECT * FROM "{tbl}" ORDER BY {order_by}').fetchall()
            arows = aconn.execute(f'SELECT * FROM "{tbl}" ORDER BY {order_by}').fetchall()
            en, an = len(erows), len(arows)
            row_diffs = 0
            col_diff_counts: collections.Counter[str] = collections.Counter()
            if en != an:
                row_diffs += abs(en - an)
            for er, ar in zip(erows, arows):
                if er != ar:
                    row_diffs += 1
                    for i, c in enumerate(ecols):
                        if type(er[i]) is not type(ar[i]) or er[i] != ar[i]:
                            col_diff_counts[c] += 1
                else:
                    for i, c in enumerate(ecols):
                        if type(er[i]) is not type(ar[i]):
                            row_diffs += 1
                            col_diff_counts[c] += 1
                            break

            cb_ok = True
            float_fmt_note: dict[str, list[int]] = {}
            if manifest:
                col_types = {r[1]: str(r[2] or "").upper() for r in aconn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
                exp_n = (manifest.get("tables") or {}).get(tbl)
                exp_cb = ((manifest.get("column_bytes") or {}).get(tbl) or {}).get("bytes") or {}
                _, act_cb = _compute_table_col_bytes(aconn, tbl)
                cb_diffs = {c: [int(eb), act_cb.get(c)] for c, eb in exp_cb.items() if act_cb.get(c) != int(eb)}
                if cb_diffs:
                    _, act_py = _compute_table_col_bytes_py(aconn, tbl)
                    py_diffs = {c: [int(eb), act_py.get(c)] for c, eb in exp_cb.items() if act_py.get(c) != int(eb)}
                    if not py_diffs:
                        cb_diffs = {}
                    else:
                        non_float = {
                            c: d for c, d in cb_diffs.items()
                            if "REAL" not in col_types.get(c, "") and "FLOAT" not in col_types.get(c, "") and "DOUB" not in col_types.get(c, "")
                        }
                        float_fmt_note = {c: d for c, d in cb_diffs.items() if c not in non_float}
                        cb_diffs = non_float if row_diffs == 0 else cb_diffs
                if (exp_n is not None and an != int(exp_n)) or cb_diffs:
                    cb_ok = False
                    manifest_ok = False

            total_diffs += row_diffs + (0 if cb_ok else 1)
            tbl_report[tbl] = {
                "ok": (row_diffs == 0 and cb_ok),
                "expected_rows": en,
                "actual_rows": an,
                "row_diffs": row_diffs,
                "col_diff_counts": dict(col_diff_counts),
                "manifest_ok": cb_ok,
                "float_fmt_note": float_fmt_note,
            }
    finally:
        econn.close()
        aconn.close()

    return {
        "diff_count": total_diffs,
        "manifest_ok": manifest_ok,
        "ok": (total_diffs == 0 and manifest_ok),
        "tables": tbl_report,
    }


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.release")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("verify")
    p_ver.add_argument("--master", required=True)
    p_ver.add_argument("--against", required=True)
    p_ver.add_argument("--manifest", default="")
    p_ver.add_argument("--out-sqlite", default="/tmp/rebuilt_site.sqlite")
    p_ver.add_argument("--out-report", default="")

    p_g11 = sub.add_parser("verify-g11")
    p_g11.add_argument("--master", required=True)
    p_g11.add_argument("--against", required=True)
    p_g11.add_argument("--prep-temp", action="store_true")
    p_g11.add_argument("--out-report", default="")

    p_bld = sub.add_parser("build")
    p_bld.add_argument("--master", required=True)
    p_bld.add_argument("--out-sqlite", required=True)
    p_bld.add_argument("--baseline", default="")
    p_bld.add_argument("--swap-sql", default="")
    p_bld.add_argument("--allow-drop", action="store_true")
    p_bld.add_argument("--no-i18n", action="store_true")

    args = ap.parse_args()
    if args.cmd == "verify":
        build_info = build_site_sqlite(
            args.master,
            args.out_sqlite,
            include_i18n=True,
            baseline_sqlite_path=args.against,
            enforce_safety_gates=False,
        )
        diff = diff_site_dbs(args.against, args.out_sqlite, manifest_path=args.manifest)
        report = {"build": build_info, **diff}
        if args.out_report:
            os.makedirs(os.path.dirname(os.path.abspath(args.out_report)), exist_ok=True)
            with open(args.out_report, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
                f.write("\n")
        print(json.dumps(report), flush=True)
        if not diff["ok"]:
            sys.exit(1)
    elif args.cmd == "verify-g11":
        report = verify_g11_roundtrip(args.master, args.against, prep_temp_copy=args.prep_temp)
        if args.out_report:
            os.makedirs(os.path.dirname(os.path.abspath(args.out_report)), exist_ok=True)
            with open(args.out_report, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
                f.write("\n")
        print(json.dumps(report), flush=True)
        if not report["ok"]:
            sys.exit(1)
    elif args.cmd == "build":
        res = build_site_sqlite(
            args.master,
            args.out_sqlite,
            include_i18n=not args.no_i18n,
            baseline_sqlite_path=args.baseline,
            enforce_safety_gates=True,
            allow_drop=args.allow_drop,
            swap_sql_path=args.swap_sql,
        )
        print(json.dumps(res), flush=True)


if __name__ == "__main__":
    _cli()
