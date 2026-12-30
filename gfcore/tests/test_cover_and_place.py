from gfcore.manual_read import restore_live
from gfcore.master import connect_master
from gfcore.release import cover_photo, ready_cover


def test_ready_cover_follows_the_first_photo():
    # hash of the live site for this photo
    img = '[["https://hotelaphrodite.com/wp-content/uploads/2020/07/hotel-roma-colazione.jpg",1280,853,0],["https://b/2.jpg",1280,853,1]]'
    assert ready_cover("fba912|#a3917b", img) == "fba912|#a3917b"
    assert ready_cover("fba912|#a3917b", img.replace("colazione", "x")) == ""
    assert ready_cover("", img) == ""
    assert cover_photo('[["a",500,300,0],["b",400,300,1],["c",900,600,2]]') == "c"
    assert cover_photo('[["a",500,300],["b",900,600],["c",600,900]]') == "b"


def test_hotel_moves_to_its_real_town(tmp_path):
    m = str(tmp_path / "m.sqlite")
    c = connect_master(m)
    c.execute("INSERT INTO hotels (id,slug,name,city,city_slug,country_code,quote,evidence_url,state,baseline_state,imported_at,updated_at) "
              "VALUES ('h','alma-us','Alma','Sterling','sterling-us','US','gluten free options','https://a/f','rejected','published','2026-01-01','2026-01-01')")
    c.execute("INSERT INTO evidence(hotel_id,page_url,decision,decision_by,checked_at,is_current) VALUES('h','https://a/f','published','baseline_import','2026-12-01',0)")
    c.commit(); c.close()
    p = {"slug": "alma-comporta", "name": "Alma", "address": "Rua 3", "city": "Comporta", "city_slug": "comporta-pt", "country_code": "PT", "lat": 38.3, "lon": -8.7}
    assert restore_live(m, [{"id": "h", "verdict": "restore", "read_on": "2026-12-26", "place": p}])["restored"] == 1
    c = connect_master(m)
    r = c.execute("SELECT slug, city_slug, country_code, state FROM hotels WHERE id='h'").fetchone()
    assert tuple(r) == ("alma-comporta", "comporta-pt", "PT", "published")
    assert c.execute("SELECT new FROM aliases WHERE old='alma-us'").fetchone()[0] == "alma-comporta"
    assert c.execute("SELECT new FROM aliases WHERE kind='city' AND old='sterling-us'").fetchone()[0] == "comporta-pt"
    assert c.execute("SELECT COUNT(*) FROM places WHERE slug='comporta-pt'").fetchone()[0] == 1


def test_reviewed_link_reaches_the_site(tmp_path):
    import json

    from gfcore.links import apply_link_reviews
    from gfcore.release import _hotel_row_dict

    m = str(tmp_path / "m.sqlite")
    c = connect_master(m)
    c.execute("INSERT INTO hotels (id,slug,name,country_code,raw_links_json,state,baseline_state,imported_at,updated_at) "
              "VALUES ('h','s','H','IT','{}','published','published','2026-01-01','2026-01-01')")
    c.commit(); c.close()
    apply_link_reviews(m, [{"id": "h", "set": {"b": "https://www.booking.com/hotel/it/x.html"}}])
    c = connect_master(m)
    row = _hotel_row_dict(c, c.execute("SELECT * FROM hotels").fetchone())
    assert json.loads(row["links"]) == {"b": "https://www.booking.com/hotel/it/x.html"}


def test_hidden_photo_leaves_the_site(tmp_path):
    from gfcore.manual_read import set_covers
    from gfcore.release import _hotel_row_dict

    m = str(tmp_path / "m.sqlite")
    c = connect_master(m)
    c.execute("INSERT INTO hotels (id,slug,name,raw_img_json,has_img,state,baseline_state,imported_at,updated_at) "
              "VALUES ('h','s','H','[[\"https://a/1.jpg\",900,600]]',1,'published','published','2026-01-01','2026-01-01')")
    c.execute("INSERT INTO photos (hotel_id,url,width,height,status) VALUES ('h','https://a/1.jpg',900,600,'pending')")
    c.commit(); c.close()
    set_covers(m, [{"id": "h", "verdict": "cover", "hide": ["https://a/1.jpg"], "kapak": ""}])
    c = connect_master(m)
    row = _hotel_row_dict(c, c.execute("SELECT * FROM hotels").fetchone())
    assert (row["img"], row["has_img"], row["kapak"]) == ("[]", 0, "")
