"""Unit tests for Stage 5 fixes: G9, G14, D9, D10, G10, G11, G12, G13."""
from __future__ import annotations

from typing import Any

import pytest

import gfcore.judge as jmod
from gfcore.judge import JudgePool, _call_model_json, judge_items


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.t += sec


def _make_item(iid: str, *, flagged: bool = False) -> dict[str, Any]:
    url = "https://partner-dining.example/dining" if flagged else "https://examplehotel.com/restaurant"
    return {
        "id": iid,
        "slug": f"slug-{iid}",
        "cohort": "stage5_existing",
        "name": f"Hotel {iid}",
        "city": "Rome",
        "country_code": "IT",
        "website": "https://examplehotel.com/",
        "final_url": "https://examplehotel.com/",
        "fetch_status": "read_ok",
        "packets": [
            {
                "page_url": url,
                "page_title": f"Hotel {iid} Rome",
                "zone": "main",
                "lang": "en",
                "heading_path": "Breakfast",
                "paragraph": "We offer gluten-free bread and pasta daily for celiac guests at Hotel " + iid + " in Rome.",
                "quote": "We offer gluten-free bread and pasta daily for celiac guests at Hotel " + iid + " in Rome.",
                "prev_paragraph": "",
                "next_paragraph": "",
                "faq_question": "",
                "faq_answer": "",
                "menu_section": "",
                "quote_sha256": f"sha-{iid}",
                "strength": "strong",
            }
        ],
    }


def _ok_verdict(iid: str) -> dict[str, Any]:
    return {
        "id": iid,
        "is_lodging": "yes",
        "is_this_hotel": "yes",
        "offers_gf": "yes",
        "page_kind": "hotel_dining",
        "provider": "this_hotel",
        "commitment": "offers",
        "location_match": "yes",
        "evidence_type": "official_statement",
        "quote": f"We offer gluten-free bread and pasta daily for celiac guests at Hotel {iid} in Rome.",
        "warning_quote": "",
        "cross_contamination": "not_mentioned",
        "scope": ["breakfast"],
        "reason": "Explicit official offer.",
    }


def test_g9_transient_503_cooldown_and_recovery_in_same_run(monkeypatch: pytest.MonkeyPatch) -> None:
    clk = _FakeClock()
    m1_calls = 0
    m2_calls = 0
    call_log: list[tuple[str, float, bool]] = []

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        nonlocal m1_calls, m2_calls
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        call_log.append((model, clk.now(), len(ids) <= 5))
        if model == "gemini-3.5-flash-lite":
            m1_calls += 1
            # First call hits transient HTTP 503 -> cools down for 120s (NOT permanently dead!)
            if m1_calls == 1:
                return None, "TRANSIENT:HTTP_503"
            return [_ok_verdict(i) for i in ids], "ok"
        m2_calls += 1
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool(
        "dummy",
        ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        call_gap=0.0,
        cooldown_schedule=(120.0, 300.0, 600.0),
        clock=clk.now,
        sleep_fn=clk.sleep,
    )
    items = [_make_item(f"h{i}", flagged=(i == 0)) for i in range(12)]
    recs, st = judge_items(items, pool, max_seconds=1800.0)

    assert st == "done"
    assert len(recs) == 12
    assert "gemini-3.5-flash-lite" not in pool.dead
    # Strike reset to 0 after recovery!
    assert pool.transient_strikes["gemini-3.5-flash-lite"] == 0
    # Model 2 handled primary while Model 1 cooled down, then Model 1 recovered and gave distinct second opinion!
    r0 = next(r for r in recs if r["id"] == "h0")
    assert r0["by"] == "primary+second"
    assert r0["primary_model"] == "gemini-3.1-flash-lite"
    assert r0["second_model"] == "gemini-3.5-flash-lite"
    assert m1_calls >= 2 and m2_calls >= 1


