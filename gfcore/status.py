"""Strictly numeric public-safe status generator for master.sqlite (§5, D9, G12, G13, G17).

Hard invariant: ZERO hotel names, slugs, URLs, quotes, dynamic branch suffixes, or PII ever appear in status output.
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import re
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
CHECK_STATUS_COLS = ("ok", "format_ok", "hide", "review", "pending", "blocked", "retry")

_SAFE_REASON_RE = re.compile(r"^[a-z0-9_+:.-]{1,48}$")
_SAFE_TOKEN_RE = re.compile(r"^[a-z0-9_.-]{1,36}$")


def _sanitize_code_token(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if ":" in s:
        s = s.split(":", 1)[0].strip()
    if "=" in s or "/" in s or " " in s:
        s = re.split(r"[=/\s]", s, 1)[0].strip()
    if not s or not _SAFE_TOKEN_RE.match(s):
        return ""
    return s


def sanitize_drop_reason(
    reject_codes_json: str | None,
    hold_reason: str | None = None,
    decision_by: str | None = None,
    check_detail: str | None = None,
) -> str:
    """Return strictly sanitized, non-PII categorical drop reason tag (G17)."""
    tokens: list[str] = []
    if reject_codes_json:
        try:
            parsed = json.loads(reject_codes_json)
            if isinstance(parsed, list):
                for x in parsed:
                    t = _sanitize_code_token(str(x))
                    if t and t not in tokens:
                        tokens.append(t)
        except Exception:
            pass
    if not tokens and hold_reason:
        for part in str(hold_reason).split(","):
            t = _sanitize_code_token(part)
            if t and t not in tokens:
                tokens.append(t)
    if not tokens and decision_by:
        t = _sanitize_code_token(decision_by)
        if t:
            tokens.append(t)
    if not tokens and check_detail:
        for part in str(check_detail).split(","):
            t = _sanitize_code_token(part)
            if t and t not in tokens:
                tokens.append(t)
    if not tokens:
        return "other"
    reason = "+".join(sorted(tokens)[:3])[:48]
    return reason if _SAFE_REASON_RE.match(reason) else "other"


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

        # Stage 5 completion metrics (Claude 22 Ara 18:45 / G13 / A12): photos separate; 'retry' counts as pending.
        req_ph = ",".join("?" for _ in STAGE5_REQUIRED_FIELDS)
        stage5_core_pending_hotels = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT hotel_id) FROM checks WHERE status IN ('pending','retry') AND field IN ({req_ph})",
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

        # G17: Live drops breakdown (strictly sanitized reason tags x counts, >50 alert)
        live_total = int(
            conn.execute("SELECT COUNT(*) FROM hotels WHERE baseline_state='published'").fetchone()[0]
        )
        live_checked = int(
            conn.execute(
                """SELECT COUNT(*) FROM hotels h
                   JOIN checks ce ON ce.hotel_id = h.id AND ce.field = 'evidence'
                   WHERE h.baseline_state='published' AND ce.status NOT IN ('pending','retry')"""
            ).fetchone()[0]
        )
        drop_rows = conn.execute(
            """SELECT h.state, e.reject_codes_json, h.hold_reason, e.decision_by, ce.detail
               FROM hotels h
               LEFT JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
               LEFT JOIN checks ce ON ce.hotel_id = h.id AND ce.field = 'evidence'
               WHERE h.baseline_state = 'published' AND h.state != 'published'"""
        ).fetchall()
        drop_counts: collections.Counter[tuple[str, str]] = collections.Counter()
        for st_val, rc_json, h_rsn, dec_by, c_det in drop_rows:
            st_s = str(st_val or "unknown")
            rsn_s = sanitize_drop_reason(rc_json, h_rsn, dec_by, c_det)
            drop_counts[(st_s, rsn_s)] += 1
        live_dropped_total = len(drop_rows)
        live_drop_rate_pct = round(100.0 * live_dropped_total / live_checked, 2) if live_checked else 0.0
        live_drops_by_reason = [
            {
                "state": st_s,
                "reason": rsn_s,
                "count": cnt,
                "over_50_alert": cnt > 50,
            }
            for (st_s, rsn_s), cnt in sorted(drop_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
        ]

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

        recent_runs: list[dict[str, Any]] = []
        for r in conn.execute(
            "SELECT run_id, job, started_at, finished_at, expected, processed, status, summary_json FROM runs ORDER BY started_at DESC LIMIT 10"
        ):
            r_obj: dict[str, Any] = {
                "run_id": str(r[0]),
                "job": str(r[1]),
                "started_at": str(r[2]),
                "finished_at": str(r[3] or ""),
                "expected": int(r[4] or 0),
                "processed": int(r[5] or 0),
                "status": str(r[6]),
            }
            if r[7]:
                try:
                    sm = json.loads(r[7])
                    if isinstance(sm, dict) and "live_processed" in sm:
                        r_obj["live_processed"] = int(sm.get("live_processed") or 0)
                        r_obj["live_dropped"] = int(sm.get("live_dropped") or 0)
                        r_obj["live_drop_rate_pct"] = float(sm.get("live_drop_rate_pct") or 0.0)
                except Exception:
                    pass
            recent_runs.append(r_obj)

        pending_any_hotels = int(
            conn.execute("SELECT COUNT(DISTINCT hotel_id) FROM checks WHERE status IN ('pending','retry')").fetchone()[0]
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
            "live_drops": {
                "live_total": live_total,
                "live_checked": live_checked,
                "live_dropped_total": live_dropped_total,
                "live_drop_rate_pct": live_drop_rate_pct,
            },
            "live_drops_by_reason": live_drops_by_reason,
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
    ld = snap.get("live_drops") or {}
    lines = [
        "# Master Database Status (Numeric Only)",
        "",
        f"- Updated: `{snap['generated_at']}`",
        f"- Total hotels: **{snap['total_hotels']}** | Fully checked: **{snap['fully_checked_hotels']}** | Any pending/retry: **{snap['pending_any_hotels']}**",
        f"- Stage 5 core pending/retry (excl. photos): **{snap.get('stage5_core_pending_hotels', 0)}** | Live open reviews (excl. photos): **{snap.get('live_open_reviews', 0)}** | Photos pending (separate): **{snap.get('photos_pending_hotels', 0)}**",
        f"- Live drops: **{ld.get('live_dropped_total', 0)}** / **{ld.get('live_checked', 0)}** checked (**{ld.get('live_drop_rate_pct', 0.0)}%**) of {ld.get('live_total', 0)} baseline live",
        f"- States: `{snap['by_state']}`",
        f"- Sites scanned: **{snap['sites_total']}** (`{snap['site_statuses']}`)",
        f"- Pages: **{snap['pages_total']}** | Decisions locked: **{snap['decisions_total']}** | Photos: **{snap['photos_total']}** | Links: **{snap['links_total']}** | Translation quote keys: **{snap['translation_quote_keys']}**",
    ]
    if snap.get("adjudications"):
        lines.append(f"- Adjudications: `{snap['adjudications']}`")
    lines.extend([
        "",
        "## Checks by Field",
        "| Field | ok | format_ok | hide | review | pending | blocked | retry |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for fld in CHECK_FIELDS:
        b = snap["checks"].get(fld, {})
        lines.append(
            f"| `{fld}` | {b.get('ok', 0)} | {b.get('format_ok', 0)} | {b.get('hide', 0)} | {b.get('review', 0)} | {b.get('pending', 0)} | {b.get('blocked', 0)} | {b.get('retry', 0)} |"
        )
    drops = snap.get("live_drops_by_reason") or []
    lines.extend([
        "",
        "## Yayından Düşenler (Neden × Sayı)",
        "| Durum | Neden | Sayı | Uyarı |",
        "|---|---|---:|---|",
    ])
    if drops:
        for row in drops:
            alert = ">50 (10 örnek oku)" if row.get("over_50_alert") else ""
            lines.append(f"| `{row['state']}` | `{row['reason']}` | {row['count']} | {alert} |")
    else:
        lines.append("| `-` | `none` | 0 | |")

    if snap.get("recent_runs"):
        lines.extend([
            "",
            "## Recent Runs",
            "| Run | Job | Expected | Processed | Live Drop | Status |",
            "|---|---|---:|---:|---:|---|",
        ])
        for rr in snap["recent_runs"]:
            if "live_processed" in rr and rr["live_processed"]:
                ld_txt = f"{rr['live_dropped']}/{rr['live_processed']} ({rr['live_drop_rate_pct']}%)"
            else:
                ld_txt = "-"
            lines.append(f"| `{rr['run_id']}` | `{rr['job']}` | {rr['expected']} | {rr['processed']} | {ld_txt} | `{rr['status']}` |")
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
        "live_drops": snap["live_drops"],
    }), flush=True)


if __name__ == "__main__":
    _cli()
