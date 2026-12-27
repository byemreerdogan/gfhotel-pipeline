"""Translation loop: transient errors, cut-off answers and daily quota must not end the run early."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import gfcore.translate as tr


def _db(tmp_path: Path) -> str:
    from gfcore.master import import_live_d1
    from gfcore.tests.test_stage5_modules import _make_synthetic_live_d1

    live_db, man = _make_synthetic_live_d1(tmp_path, num_it_hotels=6)
    db = str(tmp_path / "m.sqlite")
    import_live_d1(db, str(live_db), str(man))
    c = sqlite3.connect(db)
    for n, (hid,) in enumerate(c.execute("SELECT id FROM hotels ORDER BY id").fetchall()):
        q = f"Gluten-free breakfast number {n}."
        c.execute("UPDATE hotels SET quote=?, quote_sha256=? WHERE id=?", (q, f"sha{n}", hid))
        c.execute("INSERT OR REPLACE INTO checks(hotel_id, field, status) VALUES(?, 'translations', 'pending')", (hid,))
        c.execute("INSERT OR REPLACE INTO checks(hotel_id, field, status) VALUES(?, 'evidence', 'ok')", (hid,))
    c.commit()
    c.close()
    return db


def _run(tmp_path, monkeypatch, fake, models=("a", "b")):
    db = _db(tmp_path)
    monkeypatch.setattr(tr, "_probe_models", lambda _k: (list(models), "ok"))
    monkeypatch.setattr(tr, "COOLDOWN_S", 0.01)
    monkeypatch.setattr(tr, "CALL_GAP_S", 0.0)
    monkeypatch.setattr(tr, "_call_translate_batch", fake)
    return db, tr.run_translate_pending(db, api_key="x", batch_size=4)


def _full(chunk):
    return {s: {"src": "en"} | {lang: f"{lang}:{q}" for lang in tr.SITE_LANGS} for s, q in chunk}


def test_transient_and_cut_off_answers_are_retried(tmp_path, monkeypatch):
    calls = []

    def fake(model, _k, chunk, _l):
        calls.append((model, len(chunk)))
        if len(calls) <= 2:
            return None, "TRANSIENT:HTTP_503"
        if len(chunk) > 2:
            return None, "BAD_JSON:cut"
        return _full(chunk), "ok"

    db, res = _run(tmp_path, monkeypatch, fake)
    assert res["status"] == "done" and res["translated"] == res["pending"] > 4
    assert sqlite3.connect(db).execute("SELECT count(*) FROM checks WHERE field='translations' AND status='pending'").fetchone()[0] == 0


def test_daily_quota_stops_and_half_translations_stay_pending(tmp_path, monkeypatch):
    db, res = _run(tmp_path, monkeypatch, lambda *_a: (None, "DAILY_QUOTA"))
    assert res["status"] == "quota_wait" and res["translated"] == 0
    (tmp_path / "x").mkdir()
    db, res = _run(tmp_path / "x", monkeypatch, lambda _m, _k, chunk, _l: ({s: {"en": q} for s, q in chunk}, "ok"))
    assert res["status"] == "done" and res["translated"] == 0


def test_src_is_needed_and_backfilled_only_when_certain():
    base = {lang: f"wort{n} " * 9 for n, lang in enumerate(tr.SITE_LANGS)}
    q = "Per la colazione abbiamo prodotti senza glutine e senza lattosio."
    assert tr.infer_src(q, base | {"it": q}) == "it"
    assert tr.infer_src(q, base) == ""
    assert tr.infer_src(q, base | {"it": q, "en": q}) == ""
    assert sorted(tr.copied_langs(base | {"it": q, "en": q})) == ["en", "it"]
    assert not tr._shown_ok(base) and tr._shown_ok(base | {"src": "it"})
    assert not tr._shown_ok({"src": "it", "it": q, "en": "x", "tr": "x", "de": "x", "fr": "x", "es": "x"})


def test_copied_translation_is_asked_again_once(tmp_path, monkeypatch):
    seen: dict[str, int] = {}

    def fake(_m, _k, chunk, _l):
        out = _full(chunk)
        for s, q in chunk:
            seen[s] = seen.get(s, 0) + 1
            if seen[s] == 1:
                out[s]["en"] = out[s]["it"] = f"{q} ma questa frase non e stata tradotta"
        return out, "ok"

    db, res = _run(tmp_path, monkeypatch, fake)
    assert res["translated"] == res["pending"] and set(seen.values()) == {2}
    rows = dict(sqlite3.connect(db).execute("SELECT lang, text FROM translations WHERE quote_sha256='sha0'").fetchall())
    assert rows["src"] == "en" and rows["en"].startswith("en:")