def test_g9_rpm_429_is_transient_not_daily_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text

        def json(self) -> dict[str, Any]:
            return {}

    calls = 0

    def _fake_post(*args: Any, **kwargs: Any) -> _Resp:
        nonlocal calls
        calls += 1
        if calls <= 5:
            return _Resp(429, '{"error":{"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded for RequestsPerMinute"}}')
        return _Resp(429, '{"error":{"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded for GenerateRequestsPerDay"}}')

    monkeypatch.setattr(jmod.requests, "post", _fake_post)
    monkeypatch.setattr(jmod.time, "sleep", lambda _s: None)

    _, st_rpm = _call_model_json("gemini-3.5-flash-lite", "dummy", "hello", backoff_base=0.0)
    assert st_rpm == "TRANSIENT:HTTP_429_RPM"

    _, st_day = _call_model_json("gemini-3.5-flash-lite", "dummy", "hello", backoff_base=0.0)
    assert st_day == "DAILY_QUOTA"

    clk = _FakeClock()
    pool = JudgePool("dummy", ["m1", "m2"], call_gap=0.0, cooldown_schedule=(120.0, 300.0, 600.0), clock=clk.now, sleep_fn=clk.sleep)
    assert pool.record_transient("m1", "TRANSIENT:HTTP_429_RPM") == 120.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 300.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 600.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 600.0
    assert "m1" not in pool.dead
    pool.record_success("m1")
    assert pool.transient_strikes["m1"] == 0
    pool.record_daily_dead("m1", "DAILY_QUOTA")
    assert "m1" in pool.dead


def test_g9_daily_quota_on_one_model_keeps_other_running_and_defers_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    clk = _FakeClock()

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        if model == "gemini-3.5-flash-lite":
            return None, "DAILY_QUOTA"
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], call_gap=0.0, clock=clk.now, sleep_fn=clk.sleep)
    items = [_make_item("flag1", flagged=True), _make_item("clean1", flagged=False), _make_item("clean2", flagged=False)]
    recs, st = judge_items(items, pool, max_seconds=600.0)

    # Surviving model processed unflagged items; flagged item was safely deferred (never emitted with 1 model!)
    assert st == "quota_wait"
    assert pool.dead == {"gemini-3.5-flash-lite"}
    emitted_ids = {r["id"] for r in recs}
    assert emitted_ids == {"clean1", "clean2"}
    assert "flag1" not in emitted_ids


