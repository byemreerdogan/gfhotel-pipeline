"""Unit tests for B28 (live-only 2-model flags, false review/distance/PDF fixes) and B29 (short GF item context)."""
from __future__ import annotations

import pytest

from gfcore.extract import EvidencePacket, build_evidence_packets
from gfcore.fetch import PageRecord, SiteRecord, parse_html_page
from gfcore.judge import JudgePool, judge_items
from gfcore.rules import check_b24_post_llm_gate, evaluate_pre_llm


def _site(html: str, url: str = "https://hotel.example/dining", cc: str = "GB") -> SiteRecord:
    title, lang, headings, jld, blocks, clean, _links = parse_html_page(html, url)
    return SiteRecord(
        site_key="s1",
        website="https://hotel.example/",
        final_url="https://hotel.example/",
        country_code=cc,
        status="read_ok",
        pages=[PageRecord(url=url, final_url=url, http_status=200, outcome="ok", title=title, lang=lang, headings=headings, json_ld=jld, blocks=blocks, clean_text=clean)],
    )


def _pkt(
    quote: str,
    *,
    url: str = "https://hotel.example/dining",
    zone: str = "main",
    heading_path: str = "",
    prev_p: str = "",
    next_p: str = "",
    menu_section: str = "",
    nearby_signal: bool = False,
) -> EvidencePacket:
    return EvidencePacket(
        page_url=url,
        page_title="Example Hotel",
        lang="en",
        menu_section=menu_section,
        zone=zone,
        heading_path=heading_path,
        paragraph=quote,
        prev_paragraph=prev_p,
        next_paragraph=next_p,
        faq_question="",
        faq_answer="",
        quote=quote,
        quote_sha256="sha",
        strength=40.0,
        nearby_distance_signal=nearby_signal,
    )


def _llm_verdict(iid: str, quote: str, *, provider: str = "this_hotel", offers_gf: str = "yes", page_kind: str = "hotel_dining") -> dict:
    return {
        "id": iid,
        "is_lodging": "yes",
        "is_this_hotel": "yes",
        "page_kind": page_kind,
        "provider": provider,
        "offers_gf": offers_gf,
        "commitment": "offers" if offers_gf == "yes" else "none",
        "cross_contamination": "not_mentioned",
        "warning_quote": "",
        "location_match": "yes",
        "evidence_type": "official_statement" if offers_gf == "yes" else "none",
        "scope": ["breakfast"] if offers_gf == "yes" else [],
        "quote": quote,
        "confidence": "high",
    }


def test_b28_distance_landmark_vs_named_eatery() -> None:
    # Rowan Tree House / Hotel Seven 7 / Peli Kastri style: hotel breakfast near beach/town/park distance
    for name, txt in (
        ("Rowan Tree House", "<h1>Breakfast</h1><p>We serve homemade gluten-free breakfast daily for guests.</p><p>2.5 km</p><p>City centre and train station</p>"),
        ("Hotel Seven 7", "<h1>Breakfast</h1><p>Gluten-free bread and cereal are available every morning.</p><p>1.2 miles</p><p>Historic town square and park</p>"),
        ("Peli Kastri", "<h1>Breakfast</h1><p>Fresh gluten-free breakfast items prepared on request.</p><p>0.8 km</p><p>Sandy beach access</p>"),
    ):
        sr = _site(f"<html><title>{name}</title><body>{txt}</body></html>", url="https://hotel.example/breakfast")
        pkts = build_evidence_packets(sr)
        assert pkts and all(not p.nearby_distance_signal for p in pkts), f"False signal on {name}"
        dec, codes, flags, _ = evaluate_pre_llm(
            {"name": name, "website": "https://hotel.example/", "is_live_hotel": True}, pkts
        )
        assert dec == "pass_to_llm" and not codes
        assert "nearby_or_local_heading" not in flags

    # Named eatery card (non-live) MUST still hard-reject!
    sr_bad = _site(
        "<html><title>Chain Hotel</title><body><p>Five Loaves Cafe</p><p>Serves gluten-free bread daily.</p><p>4.2 Miles</p></body></html>",
        url="https://hotel.example/dining",
    )
    pkts_bad = build_evidence_packets(sr_bad)
    assert any(p.nearby_distance_signal for p in pkts_bad)
    dec_bad, codes_bad, _, _ = evaluate_pre_llm(
        {"name": "Chain Hotel", "website": "https://hotel.example/", "is_live_hotel": False}, pkts_bad
    )
    assert dec_bad == "reject" and "nearby_distance" in codes_bad


