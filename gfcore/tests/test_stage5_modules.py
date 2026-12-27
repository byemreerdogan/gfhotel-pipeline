"""Unit tests for Stage 5 modules: places, links, assoc, photos, translate, scan_shard, adjudicate."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from gfcore.adjudicate import collect_adjudication_candidates, run_blind_adjudication
from gfcore.assoc import run_assoc_checks
from gfcore.fetch import PageRecord, SiteRecord
from gfcore.judge import JudgePool
from gfcore.links import check_booking_link, check_website_url, run_links_checks
from gfcore.master import import_live_d1, merge_judge_results
from gfcore.photos import run_deterministic_photo_checks
from gfcore.places import run_places_checks
from gfcore.scan_shard import _compact_record
from gfcore.tests.test_master_release import _make_synthetic_live_d1
from gfcore.translate import run_translation_hash_check


def test_stage5_places_links_assoc_photos_translate(tmp_path: Path) -> None:
    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    master_db = tmp_path / "master.sqlite"
    cov_path = tmp_path / "progress.jsonl"
    cov_path.write_text(
        json.dumps({"slug": "hotel-alpha-000-rome", "status": "ok", "old_url": "https://hotel0.it/cover.jpg", "cat": "exterior"}) + "\n",
        encoding="utf-8",
    )
    import_live_d1(str(master_db), str(live_db), str(man_path), cover_progress_path=str(cov_path))

    # Mutate h-001 far from Rome center (>40 km), h-002 to OTA website, h-003 to near-duplicate of h-000
    conn = sqlite3.connect(str(master_db))
    conn.execute("UPDATE hotels SET lat=43.5, lon=12.49 WHERE id='h-001'")
    conn.execute("UPDATE hotels SET website='https://www.booking.com/hotel/it/test.html' WHERE id='h-002'")
    conn.execute("UPDATE hotels SET lat=41.9, lon=12.49, name='Hotel Alpha 0' WHERE id='h-003'")
    conn.execute("INSERT OR REPLACE INTO links(hotel_id, provider, url, status) VALUES('h-002','booking','https://www.booking.com/searchresults.html?ss=Rome','pending')")
    conn.commit()
    conn.close()

    p_res = run_places_checks(str(master_db), run_id="t-places")
    assert p_res["review"] >= 2  # h-001 far + h-000/h-003 near-dup

    assert check_website_url("https://www.tripadvisor.com/foo")[0] == "hide"
    assert check_website_url("https://realhotel.it")[0] == "ok"
    assert check_booking_link("b", "https://www.booking.com/searchresults.html?ss=Rome")[0] == "hide"
    assert check_booking_link("e", "h123456")[0] == "format_ok"
    assert check_booking_link("b", "https://www.booking.com/hotel/it/rome.html?aid=12345")[0] == "hide"
    l_res = run_links_checks(str(master_db), run_id="t-links")
    assert l_res["website"]["hide"] >= 1

    a_res = run_assoc_checks(str(master_db), run_id="t-assoc")
    assert a_res["total_badged"] == 0

    # Deterministic photo check MUST preserve c_cover_audit verdict on h-000 AND backfill [[url,w,h,rank]] lists!
    conn = sqlite3.connect(str(master_db))
    conn.execute("UPDATE hotels SET raw_img_json=? WHERE id='h-001'", (json.dumps([["https://hotel1.it/real-photo.jpg", 1200, 800, 0]]),))
    conn.commit()
    conn.close()
    ph_res = run_deterministic_photo_checks(str(master_db), run_id="t-photos")
    assert ph_res["kept_ok"] == 1
    assert ph_res["hide_no_photo"] >= 1  # hh-001 has empty gallery
    assert ph_res.get("backfilled_from_raw", 0) >= 1
    conn = sqlite3.connect(str(master_db))
    assert conn.execute("SELECT url, width, height FROM photos WHERE hotel_id='h-001' AND url='https://hotel1.it/real-photo.jpg'").fetchone() == ("https://hotel1.it/real-photo.jpg", 1200, 800)
    conn.close()

    tr_res = run_translation_hash_check(str(master_db), run_id="t-tr", strict=False)
    assert tr_res["ok"] == 4 and tr_res["pending"] == 1  # 4 live hotels match quote_sha256; hh-001 lacks qt

    conn = sqlite3.connect(str(master_db))
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-000' AND field='photos'").fetchone()["rule_no"] == "c_cover_audit"
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-001' AND field='location'").fetchone()["rule_no"] == "c1_city_dist_far"
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-002' AND field='website'").fetchone()["rule_no"] == "d3_ota_or_social"
    conn.close()


def test_stage5_scan_compact_record_and_adjudicate_blind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. _compact_record extracts packets, site_identity, pages_meta
    sr = SiteRecord(
        site_key="s1",
        website="https://hotel-sole.it/",
        final_url="https://hotel-sole.it/",
        country_code="IT",
        status="read_ok",
        pages_read=1,
        pages=[PageRecord(
            url="https://hotel-sole.it/breakfast",
            final_url="https://hotel-sole.it/breakfast",
            http_status=200,
            outcome="ok",
            title="Hotel Sole Milan",
            headings=["Breakfast"],
            blocks=[{"tag": "p", "zone": "main", "h": "Breakfast", "text": "We serve gluten-free bread every morning for celiac guests."}],
            clean_text="We serve gluten-free bread every morning for celiac guests.",
            text_sha256="abc123",
        )],
    )
    comp = _compact_record({"id": "s1", "slug": "hotel-sole", "name": "Hotel Sole", "city": "Milan", "country_code": "IT", "website": "https://hotel-sole.it/"}, sr)
    assert comp["packets"] and comp["site_identity"]["titles"] == ["Hotel Sole Milan"] and comp["pages_meta"][0]["text_sha256"] == "abc123"

    # 2. §4.3 item 5 + G12 blind batch-of-5 adjudication: prompt NEVER leaks first_decision or reject_codes!
    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=3)
    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))
    merge_judge_results(str(master_db), [
        {"id": "h-000", "decision": "rejected", "by": "primary", "primary_model": "gemini-3.5-flash-lite", "reject_codes": ["offers_gf_no"], "quote": "q0"},
        {"id": "h-001", "decision": "review", "by": "b24_b25_gate", "primary_model": "gemini-3.5-flash-lite", "reject_codes": ["b24_url"], "quote": "q1"},
    ])
    fake_pkts = {
        "h-000": {"packets": comp["packets"], "final_url": "https://hotel0.it/", "site_addresses": []},
        "h-001": {"packets": comp["packets"], "final_url": "https://hotel1.it/", "site_addresses": []},
    }
    cands = collect_adjudication_candidates(str(master_db), fake_pkts)
    assert len(cands) == 2

    seen_prompts: list[str] = []

    def _fake_blind(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        seen_prompts.append(prompt)
        assert "offers_gf_no" not in prompt and "b24_url" not in prompt and "rejected" not in prompt
        # Both arrive in 1 blind batch of 2 (<= 5): h-000 reject -> agreed_hold, h-001 yes -> review_open
        return [
            {
                "id": "h-000", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "no",
                "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "none", "location_match": "yes",
                "evidence_type": "negative", "quote": "", "warning_quote": "", "cross_contamination": "not_mentioned",
                "scope": [], "reason": "no gf",
            },
            {
                "id": "h-001", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
                "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "offers", "location_match": "yes",
                "evidence_type": "official_statement", "quote": "We serve gluten-free bread every morning for celiac guests.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "yes",
            },
        ], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_blind)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    res = run_blind_adjudication(str(master_db), cands, pool, batch_size=5)
    assert res["status"] == "done"
    assert len(seen_prompts) == 1
    assert res["buckets"] == {"agreed_hold": 1, "review_open": 1}
    assert res["holds_written"] == 1
    conn = sqlite3.connect(str(master_db))
    assert conn.execute("SELECT state FROM hotels WHERE id='h-000'").fetchone()[0] == "hold"
    assert conn.execute("SELECT bucket, blind_model FROM adjudications WHERE hotel_id='h-000'").fetchone() == ("agreed_hold", "gemini-3.5-flash")
    assert conn.execute("SELECT bucket FROM adjudications WHERE hotel_id='h-001'").fetchone()[0] == "review_open"
    assert conn.execute("SELECT status FROM checks WHERE hotel_id='h-000' AND field='lodging'").fetchone()[0] == "ok"
    assert conn.execute("SELECT status FROM checks WHERE hotel_id='h-000' AND field='identity'").fetchone()[0] == "ok"
    conn.close()