def test_g14_gemma4_discovery_plain_fallback_and_path_a_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.g14_probe as gp

    class _Resp:
        def __init__(self, status_code: int, text: str, data: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self.text = text
            self._data = data or {}

        def json(self) -> dict[str, Any]:
            return self._data

    def _fake_get(url: str, timeout: int = 30) -> _Resp:
        return _Resp(
            200,
            "",
            {
                "models": [
                    {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-12b-it", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-31b-it", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-31b-pt", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-3-27b-it", "supportedGenerationMethods": ["generateContent"]},
                ]
            },
        )

    monkeypatch.setattr(gp.requests, "get", _fake_get)
    found = gp.discover_gemma4_models("dummy")
    assert found == ["gemma-4-31b-it", "gemma-4-31b-pt", "gemma-4-12b-it"]

    # Gemma HTTP 400 rejecting systemInstruction -> caches plain-text mode, strips thought block, parses JSON array!
    jmod._GEMMA_PLAIN_MODELS.clear()
    seen_bodies: list[dict[str, Any]] = []

    def _fake_post(url: str, params: Any = None, json: dict[str, Any] | None = None, timeout: int = 120) -> _Resp:
        seen_bodies.append(json or {})
        if len(seen_bodies) == 1:
            return _Resp(400, "Developer instruction is not enabled for models/gemma-4-31b-it")
        txt = '<|thought|>checking<|/thought|>[{"id":"h1","is_lodging":"yes"}]'
        return _Resp(200, "", {"candidates": [{"content": {"parts": [{"text": txt}]}}]})

    monkeypatch.setattr(jmod.requests, "post", _fake_post)
    parsed, st = _call_model_json("gemma-4-31b-it", "dummy", "### id=h1", backoff_base=0.0)
    assert st == "ok" and parsed == [{"id": "h1", "is_lodging": "yes"}]
    assert "systemInstruction" in seen_bodies[0]
    assert "systemInstruction" not in seen_bodies[1]
    assert "gemma-4-31b-it" in jmod._GEMMA_PLAIN_MODELS

    # Path A routing: primary=gemma-4-31b-it (batch <= 5), flagged second opinion=gemini-3.5-flash-lite
    clk = _FakeClock()
    seen_calls: list[tuple[str, int]] = []

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        seen_calls.append((model, len(ids)))
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool(
        "dummy",
        ["gemma-4-31b-it", "gemini-3.5-flash-lite"],
        call_gap=0.0,
        preferred_primary="gemma-4-31b-it",
        clock=clk.now,
        sleep_fn=clk.sleep,
    )
    items = [_make_item(f"p{i}", flagged=(i == 0)) for i in range(7)]
    recs, st2 = judge_items(items, pool, primary_batch_size=5, max_seconds=600.0)
    assert st2 == "done" and len(recs) == 7
    assert seen_calls[0] == ("gemma-4-31b-it", 5)
    assert seen_calls[1] == ("gemma-4-31b-it", 2)
    assert seen_calls[2] == ("gemini-3.5-flash-lite", 1)
    r0 = next(r for r in recs if r["id"] == "p0")
    assert r0["primary_model"] == "gemma-4-31b-it"
    assert r0["second_model"] == "gemini-3.5-flash-lite"
    jmod._GEMMA_PLAIN_MODELS.clear()


def test_d9_d10_bid_bmis_flags_country_exceptions_and_dup_ids(tmp_path: Path) -> None:
    import json
    import sqlite3

    from gfcore.links import check_booking_link, run_links_checks
    from gfcore.master import import_live_d1
    from gfcore.status import build_status_snapshot, render_status_markdown
    from gfcore.tests.test_master_release import _make_synthetic_live_d1

    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=10)
    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))

    conn = sqlite3.connect(str(master_db))
    # h-000: bid-only (numeric int) with hv=1 flag, NO bmis -> format_ok!
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-000'", (json.dumps({"bid": 123456, "hv": 1}),))
    # h-001: bmis=1 with bid -> Booking hidden, rule_no=d10_bmis_only (NOT no_links!)
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-001'", (json.dumps({"bid": 999888, "bmis": 1}),))
    # h-002: bmis=1 with b + valid e -> b hidden, e format_ok -> hotel format_ok
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-002'", (json.dumps({"b": "https://www.booking.com/hotel/it/h2.html", "e": "h777", "bmis": 1, "ev": 1}),))
    # h-003: genuinely empty {} -> hide / no_links
    conn.execute("UPDATE hotels SET raw_links_json='{}', links_flags_json=NULL WHERE id='h-003'")
    # h-004: Booking URL country mismatch (DE URL on IT hotel) -> review
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-004'", (json.dumps({"b": "https://www.booking.com/hotel/de/wrong-country.html"}),))
    # h-005 & h-006: D5 exceptions (GG->GB and SJ->NO) -> format_ok
    conn.execute("UPDATE hotels SET country_code='GG', raw_links_json=?, links_flags_json=NULL WHERE id='h-005'", (json.dumps({"b": "https://www.booking.com/hotel/gb/guernsey.html"}),))
    conn.execute("UPDATE hotels SET country_code='SJ', raw_links_json=?, links_flags_json=NULL WHERE id='h-006'", (json.dumps({"b": "https://www.booking.com/hotel/no/svalbard.html"}),))
    # h-007 & h-008: duplicate Expedia ID h555 -> owner unknown, hidden on both (D11)
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-007'", (json.dumps({"e": "h555"}),))
    conn.execute("UPDATE hotels SET raw_links_json=?, links_flags_json=NULL WHERE id='h-008'", (json.dumps({"e": "h555"}),))
    # Inject stray flag row in links to ensure backfill removes it
    conn.execute("DELETE FROM links")
    conn.execute("INSERT INTO links(hotel_id, provider, url, status) VALUES('h-000','hv','1','ok')")
    conn.execute("UPDATE hotels SET lat=lat+1 WHERE id='h-008'")  # far away: not a second record of h-007
    conn.commit()
    conn.close()

    res = run_links_checks(str(master_db), run_id="t-d9-d10")
    assert res["backfill"]["removed_flag_rows"] == 1
    assert res["country_mismatch_links"] == 1
    assert res["dup_id_groups"] == 1
    assert res["dup_id_links"] == 2
    assert res["bid_only_format_ok_hotels"] == 1

    conn = sqlite3.connect(str(master_db))
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT COUNT(*) FROM links WHERE provider IN ('hv','av','ev','bmis','bok')").fetchone()[0] == 0
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-000' AND field='links'").fetchone()["status"] == "format_ok"
    h1_c = conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-001' AND field='links'").fetchone()
    assert h1_c["status"] == "hide" and h1_c["rule_no"] == "d10_bmis_only"
    assert conn.execute("SELECT status FROM checks WHERE hotel_id='h-002' AND field='links'").fetchone()["status"] == "format_ok"
    h3_c = conn.execute("SELECT status, detail FROM checks WHERE hotel_id='h-003' AND field='links'").fetchone()
    assert h3_c["status"] == "hide" and h3_c["detail"] == "no_links"
    assert conn.execute("SELECT status, country_ok FROM links WHERE hotel_id='h-004' AND provider='b'").fetchone()[:] == ("review", 0)
    assert conn.execute("SELECT status, country_ok FROM links WHERE hotel_id='h-005' AND provider='b'").fetchone()[:] == ("format_ok", 1)
    assert conn.execute("SELECT status, country_ok FROM links WHERE hotel_id='h-006' AND provider='b'").fetchone()[:] == ("format_ok", 1)
    assert conn.execute("SELECT status FROM checks WHERE hotel_id='h-007' AND field='links'").fetchone()["status"] == "hide"
    assert conn.execute("SELECT status FROM checks WHERE hotel_id='h-008' AND field='links'").fetchone()["status"] == "hide"
    conn.close()

    assert check_booking_link("b", "https://www.booking.com/hotel/im/isle.html", hotel_country_code="IM")[0] == "format_ok"
    assert check_booking_link("bid", "12345", bmis=True)[0] == "hide"

    snap = build_status_snapshot(str(master_db))
    assert "format_ok" in render_status_markdown(snap)


