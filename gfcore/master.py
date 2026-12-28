"""Master SQLite database schema, lossless live D1 importer, and single-writer merge helpers (§3, G3, F1).

Hard invariants:
- `decisions` rows are NEVER overwritten by automated code (G3).
- When a hotel's `quote_sha256` changes, stale translations are invalidated and `translations` check becomes `pending` (F1).
- Untouched rows (`dirty_mask = 0`) preserve exact imported raw columns & NULL/empty distinctions so `release.py` achieves 0-diff round-trip.
- Zero hotel names/quotes/URLs printed in logs (public repo hygiene).
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
from typing import Any

SITE_TABLES = (
    "hotels",
    "hotels_hold",
    "cities",
    "cities_hold",
    "countries",
    "countries_hold",
    "hotel_alias",
    "city_alias",
    "i18n",
    "i18n_src",
)

CHECK_FIELDS = (
    "lodging",
    "identity",
    "evidence",
    "location",
    "website",
    "links",
    "photos",
    "translations",
)

VALID_STATES = frozenset({"candidate", "published", "review", "hold", "rejected"})
VALID_CHECK_STATUSES = frozenset({"ok", "format_ok", "hide", "review", "pending", "blocked", "retry"})
LINK_FLAG_KEYS = frozenset({"hv", "av", "ev", "bmis", "bok"})
TARGET_LANGS = ("de", "es", "fr", "it", "nl", "pt", "tr")

# Per-field dirty bits (G10)
DIRTY_CORE = 1
DIRTY_IMG = 2
DIRTY_LINKS = 4
DIRTY_QT = 8
DIRTY_TC = 16

MASTER_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS hotels (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    name TEXT,
    hotel_type TEXT DEFAULT 'hotel',
    lat REAL,
    lon REAL,
    address TEXT,
    city TEXT,
    city_slug TEXT,
    admin1 TEXT,
    country_code TEXT,
    website TEXT,
    state TEXT NOT NULL CHECK (state IN ('candidate','published','review','hold','rejected')),
    baseline_state TEXT NOT NULL CHECK (baseline_state IN ('candidate','published','hold','new')),
    badge TEXT,
    scope TEXT,
    cc TEXT,
    certification TEXT,
    quote TEXT,
    quote_sha256 TEXT,
    evidence_url TEXT,
    checked TEXT,
    has_img INTEGER,
    score INTEGER,
    rnd REAL,
    kapak INTEGER,
    ctx TEXT,
    src_url TEXT,
    etype TEXT,
    hold_reason TEXT,
    held_at TEXT,
    raw_img_json TEXT,
    raw_qt_json TEXT,
    raw_tc_json TEXT,
    raw_links_json TEXT,
    raw_assoc_json TEXT,
    raw_quote_sha256 TEXT,
    links_flags_json TEXT,
    assoc_verified INTEGER NOT NULL DEFAULT 0,
    assoc_match_json TEXT,
    dirty_mask INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hotels_state ON hotels(state);
CREATE INDEX IF NOT EXISTS idx_hotels_slug ON hotels(slug);
CREATE INDEX IF NOT EXISTS idx_hotels_country ON hotels(country_code);
CREATE INDEX IF NOT EXISTS idx_hotels_city_slug ON hotels(city_slug);

CREATE TABLE IF NOT EXISTS sites (
    domain TEXT PRIMARY KEY,
    last_read TEXT,
    status TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT,
    final_url TEXT,
    pages_read INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_domain TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    final_url TEXT,
    lang TEXT,
    heading_chain TEXT,
    text_sha256 TEXT,
    pack_file TEXT,
    pack_line INTEGER,
    read_at TEXT,
    truncated INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_pages_domain ON pages(site_domain);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hotel_id TEXT NOT NULL,
    page_url TEXT,
    paragraph TEXT,
    quote TEXT,
    quote_sha256 TEXT,
    ev_type TEXT,
    page_kind TEXT,
    provider TEXT,
    commitment TEXT,
    location_match TEXT,
    scope_json TEXT,
    cc TEXT,
    warning_quote TEXT,
    decision TEXT,
    rule_flags_json TEXT,
    reject_codes_json TEXT,
    decision_by TEXT,
    primary_model TEXT,
    second_model TEXT,
    checked_at TEXT,
    is_current INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
);
CREATE INDEX IF NOT EXISTS idx_evidence_hotel ON evidence(hotel_id, is_current);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hotel_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    url TEXT,
    raw_is_int INTEGER NOT NULL DEFAULT 0,
    country_ok INTEGER,
    name_ok INTEGER,
    city_ok INTEGER,
    final_url TEXT,
    status TEXT,
    checked_at TEXT,
    UNIQUE(hotel_id, provider),
    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
);

CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hotel_id TEXT NOT NULL,
    url TEXT NOT NULL,
    source_page TEXT,
    width INTEGER,
    height INTEGER,
    sha256 TEXT,
    dhash TEXT,
    photo_class TEXT,
    status TEXT,
    cover_rank INTEGER,
    raw_fmt TEXT,
    orig_idx INTEGER,
    raw_rank INTEGER,
    license TEXT,
    checked_at TEXT,
    UNIQUE(hotel_id, url),
    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
);
CREATE INDEX IF NOT EXISTS idx_photos_hotel ON photos(hotel_id);
CREATE INDEX IF NOT EXISTS idx_photos_sha ON photos(sha256);
CREATE INDEX IF NOT EXISTS idx_photos_dhash ON photos(dhash);

CREATE TABLE IF NOT EXISTS translations (
    quote_sha256 TEXT NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'qt',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(quote_sha256, lang, kind)
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hotel_id TEXT NOT NULL,
    field TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    actor TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    source_file TEXT,
    liftable INTEGER NOT NULL DEFAULT 0,
    UNIQUE(hotel_id, field)
);

CREATE TABLE IF NOT EXISTS adjudications (
    hotel_id TEXT PRIMARY KEY,
    first_decision TEXT NOT NULL,
    first_by TEXT,
    primary_model TEXT,
    reject_codes_json TEXT,
    blind_model TEXT,
    blind_cls TEXT NOT NULL,
    blind_reasons_json TEXT,
    blind_verdict_json TEXT,
    bucket TEXT NOT NULL CHECK (bucket IN ('agreed_hold','disagreement','review_open','no_packets_review','agreed_publish')),
    checked_at TEXT NOT NULL,
    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
);

CREATE TABLE IF NOT EXISTS checks (
    hotel_id TEXT NOT NULL,
    field TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok','format_ok','hide','review','pending','blocked','retry')),
    rule_no TEXT,
    detail TEXT,
    checked_at TEXT,
    PRIMARY KEY(hotel_id, field),
    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
);
CREATE INDEX IF NOT EXISTS idx_checks_field_status ON checks(field, status);

CREATE TABLE IF NOT EXISTS places (
    place_type TEXT NOT NULL CHECK (place_type IN ('city','city_hold','country','country_hold')),
    key_id TEXT NOT NULL,
    code TEXT,
    slug TEXT,
    name TEXT,
    admin1 TEXT,
    country_code TEXT,
    hotel_count INTEGER,
    city_count INTEGER,
    lat REAL,
    lon REAL,
    img TEXT,
    page TEXT,
    held_at TEXT,
    is_dirty INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(place_type, key_id)
);

CREATE TABLE IF NOT EXISTS aliases (
    kind TEXT NOT NULL CHECK (kind IN ('hotel','city')),
    old TEXT NOT NULL,
    new TEXT NOT NULL,
    PRIMARY KEY(kind, old)
);

CREATE TABLE IF NOT EXISTS i18n_store (
    tbl TEXT NOT NULL,
    k TEXT NOT NULL,
    json TEXT,
    PRIMARY KEY(tbl, k)
);

CREATE TABLE IF NOT EXISTS schema_meta (
    tbl TEXT PRIMARY KEY,
    ddl TEXT NOT NULL,
    col_order_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    expected INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    summary_json TEXT
);
"""


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quote_sha256(text: str | None) -> str:
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8", "ignore")).hexdigest()


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _migrate_master_schema(conn: sqlite3.Connection) -> None:
    """Idempotent migration for existing master.sqlite snapshots (D9/D10/G10/G11/G12/G16/A12/B27)."""
    h_cols = {r[1] for r in conn.execute("PRAGMA table_info(hotels)").fetchall()}
    if "links_flags_json" not in h_cols:
        conn.execute("ALTER TABLE hotels ADD COLUMN links_flags_json TEXT")
    if "assoc_verified" not in h_cols:
        conn.execute("ALTER TABLE hotels ADD COLUMN assoc_verified INTEGER NOT NULL DEFAULT 0")
    if "assoc_match_json" not in h_cols:
        conn.execute("ALTER TABLE hotels ADD COLUMN assoc_match_json TEXT")

    l_cols = {r[1] for r in conn.execute("PRAGMA table_info(links)").fetchall()}
    if "raw_is_int" not in l_cols:
        conn.execute("ALTER TABLE links ADD COLUMN raw_is_int INTEGER NOT NULL DEFAULT 0")

    p_cols = {r[1] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
    if "raw_fmt" not in p_cols:
        conn.execute("ALTER TABLE photos ADD COLUMN raw_fmt TEXT")
    if "orig_idx" not in p_cols:
        conn.execute("ALTER TABLE photos ADD COLUMN orig_idx INTEGER")
    if "raw_rank" not in p_cols:
        conn.execute("ALTER TABLE photos ADD COLUMN raw_rank INTEGER")

    d_cols = {r[1] for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}
    if "liftable" not in d_cols:
        conn.execute("ALTER TABLE decisions ADD COLUMN liftable INTEGER NOT NULL DEFAULT 0")

    chk_ddl_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='checks'").fetchone()
    chk_ddl = str(chk_ddl_row[0] or "") if chk_ddl_row else ""
    if chk_ddl and ("format_ok" not in chk_ddl or "'retry'" not in chk_ddl):
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """CREATE TABLE checks__new (
                    hotel_id TEXT NOT NULL,
                    field TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('ok','format_ok','hide','review','pending','blocked','retry')),
                    rule_no TEXT,
                    detail TEXT,
                    checked_at TEXT,
                    PRIMARY KEY(hotel_id, field),
                    FOREIGN KEY(hotel_id) REFERENCES hotels(id)
                )"""
            )
            conn.execute("INSERT INTO checks__new(hotel_id, field, status, rule_no, detail, checked_at) SELECT hotel_id, field, status, rule_no, detail, checked_at FROM checks")
            conn.execute("DROP TABLE checks")
            conn.execute("ALTER TABLE checks__new RENAME TO checks")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_checks_field_status ON checks(field, status)")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    # G18: adjudications gains the 'agreed_publish' bucket
    adj_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='adjudications'").fetchone()
    adj_ddl = str(adj_row[0] or "") if adj_row else ""
    if adj_ddl and "agreed_publish" not in adj_ddl:
        cols = ",".join(r[1] for r in conn.execute("PRAGMA table_info(adjudications)").fetchall())
        new_ddl = adj_ddl.replace("'no_packets_review'", "'no_packets_review','agreed_publish'")
        new_ddl = re.sub(r"(?i)^CREATE TABLE (?:IF NOT EXISTS )?\"?adjudications\"?", "CREATE TABLE adjudications__new", new_ddl, count=1)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(new_ddl)
            conn.execute(f"INSERT INTO adjudications__new({cols}) SELECT {cols} FROM adjudications")
            conn.execute("DROP TABLE adjudications")
            conn.execute("ALTER TABLE adjudications__new RENAME TO adjudications")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    conn.commit()


