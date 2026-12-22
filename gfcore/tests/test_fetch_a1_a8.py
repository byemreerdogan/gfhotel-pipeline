"""Loopback tests verifying all A1-A8 guarantees of gfcore/fetch.py (Stage 1.3)."""
from __future__ import annotations

import asyncio
import gzip
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from gfcore.fetch import (
    MAX_HTML_BYTES,
    USER_AGENT,
    RobotsCache,
    classify_site_status,
    fetch_page,
    fetch_site,
    load_packet,
    reevaluate_site_record,
    save_packet,
)


def _make_pdf_bytes(text: str) -> bytes:
    """Build a minimal valid 1-page PDF containing `text` without external dependencies."""
    esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({esc}) Tj ET".encode("latin-1", "replace")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_off = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_off}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


async def _start_server(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # type: ignore[union-attr]
    port = sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def test_a1_full_chunked_read_5k_60k_150k_400k_and_4mb_cap() -> None:
    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))

        sizes = [5_000, 60_000, 150_000, 400_000]
        for sz in sizes:
            marker = f"We serve certified gluten-free breakfast options every morning for celiac guests SZ{sz}."
            pad = ("<p>" + ("Welcome to our comfortable hotel rooms and lobby. " * 20) + "</p>\n")
            repeats = max(1, sz // len(pad))
            body = f"<html><head><title>Hotel {sz}</title></head><body>" + (pad * repeats) + f"<p>{marker}</p></body></html>"

            async def _h(req: web.Request, b: str = body) -> web.Response:
                return web.Response(text=b, content_type="text/html")

            app.router.add_get(f"/p{sz}", _h)

        # > 4 MB page should trigger truncated=True
        big_chunk = "A" * 100_000
        big_body = "<html><body><p>" + (big_chunk * 45) + "</p></body></html>"
        app.router.add_get("/huge", lambda req: web.Response(text=big_body, content_type="text/html"))

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                rb = RobotsCache()
                for sz in sizes:
                    pr, _ = await fetch_page(sess, f"{base}/p{sz}", rb, country_code="US")
                    assert pr.outcome == "ok"
                    assert pr.truncated is False
                    assert f"SZ{sz}" in pr.clean_text

                pr_big, _ = await fetch_page(sess, f"{base}/huge", rb, country_code="US")
                assert pr_big.outcome == "ok"
                assert pr_big.truncated is True
                assert pr_big.byte_len == MAX_HTML_BYTES
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a2_exhaust_priority_and_rank_strong_over_weak_footer() -> None:
    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get(
            "/",
            lambda req: web.Response(
                text="""
                <html><head><title>Grand Hotel</title></head><body>
                <p>Welcome to Grand Hotel in Florence.</p>
                <a href="/breakfast">Breakfast</a>
                <footer>
                    <p>Gluten-free info 1.</p>
                    <p>Gluten-free info 2.</p>
                    <p>Gluten-free info 3.</p>
                </footer>
                </body></html>
                """,
                content_type="text/html",
            ),
        )
        app.router.add_get(
            "/breakfast",
            lambda req: web.Response(
                text="""
                <html><head><title>Breakfast</title></head><body>
                <h1>Our Breakfast</h1>
                <p>We prepare fresh gluten-free bread, pastries and hot dishes daily for guests with celiac disease.</p>
                </body></html>
                """,
                content_type="text/html",
            ),
        )
        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr = await fetch_site(sess, "grand-hotel", base + "/", country_code="IT", use_sitemap=False)
                assert sr.status == "read_ok"
                assert sr.pages_read == 2
                assert len(sr.hits) >= 1
                assert len(sr.hits) <= 5
                top = sr.hits[0]
                assert "/breakfast" in top.url
                assert top.zone == "menu" or top.zone == "main"
                assert "celiac disease" in top.text
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a3_pdf_menu_extraction_and_limits() -> None:
    async def _run() -> None:
        pdf_bytes = _make_pdf_bytes("Our restaurant menu includes gluten-free pasta and bread on request.")
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get(
            "/",
            lambda req: web.Response(
                text="""
                <html><body>
                <a href="/menu-1.pdf">Breakfast Menu PDF</a>
                <a href="/menu-2.pdf">Dinner Menu PDF</a>
                <a href="/menu-3.pdf">Allergen Menu PDF</a>
                <a href="/menu-4.pdf">Extra Menu PDF</a>
                </body></html>
                """,
                content_type="text/html",
            ),
        )
        for i in range(1, 5):
            async def _pdf(req: web.Request, data: bytes = pdf_bytes) -> web.Response:
                return web.Response(body=data, content_type="application/pdf")

            app.router.add_get(f"/menu-{i}.pdf", _pdf)

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr = await fetch_site(sess, "pdf-hotel", base + "/", country_code="GB", use_sitemap=False)
                assert sr.pdfs_read == 3  # hard cap: max 3 PDFs per site
                assert sr.status == "read_ok"
                assert any(h.is_pdf and "gluten-free pasta" in h.text.lower() for h in sr.hits)
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a4_spa_fallback_only_under_300_chars_and_robots_allowed() -> None:
    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /spa\nDisallow: /blocked\n"))
        app.router.add_get("/spa", lambda req: web.Response(text="<html><body><div id='root'></div></body></html>", content_type="text/html"))
        app.router.add_get("/static", lambda req: web.Response(text="<html><body><p>" + ("Rich hotel description. " * 25) + "</p></body></html>", content_type="text/html"))
        app.router.add_get("/blocked", lambda req: web.Response(text="<html><body><div id='root'></div></body></html>", content_type="text/html"))

        spa_calls: list[tuple[str, str]] = []

        async def fake_spa(url: str, ua: str) -> str | None:
            spa_calls.append((url, ua))
            return "<html><head><title>SPA Hotel</title></head><body><p>" + (
                "Our dedicated kitchen serves gluten-free breakfast and dinner every day for celiac guests. " * 6
            ) + "</p></body></html>"

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                rb = RobotsCache()
                pr_spa, _ = await fetch_page(sess, f"{base}/spa", rb, allow_spa=True, spa_renderer=fake_spa)
                assert pr_spa.via == "spa"
                assert "gluten-free breakfast" in pr_spa.clean_text
                assert spa_calls == [(f"{base}/spa", USER_AGENT)]

                pr_static, _ = await fetch_page(sess, f"{base}/static", rb, allow_spa=True, spa_renderer=fake_spa)
                assert pr_static.via == "live"
                assert len(spa_calls) == 1  # NOT called when static text >= 300 chars

                pr_blk, _ = await fetch_page(sess, f"{base}/blocked", rb, allow_spa=True, spa_renderer=fake_spa)
                assert pr_blk.outcome == "blocked"
                assert len(spa_calls) == 1  # NOT called when robots disallows
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a5_robots_before_homepage_zero_requests_on_disallow_and_5xx_and_single_ua() -> None:
    async def _run() -> None:
        log_disallow: list[tuple[str, str]] = []
        app1 = web.Application()

        async def _rb1(req: web.Request) -> web.Response:
            log_disallow.append((req.path, req.headers.get("User-Agent", "")))
            return web.Response(text="User-agent: *\nDisallow: /\n")

        async def _home1(req: web.Request) -> web.Response:
            log_disallow.append((req.path, req.headers.get("User-Agent", "")))
            return web.Response(text="<html><body>Should never be fetched</body></html>", content_type="text/html")

        app1.router.add_get("/robots.txt", _rb1)
        app1.router.add_get("/", _home1)

        log_5xx: list[str] = []
        app2 = web.Application()

        async def _rb2(req: web.Request) -> web.Response:
            log_5xx.append(req.path)
            return web.Response(status=503, text="error")

        async def _home2(req: web.Request) -> web.Response:
            log_5xx.append(req.path)
            return web.Response(text="<html><body>Should never be fetched</body></html>", content_type="text/html")

        app2.router.add_get("/robots.txt", _rb2)
        app2.router.add_get("/", _home2)

        r1, base1 = await _start_server(app1)
        r2, base2 = await _start_server(app2)
        try:
            async with aiohttp.ClientSession() as sess:
                sr1 = await fetch_site(sess, "disallowed", base1 + "/", use_sitemap=False)
                assert sr1.status == "blocked"
                assert [p for p, _ in log_disallow] == ["/robots.txt"]
                assert log_disallow[0][1] == USER_AGENT
                assert "Chrome" not in log_disallow[0][1]

                sr2 = await fetch_site(sess, "rb5xx", base2 + "/", use_sitemap=False)
                assert sr2.status == "temporary"
                assert log_5xx == ["/robots.txt"]
        finally:
            await r1.cleanup()
            await r2.cleanup()

    asyncio.run(_run())


def test_a6_language_priority_non_cjk_vs_cjk_country() -> None:
    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get(
            "/",
            lambda req: web.Response(
                text="""
                <html lang="en"><body>
                <a href="/zh/breakfast">中文早餐</a>
                <a href="/it/colazione">Colazione</a>
                </body></html>
                """,
                content_type="text/html",
            ),
        )
        app.router.add_get(
            "/zh/breakfast",
            lambda req: web.Response(
                text='<html lang="zh"><body><p>我们为乳糜泻客人提供无麸质早餐和面包选择，请提前告知前台。</p></body></html>',
                content_type="text/html",
            ),
        )
        app.router.add_get(
            "/it/colazione",
            lambda req: web.Response(
                text='<html lang="it"><body><p>Offriamo ogni mattina una ricca colazione senza glutine certificata per ospiti celiaci.</p></body></html>',
                content_type="text/html",
            ),
        )

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr_it = await fetch_site(sess, "it-hotel", base + "/", country_code="IT", use_sitemap=False)
                assert sr_it.status == "read_ok"
                assert sr_it.hits[0].lang == "it"

                sr_cn = await fetch_site(sess, "cn-hotel", base + "/", country_code="CN", use_sitemap=False)
                assert sr_cn.status == "read_ok"
                assert sr_cn.hits[0].lang == "zh"
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a7_saved_packet_offline_reevaluation_zero_http(tmp_path: Path) -> None:
    async def _run() -> None:
        hits_count = 0
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))

        async def _home(req: web.Request) -> web.Response:
            nonlocal hits_count
            hits_count += 1
            return web.Response(
                text='<html lang="en"><body><p>Our hotel restaurant offers dedicated gluten-free breakfast options daily.</p></body></html>',
                content_type="text/html",
            )

        app.router.add_get("/", _home)
        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr = await fetch_site(sess, "pkt-hotel", base + "/", country_code="US", use_sitemap=False)
        finally:
            await runner.cleanup()

        assert hits_count == 1
        pkt_path = tmp_path / "pages.jsonl.zst"
        save_packet([sr], str(pkt_path))
        loaded = load_packet(str(pkt_path))
        assert len(loaded) == 1
        loaded[0].hits = []
        reeval = reevaluate_site_record(loaded[0])
        assert reeval.status == "read_ok"
        assert len(reeval.hits) == 1
        assert hits_count == 1  # zero extra HTTP requests

    asyncio.run(_run())


