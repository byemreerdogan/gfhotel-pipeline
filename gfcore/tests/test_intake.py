"""A hotel that applied by itself is added only with its own sentence."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from gfcore.intake import add_hotel
from gfcore.release import build_site_sqlite

SPEC = {
    "name": "Quinta Exemplo", "city": "Vila Teste", "city_slug": "vila-teste-pt", "city_lat": 41.8, "city_lon": -8.4, "country_code": "PT",
    "address": "Rua 1", "website": "https://www.quinta-exemplo.pt", "lat": 41.84, "lon": -8.41, "pages": ["https://www.quinta-exemplo.pt/en/"],
    "quote_re": "everything we serve", "scope": ["breakfast", "dedicated_gf_kitchen"],
}
HTML = "<html><body><h1>Welcome</h1><p>We love walking. That is why everything we serve is 100% gluten-free.</p></body></html>"


def test_intake(tmp_path: Path):
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db, out = str(tmp_path / "m.sqlite"), str(tmp_path / "s.sqlite")
    import_live_d1(db, str(live_db), str(man))
    assert add_hotel(db, SPEC, lambda u: (200, u, "<p>We bake bread for everyone here.</p>", "ok")) == "no_quote"
    assert add_hotel(db, SPEC, lambda u: (200, u, HTML, "ok")) == "added"
    assert add_hotel(db, SPEC, lambda u: (200, u, HTML, "ok")) == "already_known"
    build_site_sqlite(db, out, allow_drop=True)
    s = sqlite3.connect(out)
    row = s.execute("SELECT slug, quote, scope, src_url, badge FROM hotels WHERE country_code='PT' AND city_slug='vila-teste-pt'").fetchone()
    assert row == ("quinta-exemplo-vila-teste", "That is why everything we serve is 100% gluten-free.", "breakfast,dedicated_gf_kitchen", "https://www.quinta-exemplo.pt/en/", "official")
    assert s.execute("SELECT hotel_count FROM cities WHERE slug='vila-teste-pt'").fetchone()[0] == 1
    st = sqlite3.connect(db).execute("SELECT status FROM checks WHERE field='translations' AND hotel_id=(SELECT id FROM hotels WHERE city_slug='vila-teste-pt')").fetchone()
    assert st[0] == "pending"
