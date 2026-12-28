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