def test_a8_status_state_machine_partial_and_temporary_never_no_gf() -> None:
    assert classify_site_status(
        robots_status="allow", pages_ok=2, pages_failed_temp=1, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "partial"
    assert classify_site_status(
        robots_status="allow", pages_ok=1, pages_failed_temp=0, pages_truncated=1,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "partial"
    assert classify_site_status(
        robots_status="allow", pages_ok=0, pages_failed_temp=1, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "temporary"
    assert classify_site_status(
        robots_status="temporary", pages_ok=0, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "temporary"
    assert classify_site_status(
        robots_status="blocked", pages_ok=0, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "blocked"
    assert classify_site_status(
        robots_status="allow", pages_ok=0, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=1, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "dead"
    assert classify_site_status(
        robots_status="allow", pages_ok=3, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
    ) == "no_gf"
    assert classify_site_status(
        robots_status="allow", pages_ok=2, pages_failed_temp=1, pages_truncated=1,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=True, has_any_gf_hit=True,
    ) == "read_ok"


def test_zone_of_ancestors_avoids_preview_and_body_false_reviews() -> None:
    from gfcore.fetch import parse_html_page

    html = """
    <html>
      <body class="home has-reviews elementor-preview">
        <div class="page-preview">
          <p id="menu-p">Our breakfast includes fresh gluten-free bread daily.</p>
        </div>
        <section class="guest-reviews">
          <p id="rev-p">We stayed here and loved the gluten-free toast.</p>
        </section>
      </body>
    </html>
    """
    _, _, _, _, blocks, _, _ = parse_html_page(html, "https://hotel-example.com/")
    by_snip = {b["text"]: b["zone"] for b in blocks}
    assert by_snip["Our breakfast includes fresh gluten-free bread daily."] == "main"
    assert by_snip["We stayed here and loved the gluten-free toast."] == "review"


def test_a9_div_span_br_accordion_and_full_text_invariant() -> None:
    from gfcore.fetch import PageRecord, extract_hits_from_pages, parse_html_page
    from gfcore.keywords import KW

    # 1. Plain <div>, 2. <span>, 3. <div>...<br>...</div>, 4. <button>+<div hidden>, header-wrapped accordion, <details>
    cases = {
        "div": "<html><body><div class='outer'><div class='inner'>Dedicated gluten-free breakfast buffet daily.</div></div></body></html>",
        "span": "<html><body><div>Notice: <span>we offer celiac-safe gluten-free bread</span> upon request.</div></body></html>",
        "br": "<html><body><div class='info'>Welcome to our hotel.<br>Kitchen serves gluten-free pasta every evening.<br>Book early.</div></body></html>",
        "btn_hidden": "<html><body><button aria-controls='gf-ans'>Do you serve gluten-free food?</button><div id='gf-ans' hidden>Yes, gluten-free rolls and cakes are available every morning.</div></body></html>",
        "hdr_acc": "<html><body><h2><button aria-expanded='false'>Dietary needs?</button></h2><div class='panel'>Gluten-free meals are prepared on request.</div></body></html>",
        "details": "<html><body><details><summary>Allergies?</summary>We prepare gluten-free dishes for celiac guests.</details></body></html>",
    }
    for name, html in cases.items():
        _, _, _, _, blocks, clean_text, _ = parse_html_page(html, "https://hotel-example.com/")
        assert KW.search(clean_text), f"{name}: KW missing from clean_text"
        pg = PageRecord(url="https://hotel-example.com/", final_url="https://hotel-example.com/", http_status=200, outcome="ok", blocks=blocks, clean_text=clean_text)
        hits = extract_hits_from_pages([pg], country_code="US")
        assert hits, f"{name}: invariant broken (KW in clean_text but hits empty!)"

    # Verify zero nested duplication & accordion question+answer kept together in faq zone.
    _, _, _, _, acc_blocks, _, _ = parse_html_page(cases["btn_hidden"], "https://hotel-example.com/")
    assert len(acc_blocks) == 1
    assert acc_blocks[0]["tag"] == "accordion"
    assert acc_blocks[0]["zone"] == "faq"
    assert "Do you serve gluten-free food?" in acc_blocks[0]["text"]
    assert "gluten-free rolls and cakes" in acc_blocks[0]["text"]

    _, _, _, _, div_blocks, _, _ = parse_html_page(cases["div"], "https://hotel-example.com/")
    assert len(div_blocks) == 1

    # Verify long text (>2000 chars) is chunked rather than silently truncated.
    long_txt = ("Welcome to our alpine resort with comfortable rooms and scenic mountain views. " * 32) + "We serve certified gluten-free breakfast daily."
    _, _, _, _, long_blocks, long_clean, _ = parse_html_page(f"<html><body><div>{long_txt}</div></body></html>", "https://hotel-example.com/")
    assert len(long_blocks) >= 2
    assert "certified gluten-free breakfast" in long_clean
    assert any("certified gluten-free breakfast" in b["text"] for b in long_blocks)


def test_a10_cookie_wrapper_threshold_30_pct() -> None:
    from gfcore.fetch import PageRecord, extract_hits_from_pages, parse_html_page

    html = """
    <html><body>
      <div class="cookie-consent-loaded">
        <div class="cookie-banner">We use cookies and gluten-free cookies? No, just tracking preferences here.</div>
        <main>
          <h1>Alpine Hotel</h1>
          <div>Welcome to our historic mountain hotel with spa, pool, comfortable rooms, and panoramic dining room overlooking the valley every season.</div>
          <div>Our restaurant kitchen prepares fresh gluten-free bread, pasta, and desserts every morning for celiac guests.</div>
        </main>
      </div>
    </body></html>
    """
    _, _, _, _, blocks, clean_text, _ = parse_html_page(html, "https://hotel-example.com/")
    assert blocks, "Large cookie-consent-loaded wrapper must NOT drop the page"
    assert not any("tracking preferences" in b["text"] for b in blocks), "Small cookie-banner (<30%) must still be skipped"
    assert any("fresh gluten-free bread" in b["text"] for b in blocks)
    pg = PageRecord(url="https://hotel-example.com/", final_url="https://hotel-example.com/", http_status=200, outcome="ok", blocks=blocks, clean_text=clean_text)
    hits = extract_hits_from_pages([pg], country_code="AT")
    assert hits and "fresh gluten-free bread" in hits[0].text


def test_a11_unreadable_evidence_never_no_gf_and_prior_quote_selfcheck() -> None:
    from gfcore.fetch import PageRecord, SiteRecord, check_prior_quote_in_full_text

    # Unit state machine checks
    assert classify_site_status(
        robots_status="allow", pages_ok=11, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=1, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
        evidence_outcome="blocked",
    ) == "blocked"
    assert classify_site_status(
        robots_status="allow", pages_ok=11, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=1, has_non_review_gf_hit=False, has_any_gf_hit=False,
        evidence_outcome="dead",
    ) == "partial"
    assert classify_site_status(
        robots_status="allow", pages_ok=11, pages_failed_temp=0, pages_truncated=0,
        pages_blocked=0, pages_dead=0, has_non_review_gf_hit=False, has_any_gf_hit=False,
        evidence_outcome="temporary",
    ) == "partial"

    # End-to-end fetch_site: blocked evidence_url + readable subpage with no GF -> blocked (never no_gf)
    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get("/", lambda req: web.Response(text="<html><body><p>Welcome to our lovely hotel rooms.</p><a href='/spa'>Spa</a></body></html>", content_type="text/html"))
        app.router.add_get("/spa", lambda req: web.Response(text="<html><body><p>Relax in our sauna and pool.</p></body></html>", content_type="text/html"))
        app.router.add_get("/gf-info", lambda req: web.Response(status=403, text="Forbidden"))

        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr = await fetch_site(sess, "ev-blocked", base + "/", evidence_url=base + "/gf-info", use_sitemap=False)
                assert sr.evidence_outcome == "blocked"
                assert sr.status == "blocked"
                reeval = reevaluate_site_record(SiteRecord.from_dict(sr.to_dict()))
                assert reeval.status == "blocked"
        finally:
            await runner.cleanup()

    asyncio.run(_run())

    # Prior quote self-check catches reader bug when status is no_gf
    no_gf_rec = SiteRecord(
        site_key="bug-check",
        website="https://example.com",
        status="no_gf",
        pages=[PageRecord(
            url="https://example.com/", final_url="https://example.com/", http_status=200, outcome="ok",
            clean_text="Welcome to our hotel. Our kitchen proudly offers fresh gluten-free breakfast options every day.",
        )],
    )
    assert check_prior_quote_in_full_text(no_gf_rec, "Our kitchen proudly offers fresh gluten-free breakfast options every day.") is True
    assert check_prior_quote_in_full_text(no_gf_rec, "Completely unrelated sentence removed from site.") is False

    # Bot Verification HTTP 200 challenge page must classify as blocked, never no_gf
    async def _run_bot_verif() -> None:
        app = web.Application()
        app.router.add_get("/robots.txt", lambda req: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get(
            "/",
            lambda req: web.Response(
                text="<html><head><title>Bot Verification</title></head><body><h3>Verifying that you are not a robot...</h3></body></html>",
                content_type="text/html",
            ),
        )
        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                sr = await fetch_site(sess, "bot-verif", base + "/", use_sitemap=False)
                assert sr.status == "blocked"
        finally:
            await runner.cleanup()

    asyncio.run(_run_bot_verif())
