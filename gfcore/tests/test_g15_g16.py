"""Unit tests for G15 (risk-ordered judging) and G16 (27 locked holds with liftable semantics)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from gfcore.extract import EvidencePacket
from gfcore.judge import JudgePool, judge_items
from gfcore.master import (
    apply_human_decisions,
    connect_master,
    merge_judge_results,
)
from gfcore.release import build_site_sqlite
from gfcore.rules import g15_priority_key, sort_items_g15


def _pkt(url: str, quote: str, *, page_title: str = "Hotel Dining", section: str = "dining") -> dict:
    return EvidencePacket(
        page_url=url,
        page_title=page_title,
        lang="en",
        menu_section=section,
        zone="body",
        heading_path="Breakfast",
        paragraph=quote,
        prev_paragraph="",
        next_paragraph="",
        faq_question="",
        faq_answer="",
        quote=quote,
        quote_sha256="sha_" + section,
        strength="strong",
    ).to_dict()


def _verdict(iid: str, quote: str = "We offer dedicated gluten-free breakfast options daily.") -> dict:
    return {
        "id": iid,
        "is_lodging": "yes",
        "is_this_hotel": "yes",
        "page_kind": "hotel_dining",
        "provider": "hotel",
        "offers_gf": "yes",
        "commitment": "explicit_offer",
        "cross_contamination": "none_stated",
        "warning_quote": "",
        "location_match": "matches",
        "evidence_type": "hotel_statement",
        "scope": ["breakfast"],
        "quote": quote,
        "confidence": "high",
    }


def _seed_master_for_g16(path: Path) -> None:
    conn = connect_master(str(path))
    try:
        conn.execute(
            "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
            (
                "hotels",
                'CREATE TABLE "hotels" (id TEXT PRIMARY KEY, slug TEXT, name TEXT, city TEXT, city_slug TEXT, country_code TEXT, website TEXT, quote TEXT, evidence_url TEXT, checked TEXT, has_img INTEGER, img TEXT, qt TEXT, tc TEXT, links TEXT, assoc TEXT, badge TEXT, scope TEXT, cc TEXT, certification TEXT, lat REAL, lon REAL, address TEXT, admin1 TEXT, score INTEGER, rnd REAL, kapak INTEGER, ctx TEXT, src_url TEXT, etype TEXT)',
                json.dumps([
                    "id", "slug", "name", "city", "city_slug", "country_code", "website", "quote",
                    "evidence_url", "checked", "has_img", "img", "qt", "tc", "links", "assoc",
                    "badge", "scope", "cc", "certification", "lat", "lon", "address", "admin1",
                    "score", "rnd", "kapak", "ctx", "src_url", "etype",
                ]),
            ),
        )
        conn.execute(
            "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
            (
                "hotels_hold",
                'CREATE TABLE "hotels_hold" (id TEXT PRIMARY KEY, slug TEXT, name TEXT, city TEXT, city_slug TEXT, country_code TEXT, website TEXT, quote TEXT, evidence_url TEXT, checked TEXT, has_img INTEGER, img TEXT, qt TEXT, tc TEXT, links TEXT, assoc TEXT, badge TEXT, scope TEXT, cc TEXT, certification TEXT, lat REAL, lon REAL, address TEXT, admin1 TEXT, score INTEGER, rnd REAL, kapak INTEGER, ctx TEXT, src_url TEXT, etype TEXT, hold_reason TEXT, held_at TEXT)',
                json.dumps([
                    "id", "slug", "name", "city", "city_slug", "country_code", "website", "quote",
                    "evidence_url", "checked", "has_img", "img", "qt", "tc", "links", "assoc",
                    "badge", "scope", "cc", "certification", "lat", "lon", "address", "admin1",
                    "score", "rnd", "kapak", "ctx", "src_url", "etype", "hold_reason", "held_at",
                ]),
            ),
        )
        for tbl in ("cities", "cities_hold", "countries", "countries_hold"):
            conn.execute(
                "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
                (tbl, f'CREATE TABLE "{tbl}" (slug TEXT PRIMARY KEY, name TEXT, hotel_count INTEGER)', json.dumps(["slug", "name", "hotel_count"])),
            )
        for tbl in ("hotel_alias", "city_alias"):
            conn.execute(
                "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
                (tbl, f'CREATE TABLE "{tbl}" (old TEXT PRIMARY KEY, new TEXT)', json.dumps(["old", "new"])),
            )
        conn.execute(
            "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
            ("i18n", 'CREATE TABLE "i18n" (lang TEXT PRIMARY KEY, json TEXT)', json.dumps(["lang", "json"])),
        )
        conn.execute(
            "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
            ("i18n_src", 'CREATE TABLE "i18n_src" (k TEXT PRIMARY KEY, json TEXT)', json.dumps(["k", "json"])),
        )
        for i in range(1, 28):
            hid = f"h{i:02d}"
            conn.execute(
                """INSERT INTO hotels(
                    id, slug, name, city, city_slug, country_code, website, state, baseline_state,
                    quote, evidence_url, checked, imported_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,'published','published','We offer gluten-free breakfast daily.',?, '2026-12-01', '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')""",
                (hid, f"hotel-{i:02d}", f"Hotel {i:02d}", "Test City", "test-city", "DE", f"https://hotel-{i:02d}.example/", f"https://hotel-{i:02d}.example/dining"),
            )
            conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES(?, 'evidence', 'pending')", (hid,))
        conn.commit()
    finally:
        conn.close()


def test_g15_priority_tiers_and_judge_order(monkeypatch) -> None:
    good_q = "We offer dedicated gluten-free breakfast options every morning."
    items = [
        {
            "id": "t4_hold", "name": "Hold Hotel", "city": "Smalltown", "country_code": "AT",
            "website": "https://hold.example/", "evidence_url": "https://hold.example/gf",
            "prior_quote": good_q, "is_live_hotel": False, "prior_decision": "hold",
            "packets": [_pkt("https://hold.example/gf", good_q, page_title="Hold Hotel")],
        },
        {
            "id": "t3_other", "name": "Alpine Lodge", "city": "Smalltown", "country_code": "AT",
            "website": "https://alpine.example/", "evidence_url": "https://alpine.example/gf",
            "prior_quote": good_q, "is_live_hotel": True, "city_hotel_count": 2,
            "packets": [_pkt("https://alpine.example/gf", good_q, page_title="Alpine Lodge")],
        },
        {
            "id": "t2_country", "name": "Harbor Hotel", "city": "Tinyville", "country_code": "US",
            "website": "https://harbor.example/", "evidence_url": "https://harbor.example/gf",
            "prior_quote": good_q, "is_live_hotel": True, "city_hotel_count": 1,
            "packets": [_pkt("https://harbor.example/gf", good_q, page_title="Harbor Hotel")],
        },
        {
            "id": "t2_city5", "name": "Canal Hotel", "city": "Amsterdam", "country_code": "NL",
            "website": "https://canal.example/", "evidence_url": "https://canal.example/gf",
            "prior_quote": good_q, "is_live_hotel": True, "city_hotel_count": 5,
            "packets": [_pkt("https://canal.example/gf", good_q, page_title="Canal Hotel")],
        },
        {
            "id": "t1_short", "name": "Short Quote Hotel", "city": "Graz", "country_code": "AT",
            "website": "https://short.example/", "evidence_url": "https://short.example/gf",
            "prior_quote": "gluten free ok", "is_live_hotel": True,
            "packets": [_pkt("https://short.example/gf", good_q, page_title="Short Quote Hotel")],
        },
        {
            "id": "t1_ext", "name": "Ext Ev Hotel", "city": "Graz", "country_code": "AT",
            "website": "https://ext.example/", "evidence_url": "https://partner-dining.example/menu",
            "prior_quote": good_q, "is_live_hotel": True,
            "packets": [_pkt("https://ext.example/gf", good_q, page_title="Ext Ev Hotel")],
        },
        {
            "id": "t1_mismatch", "name": "Mismatch Hotel", "city": "Graz", "country_code": "AT",
            "website": "https://mm.example/", "evidence_url": "https://mm.example/gf",
            "prior_quote": good_q, "is_live_hotel": True, "has_name_city_flag": True,
            "packets": [_pkt("https://mm.example/gf", good_q, page_title="Mismatch Hotel")],
        },
        {
            "id": "t1_chain", "name": "Marriott Downtown", "city": "Graz", "country_code": "AT",
            "website": "https://www.marriott.com/hotels/x", "evidence_url": "https://marriott.com/dining",
            "prior_quote": good_q, "is_live_hotel": True,
            "packets": [_pkt("https://www.marriott.com/hotels/x/dining", good_q, page_title="Marriott Downtown")],
        },
        {
            "id": "t1_rest", "name": "Restaurace Ricky", "city": "Ricky", "country_code": "CZ",
            "website": "https://ricky.example/", "evidence_url": "https://ricky.example/menu",
            "prior_quote": good_q, "is_live_hotel": True,
            "packets": [_pkt("https://ricky.example/menu", good_q, page_title="Restaurace Ricky")],
        },
        {
            "id": "t0_nogf", "name": "Dead GF Hotel", "city": "Rome", "country_code": "IT",
            "website": "https://dead.example/", "fetch_status": "no_gf",
            "prior_quote": good_q, "is_live_hotel": True, "packets": [],
        },
    ]

    tiers = {it["id"]: g15_priority_key(it)[0] for it in items}
    assert tiers["t0_nogf"] == 0
    for k in ("t1_short", "t1_ext", "t1_mismatch", "t1_chain", "t1_rest"):
        assert tiers[k] == 1, f"{k} got tier {tiers[k]}"
    assert tiers["t2_country"] == 2
    assert tiers["t2_city5"] == 2
    assert tiers["t3_other"] == 3
    assert tiers["t4_hold"] == 4

    sorted_ids = [it["id"] for it in sort_items_g15(items)]
    assert sorted_ids[0] == "t0_nogf"
    assert sorted_ids[-1] == "t4_hold"
    assert sorted_ids.index("t1_short") < sorted_ids.index("t2_country") < sorted_ids.index("t3_other")

    # Verify judge_items resolves Tier 0 with 0 LLM calls and dispatches LLM strictly Tier 1 -> 2 -> 3 -> 4
    dispatched_ids: list[str] = []

    import re
    import gfcore.judge as judge_mod

    def fake_caller(model: str, api_key: str, prompt: str, **kwargs):
        ids = re.findall(r"^### id=(\S+)$", prompt, flags=re.M)
        dispatched_ids.extend(ids)
        return [_verdict(iid) for iid in ids], "ok"

    monkeypatch.setattr(judge_mod, "_call_model_json", fake_caller)
    pool = JudgePool("k", ["gemini-3.5-flash-lite"], call_gap=0.0, sleep_fn=lambda _: None)
    recs, st = judge_items(items, pool, primary_batch_size=1, max_seconds=600.0)
    assert st == "done"
    assert "t0_nogf" not in dispatched_ids
    by_id = {r["id"]: r for r in recs}
    assert by_id["t0_nogf"]["decision"] == "rejected"
    assert dispatched_ids[:5] == ["t1_chain", "t1_ext", "t1_mismatch", "t1_rest", "t1_short"]
    assert dispatched_ids[5:7] == ["t2_city5", "t2_country"]
    assert dispatched_ids[7] == "t3_other"
    assert dispatched_ids[8] == "t4_hold"


def test_g16_locked_holds_and_liftable_semantics(tmp_path: Path) -> None:
    master = tmp_path / "master.sqlite"
    out_sqlite = tmp_path / "site.sqlite"
    _seed_master_for_g16(master)

    decs = []
    for i in range(1, 21):
        decs.append({
            "hotel_id": f"h{i:02d}", "field": "evidence", "decision": "hold",
            "reason": f"Locked FP {i}", "actor": "blind_oracle+claude", "decided_at": "2026-12-22",
            "liftable": False,
        })
    for i in range(21, 28):
        decs.append({
            "hotel_id": f"h{i:02d}", "field": "evidence", "decision": "hold",
            "reason": f"No GF found {i}", "actor": "blind_oracle+claude", "decided_at": "2026-12-22",
            "liftable": True,
        })

    res = apply_human_decisions(str(master), decs, source_file="locked_holds_2026-12-22.jsonl")
    assert res == {"applied": 27, "skipped": 0, "liftable_true": 7, "liftable_false": 20}

    conn = connect_master(str(master))
    try:
        assert conn.execute("SELECT COUNT(*) FROM hotels WHERE state='hold'").fetchone()[0] == 27
        assert conn.execute("SELECT COUNT(*) FROM checks WHERE field='evidence' AND status='hide'").fetchone()[0] == 27
        assert conn.execute("SELECT COUNT(*) FROM decisions WHERE liftable=0").fetchone()[0] == 20
        assert conn.execute("SELECT COUNT(*) FROM decisions WHERE liftable=1").fetchone()[0] == 7
    finally:
        conn.close()

    # Attempt to overwrite h01 (liftable=false), h21 (liftable=true, external), h22 (liftable=true, prior),
    # and h23 (liftable=true, fresh own-site verbatim quote).
    mres = merge_judge_results(str(master), [
        {
            "id": "h01", "decision": "published", "quote": "Fresh GF quote on own site.",
            "evidence_url": "https://hotel-01.example/dining", "flags": [], "used_prior_blocked": False,
        },
        {
            "id": "h21", "decision": "published", "quote": "External dining GF quote.",
            "evidence_url": "https://other-site.example/menu", "flags": [], "used_prior_blocked": False,
        },
        {
            "id": "h22", "decision": "published", "quote": "Old blocked prior GF quote.",
            "evidence_url": "https://hotel-22.example/dining", "flags": [], "used_prior_blocked": True,
        },
        {
            "id": "h23", "decision": "published", "quote": "Brand new verified GF breakfast on our site.",
            "evidence_url": "https://hotel-23.example/breakfast", "flags": [], "used_prior_blocked": False,
        },
    ])
    assert mres["g3_locked"] == 3

    conn = connect_master(str(master))
    try:
        st = {r["id"]: (r["state"], r["hold_reason"]) for r in conn.execute("SELECT id, state, hold_reason FROM hotels WHERE id IN ('h01','h21','h22','h23')")}
        assert st["h01"][0] == "hold"
        assert st["h21"][0] == "hold"
        assert st["h22"][0] == "hold"
        assert st["h23"] == ("published", None)

        # Tamper h01 back to 'published' directly in SQLite to prove release.py defense-in-depth!
        conn.execute("UPDATE hotels SET state='published' WHERE id='h01'")
        conn.commit()
    finally:
        conn.close()

    build_site_sqlite(str(master), str(out_sqlite), enforce_safety_gates=False)
    sconn = sqlite3.connect(str(out_sqlite))
    try:
        pub_ids = {r[0] for r in sconn.execute("SELECT id FROM hotels")}
        hold_ids = {r[0] for r in sconn.execute("SELECT id FROM hotels_hold")}
        locked_20 = {f"h{i:02d}" for i in range(1, 21)}
        assert pub_ids & locked_20 == set()
        assert locked_20 <= hold_ids
        assert "h23" in pub_ids
    finally:
        sconn.close()
