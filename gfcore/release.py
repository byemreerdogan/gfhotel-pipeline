"""Site SQLite builder, strict 0-diff round-trip verifier, and G7 safety gates (§3, §7, C8, G7).

- Never touches `subscribers`, `msg`, `_src`, `assets`, or `i18n` in live swap SQL (§7).
- Untouched rows (`dirty_mask = 0`) reproduce imported D1 values byte-for-byte.
- Safety gate G7 aborts when published hotels drop >5% overall or >20% in any country (>=10 hotels).
- Logs contain numeric counts ONLY (public repo hygiene).
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sqlite3
import sys
from typing import Any

from gfcore.master import (
    SITE_TABLES,
    _compute_table_col_bytes,
    _compute_table_col_bytes_py,
    _safe_json_loads,
    connect_master,
)

EXCLUDED_LIVE_TABLES = frozenset({"subscribers", "msg", "_src", "assets", "i18n", "i18n_src"})
SWAP_TABLES = ("hotels", "hotels_hold", "cities", "cities_hold", "countries", "countries_hold", "hotel_alias", "city_alias")


def _serialize_qt_tc(conn: sqlite3.Connection, qsha: str | None, kind: str) -> str | None:
    if not qsha:
        return None
    rows = conn.execute(
        "SELECT lang, text FROM translations WHERE quote_sha256=? AND kind=? ORDER BY lang",
        (qsha, kind),
    ).fetchall()
    if not rows:
        return None
    return json.dumps({r[0]: r[1] for r in rows}, ensure_ascii=False, separators=(",", ":"))


def _serialize_img(conn: sqlite3.Connection, hotel_id: str, raw_img_json: str | None) -> tuple[str | None, int]:
    rows = conn.execute(
        "SELECT url FROM photos WHERE hotel_id=? AND status!='hide' ORDER BY cover_rank ASC, id ASC",
        (hotel_id,),
    ).fetchall()
    if not rows:
        if raw_img_json:
            return raw_img_json, 1
        return "[]", 0
    return json.dumps([r[0] for r in rows], ensure_ascii=False, separators=(",", ":")), 1


def _serialize_links(conn: sqlite3.Connection, hotel_id: str, raw_links_json: str | None) -> str | None:
    rows = conn.execute(
        "SELECT provider, url FROM links WHERE hotel_id=? AND status!='hide' ORDER BY provider",
        (hotel_id,),
    ).fetchall()
    if not rows:
        return raw_links_json
    return json.dumps({r[0]: r[1] for r in rows}, ensure_ascii=False, separators=(",", ":"))


def _hotel_row_dict(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    dirty = int(d.get("dirty_mask") or 0)
    if dirty == 0:
        img_val = d["raw_img_json"]
        qt_val = d["raw_qt_json"]
        tc_val = d["raw_tc_json"]
        links_val = d["raw_links_json"]
        has_img = d["has_img"]
    else:
        if d["raw_img_json"] is not None:
            img_val, has_img = d["raw_img_json"], d["has_img"]
        else:
            img_val, has_img = _serialize_img(conn, d["id"], d["raw_img_json"])
        qt_val = d["raw_qt_json"] if d["raw_qt_json"] is not None else _serialize_qt_tc(conn, d["quote_sha256"], "qt")
        tc_val = d["raw_tc_json"] if d["raw_tc_json"] is not None else _serialize_qt_tc(conn, d["quote_sha256"], "tc")
        links_val = d["raw_links_json"] if d["raw_links_json"] is not None else _serialize_links(conn, d["id"], d["raw_links_json"])
    return {
        "id": d["id"],
        "slug": d["slug"],
        "name": d["name"],
        "city": d["city"],
        "city_slug": d["city_slug"],
        "admin1": d["admin1"],
        "country_code": d["country_code"],
        "address": d["address"],
        "lat": d["lat"],
        "lon": d["lon"],
        "website": d["website"],
        "badge": d["badge"],
        "scope": d["scope"],
        "cc": d["cc"],
        "certification": d["certification"],
        "quote": d["quote"],
        "evidence_url": d["evidence_url"],
        "assoc": d["raw_assoc_json"],
        "checked": d["checked"],
        "img": img_val,
        "qt": qt_val,
        "has_img": has_img,
        "score": d["score"],
        "rnd": d["rnd"],
        "ctx": d["ctx"],
        "src_url": d["src_url"],
        "etype": d["etype"],
        "tc": tc_val,
        "links": links_val,
        "kapak": d["kapak"],
        "hold_reason": d["hold_reason"],
        "held_at": d["held_at"],
    }


def _check_safety_gates(
    master_conn: sqlite3.Connection,
    baseline_sqlite_path: str,
    *,
    allow_drop: bool = False,
) -> dict[str, Any]:
    """G7: Abort if published hotels drop >5% total or >20% in any country with >=10 baseline hotels."""
    new_by_cc = collections.Counter(
        r[0] for r in master_conn.execute("SELECT country_code FROM hotels WHERE state='published'")
    )
    new_total = sum(new_by_cc.values())

    if baseline_sqlite_path and os.path.exists(baseline_sqlite_path):
        bconn = sqlite3.connect(baseline_sqlite_path)
        try:
            old_by_cc = collections.Counter(r[0] for r in bconn.execute("SELECT country_code FROM hotels"))
        finally:
            bconn.close()
    else:
        old_by_cc = collections.Counter(
            r[0] for r in master_conn.execute("SELECT country_code FROM hotels WHERE baseline_state='published'")
        )
    old_total = sum(old_by_cc.values())

    drop_pct = ((old_total - new_total) / old_total * 100.0) if old_total else 0.0
    country_alerts: list[dict[str, Any]] = []
    for cc, old_n in sorted(old_by_cc.items()):
        if old_n < 10:
            continue
        new_n = new_by_cc.get(cc, 0)
        c_drop = (old_n - new_n) / old_n * 100.0
        if c_drop > 20.0:
            country_alerts.append({"country_code": cc, "old": old_n, "new": new_n, "drop_pct": round(c_drop, 2)})

    passed = (drop_pct <= 5.0) and (not country_alerts)
    res = {
        "ok": passed or allow_drop,
        "passed": passed,
        "allow_drop": allow_drop,
        "old_total": old_total,
        "new_total": new_total,
        "total_drop_pct": round(drop_pct, 2),
        "country_alerts": country_alerts,
    }
    if not passed and not allow_drop:
        raise RuntimeError(f"G7 safety gate failed: {json.dumps(res)}")
    return res


def _write_swap_sql(out_path: str) -> None:
    lines = ["-- Generated __new atomic swap SQL (§7). Excludes subscribers, msg, _src, assets, i18n."]
    for tbl in SWAP_TABLES:
        if tbl in EXCLUDED_LIVE_TABLES:
            continue
        lines.append(f'DROP TABLE IF EXISTS "{tbl}__old";')
        lines.append(f'ALTER TABLE "{tbl}" RENAME TO "{tbl}__old";')
        lines.append(f'ALTER TABLE "{tbl}__new" RENAME TO "{tbl}";')
        lines.append(f'DROP TABLE IF EXISTS "{tbl}__old";')
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def build_site_sqlite(
    master_path: str,
    out_sqlite_path: str,
    *,
    include_i18n: bool = True,
    baseline_sqlite_path: str = "",
    enforce_safety_gates: bool = True,
    allow_drop: bool = False,
    swap_sql_path: str = "",
) -> dict[str, Any]:
    """Rebuild all 10 site tables from master.sqlite into out_sqlite_path."""
    mconn = connect_master(master_path)
    if os.path.exists(out_sqlite_path):
        os.remove(out_sqlite_path)
    os.makedirs(os.path.dirname(os.path.abspath(out_sqlite_path)), exist_ok=True)
    oconn = sqlite3.connect(out_sqlite_path)
    try:
        gate_info = (
            _check_safety_gates(mconn, baseline_sqlite_path, allow_drop=allow_drop)
            if enforce_safety_gates
            else {"ok": True, "skipped": True}
        )

        meta_rows = mconn.execute("SELECT tbl, ddl, col_order_json FROM schema_meta").fetchall()
        meta = {r["tbl"]: (r["ddl"], json.loads(r["col_order_json"])) for r in meta_rows}
        for tbl in SITE_TABLES:
            if tbl not in meta:
                raise RuntimeError(f"schema_meta missing table {tbl}")
            oconn.execute(meta[tbl][0])

        any_hotel_dirty = int(mconn.execute("SELECT COUNT(*) FROM hotels WHERE dirty_mask != 0").fetchone()[0]) > 0

        # hotels (published) & hotels_hold (hold)
        h_cols = meta["hotels"][1]
        hh_cols = meta["hotels_hold"][1]
        h_sql = f'INSERT INTO "hotels"({",".join(f"{chr(34)}{c}{chr(34)}" for c in h_cols)}) VALUES({",".join("?" for _ in h_cols)})'
        hh_sql = f'INSERT INTO "hotels_hold"({",".join(f"{chr(34)}{c}{chr(34)}" for c in hh_cols)}) VALUES({",".join("?" for _ in hh_cols)})'

        pub_count = 0
        hold_count = 0
        city_pub_counts: collections.Counter[str] = collections.Counter()
        city_hold_counts: collections.Counter[str] = collections.Counter()
        cc_pub_cities: dict[str, set[str]] = collections.defaultdict(set)
        cc_pub_counts: collections.Counter[str] = collections.Counter()
        cc_hold_cities: dict[str, set[str]] = collections.defaultdict(set)
        cc_hold_counts: collections.Counter[str] = collections.Counter()
        today_str = datetime.date.today().isoformat()

        for r in mconn.execute("SELECT * FROM hotels ORDER BY id"):
            state = r["state"]
            if state == "published":
                rd = _hotel_row_dict(mconn, r)
                oconn.execute(h_sql, tuple(rd.get(c) for c in h_cols))
                pub_count += 1
                cs = str(rd.get("city_slug") or "")
                cc = str(rd.get("country_code") or "")
                if cs:
                    city_pub_counts[cs] += 1
                    if cc:
                        cc_pub_cities[cc].add(cs)
                if cc:
                    cc_pub_counts[cc] += 1
            elif state == "hold":
                rd = _hotel_row_dict(mconn, r)
                if not rd.get("held_at"):
                    rd["held_at"] = today_str
                if rd.get("hold_reason") is None:
                    rd["hold_reason"] = ""
                oconn.execute(hh_sql, tuple(rd.get(c) for c in hh_cols))
                hold_count += 1
                cs = str(rd.get("city_slug") or "")
                cc = str(rd.get("country_code") or "")
                if cs:
                    city_hold_counts[cs] += 1
                    if cc:
                        cc_hold_cities[cc].add(cs)
                if cc:
                    cc_hold_counts[cc] += 1

        # places: lossless when untouched, dynamically recomputed counts when any hotel changed (C8)
        def _insert_places(tbl: str, place_type: str, row_fn: Any) -> None:
            cols = meta[tbl][1]
            ins = f'INSERT INTO "{tbl}"({",".join(f"{chr(34)}{c}{chr(34)}" for c in cols)}) VALUES({",".join("?" for _ in cols)})'
            for p in mconn.execute("SELECT * FROM places WHERE place_type=? ORDER BY key_id", (place_type,)):
                pd = row_fn(dict(p))
                if pd is not None:
                    oconn.execute(ins, tuple(pd.get(c) for c in cols))

        if not any_hotel_dirty:
            _insert_places("cities", "city", lambda d: d)
            _insert_places("cities_hold", "city_hold", lambda d: d)
            _insert_places("countries", "country", lambda d: d)
            _insert_places("countries_hold", "country_hold", lambda d: d)
        else:
            def _city_live(d: dict[str, Any]) -> dict[str, Any] | None:
                c = city_pub_counts.get(str(d.get("slug") or ""), 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                return d

            def _city_hold(d: dict[str, Any]) -> dict[str, Any] | None:
                c = city_hold_counts.get(str(d.get("slug") or ""), 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                return d

            def _cc_live(d: dict[str, Any]) -> dict[str, Any] | None:
                cc = str(d.get("code") or "")
                c = cc_pub_counts.get(cc, 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                d["city_count"] = len(cc_pub_cities.get(cc, set()))
                return d

            def _cc_hold(d: dict[str, Any]) -> dict[str, Any] | None:
                cc = str(d.get("code") or "")
                c = cc_hold_counts.get(cc, 0)
                if c <= 0:
                    return None
                d["hotel_count"] = c
                d["city_count"] = len(cc_hold_cities.get(cc, set()))
                return d

            _insert_places("cities", "city", _city_live)
            _insert_places("cities_hold", "city_hold", _city_hold)
            _insert_places("countries", "country", _cc_live)
            _insert_places("countries_hold", "country_hold", _cc_hold)

        # aliases
        for r in mconn.execute("SELECT old, new FROM aliases WHERE kind='hotel' ORDER BY old"):
            oconn.execute("INSERT INTO hotel_alias(old, new) VALUES(?,?)", (r[0], r[1]))
        for r in mconn.execute("SELECT old, new FROM aliases WHERE kind='city' ORDER BY old"):
            oconn.execute("INSERT INTO city_alias(old, new) VALUES(?,?)", (r[0], r[1]))

        # i18n
        if include_i18n:
            for r in mconn.execute("SELECT k, json FROM i18n_store WHERE tbl='i18n' ORDER BY k"):
                oconn.execute("INSERT INTO i18n(lang, json) VALUES(?,?)", (r[0], r[1]))
            for r in mconn.execute("SELECT k, json FROM i18n_store WHERE tbl='i18n_src' ORDER BY k"):
                oconn.execute("INSERT INTO i18n_src(k, json) VALUES(?,?)", (r[0], r[1]))

        oconn.commit()
        if swap_sql_path:
            _write_swap_sql(swap_sql_path)

        return {
            "published": pub_count,
            "hold": hold_count,
            "any_hotel_dirty": any_hotel_dirty,
            "safety_gate": gate_info,
        }
    finally:
        mconn.close()
        oconn.close()


def _pk_cols(conn: sqlite3.Connection, table: str) -> list[str]:
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    pks = sorted([r for r in info if r[5] > 0], key=lambda r: r[5])
    if pks:
        return [r[1] for r in pks]
    return [r[1] for r in info]


def diff_site_dbs(expected_sqlite: str, actual_sqlite: str, manifest_path: str = "") -> dict[str, Any]:
    """Compare all 10 site tables row-by-row & column-by-column (strict value + type equality)."""
    econn = sqlite3.connect(expected_sqlite)
    aconn = sqlite3.connect(actual_sqlite)
    total_diffs = 0
    tbl_report: dict[str, Any] = {}
    manifest_ok = True
    try:
        manifest: dict[str, Any] = {}
        if manifest_path and os.path.exists(manifest_path):
            manifest = json.load(open(manifest_path, encoding="utf-8"))

        for tbl in SITE_TABLES:
            ecols = [r[1] for r in econn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            acols = [r[1] for r in aconn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            if ecols != acols:
                tbl_report[tbl] = {"ok": False, "issue": "column_mismatch", "expected_cols": len(ecols), "actual_cols": len(acols)}
                total_diffs += 1
                continue
            pks = _pk_cols(econn, tbl)
            order_by = ", ".join(f'"{c}"' for c in pks)
            erows = econn.execute(f'SELECT * FROM "{tbl}" ORDER BY {order_by}').fetchall()
            arows = aconn.execute(f'SELECT * FROM "{tbl}" ORDER BY {order_by}').fetchall()
            en, an = len(erows), len(arows)
            row_diffs = 0
            col_diff_counts: collections.Counter[str] = collections.Counter()
            if en != an:
                row_diffs += abs(en - an)
            for er, ar in zip(erows, arows):
                if er != ar:
                    row_diffs += 1
                    for i, c in enumerate(ecols):
                        if type(er[i]) is not type(ar[i]) or er[i] != ar[i]:
                            col_diff_counts[c] += 1
                else:
                    # Also ensure strict Python type equality (e.g., 1 vs 1.0)
                    for i, c in enumerate(ecols):
                        if type(er[i]) is not type(ar[i]):
                            row_diffs += 1
                            col_diff_counts[c] += 1
                            break

            cb_ok = True
            float_fmt_note: dict[str, list[int]] = {}
            if manifest:
                col_types = {r[1]: str(r[2] or "").upper() for r in aconn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
                exp_n = (manifest.get("tables") or {}).get(tbl)
                exp_cb = ((manifest.get("column_bytes") or {}).get(tbl) or {}).get("bytes") or {}
                _, act_cb = _compute_table_col_bytes(aconn, tbl)
                cb_diffs = {c: [int(eb), act_cb.get(c)] for c, eb in exp_cb.items() if act_cb.get(c) != int(eb)}
                if cb_diffs:
                    _, act_py = _compute_table_col_bytes_py(aconn, tbl)
                    py_diffs = {c: [int(eb), act_py.get(c)] for c, eb in exp_cb.items() if act_py.get(c) != int(eb)}
                    if not py_diffs:
                        cb_diffs = {}
                    else:
                        non_float = {
                            c: d for c, d in cb_diffs.items()
                            if "REAL" not in col_types.get(c, "") and "FLOAT" not in col_types.get(c, "") and "DOUB" not in col_types.get(c, "")
                        }
                        float_fmt_note = {c: d for c, d in cb_diffs.items() if c not in non_float}
                        # Allow REAL dtoa formatting note ONLY when exact row-by-row DB comparison has 0 diffs
                        cb_diffs = non_float if row_diffs == 0 else cb_diffs
                if (exp_n is not None and an != int(exp_n)) or cb_diffs:
                    cb_ok = False
                    manifest_ok = False

            total_diffs += row_diffs + (0 if cb_ok else 1)
            tbl_report[tbl] = {
                "ok": (row_diffs == 0 and cb_ok),
                "expected_rows": en,
                "actual_rows": an,
                "row_diffs": row_diffs,
                "col_diff_counts": dict(col_diff_counts),
                "manifest_ok": cb_ok,
                "float_fmt_note": float_fmt_note,
            }
    finally:
        econn.close()
        aconn.close()

    return {
        "diff_count": total_diffs,
        "manifest_ok": manifest_ok,
        "ok": (total_diffs == 0 and manifest_ok),
        "tables": tbl_report,
    }


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.release")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("verify")
    p_ver.add_argument("--master", required=True)
    p_ver.add_argument("--against", required=True)
    p_ver.add_argument("--manifest", default="")
    p_ver.add_argument("--out-sqlite", default="/tmp/rebuilt_site.sqlite")
    p_ver.add_argument("--out-report", default="")

    p_bld = sub.add_parser("build")
    p_bld.add_argument("--master", required=True)
    p_bld.add_argument("--out-sqlite", required=True)
    p_bld.add_argument("--baseline", default="")
    p_bld.add_argument("--swap-sql", default="")
    p_bld.add_argument("--allow-drop", action="store_true")
    p_bld.add_argument("--no-i18n", action="store_true")

    args = ap.parse_args()
    if args.cmd == "verify":
        build_info = build_site_sqlite(
            args.master,
            args.out_sqlite,
            include_i18n=True,
            baseline_sqlite_path=args.against,
            enforce_safety_gates=False,
        )
        diff = diff_site_dbs(args.against, args.out_sqlite, manifest_path=args.manifest)
        report = {"build": build_info, **diff}
        if args.out_report:
            os.makedirs(os.path.dirname(os.path.abspath(args.out_report)), exist_ok=True)
            with open(args.out_report, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
                f.write("\n")
        print(json.dumps(report), flush=True)
        if not diff["ok"]:
            sys.exit(1)
    elif args.cmd == "build":
        res = build_site_sqlite(
            args.master,
            args.out_sqlite,
            include_i18n=not args.no_i18n,
            baseline_sqlite_path=args.baseline,
            enforce_safety_gates=True,
            allow_drop=args.allow_drop,
            swap_sql_path=args.swap_sql,
        )
        print(json.dumps(res), flush=True)


if __name__ == "__main__":
    _cli()