def connect_master(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(MASTER_SCHEMA_SQL)
    _migrate_master_schema(conn)
    return conn


def load_known_cities(conn: sqlite3.Connection) -> set[str]:
    """B31: folded names of every known city (>= 4 letters, so short words never look like a branch)."""
    from gfcore.rules import _fold_ascii

    return {
        c
        for r in conn.execute("SELECT DISTINCT name FROM places WHERE place_type IN ('city','city_hold') AND name IS NOT NULL")
        if len(c := _fold_ascii(str(r[0])).strip()) >= 4
    }


def record_page_urls(rec: dict[str, Any]) -> list[str]:
    """Every page URL known for a stored scan record (visited pages + evidence packets)."""
    urls = [str(p.get("url") or "") for p in (rec.get("pages_meta") or []) if isinstance(p, dict)]
    urls += [str(p.get("final_url") or "") for p in (rec.get("pages_meta") or []) if isinstance(p, dict)]
    urls += [str(p.get("page_url") or "") for p in (rec.get("packets") or []) if isinstance(p, dict)]
    return [u for u in dict.fromkeys(urls) if u]


def _norm_domain(url: str | None) -> str:
    import urllib.parse

    s = str(url or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        return (urllib.parse.urlparse(s).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _compute_table_col_bytes(conn: sqlite3.Connection, table: str) -> tuple[int, dict[str, int]]:
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    n = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    if n == 0 or not cols:
        return n, {c: 0 for c in cols}
    exprs = [f'COALESCE(SUM(LENGTH(CAST("{c}" AS BLOB))), 0)' for c in cols]
    row = conn.execute(f'SELECT {", ".join(exprs)} FROM "{table}"').fetchone()
    return n, {c: int(row[i] or 0) for i, c in enumerate(cols)}


def _compute_table_col_bytes_py(conn: sqlite3.Connection, table: str) -> tuple[int, dict[str, int]]:
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    totals = {c: 0 for c in cols}
    n = 0
    for row in conn.execute(f'SELECT * FROM "{table}"'):
        n += 1
        for i, c in enumerate(cols):
            v = row[i]
            if v is None:
                continue
            if isinstance(v, bytes):
                totals[c] += len(v)
            else:
                totals[c] += len(str(v).encode("utf-8"))
    return n, totals


def _compute_table_col_bytes_json(conn: sqlite3.Connection, table: str) -> dict[str, int]:
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    totals = {c: 0 for c in cols}
    for row in conn.execute(f'SELECT * FROM "{table}"'):
        for i, c in enumerate(cols):
            v = row[i]
            if v is None:
                continue
            if isinstance(v, bytes):
                totals[c] += len(v)
            elif isinstance(v, float):
                totals[c] += len(repr(v).encode("utf-8"))
            else:
                totals[c] += len(str(v).encode("utf-8"))
    return totals


def _compute_table_col_bytes_text(conn: sqlite3.Connection, table: str) -> dict[str, int]:
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    if not cols:
        return {}
    exprs = [f'COALESCE(SUM(LENGTH(CAST("{c}" AS TEXT))), 0)' for c in cols]
    row = conn.execute(f'SELECT {", ".join(exprs)} FROM "{table}"').fetchone()
    return {c: int(row[i] or 0) for i, c in enumerate(cols)}


def verify_sqlite_against_manifest(sqlite_path: str, manifest_path: str, *, check_sha256: bool = True) -> dict[str, Any]:
    """Verify decrypted SQLite snapshot matches manifest.json sha256, row counts, and per-column byte sums."""
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    expected_sha = str(manifest.get("sha256_sqlite") or "")
    actual_sha = file_sha256(sqlite_path)
    sha_ok = (not check_sha256) or (not expected_sha) or (actual_sha == expected_sha)

    conn = sqlite3.connect(sqlite_path)
    try:
        tables_expected: dict[str, int] = manifest.get("tables") or {}
        col_bytes_expected: dict[str, dict[str, Any]] = manifest.get("column_bytes") or {}
        mismatches: list[dict[str, Any]] = []
        float_fmt_notes: list[dict[str, Any]] = []
        mode_used = "sqlite_blob_cast"

        for tbl, exp_n in sorted(tables_expected.items()):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            if not exists:
                mismatches.append({"table": tbl, "issue": "missing_table"})
                continue
            col_types = {r[1]: str(r[2] or "").upper() for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            act_n, act_bytes = _compute_table_col_bytes(conn, tbl)
            if act_n != int(exp_n):
                mismatches.append({"table": tbl, "issue": "row_count", "expected": int(exp_n), "actual": act_n})
            exp_cb = (col_bytes_expected.get(tbl) or {}).get("bytes") or {}
            col_diffs = {c: {"expected": int(eb), "actual": act_bytes.get(c)} for c, eb in exp_cb.items() if act_bytes.get(c) != int(eb)}
            if col_diffs:
                txt_bytes = _compute_table_col_bytes_text(conn, tbl)
                txt_diffs = {c: {"expected": int(eb), "actual": txt_bytes.get(c)} for c, eb in exp_cb.items() if txt_bytes.get(c) != int(eb)}
                _, py_bytes = _compute_table_col_bytes_py(conn, tbl)
                py_diffs = {c: {"expected": int(eb), "actual": py_bytes.get(c)} for c, eb in exp_cb.items() if py_bytes.get(c) != int(eb)}
                repr_bytes = _compute_table_col_bytes_json(conn, tbl)
                repr_diffs = {c: {"expected": int(eb), "actual": repr_bytes.get(c)} for c, eb in exp_cb.items() if repr_bytes.get(c) != int(eb)}
                if not txt_diffs:
                    mode_used = "sqlite_text_cast"
                elif not py_diffs:
                    mode_used = "python_utf8_str"
                elif not repr_diffs:
                    mode_used = "python_repr_float"
                else:
                    non_float_diffs = {
                        c: d for c, d in col_diffs.items()
                        if "REAL" not in col_types.get(c, "") and "FLOAT" not in col_types.get(c, "") and "DOUB" not in col_types.get(c, "")
                    }
                    float_diffs = {c: d for c, d in col_diffs.items() if c not in non_float_diffs}
                    if non_float_diffs:
                        mismatches.append({"table": tbl, "issue": "column_bytes", "cols": non_float_diffs})
                    if float_diffs:
                        # REAL text representation can differ between SQLite CAST and JS/Python dtoa by ~1-15 bytes across 13k rows.
                        # If sha256 matches bit-for-bit, record numeric note instead of failing; otherwise fail strictly.
                        if sha_ok and check_sha256 and expected_sha:
                            float_fmt_notes.append({"table": tbl, "cols": float_diffs})
                        else:
                            mismatches.append({"table": tbl, "issue": "column_bytes_float", "cols": float_diffs})
    finally:
        conn.close()

    ok = sha_ok and not mismatches
    return {
        "ok": ok,
        "sha_ok": sha_ok,
        "expected_sha256": expected_sha,
        "actual_sha256": actual_sha,
        "byte_mode": mode_used,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "float_format_notes": float_fmt_notes,
    }


def _import_decisions_from_files(
    conn: sqlite3.Connection,
    slug_to_id: dict[str, str],
    id_set: set[str],
    now: str,
    *,
    decisions_seed_path: str = "",
    claude_keep_path: str = "",
) -> int:
    inserted = 0

    def _put(hotel_id: str, field: str, decision: str, reason: str, actor: str, decided_at: str, src: str) -> None:
        nonlocal inserted
        if not hotel_id:
            return
        cur = conn.execute(
            """INSERT OR IGNORE INTO decisions(hotel_id, field, decision, reason, actor, decided_at, source_file)
               VALUES(?,?,?,?,?,?,?)""",
            (hotel_id, field, decision, reason[:500], actor, decided_at or now, src),
        )
        inserted += cur.rowcount

    if claude_keep_path and os.path.exists(claude_keep_path):
        ck = _safe_json_loads(open(claude_keep_path, encoding="utf-8").read(), {})
        if isinstance(ck, dict):
            for k, v in ck.items():
                hid = k if k in id_set else slug_to_id.get(k, k)
                by = v.get("by", "claude_keep") if isinstance(v, dict) else "claude_keep"
                rsn = str(v.get("reason") or f"claude_keep:{by}") if isinstance(v, dict) else "claude_keep"
                _put(hid, "evidence", "published", rsn, "claude", now, "verify/claude_keep.json")
        elif isinstance(ck, list):
            for item in ck:
                if isinstance(item, str):
                    hid = item if item in id_set else slug_to_id.get(item, item)
                    _put(hid, "evidence", "published", "claude_keep", "claude", now, "verify/claude_keep.json")
                elif isinstance(item, dict):
                    k = str(item.get("id") or item.get("slug") or "")
                    hid = k if k in id_set else slug_to_id.get(k, k)
                    _put(hid, "evidence", "published", str(item.get("reason") or "claude_keep"), "claude", now, "verify/claude_keep.json")

    if decisions_seed_path and os.path.exists(decisions_seed_path):
        seed = _safe_json_loads(open(decisions_seed_path, encoding="utf-8").read(), {})
        if isinstance(seed, dict):
            # hold_2026-12-12.jsonl records
            for rec in seed.get("hold_2026_12_12") or []:
                hid = str(rec.get("id") or slug_to_id.get(str(rec.get("slug") or ""), ""))
                _put(hid, "state", "hold", str(rec.get("hold_reason") or "hold_2026-12-12"), "claude", str(rec.get("held_at") or "2026-12-12"), "docs/hold/hold_2026-12-12.jsonl")
            # claude_2026-12-11.jsonl
            for rec in seed.get("claude_2026_12_11") or []:
                sl = str(rec.get("slug") or "")
                hid = slug_to_id.get(sl, str(rec.get("id") or sl))
                act = str(rec.get("action") or "hold")
                dec = "rejected" if act == "delete" else ("hold" if act == "hold" else act)
                _put(hid, "state", dec, str(rec.get("reason") or act), "claude", "2026-12-11", "docs/data-fixes/claude_2026-12-11.jsonl")
            # gemini_audit_2026-12-12_safe.jsonl
            for rec in seed.get("gemini_audit_2026_12_12_safe") or []:
                sl = str(rec.get("slug") or "")
                hid = slug_to_id.get(sl, str(rec.get("id") or sl))
                act = str(rec.get("action") or "hold")
                dec = "hold" if act == "hold" else act
                _put(hid, "state", dec, str(rec.get("reason") or act), "gemini_audit", "2026-12-12", "docs/data-fixes/gemini_audit_2026-12-12_safe.jsonl")
            # claude_2026-12-12_audit_followup.log.json (list of [tag, slug])
            for row in seed.get("claude_2026_12_12_audit_followup") or []:
                if isinstance(row, list) and len(row) >= 2:
                    tag, sl = str(row[0]), str(row[1])
                    hid = slug_to_id.get(sl, sl)
                    if tag in ("assoc_keep_dead_site", "keep", "reconfirm"):
                        _put(hid, "evidence", "published", tag, "claude", "2026-12-12", "docs/data-fixes/claude_2026-12-12_audit_followup.log.json")
            # claude_2026-12-12_selfcheck_assoc.log.json
            for row in seed.get("claude_2026_12_12_selfcheck_assoc") or []:
                if isinstance(row, list) and len(row) >= 2:
                    tag, sl = str(row[0]), str(row[1])
                    hid = slug_to_id.get(sl, sl)
                    if tag in ("reconfirm", "dual", "keep"):
                        _put(hid, "evidence", "published", f"selfcheck_assoc:{tag}", "claude", "2026-12-12", "docs/data-fixes/claude_2026-12-12_selfcheck_assoc.log.json")
    return inserted


def _import_cover_progress(
    conn: sqlite3.Connection,
    slug_to_id: dict[str, str],
    now: str,
    cover_progress_path: str,
) -> int:
    if not cover_progress_path or not os.path.exists(cover_progress_path):
        return 0
    count = 0
    with open(cover_progress_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            sl = str(rec.get("slug") or "")
            st = str(rec.get("status") or "")
            hid = slug_to_id.get(sl)
            if not hid or not st:
                continue
            if st in ("ok", "kept_on_second_check"):
                u = str(rec.get("old_url") or "")
                matched = 0
                if u:
                    cur = conn.execute(
                        """UPDATE photos SET photo_class=?, status='ok', cover_rank=0, checked_at=?
                           WHERE hotel_id=? AND url=?""",
                        (str(rec.get("cat") or rec.get("p2_cat") or "hotel"), now, hid, u),
                    )
                    matched += cur.rowcount
                if matched > 0:
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?,?,?,?,?,?)""",
                        (hid, "photos", "ok", "c_cover_audit", st, now),
                    )
                else:
                    continue
            elif st == "reordered":
                old_u = str(rec.get("old_url") or "")
                new_u = str(rec.get("new_url") or "")
                matched = 0
                if old_u:
                    cur = conn.execute(
                        """UPDATE photos SET photo_class=?, status='hide', cover_rank=99, checked_at=?
                           WHERE hotel_id=? AND url=?""",
                        (str(rec.get("old_cat") or "bad"), now, hid, old_u),
                    )
                    matched += cur.rowcount
                if new_u:
                    cur = conn.execute(
                        """UPDATE photos SET width=COALESCE(width, ?), height=COALESCE(height, ?),
                                  photo_class=?, status='ok', cover_rank=0, checked_at=?
                           WHERE hotel_id=? AND url=?""",
                        (rec.get("new_w"), rec.get("new_h"), str(rec.get("new_cat") or "hotel"), now, hid, new_u),
                    )
                    matched += cur.rowcount
                if matched > 0:
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?,?,?,?,?,?)""",
                        (hid, "photos", "ok", "c_cover_audit", "reordered", now),
                    )
                else:
                    continue
            elif st == "no_good":
                old_u = str(rec.get("old_url") or "")
                matched = 0
                if old_u:
                    cur = conn.execute(
                        """UPDATE photos SET photo_class=?, status='hide', cover_rank=99, checked_at=?
                           WHERE hotel_id=? AND url=?""",
                        (str(rec.get("old_cat") or "bad"), now, hid, old_u),
                    )
                    matched += cur.rowcount
                if matched > 0:
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?,?,?,?,?,?)""",
                        (hid, "photos", "hide", "c_cover_audit", "no_good", now),
                    )
                else:
                    continue
            elif st == "cover_unreachable":
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?,?,?,?,?,?)""",
                    (hid, "photos", "blocked", "c_cover_audit", "cover_unreachable", now),
                )
            else:
                continue
            count += 1
    return count


def import_live_d1(
    master_path: str,
    live_sqlite_path: str,
    manifest_path: str,
    *,
    decisions_seed_path: str = "",
    claude_keep_path: str = "",
    cover_progress_path: str = "",
    check_sha256: bool = True,
) -> dict[str, Any]:
    """Verify manifest, then losslessly import all 10 live D1 tables + decisions + c_covers into master.sqlite."""
    started = _now_iso()
    ver = verify_sqlite_against_manifest(live_sqlite_path, manifest_path, check_sha256=check_sha256)
    if not ver["ok"]:
        raise RuntimeError(f"Live SQLite manifest verification failed: {json.dumps(ver)}")

    if os.path.exists(master_path):
        os.remove(master_path)
    src = sqlite3.connect(live_sqlite_path)
    src.row_factory = sqlite3.Row
    dst = connect_master(master_path)
    now = _now_iso()
    try:
        # 1. Capture exact CREATE TABLE DDL + column order for all 10 tables
        for tbl in SITE_TABLES:
            ddl_row = src.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            cols = [r[1] for r in src.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            if not ddl_row or not ddl_row[0]:
                raise RuntimeError(f"Missing DDL for table {tbl}")
            dst.execute(
                "INSERT INTO schema_meta(tbl, ddl, col_order_json) VALUES(?,?,?)",
                (tbl, str(ddl_row[0]), json.dumps(cols)),
            )

        # 2. Import hotels (13,239 live) and hotels_hold (1,348 hold); assert ZERO id overlap
        live_rows = src.execute("SELECT * FROM hotels").fetchall()
        hold_rows = src.execute("SELECT * FROM hotels_hold").fetchall()
        live_ids = {str(r["id"]) for r in live_rows}
        hold_ids = {str(r["id"]) for r in hold_rows}
        overlap = live_ids & hold_ids
        if overlap:
            raise RuntimeError(f"ID overlap between hotels and hotels_hold: {len(overlap)}")

        slug_to_id: dict[str, str] = {}
        id_set: set[str] = live_ids | hold_ids

        def _insert_hotel_row(r: sqlite3.Row, state: str) -> None:
            d = dict(r)
            hid = str(d["id"])
            sl = str(d["slug"])
            slug_to_id[sl] = hid
            qsha = quote_sha256(d.get("quote"))
            links_obj = _safe_json_loads(d.get("links"), {})
            link_flags: dict[str, Any] = {}
            if isinstance(links_obj, dict):
                for fk, fv in links_obj.items():
                    if str(fk) in LINK_FLAG_KEYS:
                        link_flags[str(fk)] = fv
            links_flags_json = (
                json.dumps(link_flags, ensure_ascii=False, separators=(",", ":"))
                if link_flags
                else None
            )
            dst.execute(
                """INSERT INTO hotels(
                    id, slug, name, hotel_type, lat, lon, address, city, city_slug, admin1, country_code,
                    website, state, baseline_state, badge, scope, cc, certification, quote, quote_sha256,
                    evidence_url, checked, has_img, score, rnd, kapak, ctx, src_url, etype,
                    hold_reason, held_at,
                    raw_img_json, raw_qt_json, raw_tc_json, raw_links_json, raw_assoc_json,
                    raw_quote_sha256, links_flags_json, dirty_mask, imported_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    hid, sl, d.get("name"), "hotel", d.get("lat"), d.get("lon"), d.get("address"),
                    d.get("city"), d.get("city_slug"), d.get("admin1"), d.get("country_code"),
                    d.get("website"), state, state, d.get("badge"), d.get("scope"), d.get("cc"),
                    d.get("certification"), d.get("quote"), qsha, d.get("evidence_url"), d.get("checked"),
                    d.get("has_img"), d.get("score"), d.get("rnd"), d.get("kapak"), d.get("ctx"),
                    d.get("src_url"), d.get("etype"), d.get("hold_reason"), d.get("held_at"),
                    d.get("img"), d.get("qt"), d.get("tc"), d.get("links"), d.get("assoc"),
                    qsha, links_flags_json, 0, now, now,
                ),
            )
            # Normalized evidence snapshot
            dst.execute(
                """INSERT INTO evidence(
                    hotel_id, page_url, paragraph, quote, quote_sha256, ev_type,
                    scope_json, cc, decision, decision_by, checked_at, is_current
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)""",
                (
                    hid, d.get("evidence_url"), d.get("ctx"), d.get("quote"), qsha,
                    d.get("etype"), d.get("scope"), d.get("cc"), state, "baseline_import", d.get("checked"),
                ),
            )
            # Normalized links (D10: flags go in hotels.links_flags_json, numeric bid/a preserved with raw_is_int!)
            if isinstance(links_obj, dict):
                for prov, u in links_obj.items():
                    pk = str(prov)
                    if pk in LINK_FLAG_KEYS:
                        continue
                    if isinstance(u, bool) or u is None:
                        continue
                    if isinstance(u, int):
                        dst.execute(
                            """INSERT OR IGNORE INTO links(hotel_id, provider, url, raw_is_int, status, checked_at)
                               VALUES(?,?,?,1,'pending',NULL)""",
                            (hid, pk, str(u)),
                        )
                    elif isinstance(u, str) and u.strip():
                        dst.execute(
                            """INSERT OR IGNORE INTO links(hotel_id, provider, url, raw_is_int, status, checked_at)
                               VALUES(?,?,?,0,'pending',NULL)""",
                            (hid, pk, u.strip()),
                        )
            elif isinstance(links_obj, list):
                for item in links_obj:
                    if isinstance(item, dict) and item.get("url"):
                        prov = str(item.get("provider") or item.get("p") or "link")
                        if prov in LINK_FLAG_KEYS:
                            continue
                        dst.execute(
                            """INSERT OR IGNORE INTO links(hotel_id, provider, url, raw_is_int, status, checked_at)
                               VALUES(?,?,?,0,'pending',NULL)""",
                            (hid, prov, str(item["url"]).strip()),
                        )
            # Normalized photos (live D1 stores [[url, w, h, rank?], ...]; record exact raw format for G11!)
            imgs = _safe_json_loads(d.get("img"), [])
            if isinstance(imgs, list):
                for idx, entry in enumerate(imgs):
                    u = ""
                    w_val = None
                    h_val = None
                    rank_val = idx
                    raw_rank = None
                    raw_fmt = "list4"
                    if isinstance(entry, str):
                        u = entry
                        raw_fmt = "str"
                    elif isinstance(entry, dict):
                        u = str(entry.get("url") or entry.get("u") or "")
                        w_val = entry.get("w") or entry.get("width")
                        h_val = entry.get("h") or entry.get("height")
                        raw_fmt = "dict"
                    elif isinstance(entry, list) and entry and isinstance(entry[0], str):
                        u = entry[0]
                        if len(entry) >= 2 and isinstance(entry[1], (int, float)) and not isinstance(entry[1], bool):
                            w_val = int(entry[1])
                        if len(entry) >= 3 and isinstance(entry[2], (int, float)) and not isinstance(entry[2], bool):
                            h_val = int(entry[2])
                        if len(entry) >= 4 and isinstance(entry[3], (int, float)) and not isinstance(entry[3], bool):
                            rank_val = int(entry[3])
                            raw_rank = int(entry[3])
                            raw_fmt = "list4"
                        elif len(entry) == 3:
                            raw_fmt = "list3"
                        elif len(entry) == 2:
                            raw_fmt = "list2"
                        else:
                            raw_fmt = "list1"
                    if u and isinstance(u, str) and u.strip():
                        dst.execute(
                            """INSERT OR IGNORE INTO photos(
                                hotel_id, url, width, height, status, cover_rank,
                                raw_fmt, orig_idx, raw_rank, checked_at
                            ) VALUES(?,?,?,?, 'pending', ?, ?, ?, ?, NULL)""",
                            (hid, u.strip(), w_val, h_val, rank_val, raw_fmt, idx, raw_rank),
                        )
            # Normalized translations keyed by quote_sha256 (F1)
            if qsha:
                qt_obj = _safe_json_loads(d.get("qt"), {})
                if isinstance(qt_obj, dict):
                    for lang, txt in qt_obj.items():
                        if isinstance(txt, str) and txt:
                            dst.execute(
                                """INSERT OR IGNORE INTO translations(quote_sha256, lang, text, kind, updated_at)
                                   VALUES(?,?,?, 'qt', ?)""",
                                (qsha, str(lang), txt, now),
                            )
                tc_obj = _safe_json_loads(d.get("tc"), {})
                if isinstance(tc_obj, dict):
                    for lang, txt in tc_obj.items():
                        if isinstance(txt, str) and txt:
                            dst.execute(
                                """INSERT OR IGNORE INTO translations(quote_sha256, lang, text, kind, updated_at)
                                   VALUES(?,?,?, 'tc', ?)""",
                                (qsha, str(lang), txt, now),
                            )
            # Initialize all 8 checks as pending
            for fld in CHECK_FIELDS:
                dst.execute(
                    "INSERT INTO checks(hotel_id, field, status, checked_at) VALUES(?,?, 'pending', NULL)",
                    (hid, fld),
                )

        for r in live_rows:
            _insert_hotel_row(r, "published")
        for r in hold_rows:
            _insert_hotel_row(r, "hold")

        # 3. Import places
        for r in src.execute("SELECT * FROM cities"):
            d = dict(r)
            dst.execute(
                """INSERT INTO places(place_type, key_id, slug, name, admin1, country_code, hotel_count, lat, lon, img, page, is_dirty)
                   VALUES('city',?,?,?,?,?,?,?,?,?,?,0)""",
                (d["slug"], d["slug"], d.get("name"), d.get("admin1"), d.get("country_code"), d.get("hotel_count"), d.get("lat"), d.get("lon"), d.get("img"), d.get("page")),
            )
        for r in src.execute("SELECT * FROM cities_hold"):
            d = dict(r)
            dst.execute(
                """INSERT INTO places(place_type, key_id, slug, name, admin1, country_code, hotel_count, lat, lon, img, page, held_at, is_dirty)
                   VALUES('city_hold',?,?,?,?,?,?,?,?,?,?,?,0)""",
                (d["slug"], d["slug"], d.get("name"), d.get("admin1"), d.get("country_code"), d.get("hotel_count"), d.get("lat"), d.get("lon"), d.get("img"), d.get("page"), d.get("held_at")),
            )
        for r in src.execute("SELECT * FROM countries"):
            d = dict(r)
            dst.execute(
                """INSERT INTO places(place_type, key_id, code, slug, name, hotel_count, city_count, img, is_dirty)
                   VALUES('country',?,?,?,?,?,?,?,0)""",
                (d["code"], d["code"], d.get("slug"), d.get("name"), d.get("hotel_count"), d.get("city_count"), d.get("img")),
            )
        for r in src.execute("SELECT * FROM countries_hold"):
            d = dict(r)
            dst.execute(
                """INSERT INTO places(place_type, key_id, code, slug, name, hotel_count, city_count, img, held_at, is_dirty)
                   VALUES('country_hold',?,?,?,?,?,?,?,?,0)""",
                (d["code"], d["code"], d.get("slug"), d.get("name"), d.get("hotel_count"), d.get("city_count"), d.get("img"), d.get("held_at")),
            )

        # 4. Import aliases
        for r in src.execute("SELECT old, new FROM hotel_alias"):
            dst.execute("INSERT INTO aliases(kind, old, new) VALUES('hotel',?,?)", (r[0], r[1]))
        for r in src.execute("SELECT old, new FROM city_alias"):
            dst.execute("INSERT INTO aliases(kind, old, new) VALUES('city',?,?)", (r[0], r[1]))

        # 5. Import i18n & i18n_src
        for r in src.execute("SELECT lang, json FROM i18n"):
            dst.execute("INSERT INTO i18n_store(tbl, k, json) VALUES('i18n',?,?)", (r[0], r[1]))
        for r in src.execute("SELECT k, json FROM i18n_src"):
            dst.execute("INSERT INTO i18n_store(tbl, k, json) VALUES('i18n_src',?,?)", (r[0], r[1]))

        # 6. Import decisions overrides (G3) & c_covers audited photos (3,274)
        dec_count = _import_decisions_from_files(
            dst, slug_to_id, id_set, now,
            decisions_seed_path=decisions_seed_path,
            claude_keep_path=claude_keep_path,
        )
        cov_count = _import_cover_progress(dst, slug_to_id, now, cover_progress_path)

        total_hotels = len(live_rows) + len(hold_rows)
        summary = {
            "manifest_ok": True,
            "byte_mode": ver["byte_mode"],
            "live_hotels": len(live_rows),
            "hold_hotels": len(hold_rows),
            "total_hotels": total_hotels,
            "decisions_imported": dec_count,
            "covers_imported": cov_count,
        }
        dst.execute(
            """INSERT INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (f"import-{started}", "stage4_import", started, _now_iso(), total_hotels, total_hotels, "done", json.dumps(summary)),
        )
        dst.commit()
        return summary
    finally:
        src.close()
        dst.close()


# written in the "state" field by the audit, but they say nothing about publishing: they must not lock a hotel
NOT_A_STATE_LOCK = ("strip_images", "clear_website", "set_city", "set_cc")


def _has_human_decision(conn: sqlite3.Connection, hotel_id: str, field: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT decision, reason, actor, decided_at, COALESCE(liftable, 0) AS liftable FROM decisions WHERE hotel_id=? AND field=?",
        (hotel_id, field),
    ).fetchone()


def apply_human_decisions(
    master_path: str,
    decisions_list: list[dict[str, Any]],
    *,
    source_file: str = "manual",
) -> dict[str, int]:
    """Write human/strong-model final overrides into `decisions` and update hotel state/checks (G3, G16)."""
    conn = connect_master(master_path)
    now = _now_iso()
    applied = 0
    skipped = 0
    liftable_true = 0
    liftable_false = 0
    try:
        for d in decisions_list:
            hid = str(d.get("hotel_id") or d.get("id") or "")
            if not hid and d.get("slug"):
                row = conn.execute("SELECT id FROM hotels WHERE slug=?", (str(d["slug"]),)).fetchone()
                hid = str(row["id"]) if row else ""
            if not hid:
                skipped += 1
                continue
            field = str(d.get("field") or "state")
            dec = str(d.get("decision") or "").strip().lower()
            reason = str(d.get("reason") or "")[:500]
            actor = str(d.get("actor") or "emre")
            dec_at = str(d.get("decided_at") or now)
            liftable_val = 1 if d.get("liftable") is True else 0
            if liftable_val:
                liftable_true += 1
            else:
                liftable_false += 1
            conn.execute(
                """INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at, source_file, liftable)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(hotel_id, field) DO UPDATE SET
                     decision=excluded.decision, reason=excluded.reason,
                     actor=excluded.actor, decided_at=excluded.decided_at,
                     source_file=excluded.source_file, liftable=excluded.liftable""",
                (hid, field, dec, reason, actor, dec_at, source_file, liftable_val),
            )
            exists = conn.execute("SELECT state FROM hotels WHERE id=?", (hid,)).fetchone()
            if exists and field in ("state", "evidence") and dec in VALID_STATES:
                if dec == "hold":
                    conn.execute(
                        "UPDATE hotels SET state='hold', hold_reason=?, held_at=?, dirty_mask=dirty_mask|1, updated_at=? WHERE id=?",
                        (reason or "human_decision", dec_at[:10], now, hid),
                    )
                elif dec == "published":
                    conn.execute(
                        "UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL, dirty_mask=dirty_mask|1, updated_at=? WHERE id=?",
                        (now, hid),
                    )
                else:
                    conn.execute(
                        "UPDATE hotels SET state=?, dirty_mask=dirty_mask|1, updated_at=? WHERE id=?",
                        (dec, now, hid),
                    )
                chk_st = "ok" if dec == "published" else ("hide" if dec in ("hold", "rejected") else "review")
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'evidence', ?, 'decision_override', ?, ?)""",
                    (hid, chk_st, f"{actor}:{dec}", now),
                )
            applied += 1
        sync_derived_checks(conn, now=now)
        conn.commit()
        return {
            "applied": applied,
            "skipped": skipped,
            "liftable_true": liftable_true,
            "liftable_false": liftable_false,
        }
    finally:
        conn.close()


def merge_packets_zst(base_zst: str, updates_zst: str, out_zst: str) -> dict[str, int]:
    """Merge retry packet records into existing stage5_packets.jsonl.zst (replacing only updated IDs)."""
    import io
    import zstandard

    updates: dict[str, str] = {}
    dctx = zstandard.ZstdDecompressor()
    with open(updates_zst, "rb") as f, dctx.stream_reader(f, read_across_frames=True) as r:
        for line in io.TextIOWrapper(r, encoding="utf-8"):
            if not line.strip():
                continue
            obj = json.loads(line)
            oid = str(obj.get("id") or obj.get("site_key") or "")
            if oid:
                updates[oid] = line.rstrip("\n")

    os.makedirs(os.path.dirname(os.path.abspath(out_zst)), exist_ok=True)
    kept = 0
    replaced = 0
    seen_upd: set[str] = set()
    cctx = zstandard.ZstdCompressor(level=6)
    with open(out_zst, "wb") as fout, cctx.stream_writer(fout) as zw:
        tw = io.TextIOWrapper(zw, encoding="utf-8")
        if base_zst and os.path.exists(base_zst):
            with open(base_zst, "rb") as fb, dctx.stream_reader(fb, read_across_frames=True) as rb:
                for line in io.TextIOWrapper(rb, encoding="utf-8"):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    oid = str(obj.get("id") or obj.get("site_key") or "")
                    if oid in updates:
                        tw.write(updates[oid] + "\n")
                        seen_upd.add(oid)
                        replaced += 1
                    else:
                        tw.write(line.rstrip("\n") + "\n")
                        kept += 1
        appended = 0
        for oid, uline in updates.items():
            if oid not in seen_upd:
                tw.write(uline + "\n")
                appended += 1
        tw.flush()
        tw.detach()
    return {"kept": kept, "replaced": replaced, "appended": appended, "total": kept + replaced + appended}


def merge_scan_results(
    master_path: str,
    scan_records: list[dict[str, Any]],
    *,
    pack_file: str = "",
    run_id: str = "",
    mode: str = "full",
) -> dict[str, int]:
    """Single-writer merge of scan shard site/page metadata into master.sqlite (A12/A13/A14)."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    today = now[:10]
    tomorrow = (datetime.date.fromisoformat(today) + datetime.timedelta(days=1)).isoformat()
    sites_up = 0
    pages_up = 0
    recovered_to_pending = 0
    spa_pages_total = 0
    bumped_domains: set[str] = set()
    try:
        for idx, rec in enumerate(scan_records):
            hid = str(rec.get("site_key") or rec.get("id") or "")
            dom = _norm_domain(rec.get("final_url") or rec.get("website") or "")
            web_dom = _norm_domain(rec.get("website") or "")
            st = str(rec.get("status") or "unknown")
            furl = str(rec.get("final_url") or "")
            pread = int(rec.get("pages_read") or 0)
            spa_pages_total += int(rec.get("spa_pages") or 0)
            for target_dom in {d for d in (dom, web_dom) if d}:
                cur_s = conn.execute("SELECT attempts FROM sites WHERE domain=?", (target_dom,)).fetchone()
                if target_dom in bumped_domains:
                    new_att = int(cur_s["attempts"] or 1) if cur_s else 1
                else:
                    new_att = (int(cur_s["attempts"] or 0) + 1) if cur_s else 1
                    bumped_domains.add(target_dom)
                nxt = tomorrow if (st in ("temporary", "partial") and new_att < 3) else None
                conn.execute(
                    """INSERT INTO sites(domain, last_read, status, attempts, next_try_at, final_url, pages_read)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(domain) DO UPDATE SET
                         last_read=excluded.last_read, status=excluded.status,
                         attempts=excluded.attempts, next_try_at=excluded.next_try_at,
                         final_url=excluded.final_url, pages_read=excluded.pages_read""",
                    (target_dom, today, st, new_att, nxt, furl, pread),
                )
                sites_up += 1
            for pg in rec.get("pages_meta") or []:
                u = str(pg.get("url") or "")
                if not u:
                    continue
                conn.execute(
                    """INSERT INTO pages(site_domain, url, final_url, lang, heading_chain, text_sha256,
                                         pack_file, pack_line, read_at, truncated, http_status, outcome)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET
                         final_url=excluded.final_url, lang=excluded.lang,
                         heading_chain=excluded.heading_chain, text_sha256=excluded.text_sha256,
                         pack_file=excluded.pack_file, pack_line=excluded.pack_line,
                         read_at=excluded.read_at, truncated=excluded.truncated,
                         http_status=excluded.http_status, outcome=excluded.outcome""",
                    (
                        dom or _norm_domain(u), u, str(pg.get("final_url") or u), str(pg.get("lang") or ""),
                        str(pg.get("heading_chain") or ""), str(pg.get("text_sha256") or ""),
                        pack_file, idx, today, 1 if pg.get("truncated") else 0,
                        pg.get("http_status"), str(pg.get("outcome") or ""),
                    ),
                )
                pages_up += 1
            # Mark blocked sites on website check when blocked/robots_disallow
            if hid and st in ("blocked", "robots_disallow"):
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'website', 'blocked', 'scan', ?, ?)""",
                    (hid, st, now),
                )
            elif hid and st in ("read_ok", "no_gf", "partial"):
                wrow = conn.execute("SELECT status FROM checks WHERE hotel_id=? AND field='website'", (hid,)).fetchone()
                if wrow and str(wrow["status"]) == "blocked":
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'website', 'ok', 'scan_retry', ?, ?)""",
                        (hid, st, now),
                    )
            # In retry mode, restore non-G3-locked live hotels dropped due to technical/fetch/A13/B28-B29 reasons -> pending
            if mode == "retry" and hid:
                hrow = conn.execute("SELECT state, baseline_state FROM hotels WHERE id=?", (hid,)).fetchone()
                if hrow and str(hrow["baseline_state"] or "") == "published":
                    lock_s = _has_human_decision(conn, hid, "state")
                    lock_e = _has_human_decision(conn, hid, "evidence")
                    hard_locked = (
                        (lock_s and int(lock_s["liftable"] or 0) == 0 and str(lock_s["decision"] or "").lower() in ("hold", "rejected"))
                        or (lock_e and int(lock_e["liftable"] or 0) == 0 and str(lock_e["decision"] or "").lower() in ("hold", "rejected"))
                    )
                    if not hard_locked:
                        ev_row = conn.execute(
                            "SELECT decision, decision_by, reject_codes_json FROM evidence WHERE hotel_id=? AND is_current=1",
                            (hid,),
                        ).fetchone()
                        chk_row = conn.execute("SELECT status FROM checks WHERE hotel_id=? AND field='evidence'", (hid,)).fetchone()
                        chk_st = str(chk_row["status"] or "") if chk_row else ""
                        dec_by = str(ev_row["decision_by"] or "") if ev_row else ""
                        rc_list = _safe_json_loads(ev_row["reject_codes_json"], []) if ev_row else []
                        rc_set = {str(x) for x in rc_list} if isinstance(rc_list, list) else set()
                        elig_b28_b29 = bool(rc_set) and rc_set <= {"nearby_distance", "guest_review", "blog_or_event_url", "tiny_quote"}
                        if chk_st in ("retry", "pending") or dec_by in ("fetch_status", "fetch_status_retry", "no_evidence") or elig_b28_b29:
                            conn.execute(
                                """UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL,
                                          dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                                (DIRTY_CORE, now, hid),
                            )
                            conn.execute(
                                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                                   VALUES(?, 'evidence', 'pending', 'scan_retry', ?, NULL)""",
                                (hid, f"mode=retry;st={st}"[:100]),
                            )
                            recovered_to_pending += 1
        summary = {
            "sites": sites_up,
            "pages": pages_up,
            "recovered_to_pending": recovered_to_pending,
            "spa_pages_total": spa_pages_total,
            "mode": mode,
        }
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, ?, ?, ?, ?, ?, 'done', ?)""",
                (run_id, "scan_retry" if mode == "retry" else "scan_merge", started, _now_iso(), len(scan_records), len(scan_records), json.dumps(summary)),
            )
        conn.commit()
        return {
            "sites_updated": sites_up,
            "pages_updated": pages_up,
            "recovered_to_pending": recovered_to_pending,
            "spa_pages_total": spa_pages_total,
        }
    finally:
        conn.close()


def merge_judge_results(
    master_path: str,
    judge_records: list[dict[str, Any]],
    *,
    run_id: str = "",
) -> dict[str, int]:
    """Single-writer merge of gfcore.judge decisions respecting G3 (decisions override) and F1 (quote_sha256)."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    tomorrow = (datetime.date.fromisoformat(now[:10]) + datetime.timedelta(days=1)).isoformat()
    updated = 0
    overridden = 0
    stale_tr = 0
    retried = 0
    live_processed = 0
    live_dropped = 0
    try:
        for rec in judge_records:
            hid = str(rec.get("id") or "")
            if "::" in hid:
                hid = hid.split("::", 1)[1]
            hrow = conn.execute(
                "SELECT id, state, baseline_state, website, quote_sha256, raw_quote_sha256 FROM hotels WHERE id=?", (hid,)
            ).fetchone()
            if not hrow:
                continue
            is_base_live = str(hrow["baseline_state"] or "") == "published"
            if is_base_live:
                live_processed += 1
            dec = str(rec.get("decision") or "review").lower()
            is_retry = dec == "retry"
            if not is_retry and dec not in VALID_STATES:
                dec = "review"
            new_q = str(rec.get("quote") or "")
            new_qsha = quote_sha256(new_q) if new_q else str(hrow["quote_sha256"] or "")
            ev_url = str(rec.get("evidence_url") or "")
            cc = str(rec.get("cc") or "")
            wq = str(rec.get("warning_quote") or "")
            scope_list = rec.get("scope") or []
            scope_json = json.dumps(scope_list, ensure_ascii=False) if isinstance(scope_list, list) else str(scope_list)
            checked = str(rec.get("checked") or now[:10])
            by = str(rec.get("by") or "")
            flags_list = rec.get("flags") or []
            flags_json = json.dumps(flags_list)
            codes_json = json.dumps(rec.get("reject_codes") or [])
            p_res = rec.get("primary") or {}
            ev_type = str(p_res.get("evidence_type") or "") if isinstance(p_res, dict) else ""

            # Archive prior current evidence and insert new row
            conn.execute("UPDATE evidence SET is_current=0 WHERE hotel_id=? AND is_current=1", (hid,))
            conn.execute(
                """INSERT INTO evidence(
                    hotel_id, page_url, quote, quote_sha256, ev_type, page_kind, provider,
                    commitment, location_match, scope_json, cc, warning_quote, decision,
                    rule_flags_json, reject_codes_json, decision_by, primary_model, second_model,
                    checked_at, is_current
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (
                    hid, ev_url, new_q, new_qsha, ev_type, str(rec.get("page_kind") or ""),
                    str(rec.get("provider") or ""), str(rec.get("commitment") or ""),
                    str(rec.get("location_match") or ""), scope_json, cc, wq, dec,
                    flags_json, codes_json, by, str(rec.get("primary_model") or ""),
                    str(rec.get("second_model") or ""), checked,
                ),
            )

            # G3 + G16: Check human decision lock on state/evidence BEFORE mutating hotels.state
            human_state = _has_human_decision(conn, hid, "state")
            human_ev = _has_human_decision(conn, hid, "evidence")
            if human_state and str(human_state["decision"] or "").lower() in NOT_A_STATE_LOCK:
                human_state = None
            lock_row = human_state or human_ev
            locked_block = False
            lift_allowed = False
            if human_state:
                hs_dec = str(human_state["decision"] or "").lower()
                hs_lift = int(human_state["liftable"] or 0)
                if hs_lift == 0:
                    locked_block = True
                elif hs_dec == "hold":
                    lift_allowed = True
                else:
                    locked_block = True
            elif human_ev:
                he_dec = str(human_ev["decision"] or "").lower()
                he_lift = int(human_ev["liftable"] or 0)
                if he_dec in ("hold", "rejected"):
                    if he_lift == 0:
                        locked_block = True
                    elif he_dec == "hold":
                        lift_allowed = True
                    else:
                        locked_block = True
                elif he_dec == "published" and dec in ("rejected", "review", "hold"):
                    if he_lift == 0:
                        locked_block = True

            if lift_allowed:
                from gfcore.rules import _domain_of, _reg_domain

                ev_reg = _reg_domain(_domain_of(ev_url))
                web_reg = _reg_domain(_domain_of(str(hrow["website"] or "")))
                own_site_ok = bool(ev_reg) and bool(web_reg) and (ev_reg == web_reg)
                can_lift = (
                    dec == "published"
                    and bool(new_q.strip())
                    and not bool(rec.get("used_prior_blocked"))
                    and "external_domain" not in (flags_list if isinstance(flags_list, list) else [])
                    and own_site_ok
                )
                if not can_lift:
                    locked_block = True

            if locked_block and lock_row is not None:
                overridden += 1
                lr_dec = str(lock_row["decision"] or "").lower()
                chk_st = "ok" if lr_dec == "published" else ("hide" if lr_dec in ("hold", "rejected") else "review")
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'evidence', ?, 'g3_locked', ?, ?)""",
                    (hid, chk_st, f"judge={dec};locked={lr_dec}", now),
                )
            elif is_retry:
                # A12: temporary/partial on live hotels is NOT a final decision; keep published & retry next day.
                retried += 1
                if is_base_live and str(hrow["state"] or "") != "published":
                    conn.execute(
                        """UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL,
                                  dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                        (DIRTY_CORE, now, hid),
                    )
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'evidence', 'retry', 'a12_retry', ?, ?)""",
                    (hid, ",".join(rec.get("reject_codes") or [])[:200], now),
                )
                wdom = _norm_domain(str(hrow["website"] or ""))
                if wdom:
                    conn.execute(
                        """UPDATE sites SET next_try_at=? WHERE domain=?""",
                        (tomorrow, wdom),
                    )
            else:
                if is_base_live and dec != "published":
                    live_dropped += 1
                # The sentence shown now decides, not the first imported one: a hotel may return to its original sentence.
                old_qsha = str(hrow["quote_sha256"] or hrow["raw_quote_sha256"] or "")
                q_changed = bool(new_q and new_qsha and new_qsha != old_qsha)
                clear_hold = bool(lift_allowed and dec == "published")
                if q_changed:
                    # F1: quote changed -> clear cached raw translations and mark translations pending!
                    if clear_hold:
                        conn.execute(
                            """UPDATE hotels SET state=?, quote=?, quote_sha256=?, evidence_url=?, cc=?,
                                      scope=?, checked=?, hold_reason=NULL, held_at=NULL,
                                      raw_qt_json=NULL, raw_tc_json=NULL,
                                      dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                            (dec, new_q, new_qsha, ev_url, cc, scope_json, checked, DIRTY_CORE | DIRTY_QT | DIRTY_TC, now, hid),
                        )
                    else:
                        conn.execute(
                            """UPDATE hotels SET state=?, quote=?, quote_sha256=?, evidence_url=?, cc=?,
                                      scope=?, checked=?, raw_qt_json=NULL, raw_tc_json=NULL,
                                      dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                            (dec, new_q, new_qsha, ev_url, cc, scope_json, checked, DIRTY_CORE | DIRTY_QT | DIRTY_TC, now, hid),
                        )
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'translations', 'pending', 'f1_quote_changed', 'quote_sha256 changed', ?)""",
                        (hid, now),
                    )
                    stale_tr += 1
                else:
                    if clear_hold:
                        conn.execute(
                            """UPDATE hotels SET state=?, checked=?, hold_reason=NULL, held_at=NULL,
                                      dirty_mask=dirty_mask|1, updated_at=? WHERE id=?""",
                            (dec, checked, now, hid),
                        )
                    else:
                        hold_rsn = ",".join(rec.get("reject_codes") or []) if dec in ("hold", "rejected") else None
                        held_at = now[:10] if dec in ("hold", "rejected") else None
                        conn.execute(
                            """UPDATE hotels SET state=?, checked=?, hold_reason=COALESCE(?, hold_reason),
                                      held_at=COALESCE(?, held_at), dirty_mask=dirty_mask|1, updated_at=? WHERE id=?""",
                            (dec, checked, hold_rsn, held_at, now, hid),
                        )
                if rec.get("drop_website"):
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'website', 'hide', 'b7_d3', 'drop_website', ?)""",
                        (hid, now),
                    )
                ev_chk = "ok" if dec == "published" else ("review" if dec == "review" else "hide")
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'evidence', ?, ?, ?, ?)""",
                    (hid, ev_chk, by or "judge", ",".join(rec.get("reject_codes") or [])[:200], now),
                )
                # Populate lodging check from judge verdict
                if isinstance(p_res, dict) and p_res.get("is_lodging"):
                    l_st = "ok" if p_res["is_lodging"] == "yes" else ("hide" if p_res["is_lodging"] == "no" else "review")
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'lodging', ?, 'judge', ?, ?)""",
                        (hid, l_st, str(p_res["is_lodging"]), now),
                    )
                if isinstance(p_res, dict) and p_res.get("is_this_hotel"):
                    i_st = "ok" if p_res["is_this_hotel"] == "yes" else ("hide" if p_res["is_this_hotel"] == "no" else "review")
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'identity', ?, 'judge', ?, ?)""",
                        (hid, i_st, str(p_res["is_this_hotel"]), now),
                    )
                # B25 gate override on identity check
                if any(str(c).startswith("b25_") for c in (rec.get("reject_codes") or [])):
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'identity', 'review', 'b25', ?, ?)""",
                        (hid, ",".join(c for c in rec.get("reject_codes") or [] if str(c).startswith("b25_"))[:200], now),
                    )
            updated += 1

        sync_derived_checks(conn, now=now)
        drop_pct = round(100.0 * live_dropped / live_processed, 2) if live_processed else 0.0
        summary = {
            "updated": updated,
            "g3_locked": overridden,
            "f1_stale_tr": stale_tr,
            "a12_retried": retried,
            "live_processed": live_processed,
            "live_dropped": live_dropped,
            "live_drop_rate_pct": drop_pct,
        }
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'judge_merge', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(judge_records), updated, json.dumps(summary)),
            )
        conn.commit()
        return summary
    finally:
        conn.close()


