"""Stage 5 translation hash check and changed-only resumable Gemini translator (F1-F2).

- Hash check (`--hash-check`, ZERO API calls): marks hotels whose `quote_sha256` already has
  translations (or has empty quote) as `checks.translations = 'ok'`.
- Translate (`--translate`, free-tier Gemini): translates ONLY `pending` quotes whose
  `quote_sha256` lacks translations across the 14 site languages; exits rc=0 `quota_wait` on quota.
"""
from __future__ import annotations

import argparse
import collections
import difflib
import json
import os
import re
import sys
import time
from typing import Any

import requests

from gfcore.judge import DAILY_QUOTA_RE, ApiFatalError, _is_daily_quota_text, _probe_models
from gfcore.master import DIRTY_QT, _now_iso, _safe_json_loads, connect_master, quote_sha256

SITE_LANGS = ("en", "tr", "de", "fr", "es", "it", "nl", "pt", "pl", "ru", "ar", "sv", "ja", "zh")
COOLDOWN_S = 45.0
CALL_GAP_S = 4.0
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"


MIN_SITE_LANGS = len(SITE_LANGS) - 1


def _norm_cmp(s: str) -> str:
    return re.sub(r"\W+", " ", s or "").strip().lower()


def copied_langs(tmap: dict[str, str]) -> list[str]:
    """Languages holding the very same long sentence: at least one of them was not translated at all."""
    groups: dict[str, list[str]] = collections.defaultdict(list)
    for lang in SITE_LANGS:
        if len(tmap.get(lang) or "") > 30:
            groups[_norm_cmp(tmap[lang])].append(lang)
    best = max(groups.values(), key=len, default=[])
    return best if len(best) >= 2 else []


def infer_src(quote: str, tmap: dict[str, str]) -> str:
    """Source language = the only language whose text is the quote itself; '' when that is not certain."""
    nq = _norm_cmp(quote[:600])
    hits = [
        lang for lang in SITE_LANGS
        if tmap.get(lang) and difflib.SequenceMatcher(None, nq, _norm_cmp(tmap[lang]), autojunk=False).ratio() >= 0.9
    ]
    return hits[0] if len(hits) == 1 else ""


def _shown_ok(tmap: dict[str, str] | None) -> bool:
    """The site shows a translation only when the source language is known (`src`)."""
    return bool(tmap and tmap.get("src") and sum(1 for lang in SITE_LANGS if tmap.get(lang)) >= MIN_SITE_LANGS)


def backfill_src(conn: Any) -> dict[str, int]:
    """Older runs stored translations without `src`; fill it where it is certain, the rest is translated again."""
    stats: collections.Counter[str] = collections.Counter()
    maps: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for r in conn.execute("SELECT quote_sha256, lang, text FROM translations WHERE kind='qt'"):
        maps[str(r[0])][str(r[1])] = str(r[2])
    quotes = {str(r[0]): str(r[1] or "") for r in conn.execute("SELECT quote_sha256, quote FROM hotels WHERE state='published'")}
    now = _now_iso()
    for sha, tmap in maps.items():
        if tmap.get("src") or sha not in quotes:
            continue
        src = "" if copied_langs(tmap) else infer_src(quotes[sha], tmap)
        if not src:
            stats["src_unknown"] += 1
            continue
        conn.execute(
            "INSERT OR REPLACE INTO translations(quote_sha256, lang, text, kind, updated_at) VALUES(?, 'src', ?, 'qt', ?)",
            (sha, src, now),
        )
        conn.execute("UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE quote_sha256=?", (DIRTY_QT, sha))
        stats["src_filled"] += 1
    return dict(stats)


def run_translation_hash_check(master_path: str, *, run_id: str = "", min_langs: int = 1, strict: bool = True) -> dict[str, int]:
    """F1: Mark translations 'ok' whenever quote_sha256 already exists in `translations` (zero API calls)."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    try:
        src_stats = backfill_src(conn)
        shown: dict[tuple[str, str], dict[str, str]] = collections.defaultdict(dict)
        for r in conn.execute("SELECT quote_sha256, kind, lang, text FROM translations"):
            shown[(str(r[0]), str(r[1]))][str(r[2])] = str(r[3])
        lang_counts = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT quote_sha256, COUNT(DISTINCT lang) FROM translations WHERE kind='qt' GROUP BY quote_sha256")
        }
        rows = conn.execute("SELECT id, state, quote, quote_sha256, raw_qt_json, raw_tc_json FROM hotels ORDER BY id").fetchall()
        for r in rows:
            hid = str(r["id"])
            q = str(r["quote"] or "").strip()
            qsha = str(r["quote_sha256"] or quote_sha256(q))
            if not q:
                st, rul, det = "hide", "f1_no_quote", "empty_quote"
            elif strict and r["state"] == "published":
                raw_ok = any(_shown_ok(_safe_json_loads(r[k], None)) for k in ("raw_qt_json", "raw_tc_json"))
                if raw_ok or any(_shown_ok(shown.get((qsha, k))) for k in ("qt", "tc")):
                    st, rul, det = "ok", "f1_shown", "src+langs"
                else:
                    st, rul, det = "pending", "f1_missing", "no_src_or_langs"
            elif lang_counts.get(qsha, 0) >= min_langs:
                st, rul, det = "ok", "f1_hash_match", f"langs={lang_counts[qsha]}"
            elif r["raw_qt_json"] and r["raw_qt_json"] not in ("", "{}", "null"):
                st, rul, det = "ok", "f1_raw_present", "raw_qt_json"
            else:
                st, rul, det = "pending", "f1_missing", "needs_translation"
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'translations', ?, ?, ?, ?)""",
                (hid, st, rul, det, now if st != "pending" else None),
            )
            counts[st] += 1

        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'translate_hash_check', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(rows), len(rows), json.dumps(dict(counts))),
            )
        conn.commit()
        return {"total": len(rows), **dict(counts), **src_stats}
    finally:
        conn.close()


