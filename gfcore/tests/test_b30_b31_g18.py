"""B30 (prior quote fallback), B31 (chain branch definition), G18 (blind publish / gone pages)."""
from __future__ import annotations

from pathlib import Path

import pytest

from gfcore import adjudicate as adj
from gfcore.extract import EvidencePacket
from gfcore.judge import _prefer_prior_quote
from gfcore.master import connect_master
from gfcore.reeval import reeval_row
from gfcore.rules import _fold_ascii, build_branch_ctx, check_b25_identity_gate

CITIES = {_fold_ascii(c) for c in ("Basel", "Prague", "Saratoga Springs", "Hanstedt")}
Q = "We offer gluten-free breakfast options on request."


def _p(text=Q, url="https://hotel-x.com/breakfast", title="Hotel X", zone="main") -> EvidencePacket:
    return EvidencePacket(
        page_url=url, page_title=title, lang="en", zone=zone, heading_path="Breakfast", prev_paragraph="", paragraph=text,
        next_paragraph="", faq_question="", faq_answer="", menu_section="", quote=text, quote_sha256="x", strength=40.0,
        json_ld_types=[], lodging_text_signal=True,
    )


def _branch(url, website, name, city, pages=()):
    ctx = build_branch_ctx([url, *pages], CITIES)
    codes = check_b25_identity_gate(
        {"name": name, "slug": "", "city": city, "website": website, "branch_ctx": ctx},
        [_p(url=url, title="")], None, evidence_url=url,
    )
    return any(c.startswith("b25_chain_other_branch") for c in codes)


@pytest.mark.parametrize("url,site,name,city", [
    ("https://www.uniongables.com/en/about-us/breakfast/", "http://www.uniongables.com/", "Union Gables Inn", "Saratoga Springs"),
    ("https://bentcreeknc.com/the-inn/breakfast/", "http://www.bentcreeknc.com/", "Bent Creek Lodge", "Arden"),
    ("https://www.hotel-sellhorn.de/uebers-sellhorn/faq/", "http://www.hotel-sellhorn.de/", "Ringhotel Sellhorn", "Hanstedt"),
    ("https://collinedefrance.com.br/bistrot-escoffier/menu/", "https://www.collinedefrance.com.br/", "Hotel Colline de France", "Gramado"),
])
def test_b31_ordinary_sections_are_not_branches(url, site, name, city):
    assert not _branch(url, site, name, city)


def test_b31_translated_sections_are_not_siblings():
    assert not _branch("https://hotel-sellhorn.de/uebers-sellhorn/faq/", "http://hotel-sellhorn.de/", "Ringhotel Sellhorn", "Hanstedt",
                       pages=["https://hotel-sellhorn.de/en/about-us/faq/"])
    assert not _branch("https://hotel-montreal.it/eng/restaurant.php", "http://hotel-montreal.it/", "Hotel Foo", "Bibione",
                       pages=["https://hotel-montreal.it/deu/restaurant.php"])


def test_b31_real_branches_still_held():
    assert _branch("https://carathotels.com/basel/faq/", "https://carathotels.com/", "carat hotel Rheingau", "Oestrich-Winkel")
    assert _branch("https://sirtobys.com/st-midtown/breakfast/", "http://www.sirtobys.com/", "Bohemian Hostels and Hotels", "Prague",
                   pages=["https://sirtobys.com/st-oldtown/breakfast/"])


def _ground(**kw):
    g = {"quote": "", "quote_verbatim": False, "quote_has_kw": False, "quote_complete": False, "not_suitable_celiac": False}
    return {**g, **kw}