def test_b28_review_zone_faq_menu_wrapper_guards() -> None:
    # Bellavista / XBusiness: FAQ/service heading inside element with review-like class -> NOT review zone
    faq_html = """
    <html><title>Bellavista Hotel</title><body>
    <section class="guest-reviews-wrapper">
      <h2>Frequently Asked Questions</h2>
      <p>Do you have gluten-free breakfast? Yes, we offer dedicated gluten-free options daily.</p>
    </section>
    <p>Unrelated filler text about rooms and spa facilities. """ + ("Room details here. " * 4) + """</p>
    </body></html>"""
    sr_faq = _site(faq_html, url="https://hotel.example/faq")
    pkts_faq = build_evidence_packets(sr_faq)
    assert pkts_faq and all(p.zone != "review" for p in pkts_faq)

    # Large page-level wrapper (>50% body) with review class -> NOT review zone
    big_html = """
    <html><title>XBusiness Hotel</title><body>
    <div class="testimonial-container">
      <h2>Hotel Services</h2>
      <p>Our hotel dining room prepares certified gluten-free meals upon request for celiac guests.</p>
      <p>""" + ("Comfortable rooms, parking, Wi-Fi, airport shuttle. " * 12) + """</p>
    </div>
    </body></html>"""
    sr_big = _site(big_html, url="https://hotel.example/services")
    pkts_big = build_evidence_packets(sr_big)
    assert pkts_big and all(p.zone != "review" for p in pkts_big)

    # Genuine small testimonial box under Reviews heading -> STILL review zone
    small_rev = """
    <html><title>Hotel A</title><body>
    <h2>Guest Reviews</h2>
    <div class="review-card"><p>Amazing stay and wonderful gluten-free breakfast options!</p></div>
    <p>""" + ("General hotel overview about suites, pool, garden, and spa. " * 20) + """</p>
    </body></html>"""
    sr_rev = _site(small_rev, url="https://hotel.example/")
    pkts_rev = build_evidence_packets(sr_rev)
    assert pkts_rev and all(p.zone == "review" for p in pkts_rev)

    # /reviews URL -> unconditionally review zone even under FAQ heading
    sr_rurl = _site(faq_html, url="https://hotel.example/reviews")
    pkts_rurl = build_evidence_packets(sr_rurl)
    assert pkts_rurl and all(p.zone == "review" for p in pkts_rurl)


