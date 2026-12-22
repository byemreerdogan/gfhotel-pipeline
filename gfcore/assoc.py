"""Stage 5 association badge verification check (B13)."""
from __future__ import annotations

import argparse
import collections
import json

from gfcore.master import _now_iso, connect_master
from gfcore.rules import is_b13_verified_association


def run_assoc_checks(master_path: str, *, run_id: str = "") -> dict[str, int]:
    """Audit badge/assoc metadata against B13 criteria and write numeric run summary."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    try:
        rows = conn.execute(
            "SELECT id, name, city, badge, quote, raw_assoc_json FROM hotels WHERE badge IN ('association','certified','association_member')"
        ).fetchall()
        for r in rows:
            try:
                assoc = json.loads(r["raw_assoc_json"]) if r["raw_assoc_json"] else []
            except Exception:
                assoc = []
            hotel = {
                "name": r["name"] or "",
                "city": r["city"] or "",
                "badge": r["badge"] or "",
                "prior_quote": r["quote"] or "",
                "assoc": assoc,
            }
            ok, reason = is_b13_verified_association(hotel, None)
            counts[reason] += 1
            if reason in ("member_recommendation", "assoc_mismatch"):
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'identity', 'review', 'b13', ?, ?)""",
                    (str(r["id"]), reason, now),
                )
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'enrich_assoc', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(rows), len(rows), json.dumps(dict(counts))),
            )
        conn.commit()
        return {"total_badged": len(rows), **dict(counts)}
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.assoc")
    ap.add_argument("--master", required=True)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    print(json.dumps(run_assoc_checks(args.master, run_id=args.run_id)), flush=True)


if __name__ == "__main__":
    _cli()
