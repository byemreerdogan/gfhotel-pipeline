"""Second reading of hotels that were about to leave the site: new page text, own locks, association pages read by eye."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import gfcore.manual_read as mr
from gfcore.tests.test_b30_b31_g18 import Q, _p


def _db(tmp_path: Path) -> str:
    from gfcore.master import import_live_d1, merge_judge_results
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live_db), str(man))
    merge_judge_results(db, [{"id": f"h-00{n}", "decision": "hold", "by": "manual_read", "reject_codes": ["manual_read"], "quote": ""} for n in (1, 2, 3)])
    return db


def test_new_packet_brings_a_hotel_back_and_lock_holds(tmp_path: Path, monkeypatch):
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    for hid, actor in (("h-002", "emre"), ("h-003", "blind_oracle+claude")):
        c.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at) VALUES(?,'evidence','hold','x',?,'t')", (hid, actor))
    c.commit()
    monkeypatch.setattr(mr, "_load_packets_zst", lambda _x: {})
    v = [{"id": f"h-00{n}", "verdict": "published", "force": True, "unlock": n > 1, "quote": Q, "packet": {"page_url": "https://h.example/faq", "paragraph": Q}} for n in (1, 2, 3)]
    assert mr.unlock_own_holds(db, v) == {"unlocked": 1, "refused": 1}
    mr.run(db, "", v)
    assert dict(c.execute("SELECT id, state FROM hotels WHERE id IN ('h-001','h-002','h-003')")) == {"h-001": "published", "h-002": "hold", "h-003": "published"}


def test_original_sentence_can_come_back(tmp_path: Path, monkeypatch):
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    first = c.execute("SELECT quote FROM hotels WHERE id='h-001'").fetchone()[0]
    other = "We also bake gluten-free cakes every morning."
    c.execute("UPDATE hotels SET quote=?, quote_sha256=?, raw_quote_sha256=? WHERE id='h-001'", (other, mr.quote_sha256(other), mr.quote_sha256(Q)))
    c.commit()
    monkeypatch.setattr(mr, "_load_packets_zst", lambda _x: {})
    mr.run(db, "", [{"id": "h-001", "verdict": "published", "force": True, "quote": Q, "packet": {"page_url": "https://h.example/faq", "paragraph": Q}}])
    assert first and c.execute("SELECT state, quote FROM hotels WHERE id='h-001'").fetchone() == ("published", Q)


def test_assoc_page_read_by_eye(tmp_path: Path):
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    url = "https://www.asociaciondeceliacos.org/establecimientos/parador-x/"
    for hid in ("h-001", "h-002"):
        c.execute("UPDATE hotels SET badge='association', raw_assoc_json=? WHERE id=?", (json.dumps([{"name": "ACSG", "url": url}]), hid))
    c.commit()
    v = [{"id": "h-001", "verdict": "assoc", "assoc_url": url, "quote": "Opciones y menú sin gluten"},
         {"id": "h-002", "verdict": "assoc", "assoc_url": "https://other.example/", "quote": ""}]
    assert mr.publish_assoc(db, v) == {"published": 1, "refused": 1}
    assert c.execute("SELECT state, quote, evidence_url, assoc_verified FROM hotels WHERE id='h-001'").fetchone() == ("published", "Opciones y menú sin gluten", url, 1)
    assert c.execute("SELECT state FROM hotels WHERE id='h-002'").fetchone()[0] == "hold"
