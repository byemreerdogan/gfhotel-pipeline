from gfcore.evidence_render import snippets_from
from gfcore.fetch import parse_html_page

PAGE = """<html><head><title>FAQ</title></head><body><h1>FAQ</h1><p>Welcome to our small family hotel near the lake.</p>
<div class="q">Do you offer gluten-free breakfast?</div><div class="a" style="display:none">Yes, we bake gluten-free bread on request.</div></body></html>"""


def test_hidden_answer_is_kept():
    t, _l, _h, _ld, blocks, text, _k = parse_html_page(PAGE, "https://h.example/faq")
    s = snippets_from(t, blocks, text, PAGE)
    assert any("Yes, we bake gluten-free bread on request." in x["text"] for x in s)


def test_source_only_text_and_no_match():
    src = '<html><script>{"answer":"Colazione per celiaci su richiesta"}</script></html>'
    assert snippets_from("", [], "nothing here", src)[0]["kind"] == "source"
    assert snippets_from("", [], "nothing here", "<html>plain</html>") == []


def test_a17_scan_renders_the_known_evidence_page_when_no_gluten_word_is_found():
    import asyncio

    import aiohttp
    from aiohttp import web

    from gfcore.fetch import fetch_site
    from gfcore.tests.test_a12_a14 import _start_server

    async def _run():
        seen = []

        async def fake_spa(url, ua):
            seen.append(url)
            return "<html><body><h1>FAQ</h1><p>" + "Our kitchen serves gluten-free breakfast to every guest on request. " * 6 + "</p></body></html>"

        def page(text):
            return lambda r: web.Response(text=f"<html><head><title>{text}</title></head><body><p>" + (f"{text} of our small hotel by the lake. " * 20) + "</p></body></html>", content_type="text/html")

        app = web.Application()
        app.router.add_get("/robots.txt", lambda r: web.Response(text="User-agent: *\nAllow: /\n"))
        app.router.add_get("/", page("Home"))
        app.router.add_get("/faq", page("Questions"))
        runner, base = await _start_server(app)
        try:
            async with aiohttp.ClientSession() as sess:
                rec = await fetch_site(sess, "x", base + "/", evidence_url=base + "/faq", use_sitemap=False, allow_spa=True, spa_renderer=fake_spa)
        finally:
            await runner.cleanup()
        assert seen == [base + "/faq"] and rec.hits and rec.status == "read_ok"

    asyncio.run(_run())
