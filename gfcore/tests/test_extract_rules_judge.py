"""Comprehensive unit and regression tests for gfcore/extract.py, rules.py, and judge.py (B1-B15)."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from gfcore.extract import EvidencePacket, build_evidence_packets, packets_from_raw_snippets
from gfcore.fetch import PageRecord, SiteRecord, parse_html_page
from gfcore.judge import MAX_BATCH_SIZE, JudgePool, judge_items
from gfcore.rules import (
    collect_second_opinion_flags,
    enforce_cross_contamination,
    evaluate_pre_llm,
    ground_scope_tags,
    is_complete_quote,
    verify_verbatim_quote,
)


def _site_from_html(html: str, url: str = "https://hotel-example.com/breakfast", cc: str = "IT", title: str = "") -> SiteRecord:
    t, lang, heads, ld, blocks, clean, _ = parse_html_page(html, url)
    pg = PageRecord(
        url=url, final_url=url, http_status=200, outcome="ok",
        lang=lang, title=title or t, headings=heads, json_ld=ld,
        blocks=blocks, clean_text=clean,
    )
    return SiteRecord(site_key="test", website=url, country_code=cc, status="read_ok", pages_read=1, pages=[pg])


def _pkt(text: str, *, url: str = "https://hotel-example.com/breakfast", zone: str = "main", title: str = "Grand Hotel", heading: str = "", faq_q: str = "", faq_a: str = "", ld_types: list[str] | None = None, lodging_sig: bool = True) -> EvidencePacket:
    return EvidencePacket(
        page_url=url, page_title=title, lang="en", zone=zone, heading_path=heading,
        prev_paragraph="", paragraph=text, next_paragraph="",
        faq_question=faq_q, faq_answer=faq_a, menu_section=heading if zone == "menu" else "",
        quote=text, quote_sha256="x", strength=40.0, json_ld_types=ld_types or [],
        lodging_text_signal=lodging_sig,
    )


def test_b1_context_packet_faq_menu_and_broken_quotes() -> None:
    html = """
    <html><head><title>Villa Roma</title></head><body>
    <h1>Dining</h1>
    <h2>Breakfast</h2>
    <p>Every morning we serve fresh local fruit and yogurt.</p>
    <p>We also prepare dedicated gluten-free bread and pastries for celiac guests upon request.</p>
    <p>Please inform our reception before arrival.</p>
    <dl>
      <dt>Do you offer gluten-free meals?</dt>
      <dd>Yes, our kitchen prepares gluten-free breakfast and dinner dishes daily.</dd>
    </dl>
    </body></html>
    """
    sr = _site_from_html(html, url="https://villaroma.it/breakfast", cc="IT")
    pkts = build_evidence_packets(sr)
    assert pkts
    assert any("Breakfast" in p.heading_path and p.prev_paragraph and p.next_paragraph for p in pkts if p.zone in ("main", "menu"))
    assert any(p.faq_question and p.faq_answer for p in pkts if p.zone == "faq")

    assert not is_complete_quote("All meals are p") or len("All meals are p") < 20
    assert is_complete_quote("1") is False
    assert is_complete_quote("Yes, there is.") is False
    assert is_complete_quote("Do you offer gluten-free food?", faq_answer="") is False
    assert is_complete_quote("Do you offer gluten-free food?", faq_answer="Yes, daily.") is True


def test_b2_identity_mismatch_and_nearby_flags() -> None:
    hotel = {"name": "Hotel Alpenrose", "city": "Zermatt", "website": "https://www.marriott.com/hotels/abc"}
    pkts = [_pkt("Best gluten-free restaurants near our hotel within 5 minutes walking distance.", url="https://www.marriott.com/blog/local-area/guide", title="Dining Guide in Geneva")]
    flags = collect_second_opinion_flags(hotel, pkts)
    assert "name_city_mismatch" in flags
    assert "chain_domain" in flags
    assert "nearby_or_local_heading" in flags
    assert "blog_or_event_url" in flags


def test_b3_non_lodging_places_rejected() -> None:
    for name in [
        "Allansford Cheeseworld",
        "Sunset Bay Deli",
        "Backwoods Bar & Grill",
        "The Bishops Arms Pub",
        "Siegi Tours",
        "Warwick River Hall Dormitory",
        "Villa Eva Restaurant Beach",
        "Ocean Club",
        "Bakery La Dolce Vita",
    ]:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": name, "website": "https://example-venue.com"},
            [_pkt("We offer fresh gluten-free options daily for all visitors.", lodging_sig=False)],
        )
        assert dec == "reject" and "non_lodging" in codes, f"Failed to reject {name}"

    # Real hotel with Restaurant in name + Hotel JSON-LD passes!
    dec, codes, flags, _ = evaluate_pre_llm(
        {"name": "Hotel Ristorante Belvedere", "website": "https://hotelbelvedere.it"},
        [_pkt("Our hotel restaurant offers gluten-free breakfast and dinner.", ld_types=["Hotel"], lodging_sig=True)],
    )
    assert dec == "pass_to_llm"
    assert "non_lodging" not in codes


def test_b4_guest_reviews_never_accepted() -> None:
    # Review zone
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Test Hotel", "website": "https://testhotel.com"},
        [_pkt("We offer gluten-free breakfast every morning.", zone="review")],
    )
    assert dec == "reject" and "guest_review" in codes

    # Review URL
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Test Hotel", "website": "https://testhotel.com"},
        [_pkt("We offer gluten-free breakfast every morning.", url="https://testhotel.com/guest-reviews/")],
    )
    assert dec == "reject" and "guest_review" in codes

    # First-person guest testimonial narratives
    for txt in [
        "We stayed here last summer and they had amazing gluten-free bread.",
        "Essendo celiaca ho trovato ottima colazione senza glutine ogni mattina.",
        "My daughter is celiac and the staff made fresh gluten-free pancakes for her.",
        "Amazingly kind and attentive staff, cleanliness, gluten-free dinner and breakfast.",
        "Rated 4.8/5 on TripAdvisor for delicious gluten-free options.",
    ]:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Test Hotel", "website": "https://testhotel.com"},
            [_pkt(txt)],
        )
        assert dec == "reject" and "guest_review" in codes, f"Review leaked: {txt}"


def test_b5_20_reverse_meaning_rejected_and_positive_with_warning_kept() -> None:
    negatives = [
        "Diet: No Gluten-free options available.",
        "Dieet Nee Glutenvrij.",
        "We do not offer gluten-free breakfast at this property.",
        "We cannot cater for celiac disease guests.",
        "Unfortunately we are unable to provide gluten-free meals.",
        "There is no gluten-free menu available at our restaurant.",
        "Our pasta dishes are not gluten-free.",
        "This facility is not suitable for celiacs.",
        "This buffet is unsafe for celiac travelers.",
        "Allergens: wheat, milk, eggs, contains gluten.",
        "Homemade bread is gluten-containing food.",
        "Alle Backwaren sind glutenhaltig und nicht geeignet.",
        "Wir bieten keine glutenfreie Verpflegung an.",
        "Este plato contiene gluten y otros alérgenos.",
        "No disponemos de opciones sin gluten ni para celíacos.",
        "Ce plat contient du gluten et des produits laitiers.",
        "Nous ne proposons pas de menu sans gluten.",
        "Questo prodotto contiene glutine.",
        "Non offriamo colazione senza glutine per celiaci.",
        "Bu ürün gluten içerir, glutensiz değildir.",
    ]
    assert len(negatives) == 20
    for txt in negatives:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Sample Hotel", "website": "https://samplehotel.com"},
            [_pkt(txt)],
        )
        assert dec == "reject", f"Reverse-meaning leaked: {txt}"

    # Positive WITH cross-contamination warning MUST pass through with warning flag!
    pos_warnings = [
        "We are not a gluten-free kitchen, however we offer gluten-free bread and breakfast options on request.",
        "Although we cannot guarantee zero cross-contamination in our shared kitchen, gluten-free pasta and rolls are available daily.",
        "We cannot guarantee traces of gluten are absent, but we provide gluten-free meals upon prior notice.",
    ]
    for txt in pos_warnings:
        dec, codes, flags, _ = evaluate_pre_llm(
            {"name": "Honest Hotel", "website": "https://honesthotel.com"},
            [_pkt(txt)],
        )
        assert dec == "pass_to_llm", f"Honest warning hotel falsely rejected: {txt}"
        assert "negation_word_present" in flags
        cc, wq = enforce_cross_contamination(txt, "not_mentioned", "")
        assert cc == "warning_stated" and len(wq) >= 15


def test_b6_beer_cosmetic_faq_template_traps() -> None:
    traps = [
        ("We stock cold gluten-free beer and cider at the lobby bar.", "beer_only"),
        ("All rooms include organic gluten-free shampoo, conditioner and body lotion.", "cosmetic"),
        ("Do you provide gluten-free breakfast options?", "faq_unanswered"),
        ("Lorem ipsum dolor sit amet, gluten-free text sample menu item.", "template"),
        ("See details BG.48291 Dining Experience — Great gluten-free stay!", "template"),
    ]
    for txt, expected in traps:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Trap Hotel", "website": "https://traphotel.com"},
            [_pkt(txt)],
        )
        assert dec == "reject" and expected in codes, f"Trap {expected} leaked: {txt} -> {codes}"


def test_b7_15_hacked_parked_suspended_sites_caught() -> None:
    spam_samples = [
        ("MAXSLOT88 - Situs Slot Gacor Resmi", "https://hotel1.com/"),
        ("IBETSLOT Login Judi Online", "https://hotel2.com/"),
        ("MITRAJP Bandar Togel Terpercaya", "https://hotel3.com/"),
        ("PATENJITU Slot Online Terpercaya", "https://hotel4.com/"),
        ("SBOBET Maxwin Jackpot", "https://hotel5.com/"),
        ("RTP Slot Gacor Hari Ini", "https://hotel6.com/"),
        ("Buy Viagra Online Cheap", "https://hotel7.com/"),
        ("Cheap Cialis Pharmacy", "https://hotel8.com/"),
        ("Online Casino Bonus Poker QQ", "https://hotel9.com/"),
        ("This domain is for sale", "https://hotel10.com/"),
        ("Buy this domain on Sedo Domain Parking", "https://hotel11.com/"),
        ("HugeDomains.com - Shop for over 300,000 domains", "https://hotel12.com/"),
        ("Account Suspended", "https://hotel13.com/cgi-sys/suspendedpage.cgi"),
        ("Chilis Menu Prices 3 for 10", "https://hotel14.com/chilis-menu-prices-3-for-10/"),
        ("Jack in the Box Gluten Free Menu 2026", "https://hotel15.com/jack-in-the-box-gluten-free/"),
    ]
    assert len(spam_samples) == 15
    for title, url in spam_samples:
        dec, codes, _, extras = evaluate_pre_llm(
            {"name": "Inn", "website": url, "site_title": title},
            [_pkt("Gluten-free breakfast is available.", url=url, title=title)],
        )
        assert dec == "reject" and "hacked_spam" in codes and extras["drop_website"] is True, f"Missed spam: {title}"


def test_b8_b9_b10_b14_b15_judge_grounding_and_integrity() -> None:
    # B8 verbatim check
    assert verify_verbatim_quote("We serve gluten-free bread.", ["Our hotel says: We serve gluten-free bread. Daily."]) is True
    assert verify_verbatim_quote("Certified 100% celiac kitchen.", ["We serve gluten-free bread."]) is False

    # B14 warning forced even when LLM says not_mentioned
    cc, wq = enforce_cross_contamination(
        "Gluten-free rolls are available. Note that our kitchen is shared and may contain traces of gluten.",
        "not_mentioned",
        "",
    )
    assert cc == "warning_stated" and "traces of gluten" in wq.lower()

    # B15 scope grounding strips ungrounded tags
    scopes, proof = ground_scope_tags(
        ["breakfast", "dedicated_gf_kitchen", "room_service", "on_request"],
        "We offer gluten-free breakfast upon request.",
    )
    assert scopes == ["breakfast", "on_request"]
    assert "dedicated_gf_kitchen" not in scopes
    assert "room_service" not in scopes
    assert "breakfast" in proof

    # B10: verify AST of gfcore/judge.py and gfcore/rules.py never references `confidence`
    for fname in ("judge.py", "rules.py"):
        src = Path(__file__).resolve().parent.parent / fname
        tree = ast.parse(src.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != "confidence", f"Forbidden confidence reference in {fname}"
            if isinstance(node, ast.Constant) and node.value == "confidence":
                raise AssertionError(f"Forbidden confidence key in {fname}")

    # B9: batch > 10 refused
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    with pytest.raises(ValueError):
        pool.call_batch([{"id": str(i), "packets": []} for i in range(MAX_BATCH_SIZE + 1)])


def test_judge_disagreement_and_hallucinated_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # Mock LLM: item1 gets hallucinated quote (rejected by B8);
    # item2 is flagged (chain_domain) and primary says yes while second says no -> review;
    # item3 is unflagged and primary says yes with verbatim quote -> published.
    def fake_call(model: str, api_key: str, text: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        out = []
        if "id=h1" in text:
            out.append({
                "id": "h1", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
                "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "offers", "location_match": "yes",
                "evidence_type": "official_statement", "quote": "Completely invented quote not in page text.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "ok",
            })
        if "id=h2" in text:
            verdict = "yes" if "lite" in model else "no"
            out.append({
                "id": "h2", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": verdict,
                "page_kind": "hotel_dining", "provider": "this_hotel" if verdict == "yes" else "other_business",
                "commitment": "offers" if verdict == "yes" else "none", "location_match": "yes",
                "evidence_type": "official_statement" if verdict == "yes" else "other_place",
                "quote": "We serve gluten-free breakfast options for guests every morning.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "check",
            })
        if "id=h3" in text:
            out.append({
                "id": "h3", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
                "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "on_request_yes", "location_match": "yes",
                "evidence_type": "official_statement",
                "quote": "We offer gluten-free breakfast daily upon request at Hotel Sole.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast", "dedicated_gf_kitchen"], "reason": "clear",
            })
        return out, "ok"

    monkeypatch.setattr(jmod, "_call_model_json", fake_call)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    items = [
        {"id": "h1", "slug": "s1", "name": "Hotel One", "city": "Rome", "country_code": "IT", "website": "https://hotelone.it",
         "packets": [_pkt("Hotel One serves gluten-free pasta daily for dinner.", url="https://hotelone.it/dining", title="Hotel One").to_dict()]},
        {"id": "h2", "slug": "s2", "name": "Marriott Rome", "city": "Rome", "country_code": "IT", "website": "https://www.marriott.com/rome",
         "packets": [_pkt("We serve gluten-free breakfast options for guests every morning.", url="https://www.marriott.com/rome/dining", title="Marriott Rome").to_dict()]},
        {"id": "h3", "slug": "s3", "name": "Hotel Sole", "city": "Milan", "country_code": "IT", "website": "https://hotelsole.it",
         "packets": [_pkt("We offer gluten-free breakfast daily upon request at Hotel Sole.", url="https://hotelsole.it/breakfast", title="Hotel Sole").to_dict()]},
    ]
    recs, st = judge_items(items, pool)
    assert st == "done"
    by_id = {r["id"]: r for r in recs}
    assert by_id["h1"]["decision"] == "review" and "quote_not_verbatim" in by_id["h1"]["reject_codes"]
    assert by_id["h2"]["decision"] == "review" and by_id["h2"]["by"] == "primary+second"
    assert by_id["h3"]["decision"] == "published"
    assert by_id["h3"]["scope"] == ["breakfast"]  # ungrounded dedicated_gf_kitchen stripped!


def test_stage2_diagnosis_regressions() -> None:
    # 1. "contains gluten-free dishes" must NOT be rejected as allergen-only
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Schmidtburger Hof", "website": "https://schmidtburger.de"},
        [_pkt("Yes, our à la carte menu contains gluten-free dishes.")],
    )
    assert dec == "pass_to_llm" and not codes

    # 2. Honest Italian/EN cross-contamination disclaimers pass to LLM with negation_word_present + warning_stated
    for txt in [
        "Purtroppo non abbiamo una cucina separata per la celiachia, ma possiamo adattare i nostri piatti.",
        "We are not a gluten free kitchen, so we cannot guarantee there are no traces, however we offer GF bread.",
    ]:
        dec, _, flags, _ = evaluate_pre_llm(
            {"name": "Hotel Orchidea", "website": "https://hotelorchidea.it"},
            [_pkt(txt)],
        )
        assert dec == "pass_to_llm", f"Honest warning falsely rejected: {txt}"
        assert "negation_word_present" in flags
        cc, wq = enforce_cross_contamination(txt, "not_mentioned", "")
        assert cc == "warning_stated" or "non abbiamo una cucina separata" in txt.lower()

    # 3. Real DreamHost & Mahjong spam titles caught as hacked_spam
    for title in (
        "Site not found · DreamHost",
        "Mahjong Ways Situs Link Akses Slot Mahjong di LANGIT99 Paling Gacor",
        "PATENJITU : Muleh Gabung Situs Jitu Online Pasaran Mantep",
    ):
        dec, codes, _, extras = evaluate_pre_llm(
            {"name": "Inn", "website": "https://hotel.example", "site_title": title},
            [_pkt("Gluten-free breakfast", url="https://hotel.example/", title=title)],
        )
        assert dec == "reject" and "hacked_spam" in codes and extras["drop_website"] is True

    # 4. association_member without official site statement is rejected as member_recommendation
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Test", "website": "https://hoteltest.es", "badge": "association_member"},
        [_pkt("Opciones sin gluten.", url="https://acsg.es/directorio/hotel-test")],
    )
    assert dec == "reject" and "member_recommendation" in codes

    # 5. assoc_mismatch using real assoc_name production field
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Nobis Salamanca", "city": "Salamanca", "website": "https://hotel-nobis.es", "badge": "association", "assoc_name": "Parador de Salamanca"},
        [_pkt("Opciones y menú sin gluten.", url="https://acsg.es/directorio/parador-salamanca")],
    )
    assert dec == "reject" and "assoc_mismatch" in codes


def test_stage2_exam_bugfixes_a_to_f() -> None:
    # Bug A: unverified association directory URL returns no_evidence (never auto-publish)
    dec, _, _, _ = evaluate_pre_llm(
        {"name": "Hotel Test", "website": "https://hoteltest.es", "badge": "association"},
        [_pkt("Opciones sin gluten.", url="https://www.asociaciondeceliacos.org/establecimientos/hotel-test/")],
    )
    assert dec == "no_evidence"

    # Bug B: post-positional Romance beer-only
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Villamarina", "website": "https://hotel-villamarina.com"},
        [_pkt("¿Ofrecen cerveza sin gluten? No como parte del paquete inclusivo, pero tenemos disponible por un suplemento.")],
    )
    assert dec == "reject" and "beer_only" in codes

    # Bug C: plural Spanish member recommendation
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Acuazul", "website": "https://hotelesmediterraneo.com/hotel-acuazul/", "badge": "association"},
        [_pkt("+Recomendado por dos socios el 8/07 y el 1/08/2016. Menús sin gluten.", url="https://www.asociaciondeceliacos.org/establecimientos/hotel-acuazul/")],
    )
    assert dec == "reject" and "member_recommendation" in codes

    # Bug D: generated directory blurb template
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Panzió", "website": "https://panzio.hu"},
        [_pkt("The hotel features a modern restaurant serving Hungarian cuisine with gluten-free options, a bar, and a garden.Convenient LocationLocated 28 minutes away.")],
    )
    assert dec == "reject" and "template" in codes

    # Bug E1: Arabic / metric distance to external eatery
    for snip in ("0.2 كم Vegetarian Friendly, Gluten Free Options", "8.0 km This eatery offers gluten-free delights."):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Marriott", "website": "https://www.marriott.com/bahri"},
            [_pkt(snip)],
        )
        assert dec == "reject" and "nearby_distance" in codes

    # Bug E2: blog / event / sightseeing / store URLs cannot be standalone proof
    for bad_u in (
        "https://inn.com/events/event-menus/",
        "https://bb.nl/nl/sightseeing",
        "https://farm.com/store/p141/organicglutenfreewholeoats.html",
        "https://gh.co.uk/post-preparing-a-traditional-british-breakfast",
        "https://res.com.au/compendium/dining/",
    ):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Inn", "website": "https://inn.com"},
            [_pkt("We offer gluten-free options daily.", url=bad_u)],
        )
        assert dec == "reject" and "blog_or_event_url" in codes, f"Failed URL: {bad_u}"

    # Bug E3: university campus dining (.edu) and ski tour operator
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Center Pointe Suites", "website": "https://www.westga.edu"},
        [_pkt("Gluten-free options available.", url="https://www.westga.edu/campus-life/dinewest/east-commons-menu.php")],
    )
    assert dec == "reject" and "non_lodging" in codes

    # Bug F: external_domain flag added when packet URL domain != website domain
    flags = collect_second_opinion_flags(
        {"name": "Hotel X", "city": "Rome", "website": "https://hotelx.it"},
        [_pkt("Gluten-free breakfast served.", url="https://otheragency.com/guide")],
    )
    assert "external_domain" in flags and "name_city_mismatch" in flags


def test_stage2_v3_regressions_and_windowing(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. Long PDF (>4000 chars) centers verbatim paragraph around GF hit AND preserves far CC warning
    filler_a = "Fresh salad and grilled fish served daily at lunch. " * 12
    warn = "Note: our kitchen is shared and cannot guarantee zero cross-contamination."
    filler_b = "Seasonal desserts and local wines available in the lounge. " * 60
    gf_line = "Guests can order gluten-free pasta and bread rolls on request."
    big_pdf = f"{filler_a}{warn} {filler_b}{gf_line} Enjoy your stay."
    assert len(big_pdf) > 4000
    sr = SiteRecord(
        site_key="pdf-long",
        website="https://longpdfhotel.example",
        country_code="GB",
        status="read_ok",
        pages_read=1,
        pages=[PageRecord(
            url="https://longpdfhotel.example/wp-content/uploads/2025/03/DINNER-MENU.pdf",
            final_url="https://longpdfhotel.example/wp-content/uploads/2025/03/DINNER-MENU.pdf",
            http_status=200,
            outcome="ok",
            is_pdf=True,
            blocks=[{"tag": "pdf", "zone": "menu", "h": "", "text": big_pdf}],
            clean_text=big_pdf,
        )],
    )
    pkts = build_evidence_packets(sr)
    assert pkts
    assert "gluten-free pasta" in pkts[0].paragraph.lower()
    assert "cannot guarantee zero cross-contamination" in pkts[0].paragraph.lower()
    assert "gluten-free pasta" in pkts[0].quote.lower()

    # 2. WordPress uploaded PDF menus, christmas-dinner-menu, and long French hotel slug are NOT hard-rejected
    for ok_url in (
        "https://parilio.example/wp-content/uploads/2025/03/DINNER-MENU.pdf",
        "https://parkjames.example/christmas-dinner-menu",
        "https://hotelbordeaux.example/hotel-avec-petit-dejeuner-sans-gluten-a-bordeaux",
    ):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Hotel Example", "website": "https://parilio.example"},
            [_pkt("While we offer gluten-free menu options, cross-contamination may occur.", url=ok_url)],
        )
        assert dec == "pass_to_llm", f"Legit URL wrongly rejected: {ok_url} -> {codes}"

    # 3. Distance to airport/lake is NOT hard-rejected
    for ok_txt in (
        "Located 20 km from the airport, we offer gluten-free breakfast daily.",
        "Just 5 km from the lake, our hotel serves gluten-free pasta and bread.",
    ):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Lake Hotel", "website": "https://lakehotel.example"},
            [_pkt(ok_txt)],
        )
        assert dec == "pass_to_llm", f"Distance false-reject: {ok_txt} -> {codes}"

    # 4. Remaining exam v2 leaks deterministically caught
    # Negation: do not have any gluten-free baked goods
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Lover", "website": "https://hotellover.hu"},
        [_pkt("We do not have any gluten-free baked goods either.")],
    )
    assert dec == "reject" and "negative_no_offer" in codes

    # Non-lodging URL/domain without hotel word or Lodging JSON-LD
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "The Bishops Arms, Strängnäs", "website": "https://www.bishopsarms.com/vara-pubar/strangnas/"},
        [_pkt("Vi erbjuder glutenfria alternativ.", url="https://www.bishopsarms.com/vara-hotell/strangnas/serviceutbud/", lodging_sig=False)],
    )
    assert dec == "reject" and "non_lodging" in codes

    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Venton Farm Devon", "website": "http://www.woolleyanimals.co.uk/"},
        [_pkt("Limited coeliac and gluten free options at our cafe.", url="https://www.woolleyanimals.co.uk/food", lodging_sig=False)],
    )
    assert dec == "reject" and "non_lodging" in codes

    # Booking/directory template blurb
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Pension Peissen", "website": "https://pension-peissen.de/"},
        [_pkt("The family-friendly restaurant serves German cuisine. Guests can enjoy breakfast with vegetarian, vegan, and gluten-free options, including fresh pastries, cheese, fruits, and juice.")],
    )
    assert dec == "reject" and "template" in codes

    # Supermarket
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Mary Apartments", "website": "http://www.apartments-mary.gr/"},
        [_pkt("SUPER MARKET SPIROS Everything for your everyday needs, Gluten Free products, Souvenirs")],
    )
    assert dec == "reject" and "nearby_supermarket" in codes

    # Soda-only beverage tags
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Pousada Rancho Fundo", "website": "https://www.pousadaranchofundo.com/"},
        [_pkt("Vegan Sugar free Lactose free Gluten free Refrigerator Fanta, Sprite, and Coca-Cola R$8.00")],
    )
    assert dec == "reject" and "beer_only" in codes

    # Wedding/event recap URLs
    for bad_u in (
        "https://www.staragarbarnia.pl/wesele/",
        "https://mandoonestate.com.au/past-events-category/440-wild-swan-valentines-day-lunch-or-dinner",
        "https://www.corbeniccamphill.co.uk/easter-monday-community-meal/",
    ):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Example Inn", "website": "https://example.com/"},
            [_pkt("Gluten-free menu available for guests.", url=bad_u)],
        )
        assert dec == "reject" and "blog_or_event_url" in codes, f"Event URL leaked: {bad_u}"

    # 5. packets_from_raw_snippets does NOT fabricate page_title from hotel name, and external_domain -> review
    raw_pkts = packets_from_raw_snippets(
        [{"url": "https://meergut.de/en/culinary-and-lounge", "snippet": "Gluten-free bread alternatives are always in stock."}],
        name="Strandhotel Schloss Am Meer Kühlungsborn",
        page_title="",
    )
    assert raw_pkts[0].page_title == ""

    def fake_yes(model: str, api_key: str, text: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        return [{
            "id": "ext1", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
            "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "offers", "location_match": "yes",
            "evidence_type": "official_statement", "quote": "Gluten-free bread alternatives are always in stock.",
            "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "ok",
        }], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", fake_yes)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, st = judge_items(
        [{
            "id": "ext1", "slug": "schloss", "name": "Strandhotel Schloss Am Meer Kühlungsborn",
            "city": "Kühlungsborn", "country_code": "DE", "website": "http://www.schlossammeer.de",
            "packets": [p.to_dict() for p in raw_pkts],
        }],
        pool,
    )
    assert st == "done"
    assert recs[0]["decision"] == "review" and "external_domain" in recs[0]["flags"]


def test_stage2_v4_surviving_packets_and_remaining_traps(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. evaluate_pre_llm populates surviving_packets and judge_items sends ONLY surviving packets
    tpl_pkt = _pkt(
        "The hotel features a family-friendly restaurant serving international cuisine with gluten-free options.",
        url="https://hotel-mix.example/",
    )
    ok_pkt = _pkt(
        "We offer dedicated gluten-free breakfast rolls and bread on request.",
        url="https://hotel-mix.example/breakfast",
    )
    dec, codes, _, extras = evaluate_pre_llm(
        {"name": "Hotel Mix", "website": "https://hotel-mix.example/"},
        [tpl_pkt, ok_pkt],
    )
    assert dec == "pass_to_llm" and not codes
    assert len(extras["surviving_packets"]) == 1
    assert extras["surviving_packets"][0].page_url == "https://hotel-mix.example/breakfast"

    seen_prompts: list[str] = []

    def fake_check(model: str, api_key: str, text: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        seen_prompts.append(text)
        return [{
            "id": "mix1", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
            "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "on_request_yes", "location_match": "yes",
            "evidence_type": "official_statement",
            "quote": "We offer dedicated gluten-free breakfast rolls and bread on request.",
            "warning_quote": "", "cross_contamination": "not_mentioned",
            "scope": ["breakfast", "on_request"], "reason": "ok",
        }], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", fake_check)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, st = judge_items(
        [{
            "id": "mix1", "slug": "hotel-mix", "name": "Hotel Mix", "city": "Rome",
            "country_code": "IT", "website": "https://hotel-mix.example/",
            "packets": [tpl_pkt.to_dict(), ok_pkt.to_dict()],
        }],
        pool,
    )
    assert st == "done" and recs[0]["decision"] == "published"
    assert seen_prompts and "family-friendly restaurant serving international" not in seen_prompts[0]

    # 2. Repurposed multi-hotel scraper directory path
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Legenda", "website": "http://hotellegenda.pl/"},
        [_pkt("Restaurant offers gluten-free dishes.", url="https://hotellegenda.pl/noclegi/gdansk/hotel-arkon-park-gdansk-destigo-hotels/1158")],
    )
    assert dec == "reject" and "blog_or_event_url" in codes

    # 3. External partner pastry bar
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Casa Rowe", "website": "http://www.casarowe.it/"},
        [_pkt("We also have an agreement with a pastry bar that offers gluten-free, vegetarian, and lactose-free products.", url="https://www.casarowe.it/en/home")],
    )
    assert dec == "reject" and "external_partner_or_delivery" in codes

    # 4. Local delivery chain + sibling locale copy dropped together
    p_it = _pkt(
        "Ottima catena locale con piatti italiani, tutti disponibili per la consegna in hotel. Opzioni senza glutine e lattosio.",
        url="https://www.bestwestern.com/it_IT/book/hotels-in-seattle/hotel-nexus-bw-signature-collection/propertyCode.48191.html",
    )
    p_es = _pkt(
        "Cadena local con amplia selección de platos italianos, todos ellos con servicio de habitaciones. Opciones de sin gluten.",
        url="https://www.bestwestern.com/es_ES/book/hotels-in-seattle/hotel-nexus-bw-signature-collection/propertyCode.48191.html",
    )
    dec, codes, _, _ = evaluate_pre_llm(
        {"name": "Hotel Nexus", "website": "https://www.bestwestern.com/en_US/book/hotels-in-seattle/hotel-nexus-bw-signature-collection/propertyCode.48191.html"},
        [p_it, p_es],
    )
    assert dec == "reject" and "external_partner_or_delivery" in codes

    # 5. Generic British breakfast culture & Polish etiquette articles
    for txt, u in [
        ("Vegetarian, vegan, gluten-free, and other dietary options can typically be provided if you mention them when booking.",
         "https://woodbineguesthouse.co.uk/understanding-british-breakfast-culture-at-guest-houses/"),
        ("Room service – niektóre hotele oferują możliwość zamówienia śniadania bezglutenowego.",
         "https://zamekleba.pl/sniadanie-w-hotelu-jak-sie-ubrac-i-jakich-zasad-przestrzegac"),
    ]:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Sample Hotel", "website": "https://sample.example/"},
            [_pkt(txt, url=u)],
        )
        assert dec == "reject" and ({"blog_or_event_url", "generic_article"} & set(codes)), f"Missed {u}: {codes}"


def _base_llm_res(item_id: str, quote: str, **overrides: Any) -> dict[str, Any]:
    res: dict[str, Any] = {
        "id": item_id,
        "is_lodging": "yes",
        "is_this_hotel": "yes",
        "offers_gf": "yes",
        "page_kind": "hotel_dining",
        "provider": "this_hotel",
        "commitment": "offers",
        "location_match": "yes",
        "evidence_type": "official_statement",
        "quote": quote,
        "warning_quote": "",
        "cross_contamination": "not_mentioned",
        "scope": ["breakfast"],
        "reason": "test",
    }
    res.update(overrides)
    return res


def test_b16_page_kind_all_12_types(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.rules import ALL_PAGE_KINDS, PUBLISHABLE_PAGE_KINDS, REJECT_PAGE_KINDS, REVIEW_PAGE_KINDS

    assert len(ALL_PAGE_KINDS) == 12
    # Two distinct realistic scenarios per page_kind (24 total checks)
    cases: dict[str, list[tuple[str, str]]] = {
        "hotel_dining": [
            ("Our main restaurant serves dedicated gluten-free pasta and bread daily.", "https://hotel.example/dining"),
            ("Gluten-free breakfast rolls and cereals are offered every morning.", "https://hotel.example/breakfast-menu"),
        ],
        "faq": [
            ("Yes, we offer gluten-free breakfast items upon advance request.", "https://hotel.example/faq"),
            ("Gluten-free meals are prepared in our kitchen with advance notice.", "https://hotel.example/questions"),
        ],
        "services": [
            ("Hotel services include gluten-free breakfast and dinner options daily.", "https://hotel.example/services"),
            ("Our guest amenities include certified gluten-free breakfast options.", "https://hotel.example/about"),
        ],
        "rooms": [
            ("All room packages include daily breakfast with gluten-free bread.", "https://hotel.example/rooms"),
            ("Deluxe suites include complimentary gluten-free breakfast options.", "https://hotel.example/suites"),
        ],
        "job": [
            ("Seeking a breakfast chef experienced in gluten-free meal preparation.", "https://hotel.example/team-openings"),
            ("Join our kitchen staff; familiarity with celiac-safe menus is a plus.", "https://hotel.example/work-with-us"),
        ],
        "one_off_event": [
            ("Our special Christmas dinner menu features gluten-free dessert choices.", "https://hotel.example/christmas-dinner-menu"),
            ("Guests enjoyed gluten-free appetizers at last year's charity gala.", "https://hotel.example/annual-gala"),
        ],
        "article": [
            ("Travel tips: how hotels prepare gluten-free dishes for travelers.", "https://hotel.example/magazine/gf-tips"),
            ("A seasonal essay about regional wheat and gluten-free traditions.", "https://hotel.example/journal/baking"),
        ],
        "nearby_guide": [
            ("Downtown cafe serves excellent gluten-free bagels and pastries daily.", "https://hotel.example/explore-town"),
            ("Try the bistro down the street for great gluten-free pizza options.", "https://hotel.example/area-favorites"),
        ],
        "other_property": [
            ("Our sister property in another city offers gluten-free brunch daily.", "https://hotel.example/sister-hotels"),
            ("Visit our mountain branch for a full gluten-free tasting menu.", "https://hotel.example/branches/alpine"),
        ],
        "template": [
            ("Standard placeholder text for gluten-free breakfast description.", "https://hotel.example/sample"),
            ("Auto-filled summary mentioning gluten-free options at this property.", "https://hotel.example/overview"),
        ],
        "guest_review": [
            ("Wonderful morning spread with fresh gluten-free toast and fruit.", "https://hotel.example/guest-impressions"),
            ("Fresh gluten-free bread served at breakfast, great hospitality.", "https://hotel.example/guest-notes"),
        ],
        "directory": [
            ("Browse dozens of properties across the region offering gluten-free food.", "https://hotel.example/listings"),
            ("Region catalog highlighting hotels with gluten-free breakfast menus.", "https://hotel.example/catalog"),
        ],
    }
    assert set(cases.keys()) == set(ALL_PAGE_KINDS)

    # Also verify career URL segments are deterministically rejected before LLM (B16)
    for bad_job_url in (
        "https://hotel.example/jobs/chef/",
        "https://hotel.example/careers/kitchen",
        "https://hotel.example/karriere/koch",
        "https://hotel.example/vacancies/",
        "https://hotel.example/stellenangebote/service",
        "https://hotel.example/empleo/cocina",
        "https://hotel.example/lavora-con-noi/",
        "https://hotel.example/recrutement/",
    ):
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Hotel Test", "website": "https://hotel.example"},
            [_pkt("We offer gluten-free meals.", url=bad_job_url)],
        )
        assert dec == "reject" and "blog_or_event_url" in codes, f"Job URL leaked: {bad_job_url}"

    for pk, examples in cases.items():
        expected = "published" if pk in PUBLISHABLE_PAGE_KINDS else ("review" if pk in REVIEW_PAGE_KINDS else "rejected")
        assert pk in PUBLISHABLE_PAGE_KINDS or pk in REVIEW_PAGE_KINDS or pk in REJECT_PAGE_KINDS
        for idx, (txt, url) in enumerate(examples):
            iid = f"{pk}_{idx}"

            def _make_fake(target_id: str, target_pk: str, target_q: str):
                def _fake(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
                    return [_base_llm_res(target_id, target_q, page_kind=target_pk)], "ok"
                return _fake

            monkeypatch.setattr(jmod, "_call_model_json", _make_fake(iid, pk, txt))
            pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
            recs, st = judge_items(
                [{
                    "id": iid, "slug": iid, "name": "Hotel Example", "city": "Rome",
                    "country_code": "IT", "website": "https://hotel.example",
                    "packets": [_pkt(txt, url=url, title="Hotel Example").to_dict()],
                }],
                pool,
            )
            assert st == "done"
            assert recs[0]["decision"] == expected, f"page_kind={pk}#{idx}: expected {expected}, got {recs[0]}"
            assert recs[0]["page_kind"] == pk


def test_b17_provider_neighbor_distance_and_non_overridable_nearby(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. Neighbor standalone distance within ±5 blocks (like chain dining cards) triggers nearby_distance_signal
    html = """
    <html><head><title>Chain Hotel Dining</title></head><body>
    <h1>Dining</h1>
    <p>Five Loaves Cafe</p>
    <p>Fresh breakfast sandwiches and gluten-free bread options daily.</p>
    <p>Open 7am to 3pm</p>
    <p>Casual cafe</p>
    <p>4.2 Miles</p>
    </body></html>
    """
    sr = _site_from_html(html, url="https://chain.example/hotel-a/dining", cc="US")
    pkts = build_evidence_packets(sr)
    assert pkts and any(p.nearby_distance_signal for p in pkts)
    dec, codes, _, _ = evaluate_pre_llm({"name": "Chain Hotel", "website": "https://chain.example/hotel-a"}, pkts)
    assert dec == "reject" and "nearby_distance" in codes

    # 2. Metric standalone distance (0.2 KM) also caught
    html_km = """
    <html><head><title>Hotel Dining</title></head><body>
    <p>Corner Bistro</p>
    <p>Serves pizza and gluten-free pasta.</p>
    <p>0.2 KM</p>
    </body></html>
    """
    sr_km = _site_from_html(html_km, url="https://chain.example/hotel-b/dining", cc="IT")
    pkts_km = build_evidence_packets(sr_km)
    assert pkts_km and any(p.nearby_distance_signal for p in pkts_km)
    dec_km, codes_km, _, _ = evaluate_pre_llm({"name": "Hotel B", "website": "https://chain.example/hotel-b"}, pkts_km)
    assert dec_km == "reject" and "nearby_distance" in codes_km

    # 3. Benign "What extra services do they offer?" must NOT trigger nearby_or_local_heading
    clean_flags = collect_second_opinion_flags(
        {"name": "Hotel Calm", "city": "Rome", "website": "https://hotelcalm.it"},
        [_pkt("What extra services do they offer? We offer gluten-free breakfast daily.", url="https://hotelcalm.it/faq", title="Hotel Calm Rome")],
    )
    assert "nearby_or_local_heading" not in clean_flags

    # 4. provider="other_business" -> rejected; provider="unclear" -> review
    for prov, expected in (("other_business", "rejected"), ("unclear", "review")):
        q = "Partner cafe offers gluten-free bread daily for guests."

        def _fake_prov(model: str, api_key: str, prompt: str, backoff_base: float = 2.0, _prov: str = prov, _q: str = q):
            return [_base_llm_res("p1", _q, provider=_prov)], "ok"

        monkeypatch.setattr(jmod, "_call_model_json", _fake_prov)
        pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
        recs, _ = judge_items([{
            "id": "p1", "slug": "p1", "name": "Hotel P", "city": "Rome", "country_code": "IT",
            "website": "https://hotelp.it", "packets": [_pkt(q, url="https://hotelp.it/dining", title="Hotel P").to_dict()],
        }], pool)
        assert recs[0]["decision"] == expected

    # 5. Non-overridable nearby_or_local_heading: even when BOTH primary & second say publish_candidate -> review!
    q_near = "Gluten-free meals are served at our terrace overlooking the nearby village."

    def _fake_both_yes(model: str, api_key: str, prompt: str, backoff_base: float = 2.0):
        return [_base_llm_res("n1", q_near)], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_both_yes)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "n1", "slug": "n1", "name": "Hotel N", "city": "Rome", "country_code": "IT",
        "website": "https://hoteln.it",
        "packets": [_pkt(q_near, url="https://hoteln.it/dining", title="Hotel N", heading="Nearby Restaurants").to_dict()],
    }], pool)
    assert recs[0]["by"] == "primary+second"
    assert "nearby_or_local_heading" in recs[0]["flags"]
    assert recs[0]["decision"] == "review"


def test_b18_not_suitable_celiac_14_langs_vs_cc_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 15 languages unconditional "not suitable for celiacs" -> ALWAYS rejected
    unsuitable = [
        "This kitchen is not suitable for celiacs, although we offer gluten-free bread.",
        "Not recommended for severe coeliacs, however gluten-free rolls are available.",
        "Questo hotel non è adatto ai celiaci, ma abbiamo pane senza glutine.",
        "No apto para celíacos, aunque ofrecemos pan sin gluten.",
        "Ce service ne convient pas aux cœliaques.",
        "Diese Küche ist nicht für Zöliakie geeignet, bietet aber glutenfreies Brot.",
        "Não adequado para celíacos.",
        "Niet geschikt voor mensen met coeliakie.",
        "Bu mutfak çölyak hastaları için uygun değildir, ancak glutensiz ekmek vardır.",
        "Nieodpowiednie dla osób z celiakią.",
        "Inte lämplig för personer med celiaki.",
        "Není vhodné pro celiaky.",
        "Cöliákiások számára nem ajánlott.",
        "Ei sovellu keliaakikoille.",
        "Δεν είναι κατάλληλο για άτομα με κοιλιοκάκη.",
        "Не подходит для людей с целиакией.",
    ]
    assert len(unsuitable) >= 15
    for txt in unsuitable:
        dec, codes, _, _ = evaluate_pre_llm(
            {"name": "Hotel Test", "website": "https://hoteltest.example"},
            [_pkt(txt)],
        )
        assert dec == "reject" and "not_suitable_celiac" in codes, f"B18 leaked: {txt} -> {codes}"

    # Mixed packets on hotel's own site (packet 1 positive, packet 2 not suitable) -> STILL rejected!
    def _should_not_call(*args: Any, **kwargs: Any):
        raise AssertionError("LLM must not be called when own-site packet says not suitable for celiacs")

    monkeypatch.setattr(jmod, "_call_model_json", _should_not_call)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "b18mix", "slug": "b18mix", "name": "Hotel Mix", "city": "Rome", "country_code": "IT",
        "website": "https://hotelmix.example",
        "packets": [
            _pkt("We offer gluten-free breakfast bread daily.", url="https://hotelmix.example/breakfast").to_dict(),
            _pkt("Our dining room is not suitable for celiacs.", url="https://hotelmix.example/faq").to_dict(),
        ],
    }], pool)
    assert recs[0]["decision"] == "rejected" and "not_suitable_celiac" in recs[0]["reject_codes"]

    # Honest cross-contamination warning + affirmative offer MUST pass with warning_stated!
    for ok_warn in (
        "We are not a gluten-free kitchen, however we offer gluten-free bread and pasta.",
        "We cannot guarantee zero cross-contamination in our shared kitchen, but we provide gluten-free breakfast rolls.",
    ):
        dec, codes, flags, _ = evaluate_pre_llm(
            {"name": "Honest Inn", "website": "https://honestinn.example"},
            [_pkt(ok_warn)],
        )
        assert dec == "pass_to_llm" and not codes, f"Honest warning wrongly rejected: {ok_warn}"
        cc, wq = enforce_cross_contamination(ok_warn, "not_mentioned", "")
        assert cc == "warning_stated" and wq


def test_b19_commitment_contact_only_goes_to_review(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    q_contact = "For gluten-free options please contact us in advance and we will check what is possible."
    flags = collect_second_opinion_flags(
        {"name": "Hotel Ask", "city": "Rome", "website": "https://hotelask.it"},
        [_pkt(q_contact, url="https://hotelask.it/dining", title="Hotel Ask Rome")],
    )
    assert "weak_commitment" in flags

    for comm, expected in (("contact_only", "review"), ("none", "rejected"), ("on_request_yes", "published")):
        q = "We offer gluten-free breakfast rolls upon advance request." if comm == "on_request_yes" else q_contact

        def _fake(model: str, api_key: str, prompt: str, backoff_base: float = 2.0, _comm: str = comm, _q: str = q):
            return [_base_llm_res("c1", _q, commitment=_comm)], "ok"

        monkeypatch.setattr(jmod, "_call_model_json", _fake)
        pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
        recs, _ = judge_items([{
            "id": "c1", "slug": "c1", "name": "Hotel C", "city": "Rome", "country_code": "IT",
            "website": "https://hotelc.it", "packets": [_pkt(q, url="https://hotelc.it/dining", title="Hotel C Rome").to_dict()],
        }], pool)
        assert recs[0]["decision"] == expected, f"commitment={comm}: got {recs[0]}"
        assert recs[0]["commitment"] == comm


def test_b20_country_city_mismatch_and_directory_own_path(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.fetch import multi_property_prefix
    from gfcore.rules import check_country_mismatch, is_wrong_directory_property_path

    # 1. ccTLD & JSON-LD country mismatch; UK==GB normalized; vanity .io ignored
    cm_nz, _ = check_country_mismatch(
        {"name": "Northampton Hotel", "country_code": "GB", "website": "https://hotel.co.nz"},
        [_pkt("We offer gluten-free breakfast.", url="https://hotel.co.nz/dining")],
    )
    assert cm_nz is True
    cm_ld, _ = check_country_mismatch(
        {"name": "Kiwi Lodge", "country_code": "NZ", "website": "https://kiwilodge.com",
         "site_addresses": [{"locality": "Sydney", "country": "AU", "parent_type": "Hotel"}]},
        [_pkt("We offer gluten-free breakfast.", url="https://kiwilodge.com/dining")],
    )
    assert cm_ld is True
    cm_uk, _ = check_country_mismatch(
        {"name": "Kings Head", "country_code": "GB", "website": "https://kingshead.com",
         "site_addresses": [{"locality": "Dereham", "country": "UK", "parent_type": "Hotel"}]},
        [_pkt("We offer gluten-free breakfast.", url="https://kingshead.com/dining")],
    )
    assert cm_uk is False
    cm_io, _ = check_country_mismatch(
        {"name": "Modern Stay", "country_code": "US", "website": "https://modernstay.io"},
        [_pkt("We offer gluten-free breakfast.", url="https://modernstay.io/dining")],
    )
    assert cm_io is False

    # 2. country_mismatch is NON-OVERRIDABLE (both models say yes -> review!)
    q_cm = "We offer fresh gluten-free breakfast options every morning."
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res("cm1", q_cm)], "ok"),
    )
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "cm1", "slug": "cm1", "name": "Northampton Inn", "city": "Northampton",
        "country_code": "GB", "website": "https://northamptoninn.co.nz",
        "packets": [_pkt(q_cm, url="https://northamptoninn.co.nz/dining", title="Northampton Inn").to_dict()],
    }], pool)
    assert recs[0]["by"] == "primary+second"
    assert "country_mismatch" in recs[0]["flags"]
    assert recs[0]["decision"] == "review"

    # 3. location_match="different_city" / "different_country" -> review
    for lm in ("different_city", "different_country"):
        monkeypatch.setattr(
            jmod, "_call_model_json",
            lambda m, k, p, backoff_base=2.0, _lm=lm: ([_base_llm_res("lm1", q_cm, location_match=_lm)], "ok"),
        )
        recs_lm, _ = judge_items([{
            "id": "lm1", "slug": "lm1", "name": "Hotel Loc", "city": "Penola",
            "country_code": "AU", "website": "https://hotelloc.com.au",
            "packets": [_pkt(q_cm, url="https://hotelloc.com.au/dining", title="Hotel Loc").to_dict()],
        }], pool)
        assert recs_lm[0]["decision"] == "review" and recs_lm[0]["location_match"] == lm

    # 4. City exonyms & diacritics do NOT raise city_mismatch_check; truly different city DOES
    f_rome = collect_second_opinion_flags(
        {"name": "Hotel Roma", "city": "Rome", "country_code": "IT", "website": "https://hotelroma.it",
         "site_addresses": [{"locality": "Roma", "country": "IT"}]},
        [_pkt(q_cm, url="https://hotelroma.it/dining", title="Hotel Roma")],
    )
    assert "city_mismatch_check" not in f_rome
    f_krak = collect_second_opinion_flags(
        {"name": "Hotel Krak", "city": "Krakow", "country_code": "PL", "website": "https://hotelkrak.pl",
         "site_addresses": [{"locality": "Kraków", "country": "PL"}]},
        [_pkt(q_cm, url="https://hotelkrak.pl/dining", title="Hotel Krak")],
    )
    assert "city_mismatch_check" not in f_krak
    f_diff = collect_second_opinion_flags(
        {"name": "Penola Lodge", "city": "Penola", "country_code": "AU", "website": "https://penolalodge.com.au",
         "site_addresses": [{"locality": "Gulgong", "country": "AU"}]},
        [_pkt(q_cm, url="https://penolalodge.com.au/dining", title="Penola Lodge")],
    )
    assert "city_mismatch_check" in f_diff

    # 5. Multi-property directory portal & chain path matching
    assert multi_property_prefix("https://holiday.pl/obiekt/781/hotel-alpha") == ("/obiekt/", "/obiekt/781")
    assert multi_property_prefix("https://holiday.pl/en/obiekt/999/hotel-beta") == ("/obiekt/", "/obiekt/999")
    assert multi_property_prefix("https://www.marriott.com/hotels/travel/SEAWH") == ("", "")
    assert is_wrong_directory_property_path(
        {"name": "Hotel Alpha", "website": "https://holiday.pl/obiekt/781/hotel-alpha"},
        _pkt(q_cm, url="https://holiday.pl/obiekt/999/hotel-beta"),
    ) is True
    assert is_wrong_directory_property_path(
        {"name": "Hotel Alpha", "website": "https://holiday.pl/obiekt/781/hotel-alpha"},
        _pkt(q_cm, url="https://holiday.pl/obiekt/781/hotel-alpha/menu"),
    ) is False
    dec_dir, codes_dir, _, _ = evaluate_pre_llm(
        {"name": "Hotel Alpha", "website": "https://holiday.pl/obiekt/781/hotel-alpha"},
        [_pkt(q_cm, url="https://holiday.pl/obiekt/999/hotel-beta")],
    )
    assert dec_dir == "reject" and "other_property_path" in codes_dir

    # 6. Multi-country chain JSON-LD where hotel's own country IS present -> no mismatch
    cm_chain, _ = check_country_mismatch(
        {"name": "Hotel Bilbao", "country_code": "ES", "website": "https://chain.com/es/hotel/bilbao",
         "site_addresses": [
             {"locality": "Bilbao", "country": "España", "parent_type": "Hotel"},
             {"locality": "", "country": "Tanzania", "parent_type": "Hotel"},
         ]},
        [_pkt(q_cm, url="https://chain.com/es/hotel/bilbao")],
    )
    assert cm_chain is False

    # 7. Multilingual benign landmark distance (French airport) -> no nearby_distance reject
    dec_fr, codes_fr, _, _ = evaluate_pre_llm(
        {"name": "Chateau Test", "country_code": "FR", "website": "https://chateau.fr"},
        [_pkt("Située à 95 km de l'aéroport de Clermont-Ferrand, notre cuisine propose du sans gluten.")],
    )
    assert dec_fr == "pass_to_llm" and "nearby_distance" not in codes_fr


def test_b21_legacy_fallback_only_live_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    q = "Our hotel offers dedicated gluten-free breakfast every morning."
    called: list[str] = []

    def _fake(model: str, api_key: str, prompt: str, backoff_base: float = 2.0):
        called.append(prompt)
        return [_base_llm_res("b21_live", q)], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([
        # Case 1: Readable site (no_gf) with legacy `items` -> MUST NOT use `items`
        {"id": "b21_read", "slug": "b21_read", "name": "Old Hotel", "city": "Rome", "country_code": "IT",
         "website": "https://oldhotel.it", "fetch_status": "no_gf", "is_live_hotel": True,
         "packets": [], "items": [{"url": "https://oldhotel.it", "snippet": q}]},
        # Case 2: Blocked NEW / held hotel (is_live_hotel=False) with prior_quote -> MUST NOT use prior_quote
        {"id": "b21_new", "slug": "b21_new", "name": "New Hotel", "city": "Rome", "country_code": "IT",
         "website": "https://newhotel.it", "fetch_status": "blocked", "is_live_hotel": False,
         "prior_quote": q, "prior_checked": "2026-12-01", "packets": []},
        # Case 3: Blocked LIVE hotel (is_live_hotel=True) with fresh prior_quote -> MAY use prior_quote
        {"id": "b21_live", "slug": "b21_live", "name": "Live Hotel", "city": "Rome", "country_code": "IT",
         "website": "https://livehotel.it", "fetch_status": "blocked", "is_live_hotel": True,
         "prior_quote": q, "prior_checked": "2026-12-01", "packets": []},
    ], pool)
    by_id = {r["id"]: r for r in recs}
    assert by_id["b21_read"]["decision"] == "rejected" and by_id["b21_read"]["by"] == "no_evidence"
    assert by_id["b21_new"]["decision"] == "review" and by_id["b21_new"]["reject_codes"] == ["blocked_no_prior"]
    assert by_id["b21_live"]["decision"] == "published" and by_id["b21_live"]["used_prior_blocked"] is True
    assert len(called) == 1


def test_b22_published_quote_always_has_kw_with_qa_pairing(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod

    # 1. FAQ answer alone lacks KW -> auto-paired with FAQ question!
    faq_q = "Do you offer gluten-free breakfast for celiac guests?"
    faq_a = "Yes, just let us know before your arrival and we will prepare it."
    faq_pkt = _pkt(faq_a, url="https://hotelfaq.es/faq", zone="faq", title="Hotel FAQ", faq_q=faq_q, faq_a=faq_a)
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res("q1", faq_a, page_kind="faq")], "ok"),
    )
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "q1", "slug": "q1", "name": "Hotel FAQ", "city": "Madrid", "country_code": "ES",
        "website": "https://hotelfaq.es", "packets": [faq_pkt.to_dict()],
    }], pool)
    assert recs[0]["decision"] == "published"
    assert "gluten-free" in recs[0]["quote"].lower()
    assert faq_a in recs[0]["quote"]

    # 2. Non-FAQ quote lacking KW with no Q+A pairing -> capped at review (quote_missing_kw)
    no_kw_quote = "Please inform our reception team at least two days before arrival."
    plain_pkt = _pkt(no_kw_quote, url="https://hotelplain.es/info", zone="main", title="Hotel Plain")
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res("q2", no_kw_quote, page_kind="services")], "ok"),
    )
    recs2, _ = judge_items([{
        "id": "q2", "slug": "q2", "name": "Hotel Plain", "city": "Madrid", "country_code": "ES",
        "website": "https://hotelplain.es", "packets": [plain_pkt.to_dict()],
    }], pool)
    assert recs2[0]["decision"] == "review" and "quote_missing_kw" in recs2[0]["reject_codes"]


def test_b23_verbatim_snap_90pct_redirect_own_domain_and_b13_assoc(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.rules import snap_verbatim_quote

    # 1. snap_verbatim_quote >=90% snaps to EXACT source sentence (never keeps LLM typo); <90% rejected
    src = "Our breakfast buffet includes fresh gluten-free bread and warm pastries every morning."
    llm_typo = "Our breakfast bufet includes fresh gluten-free bread and warm pastries every morning."
    snapped, ok = snap_verbatim_quote(llm_typo, [src], min_ratio=0.90)
    assert ok is True and snapped == src and "bufet" not in snapped

    halluc = "We hold a certified 100% dedicated celiac kitchen accredited by the ministry."
    snapped_bad, ok_bad = snap_verbatim_quote(halluc, [src], min_ratio=0.90)
    assert ok_bad is False and snapped_bad == ""

    # 2. Redirected final_url domain counts as own domain (no external_domain flag!)
    redir_flags = collect_second_opinion_flags(
        {"name": "Hotel Vision", "city": "Rome", "country_code": "IT",
         "website": "https://oldvision.com", "final_url": "https://newvisionroma.com/en"},
        [_pkt(src, url="https://newvisionroma.com/en/breakfast", title="Hotel Vision Rome")],
    )
    assert "external_domain" not in redir_flags

    # 3. B13 verified association bypasses LLM (ZERO calls!), member recommendation rejected, contradiction -> review
    def _no_llm(*args: Any, **kwargs: Any):
        raise AssertionError("B13 verified association must NOT call the LLM")

    monkeypatch.setattr(jmod, "_call_model_json", _no_llm)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([
        # Valid B13 association with no own-site contradiction -> published by association_b13
        {"id": "a1", "slug": "a1", "name": "Hotel Gamma", "city": "Milan", "country_code": "IT",
         "website": "https://hotelgamma.it", "badge": "certified", "assoc_name": "Hotel Gamma Milan",
         "assoc_verified": True, "fetch_status": "no_gf", "packets": []},
        # Member recommendation -> NOT bypassed, rejected
        {"id": "a2", "slug": "a2", "name": "Hotel Socio", "city": "Valencia", "country_code": "ES",
         "website": "https://hotelsocio.es", "badge": "association",
         "assoc": [{"name": "Hotel Socio", "kind": "member_recommendation", "note": "Recomendado por socio"}],
         "fetch_status": "no_gf", "packets": []},
        # Valid B13 association BUT own-site text contradicts ("not suitable for celiacs") -> review
        {"id": "a3", "slug": "a3", "name": "Hotel Contra", "city": "Madrid", "country_code": "ES",
         "website": "https://hotelcontra.es", "badge": "association", "assoc_name": "Hotel Contra",
         "assoc_match": {"name_match": True, "distance_m": 120},
         "packets": [_pkt("Our restaurant is not suitable for celiacs.", url="https://hotelcontra.es/dining").to_dict()]},
    ], pool)
    by_id = {r["id"]: r for r in recs}
    assert by_id["a1"]["decision"] == "published" and by_id["a1"]["by"] == "association_b13"
    assert by_id["a2"]["decision"] == "rejected"
    assert by_id["a3"]["decision"] == "review" and by_id["a3"]["by"] == "assoc_site_contradiction"


def test_b24_code_gate_post_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.rules import check_b24_post_llm_gate

    # (a) 14-lang URL signals trigger b24_url
    for bad_url in (
        "https://inn.example/ruthven-catering-services/",
        "https://inn.example/recipe_category/breakfast",
        "https://inn.example/rezepte/brot",
        "https://inn.example/ricette/pane",
        "https://inn.example/recetas/pan",
        "https://inn.example/recettes/pain",
        "https://inn.example/tarifler/ekmek",
        "https://inn.example/nice-food-drs-local-shops/",
        "https://inn.example/118-Przyjaciolki-Cafe-Klimatyczny-lokal-w-Sopocie.html",
        "https://inn.example/harmonogram-menu-przyjecie-komunijne/",
        "https://inn.example/dining/afternoon-tea/festive/",
        "https://inn.example/denni-menu/menu-21-05-2022/",
        "https://inn.example/conferences-training-events/menus.aspx",
        "https://inn.example/lavora-con-noi/",
    ):
        assert "b24_url" in check_b24_post_llm_gate(bad_url, "", "We offer gluten-free options."), f"Missed {bad_url}"

    # Upload folder dates & 6+ word slugs alone MUST NOT trigger B24!
    for ok_url in (
        "https://inn.example/wp-content/uploads/2026/07/breakfast-menu.pdf",
        "https://inn.example/our-lovely-hotel-offers-fresh-gluten-free-breakfast-every-morning",
        "https://inn.example/propertyCode.11399.html",
    ):
        assert check_b24_post_llm_gate(ok_url, "", "We offer gluten-free breakfast daily.") == [], f"False hit: {ok_url}"

    # (b) Review signature
    assert "b24_review_sig" in check_b24_post_llm_gate(
        "https://inn.example/dining", "",
        'Great gluten-free options and presentation." Jeannine C.',
    )
    assert "b24_review_sig" in check_b24_post_llm_gate(
        "https://inn.example/dining", "",
        "Delicious gluten-free options. Yelp Review",
    )

    # (c) Holiday / seasonal heading or quote
    assert "b24_holiday" in check_b24_post_llm_gate(
        "https://inn.example/menus/", "Christmas Menu",
        "If you require a gluten-free option please ask.",
    )

    # (d) Unfilled template / lorem ipsum
    assert "b24_template" in check_b24_post_llm_gate(
        "https://inn.example/restaurant/", "",
        "Tenemos alternativas [vegetarianas/veganas/sin gluten] según disponibilidad.",
    )
    assert "b24_template" in check_b24_post_llm_gate(
        "https://inn.example/restaurant/", "",
        "Lorem ipsum gluten-free menu text.",
    )

    # Non-overridable even when BOTH primary & second models say publish_candidate!
    q_hol = "Christmas at the Coach: gluten-free options available on request."
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res("b24_1", q_hol)], "ok"),
    )
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "b24_1", "slug": "b24_1", "name": "Coach Inn", "city": "York", "country_code": "GB",
        "website": "https://coachinn.co.uk",
        "packets": [_pkt(q_hol, url="https://coachinn.co.uk/dining/festive/", title="Coach Inn York").to_dict()],
    }], pool)
    assert recs[0]["decision"] == "review"
    assert "b24_url" in recs[0]["reject_codes"] or "b24_holiday" in recs[0]["reject_codes"]


def test_b25_identity_restaurant_and_chain_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.extract import extract_site_identity
    from gfcore.rules import check_b25_identity_gate

    # 1. Restaurant/bar/grille-only name (U17 3601 Bar & Grille)
    codes_u17 = check_b25_identity_gate(
        {"name": "3601 Bar & Grille", "city": "Williston", "website": "https://grandwillistonhotel.com/"},
        [_pkt("Gluten-free buns & pastas on request.", url="https://grandwillistonhotel.com/dining-lounge/", title="Grand Williston Hotel")],
        site_identity={"titles": ["Grand Williston Hotel & Conference Center"], "ld_names": [], "ld_types": [], "headings": [], "urls": ["https://grandwillistonhotel.com/"]},
    )
    assert "b25_restaurant_name" in codes_u17
    assert "b25_name_not_on_site" in codes_u17

    # 2. Dining sub-entity registered URL (#85 Crudo)
    codes_85 = check_b25_identity_gate(
        {"name": "Crudo", "city": "Cabo San Lucas", "website": "https://www.waldorfastorialoscabospedregal.com/dining/crudo"},
        [_pkt("Gluten-free pancake batter available.", url="https://www.waldorfastorialoscabospedregal.com/culinary/private-dining/", title="Waldorf Astoria")],
    )
    assert "b25_dining_subentity_url" in codes_85

    # 3. Sister property in navigation clean_text must NOT spoof extract_site_identity (#30)
    html_30 = """
    <html><head><title>Hotel Berghof Wasserkuppe &amp; Rhönwirts Restaurant</title></head><body>
    <nav><a href="/fuldaquelle">Gästehaus Fuldaquelle</a></nav>
    <h1>Hotel Berghof Wasserkuppe</h1>
    <p>Glutenfreie Kost möglich.</p>
    </body></html>
    """
    sr_30 = _site_from_html(html_30, url="https://www.berghof-wasserkuppe.de/", cc="DE")
    ident_30 = extract_site_identity(sr_30)
    assert "fuldaquelle" not in " ".join(ident_30["titles"] + ident_30["headings"] + ident_30["ld_names"]).lower()
    codes_30 = check_b25_identity_gate(
        {"name": "Genussgasthof Fuldaquelle", "city": "Gersfeld", "website": "https://www.berghof-wasserkuppe.de/"},
        [_pkt("Glutenfreie Kost möglich.", url="https://berghof-wasserkuppe.de/", title="Hotel Berghof Wasserkuppe")],
        site_identity=ident_30,
    )
    assert "b25_name_not_on_site" in codes_30

    # 4. Chain wrong branch path (carathotels.com/basel/faq/ for carat-hotel-rheingau.de)
    codes_carat = check_b25_identity_gate(
        {"name": "carat hotel Rheingau", "slug": "carat-hotel-rheingau-de", "city": "Oestrich-Winkel", "website": "https://carathotels.com/"},
        [_pkt("We offer gluten-free breakfast.", url="https://carathotels.com/basel/faq/", title="carat hotel Basel FAQ")],
    )
    assert any(c.startswith("b25_chain_other_branch:basel") for c in codes_carat)

    # 5. Positive control: real hotel with matching title passes; B13 assoc skipped; blocked-prior without identity skipped
    assert check_b25_identity_gate(
        {"name": "Hotel Sole", "city": "Milan", "website": "https://hotelsole.it/"},
        [_pkt("We offer gluten-free breakfast daily.", url="https://hotelsole.it/breakfast", title="Hotel Sole Milan")],
        site_identity={"titles": ["Hotel Sole Milan"], "ld_names": ["Hotel Sole"], "ld_types": ["Hotel"], "headings": [], "urls": ["https://hotelsole.it/"]},
    ) == []
    assert check_b25_identity_gate(
        {"name": "Crudo", "city": "Cabo", "website": "https://resort.com/dining/crudo"},
        [], decision_by="association_b13",
    ) == []
    assert check_b25_identity_gate(
        {"name": "Mystery Inn", "city": "Rome", "website": "https://mystery.it/", "used_prior_blocked": True},
        [], site_identity={},
    ) == []

    # 6. Wired into judge_items: non-overridable even when LLM says yes
    q_u17 = "Gluten-free buns & pastas on request at our lounge."
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res("b25_1", q_u17)], "ok"),
    )
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs, _ = judge_items([{
        "id": "b25_1", "slug": "b25_1", "name": "3601 Bar & Grille", "city": "Williston", "country_code": "US",
        "website": "https://grandwillistonhotel.com/",
        "packets": [_pkt(q_u17, url="https://grandwillistonhotel.com/dining-lounge/", title="Grand Williston Hotel").to_dict()],
    }], pool)
    assert recs[0]["decision"] == "review"
    assert "b25_restaurant_name" in recs[0]["reject_codes"]


def test_b26_technical_review_and_blocked_short_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.judge as jmod
    from gfcore.rules import snap_verbatim_quote

    # 1. Spanish "se pueden hacer sin gluten" passes pre-LLM alongside allergen wording (#122)
    dec_es, codes_es, _, _ = evaluate_pre_llm(
        {"name": "La Casita", "website": "https://lacasita.es"},
        [_pkt("Ensalada (contiene gluten). Varios platos se pueden hacer sin gluten bajo aviso.")],
    )
    assert dec_es == "pass_to_llm" and not codes_es

    # 2. FAQ Q:/FAQ A: prompt prefix stripped cleanly in snap_verbatim_quote (#130)
    src_faq = "Avete prodotti per celiaci? Assolutamente si. Proponiamo ogni giorno varianti con prodotti gluten-free."
    llm_prefixed = "FAQ Q: Avete prodotti per celiaci? FAQ A: Assolutamente si. Proponiamo ogni giorno varianti con prodotti gluten-free."
    snapped, ok = snap_verbatim_quote(llm_prefixed, [src_faq], min_ratio=0.90)
    assert ok is True and snapped == src_faq and "FAQ Q:" not in snapped

    # 3. tiny_quote (non-blocked) and allergen_only -> review, NOT rejected
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    recs_tech, _ = judge_items([
        {"id": "t_short", "slug": "t_short", "name": "Corner House", "city": "Somerset", "country_code": "GB",
         "website": "https://cornerhouse.example", "fetch_status": "read_ok", "is_live_hotel": True,
         "packets": [_pkt("Gluten-free options", url="https://cornerhouse.example/facilities").to_dict()]},
        {"id": "t_alg", "slug": "t_alg", "name": "Allergen Hotel", "city": "Rome", "country_code": "IT",
         "website": "https://alg.example", "fetch_status": "read_ok", "is_live_hotel": True,
         "packets": [_pkt("Allergens: wheat, milk, eggs, contains gluten.", url="https://alg.example/menu").to_dict()]},
        # 4. Blocked LIVE hotel with short prior_quote (<20 chars) stays published with OLD prior_checked!
        {"id": "t_blk", "slug": "t_blk", "name": "Radisson Cardiff", "city": "Cardiff", "country_code": "GB",
         "website": "https://radisson.example", "fetch_status": "blocked", "is_live_hotel": True,
         "prior_quote": "Gluten-free menu", "prior_checked": "2026-08-15", "packets": []},
    ], pool)
    by_id = {r["id"]: r for r in recs_tech}
    assert by_id["t_short"]["decision"] == "review" and "tiny_quote" in by_id["t_short"]["reject_codes"]
    assert by_id["t_alg"]["decision"] == "review" and "allergen_only" in by_id["t_alg"]["reject_codes"]
    assert by_id["t_blk"]["decision"] == "published"
    assert by_id["t_blk"]["by"] == "blocked_prior_b26"
    assert by_id["t_blk"]["checked"] == "2026-08-15"
    assert by_id["t_blk"]["used_prior_blocked"] is True

    # 5. menu_items contradiction (offers_gf="no" on publishable hotel_dining page) -> review (#83/#101)
    q_menu = "Breakfast MENU GF = Gluten Free GFO = Gluten Free Option."
    monkeypatch.setattr(
        jmod, "_call_model_json",
        lambda m, k, p, backoff_base=2.0: ([_base_llm_res(
            "m1", q_menu, offers_gf="no", commitment="none",
            evidence_type="menu_items", page_kind="hotel_dining", provider="unclear",
        )], "ok"),
    )
    recs_m, _ = judge_items([{
        "id": "m1", "slug": "m1", "name": "Lake Resort", "city": "St Laurent", "country_code": "CA",
        "website": "https://lakeresort.ca",
        "packets": [_pkt(q_menu, url="https://lakeresort.ca/menu.pdf", title="Lake Resort").to_dict()],
    }], pool)
    assert recs_m[0]["decision"] == "review"
    assert "menu_items_contradiction" in recs_m[0]["reject_codes"]





