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

