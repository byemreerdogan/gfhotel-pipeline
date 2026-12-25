"""Stage 5 §4.3 item 5 resumable blind adjudication pass (G12).

Workflow (§4.3 item 5 + G12):
1. Select baseline-published hotels with `evidence.decision IN ('review', 'rejected')`,
   NO existing human row in `decisions`, and NO row yet in `adjudications`.
2. Empty-packet rows are persisted immediately as `bucket='no_packets_review'`.
3. Remaining rows are grouped by `primary_model` and sent in BLIND batches of up to 5
   (strict B9 1-to-1 ID integrity + G9 transient cooldown) to a DISTINCT free model
   (`exclude_model=primary_model`). ZERO mention of first_decision or reject_codes!
4. Every batch of 5 is immediately persisted to `adjudications` and committed to master.sqlite
   so quota exhaustion NEVER restarts from 0!
5. When `first_decision == 'rejected'` AND blind distinct model also rejects (`agreed_hold`),
   write `hotels.state='hold'`, `hold_reason`, `held_at`, `DIRTY_CORE`, and `checks.evidence='hide'`
   directly into master.sqlite (unless locked by a human `decisions` row per G3!).
   G18: when the first pass said YES and only a technical/identity gate held the hotel back, and the
   blind model independently says YES for this hotel with a verbatim quote -> `agreed_publish`.
   G18: `no_gf` hotels whose evidence page was really re-read (or moved) -> `agreed_hold`, no quota.
6. Export all unresolved rows (`disagreement`, `review_open`, `no_packets_review`) from `adjudications`
   to `adjudication_queue.jsonl` (age-encrypted in Actions).
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sys
import time
from typing import Any

from gfcore.judge import (
    NON_OVERRIDABLE_REVIEW_FLAGS,
    DailyQuotaError,
    JudgePool,
    ModelCooldownWait,
    _apply_b24_b25_gate,
    _apply_grounding,
    _call_batch_with_split,
    _classify_llm_verdict,
    _pick_evidence_packet,
    _prefer_prior_quote,
    _probe_models_ex,
)
from gfcore.extract import EvidencePacket, packets_from_raw_snippets
from gfcore.master import (
    DIRTY_CORE,
    _has_human_decision,
    _now_iso,
    _safe_json_loads,
    connect_master,
    load_known_cities,
    merge_judge_results,
    record_page_urls,
)
from gfcore.rules import build_branch_ctx

DEFAULT_BATCH_SIZE = 5

# G18(b): the first pass approved the hotel; only these gates kept it in review.
# `b25_name_not_on_site` is deliberately NOT here: both models trust the website field, so a wrong website
# (another hotel's site) would pass. Those rows go to manual reading.
G18_FIRST_YES_BY = frozenset({"verbatim_check", "quote_incomplete", "quote_missing_kw", "b24_b25_gate", "primary+second"})
G18_SOFT_CODES = frozenset({
    "quote_not_verbatim", "incomplete_quote", "quote_missing_kw", "b25_chain_other_branch",
})
GONE_REASON = "ifade artik bulunamadi"


def _code_base(code: str) -> str:
    return str(code).split(":", 1)[0]


def _norm_url(u: str) -> str:
    u = str(u or "").split("#", 1)[0].strip().lower()
    for pre in ("https://", "http://"):
        if u.startswith(pre):
            u = u[len(pre):]
    return (u[4:] if u.startswith("www.") else u).rstrip("/")


def _evidence_page_seen(rec: dict[str, Any], evidence_url: str) -> bool:
    """True iff the recorded evidence page itself was fetched OK in the last scan (possibly redirected)."""
    want = _norm_url(evidence_url)
    return bool(want) and any(
        _norm_url(p.get("url")) == want and int(p.get("http_status") or 0) == 200 and str(p.get("outcome") or "ok") == "ok"
        for p in (rec.get("pages_meta") or [])
        if isinstance(p, dict)
    )


def packets_or_prior(pkt_rec: dict[str, Any], decision_by: str, prior_quote: str, evidence_url: str, name: str) -> tuple[list[Any], bool]:
    """Packets of the last scan; for an unreachable site rebuild the prior-quote packet the first pass really judged (B21)."""
    pkts = pkt_rec.get("packets") or []
    if pkts:
        return pkts, False
    unreachable = str(pkt_rec.get("fetch_status") or "") in ("blocked", "temporary", "partial")
    if not unreachable or not prior_quote or decision_by in ("no_evidence", "fetch_status", "rules", "rules_technical"):
        return [], False
    return [p.to_dict() for p in packets_from_raw_snippets([{"url": evidence_url, "snippet": prior_quote}], name=name)], True


def blind_publish_record(c: dict[str, Any], b_res: dict[str, Any], b_cls: str, blind_model: str) -> dict[str, Any] | None:
    """G18(b): judge-format `published` record when first pass AND blind model both say yes, else None."""
    codes = {_code_base(x) for x in (c.get("reject_codes") or [])}
    if c.get("first_decision") != "review" or b_cls != "publish_candidate":
        return None
    if c.get("first_by") not in G18_FIRST_YES_BY or not codes or not codes <= G18_SOFT_CODES:
        return None
    if set(c.get("flags") or []) & NON_OVERRIDABLE_REVIEW_FLAGS:
        return None
    if str(b_res.get("provider") or "") != "this_hotel" or str(b_res.get("is_this_hotel") or "") != "yes":
        return None
    pkts = [p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p) for p in (c.get("packets") or [])]
    g = _prefer_prior_quote(_apply_grounding(b_res, pkts), {"is_live_hotel": True, "prior_quote": c.get("prior_quote")}, pkts)
    if g["not_suitable_celiac"] or not (g["quote_verbatim"] and g["quote_has_kw"] and g["quote_complete"]):
        return None
    if _apply_b24_b25_gate(c, pkts, g["quote"], "blind"):
        return None
    ev = _pick_evidence_packet(pkts, g["quote"])
    return {
        "id": c["id"], "decision": "published", "by": "blind_publish", "reject_codes": [],
        "primary_model": c.get("primary_model") or "", "second_model": blind_model, "primary": b_res,
        "flags": c.get("flags") or [], "quote": g["quote"], "cc": g["cc"], "warning_quote": g["warning_quote"],
        "scope": g["scope"], "evidence_url": ev.page_url if ev else str(c.get("evidence_url") or ""),
        "page_kind": b_res.get("page_kind"), "provider": b_res.get("provider"),
        "commitment": b_res.get("commitment"), "location_match": b_res.get("location_match"),
        "used_prior_blocked": bool(c.get("used_prior_blocked")),
        "checked": (c.get("prior_checked") if c.get("used_prior_blocked") else "") or datetime.date.today().isoformat(),
    }


def collect_adjudication_candidates(
    master_path: str,
    packets_by_id: dict[str, dict[str, Any]],
    *,
    include_done: bool = False,
) -> list[dict[str, Any]]:
    conn = connect_master(master_path)
    try:
        done_clause = "" if include_done else "AND a.hotel_id IS NULL"
        rows = conn.execute(
            f"""SELECT h.id, h.slug, h.name, h.city, h.country_code, h.website, h.state,
                       e.decision AS ev_decision, e.decision_by, e.primary_model,
                       e.reject_codes_json, e.quote, e.page_url, e.rule_flags_json,
                       h.quote AS hotel_quote, h.evidence_url AS hotel_evidence_url
                FROM hotels h
                JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
                LEFT JOIN decisions d ON d.hotel_id = h.id AND d.field IN ('state', 'evidence')
                LEFT JOIN adjudications a ON a.hotel_id = h.id
                WHERE h.baseline_state = 'published'
                  AND e.decision IN ('review', 'rejected')
                  AND d.id IS NULL
                  {done_clause}
                ORDER BY h.id"""
        ).fetchall()
        known_cities = load_known_cities(conn)
        out: list[dict[str, Any]] = []
        for r in rows:
            hid = str(r["id"])
            pkt_rec = packets_by_id.get(hid) or {}
            pkts, used_prior = packets_or_prior(
                pkt_rec, str(r["decision_by"] or ""), str(r["hotel_quote"] or ""), str(r["hotel_evidence_url"] or ""), str(r["name"] or "")
            )
            out.append({
                "id": hid,
                "slug": str(r["slug"] or ""),
                "name": str(r["name"] or ""),
                "city": str(r["city"] or ""),
                "country_code": str(r["country_code"] or ""),
                "website": str(r["website"] or ""),
                "final_url": str(pkt_rec.get("final_url") or ""),
                "site_addresses": pkt_rec.get("site_addresses") or [],
                "packets": pkts,
                "used_prior_blocked": used_prior,
                "prior_checked": str(pkt_rec.get("prior_checked") or ""),
                "first_decision": str(r["ev_decision"] or ""),
                "first_by": str(r["decision_by"] or ""),
                "primary_model": str(r["primary_model"] or ""),
                "reject_codes": _safe_json_loads(r["reject_codes_json"], []),
                "first_quote": str(r["quote"] or ""),
                "evidence_url": str(r["page_url"] or ""),
                "flags": _safe_json_loads(r["rule_flags_json"], []),
                "prior_quote": str(r["hotel_quote"] or ""),
                "site_identity": pkt_rec.get("site_identity") or {},
                "branch_ctx": build_branch_ctx(record_page_urls(pkt_rec), known_cities),
                "gone": str(r["decision_by"] or "") == "no_evidence"
                and _evidence_page_seen(pkt_rec, str(r["hotel_evidence_url"] or "")),
            })
        return out
    finally:
        conn.close()


def _save_adjudication_row(
    conn: Any,
    cand: dict[str, Any],
    *,
    blind_model: str,
    blind_cls: str,
    blind_reasons: list[str],
    blind_verdict: dict[str, Any],
    bucket: str,
    now: str,
) -> bool:
    """Persist one adjudication row and apply `agreed_hold` directly to master.sqlite (G3-safe)."""
    hid = str(cand["id"])
    codes = cand.get("reject_codes") or []
    conn.execute(
        """INSERT OR REPLACE INTO adjudications(
               hotel_id, first_decision, first_by, primary_model, reject_codes_json,
               blind_model, blind_cls, blind_reasons_json, blind_verdict_json, bucket, checked_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            hid,
            str(cand.get("first_decision") or ""),
            str(cand.get("first_by") or ""),
            str(cand.get("primary_model") or ""),
            json.dumps(codes, ensure_ascii=False),
            blind_model,
            blind_cls,
            json.dumps(blind_reasons, ensure_ascii=False),
            json.dumps(blind_verdict, ensure_ascii=False),
            bucket,
            now,
        ),
    )
    applied_hold = False
    if bucket == "agreed_hold":
        # G3: NEVER override a human decision lock.
        if not _has_human_decision(conn, hid, "state") and not _has_human_decision(conn, hid, "evidence"):
            merged_codes = sorted({str(c) for c in codes if c} | {str(c) for c in blind_reasons if c})
            hold_reason = ("blind_agreed:" + ",".join(merged_codes))[:240]
            today = now[:10] if len(now) >= 10 else datetime.date.today().isoformat()
            conn.execute(
                """UPDATE hotels SET state='hold', hold_reason=?, held_at=?,
                          dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                (hold_reason, today, DIRTY_CORE, now, hid),
            )
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'evidence', 'hide', 'g12_agreed_hold', ?, ?)""",
                (hid, hold_reason[:200], now),
            )
            applied_hold = True
    return applied_hold


