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


def test_final_list_leaves_nobody_waiting(tmp_path: Path):
    """Every hotel is published or rejected; the daily scan and judge do not pick the rejected ones up again."""
    from gfcore.master import export_scan_shards

    db = _db(tmp_path)
    c = sqlite3.connect(db)
    c.execute("UPDATE hotels SET state='review' WHERE id='h-002'")
    c.execute("UPDATE checks SET status='retry' WHERE field='evidence' AND hotel_id='h-002'")
    c.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at) VALUES('h-000','state','hold','guest_review_only','claude','t')")
    c.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at, liftable) VALUES('h-003','state','hold','x','claude','t',1)")
    c.commit()
    total = c.execute("SELECT COUNT(*) FROM hotels").fetchone()[0]
    assert mr.finalize_rest(db, []) == {}
    res = mr.finalize_rest(db, [{"finalize": True, "reasons": {"h-001": "site_closed"}}])
    assert dict(c.execute("SELECT state, COUNT(*) FROM hotels GROUP BY 1")) == res and sum(res.values()) == total and set(res) <= {"published", "rejected"}
    assert res["rejected"] >= 4 and c.execute("SELECT hold_reason FROM hotels WHERE id='h-001'").fetchone()[0] == "site_closed"
    assert not c.execute("SELECT 1 FROM checks k JOIN hotels h ON h.id=k.hotel_id WHERE h.state='rejected' AND k.field='evidence' AND k.status IN ('pending','retry')").fetchone()
    export_scan_shards(db, str(tmp_path / "s"), shards=1, mode="retry")
    assert "h-00" not in (tmp_path / "s" / "shard_00.jsonl").read_text()
    assert mr.finalize_rest(db, [{"finalize": True}]) == res  # running it twice changes nothing


def test_photo_or_website_note_is_not_a_lock(tmp_path: Path, monkeypatch):
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    c.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at) VALUES('h-001','state','strip_images','x','gemini_audit','t')")
    c.commit()
    monkeypatch.setattr(mr, "_load_packets_zst", lambda _x: {})
    mr.run(db, "", [{"id": "h-001", "verdict": "published", "force": True, "quote": Q, "packet": {"page_url": "https://h.example/faq", "paragraph": Q}}])
    assert c.execute("SELECT state FROM hotels WHERE id='h-001'").fetchone()[0] == "published"
    assert c.execute("SELECT decision FROM decisions WHERE hotel_id='h-001'").fetchone()[0] == "strip_images"


def test_guest_review_badge_becomes_own_statement(tmp_path: Path):
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    c.execute("UPDATE hotels SET badge='guest_review', state='published' WHERE id='h-001'")
    c.commit()
    assert mr.set_own_badge(db, [{"id": "h-001", "badge": "official"}, {"id": "h-002", "badge": "official"}]) == {"changed": 1, "same": 1}
    assert c.execute("SELECT badge FROM hotels WHERE id='h-001'").fetchone()[0] == "official"


def test_restore_goes_back_with_the_old_date_and_spares_user_decisions(tmp_path: Path):
    from gfcore.manual_read import restore_live
    from gfcore.master import connect_master

    p = str(tmp_path / "m.sqlite")
    c = connect_master(p)
    for hid in ("a", "u"):
        c.execute("INSERT INTO hotels(id, slug, name, state, baseline_state, quote, evidence_url, hold_reason, checked, imported_at, updated_at) VALUES(?,?,?,'rejected','published','senza glutine','https://x.it/a','yok','2026-12-23','x','x')", (hid, hid, hid))
        c.execute("INSERT INTO evidence(hotel_id, page_url, quote, decision, decision_by, checked_at) VALUES(?, 'https://x.it/a', 'senza glutine', 'published', 'baseline_import', '2026-12-05')", (hid,))
        c.execute("INSERT INTO decisions(hotel_id, field, decision, actor, decided_at) VALUES(?, 'evidence', 'rejected', ?, 'x')", (hid, "claude" if hid == "a" else "emre"))
    c.commit()
    assert restore_live(p, [{"id": "a", "verdict": "restore"}, {"id": "u", "verdict": "restore"}]) == {"restored": 1, "new_quote": 0, "refused": 1}
    r = connect_master(p).execute("SELECT state, checked, hold_reason FROM hotels ORDER BY id").fetchall()
    assert tuple(r[0]) == ("published", "2026-12-05", None) and r[1]["state"] == "rejected"