def sync_derived_checks(conn: sqlite3.Connection, *, now: str = "") -> dict[str, int]:
    """Resolve lodging/identity checks left pending after non-LLM or g3_locked evidence decisions."""
    ts = now or _now_iso()
    rows = conn.execute(
        """SELECT h.id, e.decision_by, e.reject_codes_json,
                  cl.status AS lodging_st, ci.status AS identity_st
           FROM hotels h
           JOIN checks ce ON ce.hotel_id = h.id AND ce.field = 'evidence' AND ce.status NOT IN ('pending', 'retry')
           LEFT JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
           LEFT JOIN checks cl ON cl.hotel_id = h.id AND cl.field = 'lodging'
           LEFT JOIN checks ci ON ci.hotel_id = h.id AND ci.field = 'identity'
           WHERE COALESCE(cl.status, 'pending') = 'pending' OR COALESCE(ci.status, 'pending') = 'pending'"""
    ).fetchall()
    lodg_up = 0
    ident_up = 0
    for r in rows:
        hid = str(r["id"])
        by = str(r["decision_by"] or "")
        codes = _safe_json_loads(r["reject_codes_json"], [])
        if not isinstance(codes, list):
            codes = []
        code_set = {str(c) for c in codes}
        if (r["lodging_st"] or "pending") == "pending":
            if "non_lodging" in code_set:
                lst = "hide"
            elif by == "fetch_status":
                lst = "blocked"
            else:
                lst = "ok"
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'lodging', ?, 'sync_derived', ?, ?)""",
                (hid, lst, by or "derived", ts),
            )
            lodg_up += 1
        if (r["identity_st"] or "pending") == "pending":
            if any(c.startswith("b25_") for c in code_set) or "assoc_mismatch" in code_set:
                ist = "review"
            elif by == "fetch_status":
                ist = "blocked"
            else:
                ist = "ok"
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'identity', ?, 'sync_derived', ?, ?)""",
                (hid, ist, by or "derived", ts),
            )
            ident_up += 1
    return {"lodging_updated": lodg_up, "identity_updated": ident_up}


