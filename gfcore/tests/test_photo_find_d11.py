"""E5 photo search, E1 dead covers and D11 shared booking links."""
from __future__ import annotations

import base64
import io
import sqlite3
import time
from pathlib import Path

import numpy as np
from PIL import Image

import gfcore.photo_find as pf
from gfcore.links import resolve_shared_link


def _h(i, name, city="Rome", lat=41.9, lon=12.5, web=""):
    return {"id": i, "name": name, "city": city, "lat": lat, "lon": lon, "website": web}


def test_d11_shared_link_goes_only_to_its_owner():
    a, b = _h("a", "Hotel Al Piave"), _h("b", "Hotel Al Soffiador", lat=41.92)
    assert resolve_shared_link(("b", "it/al-piave"), [a, b]) == {"a"}
    assert resolve_shared_link(("h", "ho216243"), [a, b]) == set()
    r1, r2 = _h("a", "Hotel Rosa", "Cervia", 44.2), _h("b", "Hotel Rosa", "Castelrotto", 46.5)
    assert resolve_shared_link(("b", "it/hotel-rosa"), [r1, r2]) == set()


def test_d11_same_property_keeps_but_neighbours_do_not():
    p1, p2 = _h("a", "Parador de Malaga Golf", "Malaga"), _h("b", "Parador Malaga Golf", "Malaga")
    assert resolve_shared_link(("a", "96624"), [p1, p2]) == {"a", "b"}
    n1, n2 = _h("a", "Hotel Europa - Riva del Garda", "Riva del Garda"), _h("b", "Hotel Sole - Riva Del Garda", "Riva del Garda")
    assert resolve_shared_link(("a", "70528963"), [n1, n2]) == set()


def _jpg(seed: int) -> bytes:
    rng = np.random.default_rng(seed)
    im = Image.fromarray(rng.integers(0, 255, (9, 12, 3), dtype=np.uint8)).resize((900, 600), Image.Resampling.BICUBIC)
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def test_e5_finds_checks_and_remembers(tmp_path: Path, monkeypatch):
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=4)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    c.execute("DELETE FROM photos")
    c.execute("UPDATE hotels SET raw_img_json=NULL, has_img=0")
    c.commit()
    ids = [r[0] for r in c.execute("SELECT id FROM hotels WHERE state='published' ORDER BY id")]
    bp, cc = pf._pipe_mod("b_photos"), pf._pipe_mod("c_cover_audit")
    monkeypatch.setattr(cc, "_probe_gemini_models_strict", lambda _k: (["m"], "ok"))
    monkeypatch.setattr(bp, "_wikidata_lodging_match", lambda _h: [])
    # hotel 0 has its own two pictures; hotels 1 and 2 show the very same picture; hotel 3 has none
    offers = {ids[0]: [1, 2], ids[1]: [7], ids[2]: [7], ids[3]: []}
    monkeypatch.setattr(pf, "site_candidates", lambda h, *_a: ([(f"https://x{h['id']}.it/p{n}.jpg", "https://x.it/") for n in offers[h["id"]]], "ok" if offers[h["id"]] else "no_images"))
    monkeypatch.setattr(bp, "_download_img_polite", lambda u, **_k: {"err": "", "raw": _jpg(int(u.split("/p")[1][:-4])), "url": u})

    class Client:
        calls = 0

        def __init__(self, *_a, **_k):
            pass

        def call_json(self, _s, parts, _schema, *, deadline=None):
            Client.calls += 1
            assert base64.b64decode(parts[1]["inlineData"]["data"])[:2] == b"\xff\xd8"
            return [
                {"cell": 1, "verdict": "keep", "category": "room"},
                {"cell": 2, "verdict": "reject", "category": "logo_text_graphic"},
            ], "ok"

    monkeypatch.setattr(pf, "VisionPoolClient", Client)
    res = pf.run_photo_find(db, api_key="x", max_minutes=1)
    assert res["status"] == "done" and res["counts"]["found_own_site"] == 1 and res["counts"]["shared_dropped"] == 2
    assert Client.calls == 1
    rows = c.execute("SELECT hotel_id, url, status, source_page FROM photos").fetchall()
    assert rows == [(ids[0], f"https://x{ids[0]}.it/p1.jpg", "ok", "https://x.it/")]
    assert c.execute("SELECT status, rule_no FROM checks WHERE field='photos' AND hotel_id=?", (ids[0],)).fetchone() == ("ok", "e5_own_site")
    assert pf.run_photo_find(db, api_key="x", max_minutes=1) == {"status": "done", "targets": 0}  # remembered

    from gfcore.photos import run_deterministic_photo_checks

    run_deterministic_photo_checks(db)
    assert c.execute("SELECT status, rule_no FROM checks WHERE field='photos' AND hotel_id=?", (ids[0],)).fetchone() == ("ok", "e5_own_site")


def test_e1_dead_cover_is_skipped(monkeypatch):
    import gfcore.photos as ph

    answers = {"dead": {"ok": False, "dead": True}, "refused": {"ok": False, "dead": False}, "good": {"ok": True, "w": 900}}
    monkeypatch.setattr(ph, "_download_cover_thumb", lambda u, *_a: dict(answers[u]))
    r = ph._first_alive_cover({"cands": [(1, "dead"), (2, "good")]}, None, None)
    assert r["ok"] and r["dead"] == [1] and r["at"] == 1
    r = ph._first_alive_cover({"cands": [(1, "dead"), (2, "refused")]}, None, None)
    assert not r["ok"] and r["dead"] == [1]
    assert time.monotonic() > 0


def test_e5_stops_cleanly_when_the_quota_ends(tmp_path: Path, monkeypatch):
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=8)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    c.execute("DELETE FROM photos")
    c.commit()
    bp, cc = pf._pipe_mod("b_photos"), pf._pipe_mod("c_cover_audit")
    monkeypatch.setattr(cc, "_probe_gemini_models_strict", lambda _k: (["m"], "ok"))
    monkeypatch.setattr(bp, "_wikidata_lodging_match", lambda _h: [])
    monkeypatch.setattr(pf, "site_candidates", lambda h, *_a: ([(f"https://x/{h['id']}.jpg", "https://x/")], "ok"))
    monkeypatch.setattr(bp, "_download_img_polite", lambda u, **_k: {"err": "", "raw": _jpg(abs(hash(u)) % 9999), "url": u})

    class Client:
        def __init__(self, *_a, **_k):
            pass

        def call_json(self, *_a, **_k):
            raise cc.DailyQuotaError("none left")

    monkeypatch.setattr(pf, "VisionPoolClient", Client)
    res = pf.run_photo_find(db, api_key="x", max_minutes=1)
    assert res["status"] == "quota_wait"
    assert c.execute("SELECT count(*) FROM photo_search").fetchone()[0] == 0  # nothing is marked as searched