def test_b30_prior_quote_used_only_when_safe():
    it = {"is_live_hotel": True, "prior_quote": Q}
    assert _prefer_prior_quote(_ground(), it, [_p()])["quote"] == Q
    assert _prefer_prior_quote(_ground(), it, [_p("Nothing about diets on this page at all.")])["quote"] == ""
    assert _prefer_prior_quote(_ground(), {**it, "is_live_hotel": False}, [_p()])["quote"] == ""
    assert _prefer_prior_quote(_ground(not_suitable_celiac=True), it, [_p()])["quote"] == ""
    good = _ground(quote="model quote", quote_verbatim=True, quote_has_kw=True, quote_complete=True)
    assert _prefer_prior_quote(good, it, [_p()]) is good


def _item(**kw):
    return {"id": "1", "slug": "hotel-x", "name": "Hotel X", "city": "Rome", "website": "https://hotel-x.com/", "evidence_url": "",
            "prior_quote": Q, "is_live_hotel": True, "packets": [_p().to_dict()], "site_identity": {}, "site_addresses": [],
            "branch_ctx": {"other_city": [], "siblings": []}, **kw}


def test_reeval_publishes_only_model_approved_rows():
    ev = {"decision_by": "verbatim_check", "reject_codes": ["quote_not_verbatim"], "flags": []}
    rec, why = reeval_row(_item(), ev)
    assert why == "b30" and rec["decision"] == "published" and rec["quote"] == Q
    assert reeval_row(_item(), {**ev, "flags": ["chain_domain"]})[1] == "b30_needs_second_opinion"
    assert reeval_row(_item(), {**ev, "flags": ["country_mismatch"]})[1] == "locked_flag"
    # models disagreed / rejected: never published here
    assert reeval_row(_item(), {"decision_by": "primary+second", "reject_codes": ["offers_gf_no"], "flags": []})[0] is None
    assert reeval_row(_item(), {"decision_by": "b24_b25_gate", "reject_codes": ["b24_url", "b25_chain_other_branch:x"], "flags": []})[0] is None
    bad = _item(packets=[_p(Q + " Our kitchen is not suitable for coeliacs.").to_dict()])
    assert reeval_row(bad, ev)[1] == "not_suitable"


def _yes(**kw):
    return {"is_lodging": "yes", "is_this_hotel": "yes", "offers_gf": "yes", "page_kind": "hotel_dining", "provider": "this_hotel",
            "commitment": "offers", "evidence_type": "explicit", "location_match": "yes", "quote": Q, "scope": [], **kw}


def _cand(**kw):
    return {**_item(), "first_decision": "review", "first_by": "verbatim_check", "reject_codes": ["quote_not_verbatim"],
            "flags": ["chain_domain"], "primary_model": "m1", **kw}


def test_g18_blind_publish_conditions():
    pc = "publish_candidate"
    assert adj.blind_publish_record(_cand(), _yes(), pc, "m2")["by"] == "blind_publish"
    assert adj.blind_publish_record(_cand(), _yes(), "review", "m2") is None
    assert adj.blind_publish_record(_cand(first_decision="rejected"), _yes(), pc, "m2") is None
    assert adj.blind_publish_record(_cand(reject_codes=["b24_url"], first_by="b24_b25_gate"), _yes(), pc, "m2") is None
    assert adj.blind_publish_record(_cand(reject_codes=["offers_gf_no"], first_by="primary+second"), _yes(), pc, "m2") is None
    assert adj.blind_publish_record(_cand(first_by="rules_technical"), _yes(), pc, "m2") is None
    assert adj.blind_publish_record(_cand(flags=["nearby_or_local_heading"]), _yes(), pc, "m2") is None
    n = _cand(reject_codes=["b25_name_not_on_site"], first_by="b24_b25_gate")
    assert adj.blind_publish_record(n, _yes(), pc, "m2") is None


def test_g18_evidence_page_seen():
    rec = {"pages_meta": [{"url": "http://www.hotel-x.com/faq/", "http_status": 200, "outcome": "ok"}]}
    assert adj._evidence_page_seen(rec, "https://hotel-x.com/faq")
    assert not adj._evidence_page_seen(rec, "https://hotel-x.com/breakfast")
    assert not adj._evidence_page_seen({"pages_meta": []}, "https://hotel-x.com/faq")


