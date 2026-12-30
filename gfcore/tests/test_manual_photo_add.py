import json

from gfcore.manual_read import set_covers
from gfcore.master import connect_master
from gfcore.release import _serialize_img


def test_hotel_asks_for_another_photo(tmp_path):
    m = str(tmp_path / "m.sqlite")
    c = connect_master(m)
    c.execute("INSERT INTO hotels (id, slug, name, state, baseline_state, imported_at, updated_at) VALUES ('h', 's', 'H', 'published', 'published', '2026-01-01', '2026-01-01')")
    for i, u in enumerate(("https://a/1.jpg", "https://a/van.jpg", "https://a/3.jpg")):
        c.execute("INSERT INTO photos (hotel_id,url,width,height,status,cover_rank,raw_fmt,orig_idx) VALUES ('h',?,900,600,'ok',?,'list4',?)", (u, i, i))
    c.commit()
    c.close()
    v = [{"id": "h", "verdict": "cover", "hide": ["https://a/van.jpg"], "add": [{"url": "https://a/b.jpg", "width": 576, "height": 768, "rank": 1}]}]
    assert set_covers(m, v) == {"photos_hidden": 1, "photos_added": 1}
    assert set_covers(m, v).get("photos_added", 0) == 0  # a second run adds nothing
    c = connect_master(m)
    img, _ = _serialize_img(c, "h", None)
    assert [x[0] for x in json.loads(img)] == ["https://a/1.jpg", "https://a/b.jpg", "https://a/3.jpg"]
