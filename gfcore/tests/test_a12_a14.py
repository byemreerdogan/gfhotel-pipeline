"""Unit tests for A12 (retry state machine), A13 (challenge/empty/dup-shell/cross-domain), A14 (SPA pool), and translation quota gate."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import web

from gfcore.fetch import (
    CHALLENGE_TITLE_RE,
    PageRecord,
    RobotsCache,
    SiteRecord,
    classify_site_status,
    fetch_page,
    fetch_site,
    reevaluate_site_record,
)
from gfcore.judge import JudgePool, judge_items
from gfcore.master import connect_master, merge_judge_results, merge_scan_results
from gfcore.scan_shard import scan_items
from gfcore.translate import run_translate_pending


async def _start_server(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def test_a12_live_temporary_retry_then_prior_quote_at_attempt_3(tmp_path: Path, monkeypatch) -> None:
    import gfcore.judge as jmod

    good_q = "Our hotel restaurant serves freshly prepared gluten-free breakfast daily."
    # 1. Attempt 1 -> retry (NOT hold!)
    pool = JudgePool("k", ["gemini-3.5-flash-lite"], call_gap=0.0, sleep_fn=lambda _: None)
    recs1, st = judge_items(
        [
            {
                "id": "live1", "slug": "live-1", "name": "Temp Live", "city": "Rome", "country_code": "IT",
                "website": "https://templive.example/", "fetch_status": "temporary",
                "prior_quote": good_q, "prior_checked": "2026-12-01",
                "is_live_hotel": True, "site_attempts": 1, "packets": [],
            },
            {
                "id": "hold1", "slug": "hold-1", "name": "Temp Hold", "city": "Rome", "country_code": "IT",
                "website": "https://temphold.example/", "fetch_status": "temporary",
                "prior_quote": good_q, "prior_checked": "2026-12-01",
                "is_live_hotel": False, "site_attempts": 1, "packets": [],
            },
        ],
        pool,
    )
    assert st == "done"
    by_id = {r["id"]: r for r in recs1}
    assert by_id["live1"]["decision"] == "retry"
    assert by_id["live1"]["by"] == "fetch_status_retry"
    assert by_id["hold1"]["decision"] == "hold"

    # Persist into master.sqlite and confirm state stays published, checks.evidence='retry', next_try_at set
    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    conn.execute(
        "INSERT INTO hotels(id, slug, name, city, country_code, website, state, baseline_state, quote, checked, imported_at, updated_at) VALUES(?,?,?,?,?,?,'published','published',?,'2026-12-01','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')",
        ("live1", "live-1", "Temp Live", "Rome", "IT", "https://templive.example/", good_q),
    )
    conn.execute("INSERT INTO sites(domain, status, attempts, last_read) VALUES('templive.example','temporary',1,'2026-12-22')")
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('live1','evidence','pending')")
    conn.commit()
    conn.close()

    merge_judge_results(str(master), [by_id["live1"]], run_id="r-a12")
    conn = connect_master(str(master))
    hrow = conn.execute("SELECT state FROM hotels WHERE id='live1'").fetchone()
    crow = conn.execute("SELECT status, rule_no FROM checks WHERE hotel_id='live1' AND field='evidence'").fetchone()
    srow = conn.execute("SELECT next_try_at FROM sites WHERE domain='templive.example'").fetchone()
    conn.close()
    assert hrow["state"] == "published"
    assert crow["status"] == "retry"
    assert srow["next_try_at"] is not None

    # 2. Attempt 3 -> uses prior_quote through rules+LLM and stays published with OLD prior_checked date!
    def _fake_ok(model: str, api_key: str, prompt: str, **kwargs):
        return [{
            "id": "live1", "is_lodging": "yes", "is_this_hotel": "yes",
            "page_kind": "hotel_dining", "provider": "this_hotel", "offers_gf": "yes",
            "commitment": "offers", "cross_contamination": "not_mentioned",
            "warning_quote": "", "location_match": "yes", "evidence_type": "official_statement",
            "scope": ["breakfast"], "quote": good_q, "confidence": "high",
        }], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_ok)
    pool3 = JudgePool("k", ["gemini-3.5-flash-lite", "gemini-2.5-flash"], call_gap=0.0, sleep_fn=lambda _: None)
    recs3, st3 = judge_items(
        [{
            "id": "live1", "slug": "live-1", "name": "Temp Live", "city": "Rome", "country_code": "IT",
            "website": "https://templive.example/", "fetch_status": "temporary",
            "prior_quote": good_q, "prior_checked": "2026-12-01",
            "is_live_hotel": True, "site_attempts": 3, "packets": [],
        }],
        pool3,
    )
    assert st3 == "done"
    assert recs3[0]["decision"] == "published"
    assert recs3[0]["checked"] == "2026-12-01"
    assert recs3[0]["used_prior_blocked"] is True

    # Retry scan recovery sets check back to pending and increments attempts
    merge_scan_results(
        str(master),
        [{"id": "live1", "website": "https://templive.example/", "final_url": "https://templive.example/", "status": "read_ok", "pages_read": 2, "spa_pages": 1, "pages_meta": []}],
        mode="retry",
        run_id="sc-a12",
    )
    conn = connect_master(str(master))
    crow2 = conn.execute("SELECT status FROM checks WHERE hotel_id='live1' AND field='evidence'").fetchone()
    srow2 = conn.execute("SELECT attempts, next_try_at FROM sites WHERE domain='templive.example'").fetchone()
    conn.close()
    assert crow2["status"] == "pending"
    assert srow2["attempts"] == 2
    assert srow2["next_try_at"] is None


def test_a13_challenge_titles_empty_dupshell_and_cross_domain_never_no_gf() -> None:
    # 1. Challenge titles (Le Parisien / STORM ROOT / 14+ langs)
    for t in ("Vérification de sécurité", "STORM ROOT", "Weryfikacja", "Güvenlik Doğrulaması", "Sicherheitsüberprüfung", "Verifica di sicurezza"):
        assert CHALLENGE_TITLE_RE.search(t), f"Missed challenge title: {t}"

    # 2. HTTP 200 challenge page -> blocked (never no_gf, never SPA)
    async def _run() -> None:
        spa_called = False

        async def fake_spa(url: str, ua: str) -> str | None:
            nonlocal spa_called
            spa_called = True
            return "<html><body><p>Should not be called</p></body></html>"

        app = web.Application()
        app.router.add_get("/robots.txt", lambda r: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get("/paris", lambda r: web.Response(text="<html><head><title>Vérification de sécurité</title></head><body>Check</body></html>", content_type="text/html"))
        app.router.add_get("/boat", lambda r: web.Response(text="<html><head><title>Boat Inn</title></head><body>Short page</body></html>", content_type="text/html"))
        dup_html = "<html><head><title>Hotell Havsbaden</title></head><body><p>" + ("Welcome to our seaside hotel spa shell content. " * 12) + "</p></body></html>"
        app.router.add_get("/havs/menu", lambda r: web.Response(text=dup_html, content_type="text/html"))
        app.router.add_get("/havs/dining", lambda r: web.Response(text=dup_html, content_type="text/html"))
        app.router.add_get("/havs/", lambda r: web.Response(text=dup_html + "<a href='/havs/menu'>Menu</a> <a href='/havs/dining'>Dining</a>", content_type="text/html"))

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr_paris = await fetch_site(sess, "le-parisien", f"{base}/paris", use_sitemap=False, allow_spa=True, spa_renderer=fake_spa)
                assert sr_paris.status == "blocked"
                assert not spa_called

                sr_boat = await fetch_site(sess, "boat-inn", f"{base}/boat", use_sitemap=False)
                assert sr_boat.status == "partial"

                sr_havs = await fetch_site(sess, "hotell-havsbaden", f"{base}/havs/", use_sitemap=False)
                assert sr_havs.status == "partial"
        finally:
            await runner.cleanup()

    import aiohttp
    asyncio.run(_run())

    # 3. Cross-domain evidence redirect (e.g., mantrasharks -> all.accor.com) -> partial (never no_gf)
    rec = SiteRecord(
        site_key="mantra",
        website="https://mantrasharks.com.au/",
        evidence_url="https://mantrasharks.com.au/dining",
        pages=[
            PageRecord(
                url="https://mantrasharks.com.au/dining",
                final_url="https://all.accor.com/hotel/other",
                http_status=200,
                outcome="ok",
                clean_text="General hotel page without specific statement. " * 15,
                text_sha256="abc123",
            )
        ],
    )
    reeval = reevaluate_site_record(rec)
    assert reeval.evidence_outcome == "cross_domain_redirect"
    assert reeval.status == "partial"

    assert classify_site_status(
        robots_status="allow", pages_ok=2, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
        readable_ok=0, dup_shell_detected=False,
    ) == "partial"


def test_a14_scan_items_spa_on_dup_shell_and_thin_respects_robots() -> None:
    async def _run() -> None:
        spa_urls: list[str] = []

        async def fake_spa(url: str, ua: str) -> str | None:
            spa_urls.append(url)
            if "/blocked" in url:
                return "<html><body>blocked</body></html>"
            return (
                "<html><head><title>Hotell Havsbaden</title></head><body><p>"
                + "Our restaurant offers certified gluten-free breakfast buffet every morning for guests. " * 6
                + "</p></body></html>"
            )

        app = web.Application()
        shell = "<html><head><title>SPA</title></head><body><a href='/dining'>Dining</a><p>" + ("Loading app shell please wait. " * 15) + "</p></body></html>"
        app.router.add_get("/robots.txt", lambda r: web.Response(text="User-agent: *\nAllow: /\nDisallow: /blocked\n"))
        app.router.add_get("/", lambda r: web.Response(text=shell, content_type="text/html"))
        app.router.add_get("/dining", lambda r: web.Response(text=shell, content_type="text/html"))

        runner, base = await _start_server(app)
        try:
            out = await scan_items(
                [{"id": "hspa", "name": "SPA Hotel", "website": base + "/", "country_code": "SE"}],
                allow_spa=True,
                spa_renderer=fake_spa,
                retry_temp=False,
            )
            assert out[0]["fetch_status"] == "read_ok"
            assert out[0]["spa_pages"] >= 1
            assert any(pm.get("via") == "spa" for pm in out[0]["pages_meta"])
            assert spa_urls
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_translation_quota_gate_waits_for_evidence_and_retry(tmp_path: Path) -> None:
    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    conn.execute(
        "INSERT INTO hotels(id, slug, name, state, baseline_state, quote, quote_sha256, imported_at, updated_at) VALUES('h1','h1','H1','published','published','We offer gluten-free bread.','sha1','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')"
    )
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('h1','evidence','retry')")
    conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES('h1','translations','pending')")
    conn.commit()
    conn.close()

    res = run_translate_pending(str(master), api_key="should-not-be-used")
    assert res["status"] == "waiting_for_evidence"
    assert res["evidence_pending"] == 1
    assert res["translated"] == 0
