import json
import sqlite3

from gfcore.release import _serialize_img


def test_checked_cover_comes_first_even_when_another_photo_is_bigger():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE photos(id INTEGER PRIMARY KEY, hotel_id, url, width, height, cover_rank, raw_fmt, orig_idx, raw_rank, status)")
    c.executemany("INSERT INTO photos(hotel_id,url,width,height,cover_rank,raw_fmt,orig_idx,status) VALUES('h',?,?,?,?,'list3',?,?)",
                  [("ok", 900, 600, 0, 0, "ok"), ("small", 700, 500, 1, 1, "pending"), ("big", 2000, 1400, 2, 2, "pending"), ("bad", 2000, 1400, 3, 3, "hide")])
    got = json.loads(_serialize_img(c, "h", None)[0])
    assert [x[0] for x in got] == ["ok", "big", "small"] and [x[3] for x in got] == [0, 1, 2]
    c.execute("UPDATE photos SET status='pending' WHERE url='ok'")
    assert [len(x) for x in json.loads(_serialize_img(c, "h", None)[0])] == [3, 3, 3]


def test_scope_stays_with_the_same_sentence_and_else_comes_from_the_sentence():
    from gfcore.release import fill_scope

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE evidence(id INTEGER PRIMARY KEY, hotel_id, quote, scope_json, decision_by)")
    c.execute("INSERT INTO evidence(hotel_id, quote, scope_json, decision_by) VALUES('h', 'Senza glutine', 'breakfast,on_request', 'baseline_import')")
    assert fill_scope(c, "h", "Senza  glutine", None) == "breakfast,on_request"
    assert fill_scope(c, "h", "x", json.dumps({"en": "Gluten-free dishes on request"})) == "restaurant,on_request"
    assert fill_scope(c, "h", "We have gluten-free products", None) == ""