def restore_f4_quotes(
    master_path: str,
    seed_sqlite_path: str,
    packets_zst_path: str,
    *,
    run_id: str = "",
) -> dict[str, int]:
    """F4: Restore changed quotes & cached translations from seed D1 when seed quote is still verbatim in non-review packets."""
    import io
    import zstandard
    from gfcore.extract import EvidencePacket
    from gfcore.rules import should_preserve_prior_quote

    started = _now_iso()
    now = started
    seed_conn = sqlite3.connect(seed_sqlite_path)
    seed_conn.row_factory = sqlite3.Row
    try:
        seed_map = {
            str(r["id"]): {
                "quote": str(r["quote"] or ""),
                "qt": r["qt"],
                "tc": r["tc"],
                "evidence_url": str(r["evidence_url"] or ""),
            }
            for r in seed_conn.execute("SELECT id, quote, qt, tc, evidence_url FROM hotels")
        }
    finally:
        seed_conn.close()

    conn = connect_master(master_path)
    restored = 0
    skipped = 0
    tr_ok = 0
    try:
        rows = conn.execute(
            """SELECT id, quote, quote_sha256, raw_quote_sha256, raw_qt_json, raw_tc_json, evidence_url, dirty_mask
               FROM hotels
               WHERE baseline_state='published' AND state='published'"""
        ).fetchall()
        cands: list[tuple[sqlite3.Row, dict[str, Any], str]] = []
        for r in rows:
            hid = str(r["id"])
            sd = seed_map.get(hid)
            if not sd or not sd["quote"].strip():
                continue
            seed_qsha = quote_sha256(sd["quote"])
            cur_qsha = str(r["quote_sha256"] or "")
            raw_qt_missing = (r["raw_qt_json"] is None or str(r["raw_qt_json"] or "") in ("", "null", "{}")) and bool(sd["qt"])
            if cur_qsha != seed_qsha or raw_qt_missing:
                cands.append((r, sd, seed_qsha))

        cand_ids = {str(r["id"]) for r, _, _ in cands}
        pkts_by_id: dict[str, list[EvidencePacket]] = {}
        if cand_ids and packets_zst_path and os.path.exists(packets_zst_path):
            dctx = zstandard.ZstdDecompressor()
            with open(packets_zst_path, "rb") as f, dctx.stream_reader(f, read_across_frames=True) as rdr:
                for line in io.TextIOWrapper(rdr, encoding="utf-8"):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    oid = str(obj.get("id") or obj.get("site_key") or "")
                    if oid in cand_ids:
                        pkts_by_id[oid] = [
                            p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p)
                            for p in (obj.get("packets") or [])
                        ]

        for r, sd, seed_qsha in cands:
            hid = str(r["id"])
            seed_q = sd["quote"].strip()
            pkts = pkts_by_id.get(hid) or []
            if not should_preserve_prior_quote(seed_q, pkts):
                skipped += 1
                continue
            new_mask = (int(r["dirty_mask"] or 0) & ~(DIRTY_QT | DIRTY_TC)) | DIRTY_CORE
            ev_url = sd["evidence_url"] or str(r["evidence_url"] or "")
            conn.execute(
                """UPDATE hotels SET quote=?, quote_sha256=?, raw_quote_sha256=?,
                          raw_qt_json=?, raw_tc_json=?, evidence_url=?,
                          dirty_mask=?, updated_at=? WHERE id=?""",
                (seed_q, seed_qsha, seed_qsha, sd["qt"], sd["tc"], ev_url, new_mask, now, hid),
            )
            conn.execute(
                """UPDATE evidence SET quote=?, quote_sha256=? WHERE hotel_id=? AND is_current=1""",
                (seed_q, seed_qsha, hid),
            )
            qt_obj = _safe_json_loads(sd["qt"], {}) if sd["qt"] else {}
            if isinstance(qt_obj, dict):
                for lang, txt in qt_obj.items():
                    if isinstance(txt, str) and txt:
                        conn.execute(
                            """INSERT OR IGNORE INTO translations(quote_sha256, lang, text, kind, updated_at)
                               VALUES(?,?,?, 'qt', ?)""",
                            (seed_qsha, str(lang), txt, now),
                        )
            tc_obj = _safe_json_loads(sd["tc"], {}) if sd["tc"] else {}
            if isinstance(tc_obj, dict):
                for lang, txt in tc_obj.items():
                    if isinstance(txt, str) and txt:
                        conn.execute(
                            """INSERT OR IGNORE INTO translations(quote_sha256, lang, text, kind, updated_at)
                               VALUES(?,?,?, 'tc', ?)""",
                            (seed_qsha, str(lang), txt, now),
                        )
            qt_langs = {
                str(lr[0]).lower()
                for lr in conn.execute(
                    "SELECT DISTINCT lang FROM translations WHERE quote_sha256=? AND kind='qt'", (seed_qsha,)
                )
            }
            if all(tl in qt_langs for tl in TARGET_LANGS):
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'translations', 'ok', 'f4_restore', ?, ?)""",
                    (hid, f"langs={len(qt_langs)}", now),
                )
                tr_ok += 1
            restored += 1

        summary = {
            "checked_candidates": len(cands),
            "restored": restored,
            "skipped_not_verbatim_or_invalid": skipped,
            "translations_marked_ok": tr_ok,
        }
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'f4_restore', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(cands), restored, json.dumps(summary)),
            )
        conn.commit()
        return summary
    finally:
        conn.close()


def export_scan_shards(
    master_path: str,
    out_dir: str,
    *,
    shards: int = 20,
    mode: str = "full",
    due_only: bool = False,
    include_a13: bool = False,
    include_b28_b29: bool = False,
    force_retry: bool = False,
    today_override: str = "",
) -> dict[str, Any]:
    """Export hotels into JSONL scan shards (full, targeted retry, or A16 due_only scheduled retry)."""
    os.makedirs(out_dir, exist_ok=True)
    today = (today_override or _now_iso())[:10]
    reasons_cnt: dict[str, int] = {
        "a16_due_retry": 0,
        "a12_retry": 0,
        "a12_fetch_status": 0,
        "a13_no_evidence": 0,
        "b28_b29": 0,
    }
    conn = connect_master(master_path)
    try:
        if mode == "full":
            rows = conn.execute(
                """SELECT id, slug, name, city, country_code, website, badge, raw_assoc_json,
                          evidence_url, quote, checked, baseline_state
                   FROM hotels ORDER BY id"""
            ).fetchall()
        else:
            sites_map = {
                str(sr["domain"]): (int(sr["attempts"] or 0), str(sr["next_try_at"] or ""), str(sr["status"] or ""))
                for sr in conn.execute("SELECT domain, attempts, next_try_at, status FROM sites")
            }
            cand_rows = conn.execute(
                """SELECT h.id, h.slug, h.name, h.city, h.country_code, h.website, h.badge, h.raw_assoc_json,
                          h.evidence_url, h.quote, h.checked, h.baseline_state, h.state,
                          ce.status AS ev_chk, e.decision_by, e.reject_codes_json
                   FROM hotels h
                   LEFT JOIN checks ce ON ce.hotel_id = h.id AND ce.field = 'evidence'
                   LEFT JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
                   WHERE h.baseline_state = 'published' AND COALESCE(TRIM(h.website), '') != ''
                   ORDER BY h.id"""
            ).fetchall()
            hard_locked_ids: set[str] = set()
            for dr in conn.execute(
                """SELECT hotel_id FROM decisions
                   WHERE field IN ('state', 'evidence') AND COALESCE(liftable, 0) = 0
                     AND LOWER(decision) IN ('hold', 'rejected')"""
            ):
                hard_locked_ids.add(str(dr["hotel_id"]))
            b28_codes = {"nearby_distance", "guest_review", "blog_or_event_url", "tiny_quote"}
            rows = []
            for r in cand_rows:
                hid = str(r["id"])
                if hid in hard_locked_ids:
                    continue
                dom = _norm_domain(str(r["website"] or ""))
                att, nxt, sst = sites_map.get(dom, (0, "", ""))
                ev_chk = str(r["ev_chk"] or "")
                dec_by = str(r["decision_by"] or "")
                st = str(r["state"] or "")
                rc_raw = _safe_json_loads(r["reject_codes_json"], [])
                rc_set = {str(x) for x in rc_raw} if isinstance(rc_raw, list) else set()
                take = False
                if due_only:
                    if nxt and nxt <= today and att < 3 and (ev_chk == "retry" or sst in ("temporary", "partial")):
                        take = True
                        reasons_cnt["a16_due_retry"] += 1
                else:
                    if ev_chk == "retry" and (force_retry or not nxt or nxt <= today):
                        take = True
                        reasons_cnt["a12_retry"] += 1
                    elif st in ("hold", "review", "rejected") and dec_by in ("fetch_status", "fetch_status_retry"):
                        take = True
                        reasons_cnt["a12_fetch_status"] += 1
                    elif include_a13 and st in ("hold", "review", "rejected") and (
                        (dec_by == "no_evidence" and sst != "dead") or sst in ("partial", "temporary")
                    ):
                        take = True
                        reasons_cnt["a13_no_evidence"] += 1
                    elif include_b28_b29 and st in ("hold", "review", "rejected") and bool(rc_set) and rc_set <= b28_codes:
                        take = True
                        reasons_cnt["b28_b29"] += 1
                if take:
                    rows.append(r)
    finally:
        conn.close()
    nshards = max(1, int(shards))
    files = [open(os.path.join(out_dir, f"shard_{i:02d}.jsonl"), "w", encoding="utf-8") for i in range(nshards)]
    try:
        for idx, r in enumerate(rows):
            assoc = _safe_json_loads(r["raw_assoc_json"], [])
            obj = {
                "id": str(r["id"]),
                "slug": str(r["slug"] or ""),
                "name": str(r["name"] or ""),
                "city": str(r["city"] or ""),
                "country_code": str(r["country_code"] or ""),
                "website": str(r["website"] or ""),
                "badge": str(r["badge"] or ""),
                "assoc": assoc if isinstance(assoc, list) else [],
                "evidence_url": str(r["evidence_url"] or ""),
                "prior_quote": str(r["quote"] or ""),
                "prior_checked": str(r["checked"] or ""),
                "is_live_hotel": str(r["baseline_state"] or "") == "published",
            }
            files[idx % nshards].write(json.dumps(obj, ensure_ascii=False) + "\n")
    finally:
        for f in files:
            f.close()
    meta_out: dict[str, Any] = {"total": len(rows), "shards": nshards, "mode": mode, "due_only": due_only, "today": today}
    if mode == "retry":
        meta_out["reasons"] = reasons_cnt
    return meta_out


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.master")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import")
    p_imp.add_argument("--master", required=True)
    p_imp.add_argument("--live-sqlite", required=True)
    p_imp.add_argument("--manifest", required=True)
    p_imp.add_argument("--decisions-seed", default="")
    p_imp.add_argument("--claude-keep", default="")
    p_imp.add_argument("--cover-progress", default="")
    p_imp.add_argument("--no-sha256", action="store_true")

    p_dec = sub.add_parser("apply-decisions")
    p_dec.add_argument("--master", required=True)
    p_dec.add_argument("--in", dest="inp", required=True)
    p_dec.add_argument("--source", default="manual")

    p_es = sub.add_parser("export-scan-shards")
    p_es.add_argument("--master", required=True)
    p_es.add_argument("--out-dir", required=True)
    p_es.add_argument("--shards", type=int, default=20)
    p_es.add_argument("--mode", choices=("full", "retry"), default="full")
    p_es.add_argument("--due-only", action="store_true")
    p_es.add_argument("--today", default="")
    p_es.add_argument("--include-a13", action="store_true")
    p_es.add_argument("--include-b28-b29", action="store_true")
    p_es.add_argument("--force-retry", action="store_true")
    p_es.add_argument("--packets-zst", default="")

    p_mp = sub.add_parser("merge-packets")
    p_mp.add_argument("--base-zst", default="")
    p_mp.add_argument("--updates-zst", required=True)
    p_mp.add_argument("--out-zst", required=True)

    p_ms = sub.add_parser("merge-scan")
    p_ms.add_argument("--master", required=True)
    p_ms.add_argument("--in-zst", required=True)
    p_ms.add_argument("--pack-file", default="stage5_packets.jsonl.zst.age")
    p_ms.add_argument("--run-id", default="")
    p_ms.add_argument("--mode", choices=("full", "retry"), default="full")

    p_ej = sub.add_parser("export-judge-input")
    p_ej.add_argument("--master", required=True)
    p_ej.add_argument("--packets-zst", required=True)
    p_ej.add_argument("--out", required=True)

    p_mj = sub.add_parser("merge-judge")
    p_mj.add_argument("--master", required=True)
    p_mj.add_argument("--in", dest="inp", required=True)
    p_mj.add_argument("--run-id", default="")

    p_sc = sub.add_parser("sync-checks")
    p_sc.add_argument("--master", required=True)

    p_f4 = sub.add_parser("restore-f4")
    p_f4.add_argument("--master", required=True)
    p_f4.add_argument("--seed-sqlite", required=True)
    p_f4.add_argument("--packets-zst", required=True)
    p_f4.add_argument("--run-id", default="")

    args = ap.parse_args()
    if args.cmd == "import":
        res = import_live_d1(
            args.master,
            args.live_sqlite,
            args.manifest,
            decisions_seed_path=args.decisions_seed,
            claude_keep_path=args.claude_keep,
            cover_progress_path=args.cover_progress,
            check_sha256=not args.no_sha256,
        )
        print(json.dumps(res), flush=True)
    elif args.cmd == "apply-decisions":
        raw = open(args.inp, encoding="utf-8").read().strip()
        if raw.startswith("["):
            items = json.loads(raw)
        else:
            items = [json.loads(l) for l in raw.splitlines() if l.strip()]
        res = apply_human_decisions(args.master, items, source_file=args.source)
        print(json.dumps(res), flush=True)
    elif args.cmd == "export-scan-shards":
        meta_out = export_scan_shards(
            args.master,
            args.out_dir,
            shards=args.shards,
            mode=args.mode,
            due_only=args.due_only,
            include_a13=args.include_a13,
            include_b28_b29=args.include_b28_b29,
            force_retry=args.force_retry,
            today_override=args.today,
        )
        print(json.dumps(meta_out), flush=True)
    elif args.cmd == "merge-packets":
        res = merge_packets_zst(args.base_zst, args.updates_zst, args.out_zst)
        print(json.dumps(res), flush=True)
    elif args.cmd == "merge-scan":
        import io
        import zstandard

        dctx = zstandard.ZstdDecompressor()
        recs: list[dict[str, Any]] = []
        with open(args.in_zst, "rb") as f, dctx.stream_reader(f, read_across_frames=True) as r:
            for line in io.TextIOWrapper(r, encoding="utf-8"):
                if line.strip():
                    recs.append(json.loads(line))
        res = merge_scan_results(args.master, recs, pack_file=args.pack_file, run_id=args.run_id, mode=args.mode)
        print(json.dumps({"records": len(recs), **res}), flush=True)
    elif args.cmd == "export-judge-input":
        import collections
        import io
        import zstandard
        from gfcore.rules import build_branch_ctx, g15_priority_key

        today = _now_iso()[:10]
        conn = connect_master(args.master)
        try:
            cand_rows = conn.execute(
                """SELECT h.id, h.slug, h.name, h.city, h.city_slug, h.country_code, h.website, h.badge,
                          h.raw_assoc_json, h.evidence_url, h.quote, h.checked, h.baseline_state, h.state,
                          h.assoc_verified, h.assoc_match_json, c.status AS ev_chk
                   FROM hotels h
                   JOIN checks c ON c.hotel_id = h.id AND c.field = 'evidence'
                   WHERE c.status IN ('pending', 'retry')
                   ORDER BY CASE WHEN h.baseline_state='published' THEN 0 ELSE 1 END, h.id"""
            ).fetchall()
            sites_map = {
                str(sr["domain"]): (int(sr["attempts"] or 0), str(sr["next_try_at"] or ""))
                for sr in conn.execute("SELECT domain, attempts, next_try_at FROM sites")
            }
            pending_rows = []
            for r in cand_rows:
                dom = _norm_domain(str(r["website"] or ""))
                _att, nxt = sites_map.get(dom, (0, ""))
                if str(r["ev_chk"]) == "retry" and nxt and nxt > today:
                    continue
                pending_rows.append((r, _att))
            city_counts: dict[tuple[str, str], int] = {}
            for cr in conn.execute(
                """SELECT UPPER(COALESCE(country_code,'')), LOWER(COALESCE(NULLIF(city_slug,''), city, '')), COUNT(*)
                   FROM hotels WHERE baseline_state='published'
                   GROUP BY 1, 2"""
            ):
                if cr[1]:
                    city_counts[(str(cr[0]), str(cr[1]))] = int(cr[2])
            known_cities = load_known_cities(conn)
            id_loc_review_ids = {
                str(rr[0])
                for rr in conn.execute(
                    "SELECT DISTINCT hotel_id FROM checks WHERE field IN ('identity','location') AND status='review'"
                )
            }
        finally:
            conn.close()
        pending_ids = {str(r["id"]) for r, _ in pending_rows}
        pkts_by_id: dict[str, dict[str, Any]] = {}
        if os.path.exists(args.packets_zst):
            dctx = zstandard.ZstdDecompressor()
            with open(args.packets_zst, "rb") as f, dctx.stream_reader(f, read_across_frames=True) as r:
                for line in io.TextIOWrapper(r, encoding="utf-8"):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    oid = str(obj.get("id") or obj.get("site_key") or "")
                    if oid in pending_ids:
                        pkts_by_id[oid] = obj
        items: list[dict[str, Any]] = []
        tier_counts: collections.Counter[str] = collections.Counter()
        for r, site_att in pending_rows:
            hid = str(r["id"])
            p = pkts_by_id.get(hid) or {}
            assoc = _safe_json_loads(r["raw_assoc_json"], [])
            assoc_match = _safe_json_loads(r["assoc_match_json"], None)
            cc_up = str(r["country_code"] or "").strip().upper()
            c_key = (str(r["city_slug"] or "").strip() or str(r["city"] or "").strip()).lower()
            item = {
                "id": hid,
                "slug": str(r["slug"] or ""),
                "cohort": "stage5_existing",
                "name": str(r["name"] or ""),
                "city": str(r["city"] or ""),
                "city_slug": str(r["city_slug"] or ""),
                "country_code": str(r["country_code"] or ""),
                "city_hotel_count": city_counts.get((cc_up, c_key), 0),
                "has_name_city_flag": hid in id_loc_review_ids,
                "website": str(r["website"] or ""),
                "final_url": str(p.get("final_url") or ""),
                "badge": str(r["badge"] or ""),
                "assoc": assoc if isinstance(assoc, list) else [],
                "assoc_verified": bool(int(r["assoc_verified"] or 0)),
                "assoc_match": assoc_match if isinstance(assoc_match, dict) else {},
                "evidence_url": str(r["evidence_url"] or ""),
                "prior_quote": str(r["quote"] or ""),
                "prior_checked": str(r["checked"] or ""),
                "prior_decision": str(r["baseline_state"] or ""),
                "is_live_hotel": str(r["baseline_state"] or "") == "published",
                "site_attempts": site_att,
                "fetch_status": str(p.get("fetch_status") or p.get("status") or ""),
                "packets": p.get("packets") or [],
                "site_addresses": p.get("site_addresses") or [],
                "site_identity": p.get("site_identity") or {},
                "branch_ctx": build_branch_ctx(record_page_urls(p), known_cities),
            }
            items.append(item)
        keyed = [(g15_priority_key(it, city_counts=city_counts), idx, it) for idx, it in enumerate(items)]
        keyed.sort(key=lambda t: (t[0][0], t[0][1], t[1]))
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fo:
            for (tier, _), _, it in keyed:
                tier_counts[f"tier_{tier}"] += 1
                fo.write(json.dumps(it, ensure_ascii=False) + "\n")
        print(
            json.dumps({
                "pending_exported": len(keyed),
                "with_packets_record": len(pkts_by_id),
                "tier_counts": dict(sorted(tier_counts.items())),
            }),
            flush=True,
        )
    elif args.cmd == "merge-judge":
        recs = [json.loads(l) for l in open(args.inp, encoding="utf-8") if l.strip()]
        res = merge_judge_results(args.master, recs, run_id=args.run_id)
        print(json.dumps(res), flush=True)
    elif args.cmd == "sync-checks":
        conn = connect_master(args.master)
        try:
            res = sync_derived_checks(conn)
            conn.commit()
        finally:
            conn.close()
        print(json.dumps(res), flush=True)
    elif args.cmd == "restore-f4":
        res = restore_f4_quotes(
            args.master, args.seed_sqlite, args.packets_zst, run_id=args.run_id
        )
        print(json.dumps(res), flush=True)


if __name__ == "__main__":
    _cli()
