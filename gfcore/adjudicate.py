"""Stage 5 §4.3 item 5 adjudication pass for baseline-published hotels receiving review/rejected.

Workflow (§4.3 item 5):
1. Select every hotel with `baseline_state='published'`, current automated `evidence.decision` in
   ('review', 'rejected'), and NO existing row in `decisions`.
2. Step 5a (automatic, free-tier): call a DISTINCT free Gemini model (`exclude_model=primary_model`)
   1-by-1 BLINDLY (ONLY hotel identity + stored packets; NEVER the prior verdict or reject codes!).
3. If primary rejected AND blind model also unambiguously rejects (`no` on lodging/this_hotel/offers_gf):
   mark as `agreed_hold` (reported clearly to Emre before removal).
4. Otherwise (disagreement OR any `review`): export into `adjudication_queue.jsonl` (age-encrypted!)
   for Antigravity's strong Gemini to read in batches of 100 (NO subagents) and write final
   `published` / `hold` into `decisions` (open review = 0 before Stage 6!).
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import sys
import time
from typing import Any

from gfcore.judge import DailyQuotaError, JudgePool, _classify_llm_verdict, _probe_models
from gfcore.master import _now_iso, connect_master


def collect_adjudication_candidates(
    master_path: str,
    packets_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    conn = connect_master(master_path)
    try:
        rows = conn.execute(
            """SELECT h.id, h.slug, h.name, h.city, h.country_code, h.website, h.state,
                      e.decision AS ev_decision, e.decision_by, e.primary_model,
                      e.reject_codes_json, e.quote, e.page_url
               FROM hotels h
               JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
               LEFT JOIN decisions d ON d.hotel_id = h.id AND d.field IN ('state', 'evidence')
               WHERE h.baseline_state = 'published'
                 AND e.decision IN ('review', 'rejected')
                 AND d.id IS NULL
               ORDER BY h.id"""
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            hid = str(r["id"])
            pkt_rec = packets_by_id.get(hid) or {}
            out.append({
                "id": hid,
                "slug": str(r["slug"] or ""),
                "name": str(r["name"] or ""),
                "city": str(r["city"] or ""),
                "country_code": str(r["country_code"] or ""),
                "website": str(r["website"] or ""),
                "final_url": str(pkt_rec.get("final_url") or ""),
                "site_addresses": pkt_rec.get("site_addresses") or [],
                "packets": pkt_rec.get("packets") or [],
                "first_decision": str(r["ev_decision"] or ""),
                "first_by": str(r["decision_by"] or ""),
                "primary_model": str(r["primary_model"] or ""),
                "reject_codes": json.loads(r["reject_codes_json"]) if r["reject_codes_json"] else [],
                "first_quote": str(r["quote"] or ""),
                "evidence_url": str(r["page_url"] or ""),
            })
        return out
    finally:
        conn.close()


def run_blind_adjudication(
    candidates: list[dict[str, Any]],
    pool: JudgePool,
    *,
    max_seconds: float = 1800.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Run blind 1-by-1 distinct-model pass. Returns (agreed_hold, disagreements_queue, status)."""
    t0 = time.monotonic()
    agreed_hold: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    status = "done"

    try:
        for cand in candidates:
            if (time.monotonic() - t0) >= max_seconds:
                status = "time_budget"
                break
            pkts = cand.get("packets") or []
            if not pkts:
                # No fresh evidence packets to blind-read -> send directly to strong-model queue
                disagreements.append({
                    **cand,
                    "blind_model": "",
                    "blind_cls": "no_packets",
                    "blind_verdict": {},
                    "adj_bucket": "no_packets_review",
                })
                continue

            # Strictly BLIND payload: ZERO mention of first_decision or reject_codes!
            payload = [{
                "id": cand["id"],
                "name": cand["name"],
                "city": cand["city"],
                "country_code": cand["country_code"],
                "website": cand["website"],
                "final_url": cand.get("final_url") or "",
                "site_addresses": cand.get("site_addresses") or [],
                "packets": pkts[:5],
            }]
            excl = cand.get("primary_model") or ""
            # Ensure distinct model when possible
            by_id, blind_model = pool.call_batch(payload, max_size=1, exclude_model=excl)
            b_res = by_id[cand["id"]]
            b_cls, b_reasons = _classify_llm_verdict(b_res)

            if cand["first_decision"] == "rejected" and b_cls == "rejected":
                agreed_hold.append({
                    **cand,
                    "blind_model": blind_model,
                    "blind_cls": b_cls,
                    "blind_reasons": b_reasons,
                    "blind_verdict": b_res,
                    "adj_bucket": "agreed_hold",
                })
            else:
                disagreements.append({
                    **cand,
                    "blind_model": blind_model,
                    "blind_cls": b_cls,
                    "blind_reasons": b_reasons,
                    "blind_verdict": b_res,
                    "adj_bucket": "disagreement" if cand["first_decision"] == "rejected" else "review_open",
                })
    except DailyQuotaError:
        status = "quota_wait"

    return agreed_hold, disagreements, status


def _load_packets_zst(path: str) -> dict[str, dict[str, Any]]:
    import io
    import zstandard

    out: dict[str, dict[str, Any]] = {}
    if not path or not os.path.exists(path):
        return out
    dctx = zstandard.ZstdDecompressor()
    with open(path, "rb") as f, dctx.stream_reader(f, read_across_frames=True) as r:
        for line in io.TextIOWrapper(r, encoding="utf-8"):
            if not line.strip():
                continue
            obj = json.loads(line)
            out[str(obj.get("id") or obj.get("site_key") or "")] = obj
    return out


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.adjudicate")
    ap.add_argument("--master", required=True)
    ap.add_argument("--packets", required=True)
    ap.add_argument("--out-queue", required=True)
    ap.add_argument("--out-agreed", default="")
    ap.add_argument("--max-minutes", type=float, default=30.0)
    args = ap.parse_args()

    pkts = _load_packets_zst(args.packets)
    cands = collect_adjudication_candidates(args.master, pkts)
    if not cands:
        print(json.dumps({"status": "done", "candidates": 0, "agreed_hold": 0, "queue": 0}), flush=True)
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    models, pst = _probe_models(api_key)
    if pst == "daily_quota":
        print(json.dumps({"status": "quota_wait", "candidates": len(cands), "agreed_hold": 0, "queue": 0}), flush=True)
        return

    pool = JudgePool(api_key, models)
    agreed, queue, st = run_blind_adjudication(cands, pool, max_seconds=args.max_minutes * 60.0)

    os.makedirs(os.path.dirname(os.path.abspath(args.out_queue)), exist_ok=True)
    with open(args.out_queue, "w", encoding="utf-8") as f:
        for r in queue:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if args.out_agreed:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_agreed)), exist_ok=True)
        with open(args.out_agreed, "w", encoding="utf-8") as f:
            for r in agreed:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    print(json.dumps({
        "status": st,
        "candidates": len(cands),
        "agreed_hold": len(agreed),
        "queue": len(queue),
        "buckets": dict(collections.Counter(r["adj_bucket"] for r in queue)),
    }), flush=True)


if __name__ == "__main__":
    _cli()
