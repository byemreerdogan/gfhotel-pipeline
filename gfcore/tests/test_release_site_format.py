"""What the site reads must look the same for old and newly judged hotels."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from gfcore.release import build_site_sqlite, site_scope


def test_scope_format():
    assert site_scope('["breakfast", "on_request"]') == "breakfast,on_request"
    assert site_scope("breakfast,restaurant") == "breakfast,restaurant"
    assert site_scope("[]") == "" and site_scope("") == ""


def test_new_quote_replaces_context_and_page(tmp_path: Path):
    from gfcore.master import import_live_d1, quote_sha256
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db, out = str(tmp_path / "m.sqlite"), str(tmp_path / "s.sqlite")
    import_live_d1(db, str(live_db), str(man))
    q = "We bake gluten-free bread every morning."
    c = sqlite3.connect(db)
    old = c.execute("SELECT ctx, src_url FROM hotels WHERE id='h-002'").fetchone()
    c.execute("UPDATE hotels SET quote=?, quote_sha256=?, evidence_url='https://h/new', scope='[\"breakfast\"]', dirty_mask=1 WHERE id='h-001'", (q, quote_sha256(q)))
    c.commit()
    build_site_sqlite(db, out, allow_drop=True)
    s = sqlite3.connect(out)
    assert s.execute("SELECT quote, ctx, src_url, scope FROM hotels WHERE id='h-001'").fetchone() == (q, q, "https://h/new", "breakfast")
    assert s.execute("SELECT ctx, src_url FROM hotels WHERE id='h-002'").fetchone() == old


def test_every_removed_hotel_keeps_its_redirect(tmp_path: Path):
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db, out = str(tmp_path / "m.sqlite"), str(tmp_path / "s.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    c.execute("UPDATE hotels SET state='review', dirty_mask=1 WHERE id='h-001'")
    c.execute("UPDATE hotels SET state='rejected', dirty_mask=1 WHERE id='h-002'")
    c.commit()
    build_site_sqlite(db, out, allow_drop=True)
    held = {r[0] for r in sqlite3.connect(out).execute("SELECT id FROM hotels_hold")}
    assert {"h-001", "h-002"} <= held
