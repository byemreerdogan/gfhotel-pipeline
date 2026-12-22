"""Unit tests for Stage 4 master.py, release.py, and status.py (§3, §5, §7, G3, G7, F1)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from gfcore.master import (
    SITE_TABLES,
    _compute_table_col_bytes,
    apply_human_decisions,
    file_sha256,
    import_live_d1,
    merge_judge_results,
    quote_sha256,
    verify_sqlite_against_manifest,
)
from gfcore.release import build_site_sqlite, diff_site_dbs
from gfcore.status import build_status_snapshot, render_status_markdown

LIVE_DDL = {
    "hotels": """CREATE TABLE hotels (
        id TEXT PRIMARY KEY, slug TEXT, name TEXT, city TEXT, city_slug TEXT, admin1 TEXT,
        country_code TEXT, address TEXT, lat REAL, lon REAL, website TEXT, badge TEXT,
        scope TEXT, cc TEXT, certification TEXT, quote TEXT, evidence_url TEXT, assoc TEXT,
        checked TEXT, img TEXT, qt TEXT, has_img INTEGER, score INTEGER, rnd REAL,
        ctx TEXT, src_url TEXT, etype TEXT, tc TEXT, links TEXT, kapak INTEGER
    )""",
    "hotels_hold": """CREATE TABLE hotels_hold (
        id TEXT PRIMARY KEY, slug TEXT, name TEXT, city TEXT, city_slug TEXT, admin1 TEXT,
        country_code TEXT, address TEXT, lat REAL, lon REAL, website TEXT, badge TEXT,
        scope TEXT, cc TEXT, certification TEXT, quote TEXT, evidence_url TEXT, assoc TEXT,
        checked TEXT, img TEXT, qt TEXT, has_img INTEGER, score INTEGER, rnd REAL,
        ctx TEXT, src_url TEXT, etype TEXT, tc TEXT, links TEXT, hold_reason TEXT, held_at TEXT
    )""",
    "cities": """CREATE TABLE cities (
        slug TEXT PRIMARY KEY, name TEXT, admin1 TEXT, country_code TEXT,
        hotel_count INTEGER, lat REAL, lon REAL, img TEXT, page TEXT
    )""",
    "cities_hold": """CREATE TABLE cities_hold (
        slug TEXT PRIMARY KEY, name TEXT, admin1 TEXT, country_code TEXT,
        hotel_count INTEGER, lat REAL, lon REAL, img TEXT, page TEXT, held_at TEXT
    )""",
    "countries": """CREATE TABLE countries (
        code TEXT PRIMARY KEY, slug TEXT, name TEXT, hotel_count INTEGER, city_count INTEGER, img TEXT
    )""",
    "countries_hold": """CREATE TABLE countries_hold (
        code TEXT PRIMARY KEY, slug TEXT, name TEXT, hotel_count INTEGER, city_count INTEGER, img TEXT, held_at TEXT
    )""",
    "hotel_alias": "CREATE TABLE hotel_alias (old TEXT PRIMARY KEY, new TEXT)",
    "city_alias": "CREATE TABLE city_alias (old TEXT PRIMARY KEY, new TEXT)",
    "i18n": "CREATE TABLE i18n (lang TEXT PRIMARY KEY, json TEXT)",
    "i18n_src": "CREATE TABLE i18n_src (k TEXT PRIMARY KEY, json TEXT)",
}


def _make_synthetic_live_d1(tmp_path: Path, *, num_it_hotels: int = 12) -> tuple[Path, Path]:
    db_path = tmp_path / "live_d1.sqlite"
    conn = sqlite3.connect(str(db_path))
    for tbl in SITE_TABLES:
        conn.execute(LIVE_DDL[tbl])

    for i in range(num_it_hotels):
        hid = f"h-{i:03d}"
        sl = f"hotel-alpha-{i:03d}-rome"
        q = f"We serve fresh gluten-free breakfast item {i} every morning."
        conn.execute(
            "INSERT INTO hotels VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                hid, sl, f"Hotel Alpha {i}", "Rome", "rome-it", None if i % 2 == 0 else "",
                "IT", f"Via Roma {i}", 41.9 + i * 0.001, 12.49, f"https://hotel{i}.it", "official",
                '["breakfast"]', "not_mentioned", None, q, f"https://hotel{i}.it/breakfast", "[]",
                "2026-12-10", json.dumps([f"https://hotel{i}.it/cover.jpg"]),
                json.dumps({"de": f"DE {i}", "es": f"ES {i}"}, separators=(",", ":")),
                1, 10, 0.123456, f"ctx {i}", f"https://hotel{i}.it/src", "official_statement",
                json.dumps({"de": f"TC {i}"}), json.dumps({"booking": f"https://booking.com/h/{i}"}),
                None if i % 3 else 1,
            ),
        )
    conn.execute(
        "INSERT INTO hotels_hold VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "hh-001", "hotel-held-milan", "Hotel Held", "Milan", "milan-it", "",
            "IT", "Via Milano 1", 45.46, 9.19, "https://held.it", "official",
            '["breakfast"]', "warning_stated", None, "Old gluten-free quote.", "https://held.it/faq", "[]",
            "2026-12-01", "[]", "{}", 0, 5, 0.5, "ctx", "https://held.it/faq", "official_statement",
            "{}", "{}", "guest_review_only", "2026-12-12",
        ),
    )
    conn.execute("INSERT INTO cities VALUES ('rome-it','Rome','','IT',?,41.9,12.49,'[]','{}')", (num_it_hotels,))
    conn.execute("INSERT INTO cities_hold VALUES ('milan-it','Milan','','IT',1,45.46,9.19,'[]','{}','2026-12-12')")
    conn.execute("INSERT INTO countries VALUES ('IT','italy','Italy',?,1,'[]')", (num_it_hotels,))
    conn.execute("INSERT INTO countries_hold VALUES ('IT','italy','Italy',1,1,'[]','2026-12-12')")
    conn.execute("INSERT INTO hotel_alias VALUES ('old-slug','hotel-alpha-000-rome')")
    conn.execute("INSERT INTO city_alias VALUES ('roma-it','rome-it')")
    conn.execute("INSERT INTO i18n VALUES ('en','{\"k\":\"v\"}')")
    conn.execute("INSERT INTO i18n_src VALUES ('src','{\"k\":\"v\"}')")
    conn.commit()

    tables_n = {}
    col_bytes = {}
    for tbl in SITE_TABLES:
        n, cb = _compute_table_col_bytes(conn, tbl)
        tables_n[tbl] = n
        col_bytes[tbl] = {"n": n, "bytes": cb}
    conn.close()

    man_path = tmp_path / "manifest.json"
    man = {
        "source": "synthetic",
        "date": "2026-12-22",
        "tables": tables_n,
        "sha256_sqlite": file_sha256(str(db_path)),
        "column_bytes": col_bytes,
    }
    man_path.write_text(json.dumps(man, indent=2), encoding="utf-8")
    return db_path, man_path


def test_stage4_manifest_verify_and_roundtrip_zero_diff(tmp_path: Path) -> None:
    live_db, man_path = _make_synthetic_live_d1(tmp_path)
    master_db = tmp_path / "master.sqlite"
    rebuilt_db = tmp_path / "rebuilt.sqlite"

    # 1. Manifest check passes; tampered manifest fails
    ok_res = verify_sqlite_against_manifest(str(live_db), str(man_path))
    assert ok_res["ok"] is True and ok_res["sha_ok"] is True

    bad_man = tmp_path / "bad_manifest.json"
    bm = json.loads(man_path.read_text(encoding="utf-8"))
    bm["tables"]["hotels"] += 1
    bad_man.write_text(json.dumps(bm), encoding="utf-8")
    assert verify_sqlite_against_manifest(str(live_db), str(bad_man))["ok"] is False

    # 2. Seed decisions + claude_keep + c_covers progress
    seed_path = tmp_path / "seed.json"
    seed_path.write_text(json.dumps({
        "hold_2026_12_12": [{"id": "hh-001", "slug": "hotel-held-milan", "hold_reason": "guest_review_only", "held_at": "2026-12-12"}],
        "claude_2026_12_11": [{"slug": "hotel-alpha-002-rome", "action": "hold", "reason": "manual check"}],
    }), encoding="utf-8")
    ck_path = tmp_path / "claude_keep.json"
    ck_path.write_text(json.dumps({"h-000": {"by": "both_models"}}), encoding="utf-8")
    cov_path = tmp_path / "progress.jsonl"
    cov_path.write_text(
        json.dumps({"slug": "hotel-alpha-000-rome", "status": "ok", "old_url": "https://hotel0.it/cover.jpg", "cat": "exterior"}) + "\n"
        + json.dumps({"slug": "hotel-alpha-001-rome", "status": "no_good", "old_url": "https://hotel1.it/cover.jpg", "old_cat": "logo"}) + "\n",
        encoding="utf-8",
    )

    imp = import_live_d1(
        str(master_db), str(live_db), str(man_path),
        decisions_seed_path=str(seed_path),
        claude_keep_path=str(ck_path),
        cover_progress_path=str(cov_path),
    )
    assert imp["live_hotels"] == 12
    assert imp["hold_hotels"] == 1
    assert imp["decisions_imported"] == 3
    assert imp["covers_imported"] == 2

    # 3. Rebuild ALL 10 tables & verify STRICT 0-diff!
    build_site_sqlite(str(master_db), str(rebuilt_db), baseline_sqlite_path=str(live_db), enforce_safety_gates=False)
    diff = diff_site_dbs(str(live_db), str(rebuilt_db), manifest_path=str(man_path))
    assert diff["ok"] is True, diff
    assert diff["diff_count"] == 0
    assert diff["manifest_ok"] is True

    # 4. Status snapshot is strictly numeric (ZERO hotel names/URLs/quotes!)
    snap = build_status_snapshot(str(master_db))
    md = render_status_markdown(snap)
    blob = json.dumps(snap) + md
    assert "Hotel Alpha" not in blob
    assert "hotel0.it" not in blob
    assert "gluten-free breakfast" not in blob
    assert snap["total_hotels"] == 13
    assert snap["checks"]["photos"]["ok"] == 1
    assert snap["checks"]["photos"]["hide"] == 1


def test_g3_decisions_supremacy_f1_quote_sha_and_g7_safety_gate(tmp_path: Path) -> None:
    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=12)
    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))

    # G3: lock h-000 as human published override
    apply_human_decisions(str(master_db), [{"id": "h-000", "field": "state", "decision": "published", "reason": "Verified manually", "actor": "emre"}])
    # Attempt automated reject on h-000 (MUST NOT change state!) and quote change on h-001 (F1!)
    mres = merge_judge_results(str(master_db), [
        {"id": "h-000", "decision": "rejected", "by": "rules", "reject_codes": ["blog_or_event_url"], "quote": "Ignored quote."},
        {"id": "h-001", "decision": "published", "by": "primary", "quote": "Brand new gluten-free dinner sentence from today.", "evidence_url": "https://hotel1.it/dining", "scope": ["restaurant"]},
    ], run_id="test-merge-1")
    assert mres["g3_locked"] == 1
    assert mres["f1_stale_tr"] == 1

    conn = sqlite3.connect(str(master_db))
    conn.row_factory = sqlite3.Row
    h0 = conn.execute("SELECT state FROM hotels WHERE id='h-000'").fetchone()
    assert h0["state"] == "published"  # G3 held!
    h1 = conn.execute("SELECT quote_sha256, raw_qt_json, raw_tc_json FROM hotels WHERE id='h-001'").fetchone()
    assert h1["quote_sha256"] == quote_sha256("Brand new gluten-free dinner sentence from today.")
    assert h1["raw_qt_json"] is None and h1["raw_tc_json"] is None  # F1 cleared stale translations!
    tr_chk = conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-001' AND field='translations'").fetchone()
    assert tr_chk["status"] == "pending" and tr_chk["rule_no"] == "f1_quote_changed"
    conn.close()

    # G7: reject >20% country drop (drop 4 of 12 IT hotels = 33%)
    merge_judge_results(str(master_db), [
        {"id": f"h-{i:03d}", "decision": "hold", "by": "rules", "reject_codes": ["no_gf"]}
        for i in range(2, 6)
    ])
    with pytest.raises(RuntimeError, match="G7 safety gate failed"):
        build_site_sqlite(str(master_db), str(tmp_path / "blocked_out.sqlite"), baseline_sqlite_path=str(live_db), enforce_safety_gates=True)

    # Explicit allow_drop bypasses gate and dynamically recomputes city/country counts (C8)
    out_ok = tmp_path / "allowed_out.sqlite"
    swap_sql = tmp_path / "swap.sql"
    res = build_site_sqlite(
        str(master_db), str(out_ok), baseline_sqlite_path=str(live_db),
        enforce_safety_gates=True, allow_drop=True, swap_sql_path=str(swap_sql),
    )
    assert res["published"] == 8 and res["hold"] == 5
    sql_txt = swap_sql.read_text(encoding="utf-8")
    assert "subscribers" not in sql_txt.split("\n", 1)[1]
    assert 'ALTER TABLE "i18n"' not in sql_txt
    oconn = sqlite3.connect(str(out_ok))
    assert oconn.execute("SELECT hotel_count FROM cities WHERE slug='rome-it'").fetchone()[0] == 8
    assert oconn.execute("SELECT hotel_count FROM countries WHERE code='IT'").fetchone()[0] == 8
    oconn.close()