def _call_translate_batch(model: str, api_key: str, quotes: list[tuple[str, str]], langs: tuple[str, ...]) -> tuple[dict[str, dict[str, str]] | None, str]:
    sys_prompt = (
        f"Translate each hotel gluten-free evidence quote faithfully into ALL of these language codes: {','.join(langs)}. "
        "Keep exact factual meaning (do not invent certifications or drop cross-contamination warnings). "
        "Every value must be written in its own language; never copy the source sentence into another language. "
        "`src` is the ISO 639-1 code of the language the quote itself is mainly written in. "
        "Return JSON array: [{\"id\": \"<id>\", \"src\": \"de\", \"t\": {\"en\": \"...\", ...}}]."
    )
    ids = {str(n): qsha for n, (qsha, _q) in enumerate(quotes, 1)}  # short ids: models garble 64-char hashes
    user_txt = "\n\n".join(f"id={n}\nquote={q[:600]}" for n, (_s, q) in enumerate(quotes, 1))
    body = {
        "systemInstruction": {"parts": [{"text": sys_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_txt}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 65536},
    }
    try:
        r = requests.post(GEMINI_API.format(m=model), params={"key": api_key}, json=body, timeout=120)
    except Exception as ex:
        return None, f"TRANSIENT:EXC:{str(ex)[:60]}"
    if r.status_code == 200:
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            m = re.search(r"(\[.*\])", txt, re.S)
            arr = json.loads(m.group(1) if m else txt)
            out: dict[str, dict[str, str]] = {}
            for obj in arr:
                oid = ids.get(str(obj.get("id") or "").strip(), "")
                tmap = obj.get("t") or {}
                if oid and isinstance(tmap, dict):
                    out[oid] = {str(k): str(v) for k, v in tmap.items() if k in langs and str(v).strip()}
                    src = str(obj.get("src") or "").strip().lower()[:2]
                    if re.fullmatch(r"[a-z]{2}", src):
                        out[oid]["src"] = src
            return out, "ok"
        except Exception as ex:
            return None, f"BAD_JSON:{str(ex)[:60]}"
    if r.status_code == 429 and _is_daily_quota_text(r.text):
        return None, "DAILY_QUOTA"
    if r.status_code in (429, 500, 502, 503, 504):
        return None, f"TRANSIENT:HTTP_{r.status_code}"
    if r.status_code in (400, 401, 403):
        return None, f"FATAL_HTTP_{r.status_code}"
    return None, f"HTTP_{r.status_code}"


def run_translate_pending(
    master_path: str,
    *,
    api_key: str = "",
    max_minutes: float = 30.0,
    batch_size: int = 12,
    run_id: str = "",
    require_evidence_done: bool = True,
) -> dict[str, Any]:
    """Translate ONLY quotes whose `checks.translations == 'pending'`. Exits cleanly on quota_wait."""
    t0 = time.monotonic()
    conn = connect_master(master_path)
    started = _now_iso()
    try:
        rows = conn.execute(
            """SELECT DISTINCT h.quote_sha256, h.quote FROM hotels h
               JOIN checks c ON c.hotel_id=h.id AND c.field='translations'
               WHERE c.status='pending' AND h.quote IS NOT NULL AND TRIM(h.quote) != ''
               AND h.quote_sha256 IS NOT NULL AND h.quote_sha256 != ''
               GROUP BY h.quote_sha256 ORDER BY MIN(CASE h.state WHEN 'published' THEN 0 ELSE 1 END), h.quote_sha256"""
        ).fetchall()
        pending = [(str(r["quote_sha256"]), str(r["quote"])) for r in rows]
        if require_evidence_done:
            ev_pending = int(
                conn.execute(
                    "SELECT COUNT(*) FROM checks WHERE field='evidence' AND status IN ('pending','retry')"
                ).fetchone()[0]
            )
            if ev_pending > 0:
                return {
                    "status": "waiting_for_evidence",
                    "evidence_pending": ev_pending,
                    "pending": len(pending),
                    "translated": 0,
                }
        if not pending:
            return {"status": "done", "pending": 0, "translated": 0}
        if not api_key:
            raise ApiFatalError("GEMINI_API_KEY missing")
        models, pst = _probe_models(api_key)
        if pst == "daily_quota":
            return {"status": "quota_wait", "pending": len(pending), "translated": 0}

        dead: set[str] = set()
        cool: dict[str, float] = {}
        strikes: collections.Counter[str] = collections.Counter()
        errors: collections.Counter[str] = collections.Counter()
        tries: collections.Counter[str] = collections.Counter()
        deadline = t0 + max_minutes * 60.0
        translated = 0
        status = "done"
        queue = collections.deque(pending[i : i + batch_size] for i in range(0, len(pending), batch_size))
        while queue:
            now_m = time.monotonic()
            if now_m >= deadline:
                status = "time_budget"
                break
            alive = [m for m in models if m not in dead]
            if not alive:
                status = "quota_wait"
                break
            ready = [m for m in alive if cool.get(m, 0.0) <= now_m]
            if not ready:
                time.sleep(max(0.05, min(cool[m] for m in alive) - now_m))
                continue
            model, chunk = ready[0], queue.popleft()
            res, st = _call_translate_batch(model, api_key, chunk, SITE_LANGS)
            if st.startswith("FATAL_HTTP_"):
                raise ApiFatalError(f"Translation fatal error: {st}")
            if st != "ok" or res is None:
                errors[st.split(":EXC")[0][:24]] += 1
                if st == "DAILY_QUOTA":
                    dead.add(model)
                    queue.appendleft(chunk)
                elif st.startswith("BAD_JSON"):  # answer cut off or malformed: ask for fewer at a time
                    if len(chunk) > 1:
                        queue.extendleft([chunk[len(chunk) // 2 :], chunk[: len(chunk) // 2]])
                    else:
                        errors["dropped"] += 1
                else:
                    strikes[model] += 1
                    cool[model] = time.monotonic() + COOLDOWN_S * min(strikes[model], 4)
                    if strikes[model] >= 6:
                        dead.add(model)
                    queue.appendleft(chunk)
                continue
            strikes[model] = 0
            # a language can be left out only once; never store a half-translated sentence as done
            # copies (same long sentence in two languages) are asked again once, then accepted: menus can be all names
            res = {k: v for k, v in res.items() if _shown_ok(v) and (tries[k] >= 1 or not copied_langs(v))}
            missing = [c for c in chunk if c[0] not in res]
            for c in missing:
                tries[c[0]] += 1
            again = [c for c in missing if tries[c[0]] < 2]
            if again:
                queue.append(again)
            now = _now_iso()
            for qsha, tmap in res.items():
                if not tmap:
                    continue
                for lang, txt in tmap.items():
                    conn.execute(
                        """INSERT OR REPLACE INTO translations(quote_sha256, lang, text, kind, updated_at)
                           VALUES(?,?,?, 'qt', ?)""",
                        (qsha, lang, txt, now),
                    )
                conn.execute(
                    """UPDATE checks SET status='ok', rule_no='f1_translated', detail=?, checked_at=?
                       WHERE field='translations' AND hotel_id IN (SELECT id FROM hotels WHERE quote_sha256=?)""",
                    (f"langs={len(tmap)}", now, qsha),
                )
                conn.execute(
                    "UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE quote_sha256=?",
                    (DIRTY_QT, qsha),
                )
                translated += 1
            conn.commit()
            time.sleep(CALL_GAP_S)

        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'translate_pending', ?, ?, ?, ?, ?, ?)""",
                (run_id, started, _now_iso(), len(pending), translated, status, json.dumps({"translated": translated})),
            )
            conn.commit()
        return {"status": status, "pending": len(pending), "translated": translated, "errors": dict(errors)}
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.translate")
    ap.add_argument("--master", required=True)
    ap.add_argument("--hash-check", action="store_true")
    ap.add_argument("--translate", action="store_true")
    ap.add_argument("--force-translate", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=30.0)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    out: dict[str, Any] = {}
    if args.hash_check:
        out["hash_check"] = run_translation_hash_check(args.master, run_id=f"{args.run_id}-hash" if args.run_id else "")
    if args.translate:
        try:
            out["translate"] = run_translate_pending(
                args.master,
                api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
                max_minutes=args.max_minutes,
                run_id=f"{args.run_id}-tr" if args.run_id else "",
                require_evidence_done=not args.force_translate,
            )
        except ApiFatalError as ex:
            print(f"FATAL: {ex}", file=sys.stderr, flush=True)
            sys.exit(1)
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    _cli()
