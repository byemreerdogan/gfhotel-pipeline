"""Manual reading verdicts (G18e) and quote tidying (B32)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import gfcore.manual_read as mr
from gfcore.rules import NOT_SUITABLE_CELIAC_RE, quote_is_messy, tidy_quote
from gfcore.tests.test_b30_b31_g18 import Q, _p


def test_b32_messy_quote_is_cut_to_one_verbatim_sentence():
    p = _p(f"Our kitchen opens at seven. {Q}")
    assert tidy_quote(f"Hotel X > Breakfast Breakfast Our kitchen opens at seven. {Q}", [p]) == Q
    assert tidy_quote(Q, [p]) == Q


def test_b32_never_invents_or_empties():
    p = _p("Nothing relevant here.")
    messy = "Hotel X > Menu > GF"
    assert tidy_quote(messy, [p]) == messy
    menu = "| ".join(f"Dish number {i} with sauce 12" for i in range(40)) + " | gluten-free bread on request | " + "x y " * 90
    out = tidy_quote(menu, [_p(menu)])
    assert "gluten-free bread" in out and len(out) <= 320 and out in menu and not quote_is_messy(out)


def test_manual_read_publish_hold_and_guard(tmp_path: Path, monkeypatch):
    from gfcore.master import import_live_d1, merge_judge_results
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db = str(tmp_path / "master.sqlite")
    import_live_d1(db, str(live_db), str(man))
    ids = ["h-001", "h-002", "h-003"]
    merge_judge_results(db, [{"id": i, "decision": "review", "by": "primary+second", "reject_codes": ["x"], "quote": ""} for i in ids])
    c = sqlite3.connect(db)
    for i, q in zip(ids, [Q, Q, "We serve gluten-free pizza that is not on the page."]):
        c.execute(
            "INSERT INTO adjudications(hotel_id,first_decision,blind_cls,bucket,checked_at,blind_verdict_json) VALUES(?,'review','yes','disagreement','t',?)",
            (i, __import__("json").dumps({"quote": q})),
        )
    c.commit()
    c.close()
    packs = {i: {"packets": [_p(Q).to_dict()], "fetch_status": "read_ok"} for i in ids}
    monkeypatch.setattr(mr, "_load_packets_zst", lambda _p: packs)
    v = [{"id": "h-001", "verdict": "published"}, {"id": "h-002", "verdict": "hold"}, {"id": "h-003", "verdict": "published"}]
    out = mr.run(db, "", v)
    c = sqlite3.connect(db)
    st = dict(c.execute("SELECT id, state FROM hotels").fetchall())
    assert (st["h-001"], st["h-002"]) == ("published", "hold")
    page_q = "Our gluten-free breakfast is made in a separate corner."
    packs["h-001"]["packets"].append(_p(page_q).to_dict())
    more = [{"id": "h-001", "verdict": "quote", "quote": page_q}, {"id": "h-004", "verdict": "quote", "quote": "Invented gluten-free claim here."}]
    assert mr.swap_quotes(db, "", more) == {"swapped": 1, "refused": 1}
    assert c.execute("SELECT quote FROM hotels WHERE id='h-001'").fetchone()[0] == page_q
    mr.run(db, "", [{"id": "h-001", "verdict": "hold"}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-001'").fetchone()[0] == "published"
    mr.run(db, "", [{"id": "h-001", "verdict": "hold", "force": True}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-001'").fetchone()[0] == "hold"
    mr.run(db, "", [{"id": "h-002", "verdict": "published", "quote": Q}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-002'").fetchone()[0] == "hold"
    mr.run(db, "", [{"id": "h-002", "verdict": "published", "quote": "Made up gluten-free line that is absent.", "force": True}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-002'").fetchone()[0] == "hold"
    mr.run(db, "", [{"id": "h-002", "verdict": "published", "quote": Q, "force": True}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-002'").fetchone()[0] == "published"
    assert out["matched"] == 3 and c.execute("SELECT count(*) FROM decisions WHERE hotel_id='h-001'").fetchone()[0] == 0
    c.close()


def test_pt_not_suitable_for_celiacs():
    assert NOT_SUITABLE_CELIAC_RE.search("Não somos um estabelecimento apto à celíacos.")
    assert not NOT_SUITABLE_CELIAC_RE.search("Somos um estabelecimento apto para celíacos.")


def test_lift_only_own_rescan_notes(tmp_path: Path):
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    for hid, actor, reason in (("h-001", "claude", "guest_review_only: x"), ("h-002", "emre", "guest_review_only: x"), ("h-003", "claude", "beer")):
        c.execute("INSERT OR REPLACE INTO decisions(hotel_id, field, decision, reason, actor, decided_at) VALUES(?,'state','hold',?,?,'t')", (hid, reason, actor))
    c.commit()
    assert mr.lift_rescan_holds(db, [{"id": f"h-00{n}", "verdict": "lift"} for n in (1, 2, 3)]) == {"lifted": 1, "refused": 2}
    assert dict(c.execute("SELECT hotel_id, liftable FROM decisions WHERE hotel_id IN ('h-001','h-002','h-003')")) == {"h-001": 1, "h-002": 0, "h-003": 0}