def test_g10_g11_dirty_bits_exact_live_format_and_dry_run_verifier(tmp_path: Path) -> None:
    import json
    import sqlite3

    from gfcore.master import DIRTY_IMG, DIRTY_LINKS, file_sha256, import_live_d1
    from gfcore.master import _compute_table_col_bytes, SITE_TABLES
    from gfcore.release import build_site_sqlite, verify_g11_roundtrip
    from gfcore.tests.test_master_release import _make_synthetic_live_d1

    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    # Give h-000 live-shaped 4-tuple photos + links with int bid & bmis/hv/av/ev/bok flags
    lconn = sqlite3.connect(str(live_db))
    img0 = json.dumps([
        ["https://hotel0.it/bad.jpg", 800, 600, 0],
        ["https://hotel0.it/good.jpg", 1200, 800, 1],
    ], separators=(",", ":"))
    lnk0 = json.dumps({"b": "https://www.booking.com/hotel/it/h0.html", "bid": 4242, "e": "h123", "hv": 1, "av": 0, "ev": 1, "bmis": 1, "bok": 0}, separators=(",", ":"))
    img1 = json.dumps([["https://hotel1.it/three.jpg", 1024, 768]], separators=(",", ":"))
    lconn.execute("UPDATE hotels SET img=?, links=? WHERE id='h-000'", (img0, lnk0))
    lconn.execute("UPDATE hotels SET img=? WHERE id='h-001'", (img1,))
    lconn.commit()
    tables_n = {}
    col_bytes = {}
    for tbl in SITE_TABLES:
        n, cb = _compute_table_col_bytes(lconn, tbl)
        tables_n[tbl] = n
        col_bytes[tbl] = {"n": n, "bytes": cb}
    lconn.close()
    man = json.loads(man_path.read_text(encoding="utf-8"))
    man["tables"] = tables_n
    man["sha256_sqlite"] = file_sha256(str(live_db))
    man["column_bytes"] = col_bytes
    man_path.write_text(json.dumps(man), encoding="utf-8")

    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))

    # Hide 1 photo + 1 link on h-000 and set DIRTY_IMG | DIRTY_LINKS (G10)
    mconn = sqlite3.connect(str(master_db))
    mconn.execute("UPDATE photos SET status='hide' WHERE hotel_id='h-000' AND url='https://hotel0.it/bad.jpg'")
    mconn.execute("UPDATE links SET status='hide' WHERE hotel_id='h-000' AND provider='b'")
    mconn.execute("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id='h-000'", (DIRTY_IMG | DIRTY_LINKS,))
    mconn.commit()
    mconn.close()

    # Inject an orphan test-D1 photo (source_page IS NULL, not in raw_img_json) -> backfill cleans it & resets c_cover_audit!
    from gfcore.photos import backfill_photos_from_raw

    mconn = sqlite3.connect(str(master_db))
    mconn.row_factory = sqlite3.Row
    mconn.execute(
        "INSERT INTO photos(hotel_id, url, width, height, status, cover_rank, checked_at) VALUES('h-001','https://test-only.example/orphan.jpg',640,480,'ok',0,'2026-12-20')"
    )
    mconn.execute("INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no) VALUES('h-001','photos','ok','c_cover_audit')")
    backfill_photos_from_raw(mconn)
    assert mconn.execute("SELECT COUNT(*) FROM photos WHERE hotel_id='h-001' AND url='https://test-only.example/orphan.jpg'").fetchone()[0] == 0
    assert tuple(mconn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-001' AND field='photos'").fetchone()) == ("pending", "c_cover_orphan_reset")
    mconn.commit()
    mconn.close()

    # G11 forced table roundtrip across ALL rows MUST report ok=True, 0 unexpected diffs, 0 flag diffs!
    g11 = verify_g11_roundtrip(str(master_db), str(live_db))
    assert g11["ok"] is True, g11
    assert g11["pass1_include_hidden"]["img_diffs"] == 0
    assert g11["pass1_include_hidden"]["links_diffs"] == 0
    assert g11["pass2_exclude_hidden"]["flag_diffs"] == 0
    assert g11["pass2_exclude_hidden"]["hidden_links_removed"] == 1
    assert g11["pass2_exclude_hidden"]["hidden_img_removed"] == 1

    # G10 build: hidden photo & link disappear, preserved flags & [url,w,h,rank] intact, h-001/cities byte-identical!
    out_db = tmp_path / "out.sqlite"
    build_site_sqlite(str(master_db), str(out_db), baseline_sqlite_path=str(live_db), enforce_safety_gates=False)
    oconn = sqlite3.connect(str(out_db))
    lconn = sqlite3.connect(str(live_db))
    h0_out = json.loads(oconn.execute("SELECT img FROM hotels WHERE id='h-000'").fetchone()[0])
    assert h0_out == [["https://hotel0.it/good.jpg", 1200, 800, 1]]
    h0_lnk = json.loads(oconn.execute("SELECT links FROM hotels WHERE id='h-000'").fetchone()[0])
    assert h0_lnk == {"bid": 4242, "e": "h123", "hv": 1, "av": 0, "ev": 1, "bmis": 1, "bok": 0}
    assert oconn.execute("SELECT * FROM hotels WHERE id='h-001'").fetchone() == lconn.execute("SELECT * FROM hotels WHERE id='h-001'").fetchone()
    assert oconn.execute("SELECT * FROM cities").fetchall() == lconn.execute("SELECT * FROM cities").fetchall()
    oconn.close()
    lconn.close()


def test_g12_resumable_batch5_adjudication_and_agreed_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import re
    import sqlite3

    from gfcore.adjudicate import collect_adjudication_candidates, export_adjudication_queues, run_blind_adjudication
    from gfcore.judge import DailyQuotaError
    from gfcore.master import import_live_d1, merge_judge_results
    from gfcore.tests.test_master_release import _make_synthetic_live_d1

    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=7)
    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))
    merge_judge_results(str(master_db), [
        {"id": f"h-{i:03d}", "decision": "rejected", "by": "primary", "primary_model": "gemini-3.5-flash-lite", "reject_codes": ["offers_gf_no"], "quote": f"q{i}"}
        for i in range(7)
    ])
    fake_pkts = {
        f"h-{i:03d}": {"packets": _make_item(f"h-{i:03d}")["packets"], "final_url": f"https://hotel{i}.it/", "site_addresses": []}
        for i in range(7)
    }

    batch_calls = 0

    def _fake_call_batch1(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 2:
            return None, "DAILY_QUOTA"
        ids = re.findall(r"### id=([^\n]+)", prompt)
        assert len(ids) == 5
        # First 4 agree reject -> agreed_hold; 5th disagrees (yes) -> queue
        out = []
        for idx, iid in enumerate(ids):
            if idx < 4:
                out.append({
                    "id": iid, "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "no",
                    "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "none", "location_match": "yes",
                    "evidence_type": "negative", "quote": "", "warning_quote": "", "cross_contamination": "not_mentioned",
                    "scope": [], "reason": "no",
                })
            else:
                out.append(_ok_verdict(iid))
        return out, "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call_batch1)
    cands1 = collect_adjudication_candidates(str(master_db), fake_pkts)
    assert len(cands1) == 7
    pool1 = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], call_gap=0.0)
    r1 = run_blind_adjudication(str(master_db), cands1, pool1, batch_size=5)
    assert r1["status"] == "quota_wait"
    assert r1["processed_now"] == 5 and r1["remaining_unadjudicated"] == 2
    assert r1["holds_written"] == 4

    # Resume: ONLY remaining 2 candidates are sent (NEVER restarts from 0!)
    seen_resume: list[list[str]] = []

    def _fake_call_resume(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        ids = re.findall(r"### id=([^\n]+)", prompt)
        seen_resume.append(ids)
        return [_ok_verdict(iid) for iid in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call_resume)
    cands2 = collect_adjudication_candidates(str(master_db), fake_pkts)
    assert [c["id"] for c in cands2] == ["h-005", "h-006"]
    pool2 = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], call_gap=0.0)
    r2 = run_blind_adjudication(str(master_db), cands2, pool2, batch_size=5)
    assert r2["status"] == "done" and seen_resume == [["h-005", "h-006"]]

    q_path = tmp_path / "q.jsonl"
    a_path = tmp_path / "a.jsonl"
    exp = export_adjudication_queues(str(master_db), fake_pkts, str(q_path), str(a_path))
    assert exp == {"queue": 3, "agreed_hold": 4}
    conn = sqlite3.connect(str(master_db))
    assert conn.execute("SELECT state, hold_reason FROM hotels WHERE id='h-000'").fetchone()[0] == "hold"
    assert conn.execute("SELECT hold_reason FROM hotels WHERE id='h-000'").fetchone()[0].startswith("blind_agreed:")
    conn.close()


