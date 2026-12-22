"""Strictly numeric public-safe status generator for master.sqlite (§5, D9, G12, G13).

Hard invariant: ZERO hotel names, slugs, URLs, quotes, or PII ever appear in status output.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
from typing import Any

from gfcore.master import CHECK_FIELDS

STAGE5_REQUIRED_FIELDS = (
    "evidence",
    "lodging",
    "identity",
    "location",
    "website",
    "links",
    "translations",
)
CHECK_STATUS_COLS = ("ok", "format_ok", "hide", "review", "pending", "blocked")


def build_status_snapshot(master_path: str) -> dict[str, Any]:
    conn = sqlite3.connect(master_path)
    try:
        total_hotels = int(conn.execute("SELECT COUNT(*) FROM hotels").fetchone()[0])
        by_state = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT state, COUNT(*) FROM hotels GROUP BY state ORDER BY state")
        }
        by_baseline = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT baseline_state, COUNT(*) FROM hotels GROUP BY baseline_state ORDER BY baseline_state")
        }
        transitions: dict[str, dict[str, int]] = {}
        for bs, st, n in conn.execute(
            "SELECT baseline_state, state, COUNT(*) FROM hotels GROUP BY baseline_state, state ORDER BY baseline_state, state"
        ):
            transitions.setdefault(str(bs), {})[str(st)] = int(n)

        checks_breakdown: dict[str, dict[str, int]] = {}
        for fld in CHECK_FIELDS:
            checks_breakdown[fld] = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT status, COUNT(*) FROM checks WHERE field=? GROUP BY status ORDER BY status", (fld,)
                )
            }

        site_statuses = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT COALESCE(status,'unknown'), COUNT(*) FROM sites GROUP BY COALESCE(status,'unknown') ORDER BY 1")
        }
        pages_total = int(conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
        decisions_total = int(conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])
        translations_keys = int(conn.execute("SELECT COUNT(DISTINCT quote_sha256) FROM translations").fetchone()[0])
        photos_total = int(conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0])
        links_total = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])

        # Stage 5 completion metrics (Claude 22 Ara 18:45 / G13): photos tracked separately, does NOT block Stage 6
        req_ph = ",".join("?" for _ in STAGE5_REQUIRED_FIELDS)
        stage5_core_pending_hotels = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT hotel_id) FROM checks WHERE status='pending' AND field IN ({req_ph})",
                STAGE5_REQUIRED_FIELDS,
            ).fetchone()[0]
        )
        live_open_reviews = int(
            conn.execute(
                f"""SELECT COUNT(DISTINCT c.hotel_id) FROM checks c
                    JOIN hotels h ON h.id = c.hotel_id
                    WHERE h.baseline_state='published' AND c.status='review' AND c.field IN ({req_ph})""",
                STAGE5_REQUIRED_FIELDS,
            ).fetchone()[0]
        )
        photos_pending_hotels = int(
            conn.execute("SELECT COUNT(*) FROM checks WHERE field='photos' AND status='pending'").fetchone()[0]
        )

        # Adjudications table (G12) may not exist in legacy snapshots
        adjudications: dict[str, int] = {}
        has_adj = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='adjudications'"
        ).fetchone()
        if has_adj:
            adjudications = {
                str(r[0]): int(r[1])
                for r in conn.execute("SELECT bucket, COUNT(*) FROM adjudications GROUP BY bucket ORDER BY bucket")
            }

        recent_runs = [
            {
                "run_id": str(r[0]),
                "job": str(r[1]),
                "started_at": str(r[2]),
                "finished_at": str(r[3] or ""),
                "expected": int(r[4] or 0),
                "processed": int(r[5] or 0),
                "status": str(r[6]),
            }
            for r in conn.execute(
                "SELECT run_id, job, started_at, finished_at, expected, processed, status FROM runs ORDER BY started_at DESC LIMIT 10"
            )
        ]

        pending_any_hotels = int(
            conn.execute("SELECT COUNT(DISTINCT hotel_id) FROM checks WHERE status='pending'").fetchone()[0]
        )
        return {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_hotels": total_hotels,
            "by_state": by_state,
            "by_baseline_state": by_baseline,
            "transitions": transitions,
            "checks": checks_breakdown,
            "pending_any_hotels": pending_any_hotels,
            "fully_checked_hotels": max(0, total_hotels - pending_any_hotels),
            "stage5_core_pending_hotels": stage5_core_pending_hotels,
            "live_open_reviews": live_open_reviews,
            "photos_pending_hotels": photos_pending_hotels,
            "adjudications": adjudications,
            "sites_total": sum(site_statuses.values()),
            "site_statuses": site_statuses,
            "pages_total": pages_total,
            "decisions_total": decisions_total,
            "translation_quote_keys": translations_keys,
            "photos_total": photos_total,
            "links_total": links_total,
            "recent_runs": recent_runs,
        }
    finally:
        conn.close()


def render_status_markdown(snap: dict[str, Any]) -> str:
    lines = [
        "# Master Database Status (Numeric Only)",
        "",
        f"- Updated: `{snap['generated_at']}`",
        f"- Total hotels: **{snap['total_hotels']}** | Fully checked: **{snap['fully_checked_hotels']}** | Any pending: **{snap['pending_any_hotels']}**",
        f"- Stage 5 core pending (excl. photos): **{snap.get('stage5_core_pending_hotels', 0)}** | Live open reviews (excl. photos): **{snap.get('live_open_reviews', 0)}** | Photos pending (separate): **{snap.get('photos_pending_hotels', 0)}**",
        f"- States: `{snap['by_state']}`",
        f"- Sites scanned: **{snap['sites_total']}** (`{snap['site_statuses']}`)",
        f"- Pages: **{snap['pages_total']}** | Decisions locked: **{snap['decisions_total']}** | Photos: **{snap['photos_total']}** | Links: **{snap['links_total']}** | Translation quote keys: **{snap['translation_quote_keys']}**",
    ]
    if snap.get("adjudications"):
        lines.append(f"- Adjudications: `{snap['adjudications']}`")
    lines.extend([
        "",
        "## Checks by Field",
        "| Field | ok | format_ok | hide | review | pending | blocked |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for fld in CHECK_FIELDS:
        b = snap["checks"].get(fld, {})
        lines.append(
            f"| `{fld}` | {b.get('ok', 0)} | {b.get('format_ok', 0)} | {b.get('hide', 0)} | {b.get('review', 0)} | {b.get('pending', 0)} | {b.get('blocked', 0)} |"
        )
    if snap.get("recent_runs"):
        lines.extend(["", "## Recent Runs", "| Run | Job | Expected | Processed | Status |", "|---|---|---:|---:|---|"])
        for rr in snap["recent_runs"]:
            lines.append(f"| `{rr['run_id']}` | `{rr['job']}` | {rr['expected']} | {rr['processed']} | `{rr['status']}` |")
    return "\n".join(lines) + "\n"


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.status")
    ap.add_argument("--master", required=True)
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--out-md", default="")
    args = ap.parse_args()

    snap = build_status_snapshot(args.master)
    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(snap, f, indent=2)
        f.write("\n")
    if args.out_md:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_md)), exist_ok=True)
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(render_status_markdown(snap))
    print(json.dumps({
        "total_hotels": snap["total_hotels"],
        "by_state": snap["by_state"],
        "stage5_core_pending": snap["stage5_core_pending_hotels"],
        "live_open_reviews": snap["live_open_reviews"],
        "photos_pending": snap["photos_pending_hotels"],
    }), flush=True)


if __name__ == "__main__":
    _cli()
