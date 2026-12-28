"""D12: reviewed booking links survive the daily link check."""
import json
import sqlite3

from gfcore.links import apply_link_reviews, run_links_checks
from gfcore.master import import_live_d1
from gfcore.release import _serialize_links
from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1


def test_reviews_hide_add_and_last(tmp_path):
    live, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live), str(man))
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    a, b = [r[0] for r in c.execute("SELECT id FROM hotels WHERE state='published' ORDER BY id LIMIT 2")]
    old = "https://www.booking.com/hotel/it/baska-otel.html"
    own = "https://www.booking.com/hotel/it/kendi-oteli.html"
    c.execute("UPDATE hotels SET country_code='IT'")
    c.execute("DELETE FROM links")
    # the raw live json brings the old link back on every run; the verdict must still hold
    c.execute("UPDATE hotels SET raw_links_json=NULL, links_flags_json=NULL")
    c.execute("UPDATE hotels SET raw_links_json=? WHERE id=?", (json.dumps({"b": old, "e": "h11"}), a))
    c.execute("UPDATE hotels SET raw_links_json=? WHERE id=?", (json.dumps({"bid": "77", "bmis": 1}), b))
    c.commit()
    run_links_checks(db)
    out = lambda h: json.loads(_serialize_links(c, h, None, c.execute("SELECT links_flags_json FROM hotels WHERE id=?", (h,)).fetchone()[0]) or "{}")
    assert out(a) == {"b": old, "e": "h11"} and "bid" not in out(b)
    n = apply_link_reviews(db, [
        {"id": a, "hide": {"b": old, "e": "h999"}, "set": {"a": "555"}},
        {"id": b, "set": {"b": own, "e": "bozuk", "h": "ho5"}},
        {"id": "yok", "set": {"b": own}},
    ])
    assert n == {"hide_b": 1, "hide_stale": 1, "set_a": 1, "set_b": 1, "set_h": 1, "set_bad_format": 1, "unknown_hotel": 1}
    for _ in range(2):
        run_links_checks(db)
        assert out(a) == {"e": "h11", "a": "555"}
        o = out(b)
        assert o["b"] == own and o["h"] == "ho5" and "bid" not in o and "e" not in o