def _hotel(conn, hid):
    cols = [(r[1], str(r[2]).upper()) for r in conn.execute("PRAGMA table_info(hotels)") if r[3] and r[4] is None and r[1] != "id"]
    vals = [0 if "INT" in t or "REAL" in t else ("published" if "state" in c else f"{c}-{hid}") for c, t in cols]
    conn.execute(f"INSERT INTO hotels(id{''.join(',' + c for c, _ in cols)}) VALUES(?{',?' * len(cols)})", [hid, *vals])


def test_g18_old_adjudications_table_is_migrated(tmp_path: Path):
    db = tmp_path / "m.sqlite"
    ins = "INSERT INTO adjudications(hotel_id,first_decision,blind_cls,bucket,checked_at) VALUES(?,'review','x',?,'t')"
    conn = connect_master(str(db))
    _hotel(conn, "a")
    _hotel(conn, "b")
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='adjudications'").fetchone()[0]
    conn.execute("DROP TABLE adjudications")
    conn.execute(ddl.replace(",'agreed_publish'", ""))
    conn.execute(ins, ("a", "review_open"))
    conn.commit()
    conn.close()
    conn = connect_master(str(db))
    conn.execute(ins, ("b", "agreed_publish"))
    assert conn.execute("SELECT count(*) FROM adjudications").fetchone()[0] == 2
    conn.close()


def test_g18_end_to_end_publish_and_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sqlite3

    import gfcore.judge as jmod
    from gfcore.master import import_live_d1, merge_judge_results
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=3)
    db = str(tmp_path / "master.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    site, ev_url, name = c.execute("SELECT website, evidence_url, name FROM hotels WHERE id='h-001'").fetchone()
    gone_url = c.execute("SELECT evidence_url FROM hotels WHERE id='h-002'").fetchone()[0]
    c.close()
    merge_judge_results(db, [
        {"id": "h-001", "decision": "review", "by": "verbatim_check", "primary_model": "gemini-3.5-flash-lite", "reject_codes": ["quote_not_verbatim"], "flags": ["chain_domain"], "quote": ""},
        {"id": "h-002", "decision": "rejected", "by": "no_evidence", "reject_codes": ["no_gf"], "quote": ""},
    ])
    page = site.rstrip("/") + "/breakfast"
    packs = {
        "h-001": {"packets": [_p(url=page, title=name).to_dict()], "site_identity": {"titles": [name]}, "fetch_status": "read_ok"},
        "h-002": {"packets": [], "fetch_status": "read_ok", "pages_meta": [{"url": gone_url, "http_status": 200, "outcome": "ok"}]},
    }
    cands = adj.collect_adjudication_candidates(db, packs)
    monkeypatch.setattr(jmod, "_call_model_json", lambda *a, **k: ([{**_yes(), "id": "h-001", "evidence_type": "official_statement", "warning_quote": "", "cross_contamination": "not_mentioned", "reason": "y"}], "ok"))
    pool = jmod.JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.5-flash"], call_gap=0.0)
    res = adj.run_blind_adjudication(db, cands, pool)
    assert res["buckets"] == {"agreed_publish": 1, "agreed_hold": 1}
    c = sqlite3.connect(db)
    assert dict(c.execute("SELECT id, state FROM hotels WHERE id IN ('h-001','h-002')").fetchall()) == {"h-001": "published", "h-002": "hold"}
    by, quote = c.execute("SELECT decision_by, quote FROM evidence WHERE hotel_id='h-001' AND is_current=1").fetchone()
    assert by == "blind_publish" and quote.endswith(Q)
    assert dict(c.execute("SELECT hotel_id, bucket FROM adjudications").fetchall()) == {"h-001": "agreed_publish", "h-002": "agreed_hold"}
    c.close()
    assert not [x for x in adj.collect_adjudication_candidates(db, packs) if x["id"] == "h-001"]