def test_g13_evidence_first_gate_dup_url_ban_and_3x3_contact_sheet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import sqlite3
    import sys
    import os

    from PIL import Image

    from gfcore.master import import_live_d1
    from gfcore.photos import run_deterministic_photo_checks, run_vision_pending
    from gfcore.tests.test_master_release import _make_synthetic_live_d1

    live_db, man_path = _make_synthetic_live_d1(tmp_path, num_it_hotels=11)
    master_db = tmp_path / "master.sqlite"
    import_live_d1(str(master_db), str(live_db), str(man_path))

    # h-009 & h-010 share stock dup_url; h-009 also has a unique fallback!
    conn = sqlite3.connect(str(master_db))
    conn.execute("UPDATE hotels SET raw_img_json='[]'")
    conn.execute("DELETE FROM photos")
    for i in range(9):
        conn.execute(
            "INSERT INTO photos(hotel_id, url, width, height, status, cover_rank, raw_fmt, orig_idx, raw_rank) VALUES(?,?,?,?, 'pending', 0, 'list4', 0, 0)",
            (f"h-{i:03d}", f"https://hotel{i}.it/unique{i}.jpg", 800, 600),
        )
        if i == 0:
            conn.execute(
                "INSERT INTO photos(hotel_id, url, width, height, status, cover_rank, raw_fmt, orig_idx, raw_rank) VALUES(?,?,?,?, 'pending', 1, 'list4', 1, 1)",
                ("h-000", "https://hotel0.it/alt0.jpg", 800, 600),
            )
    conn.execute("INSERT INTO photos(hotel_id, url, width, height, status, cover_rank) VALUES('h-009','https://cdn.example/stock.jpg',800,600,'ok',0)")
    conn.execute("INSERT INTO photos(hotel_id, url, width, height, status, cover_rank) VALUES('h-009','https://hotel9.it/own.jpg',800,600,'pending',1)")
    conn.execute("INSERT INTO photos(hotel_id, url, width, height, status, cover_rank) VALUES('h-010','https://cdn.example/stock.jpg',800,600,'ok',0)")
    conn.execute("INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no) VALUES('h-009','photos','ok','c_cover_audit')")
    conn.execute("UPDATE photos SET source_page='live_fixture'")
    conn.commit()
    conn.close()

    # Deterministic: E3 bans dup_url even on previously c_cover_audit-ok'd h-009/h-010!
    dres = run_deterministic_photo_checks(str(master_db))
    assert dres["dup_url_distinct"] == 1
    conn = sqlite3.connect(str(master_db))
    assert conn.execute("SELECT status, photo_class FROM photos WHERE hotel_id='h-009' AND url='https://cdn.example/stock.jpg'").fetchone() == ("hide", "dup_url")
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-009' AND field='photos'").fetchone() == ("pending", "e3_cover_replaced")
    assert conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='h-010' AND field='photos'").fetchone() == ("hide", "e3_dup_only")
    conn.close()

    # Evidence-first gate: while evidence.pending > 0, Vision returns immediately with 0 API calls!
    gated = run_vision_pending(str(master_db), api_key="dummy", require_evidence_done=True)
    assert gated["status"] == "waiting_for_evidence" and gated["checked"] == 0

    # Clear evidence pending -> run 3x3 Vision on the 9 clean hotels (h-000..h-008):
    # h-000 suspicious on Pass 1 -> Pass 2 reject -> fallback alt0.jpg promoted!
    conn = sqlite3.connect(str(master_db))
    conn.execute("UPDATE checks SET status='ok' WHERE field='evidence'")
    conn.execute("UPDATE checks SET status='ok', rule_no='c_cover_audit' WHERE hotel_id='h-009' AND field='photos'")
    conn.commit()
    conn.close()

    import numpy as np

    rng = np.random.default_rng(42)
    arr = rng.integers(0, 255, size=(400, 600, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()

    import gfcore.photos as pmod
    pipe_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(pmod.__file__))), "pipeline")
    if pipe_dir not in sys.path:
        sys.path.insert(0, pipe_dir)
    import c_cover_audit as cc_mod

    class _FakeResp:
        status_code = 200
        content = jpg_bytes

    import photo_vision as pv_mod

    monkeypatch.setattr(pv_mod, "inspect_pixels", lambda _b: {"width": 800, "height": 600, "hard_bad": False})
    monkeypatch.setattr(pmod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(pmod.requests, "get", lambda *a, **kw: _FakeResp())
    monkeypatch.setattr(cc_mod, "_probe_gemini_models_strict", lambda _k: (["gemini-3.5-flash-lite"], "ok"))
    call_kinds: list[str] = []

    def _fake_vis(model: str, api_key: str, sys_txt: str, user_parts: Any, schema: Any) -> tuple[Any, str]:
        if schema.get("type") == "ARRAY":
            call_kinds.append("grid_3x3")
            return [
                {"cell": j + 1, "verdict": "reject" if j == 0 else "keep", "category": "logo_text_graphic" if j == 0 else "exterior", "reason": "ok"}
                for j in range(9)
            ], "ok"
        call_kinds.append("single")
        if "alternative photo" in user_parts[0]["text"]:
            return {"verdict": "keep", "category": "room", "reason": "clean"}, "ok"
        return {"verdict": "reject", "category": "logo_text_graphic", "reason": "logo"}, "ok"

    monkeypatch.setattr(cc_mod, "_gemini_call_strict", _fake_vis)
    vres = run_vision_pending(str(master_db), api_key="dummy", require_evidence_done=True)
    assert vres["status"] == "done"
    # EXACTLY 1 3x3 grid call for all 9 hotels + 1 pass-2 single + 1 fallback single = 3 total calls (NOT 9+)!
    assert call_kinds == ["grid_3x3", "single", "single"]
    assert vres["counts"]["ok"] == 8 and vres["counts"]["reordered"] == 1
    conn = sqlite3.connect(str(master_db))
    assert conn.execute("SELECT status, cover_rank FROM photos WHERE hotel_id='h-000' AND url='https://hotel0.it/alt0.jpg'").fetchone() == ("ok", 0)
    assert conn.execute("SELECT status FROM photos WHERE hotel_id='h-000' AND url='https://hotel0.it/unique0.jpg'").fetchone()[0] == "hide"
    conn.close()


def test_g14_local_judge_schema_and_single_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import gfcore.local_judge as lj

    assert lj.SINGLE_JSON_SCHEMA["type"] == "object"
    assert lj.SINGLE_JSON_SCHEMA["properties"]["scope"]["type"] == "array"
    assert "id" in lj.SINGLE_JSON_SCHEMA["required"]

    seen: list[dict[str, Any]] = []

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {"message": {"content": '<|thought|>ok<|/thought|>' + json.dumps(_ok_verdict("loc1"))}}
                ]
            }

    def _fake_post(url: str, json: dict[str, Any] | None = None, timeout: int = 300) -> _Resp:
        seen.append(json or {})
        return _Resp()

    monkeypatch.setattr(lj.requests, "post", _fake_post)
    obj, st = lj.call_local_one(_make_item("loc1"), "local-gemma4-e4b", url="http://127.0.0.1:8080/v1/chat/completions")
    assert st == "ok" and obj is not None and obj["id"] == "loc1" and obj["offers_gf"] == "yes"
    assert seen[0]["temperature"] == 0
    assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen[0]["response_format"]["json_schema"]["schema"]["type"] == "object"



