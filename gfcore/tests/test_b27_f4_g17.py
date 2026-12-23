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
