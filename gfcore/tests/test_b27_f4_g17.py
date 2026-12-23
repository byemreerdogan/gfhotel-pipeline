"""Unit tests for B27 (association list & page verification), with F4/G17 added next."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import web

from gfcore.assoc import match_hotel_to_assoc_entries, run_assoc_checks, verify_assoc_page_text
from gfcore.judge import JudgePool, judge_items
from gfcore.master import connect_master


def test_b27_parador_match_and_11_mismatches() -> None:
    hotel = {
        "name": "Parador de Toledo",
        "city": "Toledo",
        "country_code": "ES",
        "address": "Cerro del Emperador s/n",
        "lat": 39.8511,
        "lon": -4.0273,
        "website": "https://parador.es/es/paradores/parador-de-toledo",
        "badge": "association",
        "prior_quote": "",
    }
    # Positive: exact Parador match via <=250m
    m_geo = match_hotel_to_assoc_entries(
        hotel,
        [{
            "source": "face", "program": "FACE", "level": "association",
            "name": "Parador de Turismo de Toledo", "city": "Toledo", "country": "Spain",
            "lat": 39.8515, "lng": -4.0270, "website": "",
        }],
    )
    assert m_geo is not None and m_geo["name_match"] is True and m_geo["distance_m"] <= 250

    # Positive: shared parador.es domain WITH city match
    m_dom = match_hotel_to_assoc_entries(
        hotel,
        [{
            "source": "face", "program": "FACE", "level": "certified",
            "name": "Parador de Toledo", "city": "Toledo", "country": "ES",
            "website": "https://www.parador.es/es/paradores/parador-de-toledo",
        }],
    )
    assert m_dom is not None and m_dom["same_domain"] is True and m_dom["city_match"] is True

    # Positive: same address + city
    m_addr = match_hotel_to_assoc_entries(
        hotel,
        [{
            "source": "face", "program": "FACE", "level": "association",
            "name": "Parador de Toledo", "city": "Toledo", "country": "ES",
            "address": "Carretera Cerro del Emperador 1",
        }],
    )
    assert m_addr is not None and m_addr["same_address"] is True

    # 11 mismatch scenarios that MUST NOT match
    mismatches = [
        # 1. Wrong Parador branch (same chain domain!)
        {"level": "association", "name": "Parador de Ronda", "city": "Ronda", "country": "ES", "website": "https://parador.es/ronda"},
        # 2. Brand-only name
        {"level": "association", "name": "Parador", "city": "Toledo", "country": "ES", "lat": 39.8511, "lng": -4.0273},
        # 3. Distance > 250m (no domain/addr)
        {"level": "association", "name": "Parador de Toledo", "city": "Toledo", "country": "ES", "lat": 39.8560, "lng": -4.0273},
        # 4. Different country
        {"level": "association", "name": "Parador de Toledo", "city": "Toledo", "country": "IT", "lat": 39.8511, "lng": -4.0273},
        # 5. listing_only excluded
        {"level": "listing_only", "name": "Parador de Toledo", "city": "Toledo", "country": "ES", "lat": 39.8511, "lng": -4.0273},
        # 6. member kind excluded
        {"level": "association", "kind": "member_recommendation", "name": "Parador de Toledo", "city": "Toledo", "country": "ES", "lat": 39.8511, "lng": -4.0273},
        # 7. recomendado por socio text excluded
        {"level": "association", "name": "Parador de Toledo", "note": "Recomendado por socios", "city": "Toledo", "country": "ES", "lat": 39.8511, "lng": -4.0273},
        # 8. Shared chain domain WITHOUT matching city
        {"level": "association", "name": "Parador de Toledo", "city": "Madrid", "country": "ES", "website": "https://parador.es/x"},
        # 9. No geo, no domain, no address
        {"level": "association", "name": "Parador de Toledo", "city": "Toledo", "country": "ES"},
        # 10. Wrong street address
        {"level": "association", "name": "Parador de Toledo", "city": "Toledo", "country": "ES", "address": "Calle Alcala 50"},
        # 11. Different hotel sharing generic words in same spot
        {"level": "association", "name": "Hotel Boutique Spa Madrid", "city": "Toledo", "country": "ES", "lat": 39.8511, "lng": -4.0273},
    ]
    for idx, bad in enumerate(mismatches, 1):
        assert match_hotel_to_assoc_entries(hotel, [bad]) is None, f"Mismatch #{idx} falsely matched: {bad}"

    # Verify street number mismatch also rejected
    h_num = {**hotel, "address": "Calle Mayor 12", "lat": None, "lon": None, "website": ""}
    assert match_hotel_to_assoc_entries(
        h_num, [{"level": "association", "name": "Parador de Toledo", "city": "Toledo", "country": "ES", "address": "Calle Mayor 99"}]
    ) is None


def test_b27_assoc_page_text_and_zero_llm_recovery(tmp_path: Path) -> None:
    good_html = "<html><title>Parador de Toledo</title><body><p>" + ("Parador de Toledo in Toledo offers official celiac-safe dining services accredited by the regional association. " * 3) + "</p></body></html>"
    rec_html = "<html><title>Parador de Toledo</title><body><p>" + ("Parador de Toledo in Toledo. Recomendado por socio. " * 4) + "</p></body></html>"
    wrong_city_html = "<html><title>Parador de Ronda</title><body><p>" + ("Parador de Ronda in Ronda Malaga certified dining. " * 4) + "</p></body></html>"

    assert verify_assoc_page_text("Parador de Toledo", "Toledo", good_html) == (True, "ok")
    assert verify_assoc_page_text("Parador de Toledo", "Toledo", rec_html) == (False, "member_recommendation")
    assert verify_assoc_page_text("Parador de Toledo", "Toledo", wrong_city_html)[0] is False

    # End-to-end DB test: live association hotel in review/assoc_unverified recovers -> pending -> Tier 0 B13 (0 LLM calls)
    async def _run_server_and_check() -> None:
        app = web.Application()
        async def _robots(_r): return web.Response(text="User-agent: *\nAllow: /\n")
        async def _page(_r): return web.Response(text=good_html, content_type="text/html")
        app.router.add_get("/robots.txt", _robots)
        app.router.add_get("/parador-toledo", _page)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            master = tmp_path / "master.sqlite"
            conn = connect_master(str(master))
            conn.execute(
                """INSERT INTO hotels(id, slug, name, city, country_code, website, badge, raw_assoc_json,
                                      state, baseline_state, imported_at, updated_at)
                   VALUES('a1','a1','Parador de Toledo','Toledo','ES','https://hotel-own.example/','association',?,
                          'review','published','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')""",
                (json.dumps([{"source": "face", "url": f"{base}/parador-toledo"}]),),
            )
            conn.execute("INSERT INTO evidence(hotel_id, decision, decision_by, reject_codes_json, is_current) VALUES('a1','review','rules','[\"assoc_unverified\"]',1)")
            conn.execute("INSERT INTO checks(hotel_id, field, status, rule_no, detail) VALUES('a1','evidence','review','rules','assoc_unverified')")
            conn.execute("INSERT INTO checks(hotel_id, field, status, rule_no, detail) VALUES('a1','identity','review','b13','assoc_unverified')")
            conn.execute(
                """INSERT INTO hotels(id, slug, name, city, country_code, website, badge, raw_assoc_json,
                                      state, baseline_state, imported_at, updated_at)
                   VALUES('a2','a2','Parador Locked','Toledo','ES','https://locked.example/','association',?,
                          'hold','published','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')""",
                (json.dumps([{"source": "face", "url": f"{base}/parador-toledo"}]),),
            )
            conn.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at, liftable) VALUES('a2','state','hold','manual','emre','2026-12-22',0)")
            conn.commit()
            conn.close()

            # Write empty assoc list to force page fallback in worker thread
            empty_list = tmp_path / "assoc.jsonl"
            empty_list.write_text("", encoding="utf-8")

            res = await asyncio.to_thread(
                run_assoc_checks, str(master), assoc_list_path=str(empty_list), fetch_missing=True, run_id="b27-test"
            )
            assert res["matched_page"] == 1
            assert res["recovered_live_review"] == 1

            conn = connect_master(str(master))
            r1 = conn.execute("SELECT state, assoc_verified, assoc_match_json FROM hotels WHERE id='a1'").fetchone()
            c1 = conn.execute("SELECT status FROM checks WHERE hotel_id='a1' AND field='evidence'").fetchone()
            r2 = conn.execute("SELECT state FROM hotels WHERE id='a2'").fetchone()
            conn.close()
            assert r1["state"] == "published"
            assert int(r1["assoc_verified"]) == 1
            assert c1["status"] == "pending"
            assert r2["state"] == "hold"  # G3 lock respected!

            # Confirm judge_items publishes via B13 with 0 LLM calls!
            pool = JudgePool("unused-key", ["gemini-3.5-flash-lite"], call_gap=0.0, sleep_fn=lambda _: None)
            recs, st = judge_items(
                [{
                    "id": "a1", "slug": "a1", "name": "Parador de Toledo", "city": "Toledo", "country_code": "ES",
                    "website": "https://hotel-own.example/", "badge": "association",
                    "assoc_verified": True, "assoc_match": json.loads(r1["assoc_match_json"]),
                    "is_live_hotel": True, "packets": [],
                }],
                pool,
            )
            assert st == "done"
            assert recs[0]["decision"] == "published"
            assert recs[0]["by"] == "association_b13"
        finally:
            await runner.cleanup()

    asyncio.run(_run_server_and_check())


def test_f4_judge_preserves_prior_quote_and_no_pending_translation(tmp_path: Path, monkeypatch) -> None:
    import datetime
    import gfcore.judge as jmod
    from gfcore.extract import EvidencePacket
    from gfcore.master import merge_judge_results, quote_sha256
    from gfcore.rules import should_preserve_prior_quote

    old_q = "Our hotel kitchen prepares freshly baked gluten-free bread every morning."
    new_q = "Gluten-free pasta and pizza options are served in our dining room nightly."
    page_text = f"{old_q} {new_q}"
    pkt = EvidencePacket(
        page_url="https://hotel.example/dining",
        page_title="Hotel F4",
        lang="en",
        menu_section="",
        zone="main",
        heading_path="Dining",
        paragraph=page_text,
        prev_paragraph="",
        next_paragraph="",
        faq_question="",
        faq_answer="",
        quote=new_q,
        quote_sha256=quote_sha256(new_q),
        strength=40.0,
    )
    rev_pkt = EvidencePacket(**{**pkt.to_dict(), "zone": "review"})

    assert should_preserve_prior_quote(old_q, [pkt]) is True
    assert should_preserve_prior_quote(old_q, [rev_pkt]) is False
    assert should_preserve_prior_quote("GF bread", [pkt]) is False
    assert should_preserve_prior_quote("Not suitable for celiacs even with GF bread.", [pkt]) is False
    assert should_preserve_prior_quote("We stayed here and loved the gluten-free bread.", [pkt]) is False

    def _fake_new_q(model: str, api_key: str, prompt: str, **kwargs):
        return [{
            "id": "f4h1", "is_lodging": "yes", "is_this_hotel": "yes",
            "page_kind": "hotel_dining", "provider": "this_hotel", "offers_gf": "yes",
            "commitment": "offers", "cross_contamination": "not_mentioned",
            "warning_quote": "", "location_match": "yes", "evidence_type": "official_statement",
            "scope": ["breakfast"], "quote": new_q, "confidence": "high",
        }], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_new_q)
    pool = JudgePool("k", ["gemini-3.5-flash-lite"], call_gap=0.0, sleep_fn=lambda _: None)
    recs, st = judge_items(
        [{
            "id": "f4h1", "slug": "f4h1", "name": "Hotel F4", "city": "Rome", "country_code": "IT",
            "website": "https://hotel.example/", "evidence_url": "https://hotel.example/old",
            "prior_quote": old_q, "prior_checked": "2026-11-01",
            "is_live_hotel": True, "packets": [pkt.to_dict()],
        }],
        pool,
    )
    assert st == "done"
    assert recs[0]["decision"] == "published"
    assert recs[0]["quote"] == old_q
    assert recs[0]["checked"] == datetime.date.today().isoformat()

    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    old_sha = quote_sha256(old_q)
    conn.execute(
        """INSERT INTO hotels(id, slug, name, state, baseline_state, quote, quote_sha256, raw_quote_sha256,
                              raw_qt_json, checked, imported_at, updated_at)
           VALUES('f4h1','f4h1','Hotel F4','published','published',?,?,?,'{\"tr\":\"evet\"}','2026-11-01','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')""",
        (old_q, old_sha, old_sha),
    )
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('f4h1','translations','ok')")
    conn.commit()
    conn.close()

    res = merge_judge_results(str(master), recs, run_id="r-f4")
    assert res["f1_stale_tr"] == 0
    conn = connect_master(str(master))
    tr_st = conn.execute("SELECT status FROM checks WHERE hotel_id='f4h1' AND field='translations'").fetchone()["status"]
    conn.close()
    assert tr_st == "ok"


def test_f4_restore_quotes_from_seed_sqlite(tmp_path: Path) -> None:
    import sqlite3
    import zstandard
    from gfcore.extract import EvidencePacket
    from gfcore.master import DIRTY_CORE, DIRTY_QT, DIRTY_TC, TARGET_LANGS, quote_sha256, restore_f4_quotes

    seed_db = tmp_path / "live_d1.sqlite"
    sc = sqlite3.connect(str(seed_db))
    sc.execute("CREATE TABLE hotels (id TEXT PRIMARY KEY, quote TEXT, qt TEXT, tc TEXT, evidence_url TEXT)")
    seed_q = "We provide freshly baked gluten-free breakfast options every single day."
    qt_map = {lg: f"tr-{lg}" for lg in TARGET_LANGS}
    sc.execute("INSERT INTO hotels VALUES('h1', ?, ?, '{}', 'https://h1.example/dining')", (seed_q, json.dumps(qt_map)))
    sc.execute("INSERT INTO hotels VALUES('h2', 'Removed old gluten-free quote from last year.', ?, '{}', 'https://h2.example/')", (json.dumps(qt_map),))
    sc.commit()
    sc.close()

    pkts_zst = tmp_path / "packets.jsonl.zst"
    cctx = zstandard.ZstdCompressor()
    with open(pkts_zst, "wb") as fo, cctx.stream_writer(fo) as zw:
        pkt1 = EvidencePacket(
            page_url="https://h1.example/dining", page_title="H1", lang="en", menu_section="",
            zone="main", heading_path="Dining", paragraph=seed_q + " Plus fresh fruit.",
            prev_paragraph="", next_paragraph="", faq_question="", faq_answer="",
            quote=seed_q, quote_sha256=quote_sha256(seed_q), strength=40.0,
        )
        zw.write((json.dumps({"id": "h1", "packets": [pkt1.to_dict()]}) + "\n").encode("utf-8"))
        pkt2 = EvidencePacket(
            page_url="https://h2.example/dining", page_title="H2", lang="en", menu_section="",
            zone="main", heading_path="Dining", paragraph="Totally different page text now with gluten-free dinner.",
            prev_paragraph="", next_paragraph="", faq_question="", faq_answer="",
            quote="Totally different page text now with gluten-free dinner.", quote_sha256="x", strength=40.0,
        )
        zw.write((json.dumps({"id": "h2", "packets": [pkt2.to_dict()]}) + "\n").encode("utf-8"))

    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    for hid in ("h1", "h2"):
        conn.execute(
            """INSERT INTO hotels(id, slug, name, state, baseline_state, quote, quote_sha256, raw_quote_sha256,
                                  raw_qt_json, dirty_mask, imported_at, updated_at)
               VALUES(?, ?, ?, 'published', 'published', 'New changed quote about gluten-free dinner.', 'newsha', 'oldsha',
                      NULL, ?, '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')""",
            (hid, hid, hid, DIRTY_CORE | DIRTY_QT | DIRTY_TC),
        )
        conn.execute("INSERT INTO evidence(hotel_id, quote, quote_sha256, is_current) VALUES(?, 'new', 'newsha', 1)", (hid,))
        conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES(?, 'translations', 'pending')", (hid,))
    conn.commit()
    conn.close()

    res = restore_f4_quotes(str(master), str(seed_db), str(pkts_zst), run_id="f4-t")
    assert res["checked_candidates"] == 2
    assert res["restored"] == 1
    assert res["skipped_not_verbatim_or_invalid"] == 1
    assert res["translations_marked_ok"] == 1

    conn = connect_master(str(master))
    h1 = conn.execute("SELECT quote, raw_qt_json, dirty_mask FROM hotels WHERE id='h1'").fetchone()
    c1 = conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h1' AND field='translations'").fetchone()
    c2 = conn.execute("SELECT status FROM checks WHERE hotel_id='h2' AND field='translations'").fetchone()
    conn.close()
    assert h1["quote"] == seed_q
    assert json.loads(h1["raw_qt_json"])["tr"] == "tr-tr"
    assert (int(h1["dirty_mask"]) & (DIRTY_QT | DIRTY_TC)) == 0
    assert c1["status"] == "ok" and c1["rule_no"] == "f4_restore"
    assert c2["status"] == "pending"


def test_g17_status_table_sanitization_and_over_50_alert(tmp_path: Path) -> None:
    from gfcore.status import build_status_snapshot, render_status_markdown

    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    for i in range(51):
        hid = f"d{i}"
        conn.execute(
            "INSERT INTO hotels(id, slug, name, state, baseline_state, imported_at, updated_at) VALUES(?,?,?,'review','published','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')",
            (hid, hid, f"Secret Hotel {i}"),
        )
        conn.execute(
            "INSERT INTO evidence(hotel_id, decision, decision_by, reject_codes_json, is_current) VALUES(?, 'review', 'b24_b25_gate', '[\"b25_chain_other_branch:secret-branch-name\"]', 1)",
            (hid,),
        )
        conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES(?, 'evidence', 'review')", (hid,))
    # Leakage attempt in hold_reason
    conn.execute(
        "INSERT INTO hotels(id, slug, name, state, baseline_state, hold_reason, imported_at, updated_at) VALUES('leak1','leak1','Leak Hotel','hold','published','https://secret-hotel.example/foo','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')"
    )
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('leak1', 'evidence', 'hide')")
    # Retry hotel
    conn.execute(
        "INSERT INTO hotels(id, slug, name, state, baseline_state, imported_at, updated_at) VALUES('ret1','ret1','Retry Hotel','published','published','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')"
    )
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('ret1', 'evidence', 'retry')")
    conn.execute(
        """INSERT INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
           VALUES('j1','judge_merge','2026-12-23T00:00:00Z','2026-12-23T00:05:00Z',100,100,'done',
                  '{"live_processed":100,"live_dropped":25,"live_drop_rate_pct":25.0}')"""
    )
    conn.commit()
    conn.close()

    snap = build_status_snapshot(str(master))
    md = render_status_markdown(snap)

    assert snap["stage5_core_pending_hotels"] == 1
    assert snap["checks"]["evidence"]["retry"] == 1
    assert snap["live_drops"]["live_total"] == 53
    assert snap["live_drops"]["live_checked"] == 52
    assert snap["live_drops"]["live_dropped_total"] == 52
    assert snap["live_drops"]["live_drop_rate_pct"] == 100.0
    top = snap["live_drops_by_reason"][0]
    assert top == {"state": "review", "reason": "b25_chain_other_branch", "count": 51, "over_50_alert": True}
    assert "## Yayından Düşenler (Neden × Sayı)" in md
    assert ">50 (10 örnek oku)" in md
    assert "25/100 (25.0%)" in md
    assert "| retry |" in md
    assert "secret-branch-name" not in md and "secret-branch-name" not in json.dumps(snap)
    assert "secret-hotel.example" not in md and "secret-hotel.example" not in json.dumps(snap)

