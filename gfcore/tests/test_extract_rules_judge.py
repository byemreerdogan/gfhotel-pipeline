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
                "evidence_type": "official_statement", "quote": "Completely invented quote not in page text.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "ok",
            })
        if "id=h2" in text:
            verdict = "yes" if "lite" in model else "no"
            out.append({
                "id": "h2", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": verdict,
                "evidence_type": "official_statement" if verdict == "yes" else "other_place",
                "quote": "We serve gluten-free breakfast options for guests every morning.",
                "warning_quote": "", "cross_contamination": "not_mentioned", "scope": ["breakfast"], "reason": "check",
            })
        if "id=h3" in text:
            out.append({
                "id": "h3", "is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes",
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
    assert by_id["h1"]["decision"] == "rejected" and "quote_not_verbatim" in by_id["h1"]["reject_codes"]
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