def run_blind_adjudication(
    master_path: str,
    candidates: list[dict[str, Any]],
    pool: JudgePool,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_seconds: float = 1500.0,
) -> dict[str, Any]:
    """Run resumable batch-of-5 blind distinct-model pass, committing every batch to master.sqlite (G12)."""
    t0 = pool.clock()
    deadline = t0 + max_seconds
    bs = max(1, min(DEFAULT_BATCH_SIZE, int(batch_size)))
    conn = connect_master(master_path)
    stats: collections.Counter[str] = collections.Counter()
    status = "done"
    deferred = 0

    try:
        with_pkts: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        no_pkt_count = 0
        for cand in candidates:
            if not (cand.get("packets") or []):
                gone = bool(cand.get("gone"))
                np_bucket = "agreed_hold" if gone else "no_packets_review"
                np_applied = _save_adjudication_row(
                    conn,
                    cand,
                    blind_model="",
                    blind_cls="no_packets",
                    blind_reasons=[GONE_REASON] if gone else [],
                    blind_verdict={},
                    bucket=np_bucket,
                    now=_now_iso(),
                )
                stats[np_bucket] += 1
                stats["holds_written"] += int(np_applied)
                no_pkt_count += 1
            else:
                with_pkts[str(cand.get("primary_model") or "")].append(cand)
        if no_pkt_count:
            conn.commit()

        for excl, group in sorted(with_pkts.items()):
            for i in range(0, len(group), bs):
                if pool.clock() >= deadline:
                    status = "time_budget"
                    break
                if pool.next_ready_wait(exclude=excl) is None:
                    deferred += len(group) - i
                    status = "quota_wait"
                    break
                chunk = group[i : i + bs]
                # Strictly BLIND payload: ZERO mention of first_decision or reject_codes!
                payload = [
                    {
                        "id": str(c["id"]),
                        "name": c["name"],
                        "city": c["city"],
                        "country_code": c["country_code"],
                        "website": c["website"],
                        "final_url": c.get("final_url") or "",
                        "site_addresses": c.get("site_addresses") or [],
                        "packets": (c.get("packets") or [])[:5],
                    }
                    for c in chunk
                ]
                try:
                    by_id, blind_model = _call_batch_with_split(
                        pool,
                        payload,
                        max_size=bs,
                        exclude_model=excl,
                        deadline=deadline,
                        allow_wait=True,
                    )
                except ModelCooldownWait:
                    status = "time_budget"
                    deferred += len(group) - i
                    break
                except DailyQuotaError:
                    status = "quota_wait"
                    deferred += len(group) - i
                    break

                now = _now_iso()
                # G18(b): publish first (own transaction). If we crash before the row below is saved the hotel is
                # simply published and never re-selected, so nothing is lost.
                pub = {}
                for c in chunk:
                    b_res = by_id[str(c["id"])]
                    rec = blind_publish_record(c, b_res, _classify_llm_verdict(b_res)[0], blind_model)
                    if rec:
                        pub[str(c["id"])] = rec
                if pub:
                    conn.commit()
                    merge_judge_results(master_path, list(pub.values()))
                for c in chunk:
                    b_res = by_id[str(c["id"])]
                    b_cls, b_reasons = _classify_llm_verdict(b_res)
                    if str(c["id"]) in pub:
                        bucket = "agreed_publish"
                    elif c["first_decision"] == "rejected" and b_cls == "rejected":
                        bucket = "agreed_hold"
                    elif c["first_decision"] == "rejected":
                        bucket = "disagreement"
                    else:
                        bucket = "review_open"
                    applied = _save_adjudication_row(
                        conn,
                        c,
                        blind_model=blind_model,
                        blind_cls=b_cls,
                        blind_reasons=b_reasons,
                        blind_verdict=b_res,
                        bucket=bucket,
                        now=now,
                    )
                    stats[bucket] += 1
                    if applied:
                        stats["holds_written"] += 1
                # G12: Commit immediately after EVERY batch of 5!
                conn.commit()
            if status == "time_budget":
                break

        rem = int(
            conn.execute(
                """SELECT COUNT(*) FROM hotels h
                   JOIN evidence e ON e.hotel_id = h.id AND e.is_current = 1
                   LEFT JOIN decisions d ON d.hotel_id = h.id AND d.field IN ('state', 'evidence')
                   LEFT JOIN adjudications a ON a.hotel_id = h.id
                   WHERE h.baseline_state = 'published'
                     AND e.decision IN ('review', 'rejected')
                     AND d.id IS NULL
                     AND a.hotel_id IS NULL"""
            ).fetchone()[0]
        )
        return {
            "status": status,
            "candidates_input": len(candidates),
            "processed_now": sum(stats[k] for k in ("agreed_hold", "agreed_publish", "disagreement", "review_open", "no_packets_review")),
            "remaining_unadjudicated": rem,
            "deferred": deferred,
            "buckets": {k: stats[k] for k in ("agreed_hold", "agreed_publish", "disagreement", "review_open", "no_packets_review") if stats[k]},
            "holds_written": stats["holds_written"],
        }
    finally:
        conn.close()


