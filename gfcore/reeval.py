"""Quota-free re-evaluation of stored `review` rows after a rule fix (B30/B31).

Only rows where the MODEL(S) ALREADY SAID YES can be published here:
  - B30: `verbatim_check` / `quote_incomplete` rows without second-opinion flags whose prior quote is still on the page.
  - B31: rows held back ONLY by `b25_chain_other_branch`, re-checked with the stricter branch definition.
Everything else is left untouched for the blind pass (G12/G18). Prints numbers only (public repo hygiene).
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
from typing import Any

from gfcore.adjudicate import _code_base, _load_packets_zst, packets_or_prior
from gfcore.extract import EvidencePacket
from gfcore.judge import NON_OVERRIDABLE_REVIEW_FLAGS, _apply_b24_b25_gate, _pick_evidence_packet
from gfcore.master import (
    _safe_json_loads,
    connect_master,
    load_known_cities,
    merge_judge_results,
    record_page_urls,
)
from gfcore.rules import (
    BLOG_NEWS_POST_URL_RE,
    NOT_SUITABLE_CELIAC_RE,
    build_branch_ctx,
    is_complete_quote,
    should_preserve_prior_quote,
)

B30_BY = frozenset({"verbatim_check", "quote_incomplete"})
B31_BY = frozenset({"b24_b25_gate", "primary+second"})


def reeval_row(item: dict[str, Any], ev: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Return (published record | None, numeric-safe reason). `ev` = stored evidence row as dict."""
    by = str(ev.get("decision_by") or "")
    codes = [str(c) for c in (ev.get("reject_codes") or [])]
    flags = [str(f) for f in (ev.get("flags") or [])]
    bases = {_code_base(c) for c in codes}
    pkts = [p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p) for p in (item.get("packets") or [])]
    if not pkts:
        return None, "no_packets"
    if any(NOT_SUITABLE_CELIAC_RE.search(p.full_context_text()) for p in pkts):
        return None, "not_suitable"
    if set(flags) & NON_OVERRIDABLE_REVIEW_FLAGS:
        return None, "locked_flag"
    prior = str(item.get("prior_quote") or "").strip()
    prior_ok = bool(prior) and should_preserve_prior_quote(prior, pkts)

    if by in B30_BY:
        if flags:
            return None, "b30_needs_second_opinion"
        if not prior_ok:
            return None, "b30_no_prior_quote"
        kind, quote = "b30", prior
    elif by in B31_BY and bases == {"b25_chain_other_branch"}:
        kind = "b31"
        quote = prior if prior_ok else str(ev.get("quote") or "").strip()
        if not is_complete_quote(quote):
            return None, "b31_no_quote"
    else:
        return None, "not_applicable"

    gate = _apply_b24_b25_gate(item, pkts, quote, "reeval")
    if gate:
        return None, f"{kind}_gate_still_holds"
    pkt = _pick_evidence_packet([p for p in pkts if p.zone != "review"], quote)
    url = pkt.page_url if pkt else str(item.get("evidence_url") or "")
    if BLOG_NEWS_POST_URL_RE.search(url.lower()):
        return None, f"{kind}_blog"
    return {
        "id": str(item["id"]), "decision": "published", "by": f"reeval_{kind}", "reject_codes": [],
        "primary_model": ev.get("primary_model") or "", "second_model": ev.get("second_model") or "",
        "flags": flags, "quote": quote, "evidence_url": url, "cc": ev.get("cc") or item.get("cc") or "",
        "warning_quote": ev.get("warning_quote") or "", "scope": ev.get("scope") or item.get("scope") or [],
        "page_kind": ev.get("page_kind"), "provider": ev.get("provider"), "commitment": ev.get("commitment"),
        "location_match": ev.get("location_match"),
        "primary": {"evidence_type": ev.get("ev_type") or "", "is_lodging": "yes", "is_this_hotel": "yes"},
        "used_prior_blocked": bool(item.get("used_prior_blocked")),
        "checked": str(ev.get("checked_at") or datetime.date.today().isoformat())[:10],
    }, kind


def run_reeval(master_path: str, packets_zst: str, *, run_id: str = "", apply: bool = True) -> dict[str, Any]:
    conn = connect_master(master_path)
    try:
        known = load_known_cities(conn)
        rows = [dict(r) for r in conn.execute(
            """SELECT h.id, h.slug, h.name, h.city, h.country_code, h.website, h.evidence_url,
                      h.quote AS prior_quote, h.cc AS h_cc, h.scope AS h_scope,
                      e.decision_by, e.reject_codes_json, e.rule_flags_json, e.quote, e.cc, e.warning_quote, e.scope_json,
                      e.page_kind, e.provider, e.commitment, e.location_match, e.ev_type,
                      e.primary_model, e.second_model, e.checked_at
               FROM hotels h
               JOIN evidence e ON e.hotel_id=h.id AND e.is_current=1
               LEFT JOIN decisions d ON d.hotel_id=h.id AND d.field IN ('state','evidence')
               WHERE h.baseline_state='published' AND h.state='review' AND e.decision='review'
                 AND d.id IS NULL AND e.decision_by IN ('verbatim_check','quote_incomplete','b24_b25_gate','primary+second')"""
        )]
    finally:
        conn.close()
    packs = _load_packets_zst(packets_zst)
    stats: collections.Counter[str] = collections.Counter()
    recs: list[dict[str, Any]] = []
    for r in rows:
        p = packs.get(str(r["id"])) or {}
        pkts, used_prior = packets_or_prior(p, str(r["decision_by"] or ""), r["prior_quote"] or "", r["evidence_url"] or "", r["name"] or "")
        item = {
            "id": str(r["id"]), "slug": r["slug"] or "", "name": r["name"] or "", "city": r["city"] or "",
            "country_code": r["country_code"] or "", "website": r["website"] or "", "evidence_url": r["evidence_url"] or "",
            "prior_quote": r["prior_quote"] or "", "is_live_hotel": True, "packets": pkts, "used_prior_blocked": used_prior,
            "site_addresses": p.get("site_addresses") or [], "site_identity": p.get("site_identity") or {},
            "branch_ctx": build_branch_ctx(record_page_urls(p), known),
            "cc": r["h_cc"] or "", "scope": _safe_json_loads(r["h_scope"], []),
        }
        ev = {**r, "reject_codes": _safe_json_loads(r["reject_codes_json"], []),
              "flags": _safe_json_loads(r["rule_flags_json"], []), "scope": _safe_json_loads(r["scope_json"], [])}
        rec, why = reeval_row(item, ev)
        stats[why] += 1
        if rec:
            recs.append(rec)
    merged = merge_judge_results(master_path, recs, run_id=run_id) if (apply and recs) else {}
    return {"candidates": len(rows), "published": len(recs), "by_reason": dict(sorted(stats.items())), "merge": merged}


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.reeval")
    ap.add_argument("--master", required=True)
    ap.add_argument("--packets-zst", required=True)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    print(json.dumps(run_reeval(a.master, a.packets_zst, run_id=a.run_id, apply=not a.dry_run)), flush=True)


if __name__ == "__main__":
    _cli()