def test_b28_pdf_exempt_and_live_2model_and_blog_review(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. Jet Park PDF (/media/5652/dinner-menu-july-2025.pdf) -> NOT blog_or_event_url, NOT b24_url
    pdf_u = "https://hotel.example/media/5652/dinner-menu-july-2025.pdf"
    pdf_q = "Dinner Menu: Gluten-free pasta and bread options available daily."
    dec_pdf, codes_pdf, flags_pdf, _ = evaluate_pre_llm(
        {"name": "Jet Park Hotel", "website": "https://hotel.example/", "is_live_hotel": True},
        [_pkt(pdf_q, url=pdf_u, zone="pdf")],
    )
    assert dec_pdf == "pass_to_llm" and not codes_pdf
    assert "b28_blog_or_event_url" not in flags_pdf
    assert check_b24_post_llm_gate(pdf_u, "Dinner Menu", pdf_q) == []

    # 2. Non-live hotel keeps hard pre-LLM rejects on guest_review / nearby_distance / blog_or_event_url
    for bad_pkt, expected_code in (
        (_pkt("We offer gluten-free breakfast daily.", zone="review"), "guest_review"),
        (_pkt("We offer gluten-free breakfast daily.", nearby_signal=True), "nearby_distance"),
        (_pkt("We offer gluten-free breakfast daily.", url="https://hotel.example/blog/gf-post"), "blog_or_event_url"),
    ):
        dec_nl, codes_nl, _, _ = evaluate_pre_llm(
            {"name": "New Hotel", "website": "https://hotel.example/", "is_live_hotel": False}, [bad_pkt]
        )
        assert dec_nl == "reject" and expected_code in codes_nl

    # 3. Live hotel on /blog -> goes to 2 models AND routes to review even when both say publish + this_hotel
    blog_u = "https://hotel.example/blog/our-gluten-free-breakfast"
    blog_q = "Our hotel kitchen prepares gluten-free breakfast daily for guests."
    calls: list[str] = []

    def _fake_both_yes(model: str, api_key: str, prompt: str, **kwargs):
        calls.append(model)
        return [_llm_verdict("bl1", blog_q, provider="this_hotel")], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_both_yes)
    pool = JudgePool("k", ["gemini-3.5-flash-lite", "gemini-2.5-flash"], call_gap=0.0, sleep_fn=lambda _: None)
    recs_bl, st_bl = judge_items(
        [{
            "id": "bl1", "slug": "bl1", "name": "Hotel Example", "city": "London", "country_code": "GB",
            "website": "https://hotel.example/", "is_live_hotel": True,
            "packets": [_pkt(blog_q, url=blog_u).to_dict()],
        }],
        pool,
    )
    assert st_bl == "done" and len(calls) == 2
    assert recs_bl[0]["decision"] == "review"
    assert {"b28_blog_news_post", "b24_url"} & set(recs_bl[0]["reject_codes"])

    # 4. Live hotel with b28_guest_review -> mandatory 2 models; publishes ONLY if both approve with provider=this_hotel
    rev_q = "Our hotel restaurant serves freshly baked gluten-free bread daily."
    calls.clear()
    monkeypatch.setattr(jmod, "_call_model_json", lambda m, k, p, **kw: (calls.append(m) or [_llm_verdict("rv1", rev_q)], "ok"))
    recs_rv, _ = judge_items(
        [{
            "id": "rv1", "slug": "rv1", "name": "Hotel Example", "city": "London", "country_code": "GB",
            "website": "https://hotel.example/", "is_live_hotel": True,
            "packets": [_pkt(rev_q, zone="review").to_dict()],
        }],
        pool,
    )
    assert len(calls) == 2 and recs_rv[0]["decision"] == "published"

    # Disagreement / other_business on second model -> review (never published)
    turn = {"n": 0}
    def _fake_disagree(model: str, api_key: str, prompt: str, **kwargs):
        turn["n"] += 1
        prov = "this_hotel" if turn["n"] == 1 else "other_business"
        return [_llm_verdict("rv2", rev_q, provider=prov)], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_disagree)
    recs_dis, _ = judge_items(
        [{
            "id": "rv2", "slug": "rv2", "name": "Hotel Example", "city": "London", "country_code": "GB",
            "website": "https://hotel.example/", "is_live_hotel": True,
            "packets": [_pkt(rev_q, zone="review").to_dict()],
        }],
        pool,
    )
    assert recs_dis[0]["decision"] == "review"


def test_b29_short_explicit_gf_items_get_heading_context() -> None:
    cases = [
        ("Breakfast Buffet", "Gluten-free breads", "https://hotel.example/breakfast"),
        ("Afternoon Tea", "gluten free scones", "https://hotel.example/menu"),
        ("Desayuno", "Opciones sin TACC", "https://hotel.example/servicios"),
    ]
    for heading, line, url in cases:
        html = f"<html><title>Hotel B29</title><body><h2>{heading}</h2><ul><li>{line}</li><li>Fresh fruit</li></ul></body></html>"
        sr = _site(html, url=url)
        pkts = build_evidence_packets(sr)
        assert pkts, f"No packets built for {line}"
        assert len(pkts[0].quote) >= 20, f"Quote too short: {pkts[0].quote!r}"
        assert heading.lower() in pkts[0].quote.lower() and line.lower() in pkts[0].quote.lower()
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Hotel B29", "website": "https://hotel.example/", "is_live_hotel": True}, pkts
        )
        assert dec == "pass_to_llm" and not codes

        # Also verify evaluate_pre_llm enriches legacy pre-built short packet with heading_path!
        raw_pkt = _pkt(line, url=url, zone="main", heading_path=heading)
        dec2, codes2, _, extras2 = evaluate_pre_llm(
            {"name": "Hotel B29", "website": "https://hotel.example/", "is_live_hotel": True}, [raw_pkt]
        )
        assert dec2 == "pass_to_llm" and not codes2
        assert len(extras2["surviving_packets"][0].quote) >= 20