def export_adjudication_queues(
    master_path: str,
    packets_by_id: dict[str, dict[str, Any]],
    out_queue: str,
    out_agreed: str = "",
) -> dict[str, int]:
    """Export all persisted unresolved adjudications (and optionally agreed_hold) across resumable runs."""
    conn = connect_master(master_path)
    try:
        rows = conn.execute(
            """SELECT a.hotel_id, a.first_decision, a.first_by, a.primary_model, a.reject_codes_json,
                      a.blind_model, a.blind_cls, a.blind_reasons_json, a.blind_verdict_json,
                      a.bucket, a.checked_at,
                      h.slug, h.name, h.city, h.country_code, h.website,
                      e.quote AS first_quote, e.page_url AS evidence_url
               FROM adjudications a
               JOIN hotels h ON h.id = a.hotel_id
               LEFT JOIN evidence e ON e.hotel_id = a.hotel_id AND e.is_current = 1
               LEFT JOIN decisions d ON d.hotel_id = a.hotel_id AND d.field IN ('state', 'evidence')
               WHERE d.id IS NULL
               ORDER BY a.hotel_id"""
        ).fetchall()
        queue_recs: list[dict[str, Any]] = []
        agreed_recs: list[dict[str, Any]] = []
        for r in rows:
            hid = str(r["hotel_id"])
            pkt_rec = packets_by_id.get(hid) or {}
            obj = {
                "id": hid,
                "slug": str(r["slug"] or ""),
                "name": str(r["name"] or ""),
                "city": str(r["city"] or ""),
                "country_code": str(r["country_code"] or ""),
                "website": str(r["website"] or ""),
                "final_url": str(pkt_rec.get("final_url") or ""),
                "site_addresses": pkt_rec.get("site_addresses") or [],
                "packets": pkt_rec.get("packets") or [],
                "first_decision": str(r["first_decision"] or ""),
                "first_by": str(r["first_by"] or ""),
                "primary_model": str(r["primary_model"] or ""),
                "reject_codes": _safe_json_loads(r["reject_codes_json"], []),
                "first_quote": str(r["first_quote"] or ""),
                "evidence_url": str(r["evidence_url"] or ""),
                "blind_model": str(r["blind_model"] or ""),
                "blind_cls": str(r["blind_cls"] or ""),
                "blind_reasons": _safe_json_loads(r["blind_reasons_json"], []),
                "blind_verdict": _safe_json_loads(r["blind_verdict_json"], {}),
                "adj_bucket": str(r["bucket"] or ""),
                "checked_at": str(r["checked_at"] or ""),
            }
            if r["bucket"] == "agreed_publish":
                continue
            if r["bucket"] == "agreed_hold":
                agreed_recs.append(obj)
            else:
                queue_recs.append(obj)

        os.makedirs(os.path.dirname(os.path.abspath(out_queue)), exist_ok=True)
        with open(out_queue, "w", encoding="utf-8") as f:
            for rec in queue_recs:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if out_agreed:
            os.makedirs(os.path.dirname(os.path.abspath(out_agreed)), exist_ok=True)
            with open(out_agreed, "w", encoding="utf-8") as f:
                for rec in agreed_recs:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return {"queue": len(queue_recs), "agreed_hold": len(agreed_recs)}
    finally:
        conn.close()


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
    ap.add_argument("--packets", default="")
    ap.add_argument("--out-queue", default="")
    ap.add_argument("--out-agreed", default="")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    ap.add_argument("--max-minutes", type=float, default=25.0)
    ap.add_argument("--count-only", action="store_true")
    args = ap.parse_args()

    if args.count_only:
        cands = collect_adjudication_candidates(args.master, {})
        print(json.dumps({"pending_adjudications": len(cands)}), flush=True)
        return

    pkts = _load_packets_zst(args.packets)
    cands = collect_adjudication_candidates(args.master, pkts)
    if not cands:
        exp = export_adjudication_queues(args.master, pkts, args.out_queue, args.out_agreed) if args.out_queue else {"queue": 0, "agreed_hold": 0}
        print(json.dumps({"status": "done", "candidates": 0, "processed_now": 0, "remaining_unadjudicated": 0, **exp}), flush=True)
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    models, transient_models, pst = _probe_models_ex(api_key)
    if pst == "daily_quota":
        exp = export_adjudication_queues(args.master, pkts, args.out_queue, args.out_agreed) if args.out_queue else {"queue": 0, "agreed_hold": 0}
        print(json.dumps({"status": "quota_wait", "candidates": len(cands), "processed_now": 0, "remaining_unadjudicated": len(cands), **exp}), flush=True)
        return

    pool = JudgePool(api_key, models, initial_cooldown=transient_models)
    res = run_blind_adjudication(args.master, cands, pool, batch_size=args.batch_size, max_seconds=args.max_minutes * 60.0)
    exp = export_adjudication_queues(args.master, pkts, args.out_queue, args.out_agreed) if args.out_queue else {}
    print(json.dumps({**res, **exp}), flush=True)


if __name__ == "__main__":
    _cli()
