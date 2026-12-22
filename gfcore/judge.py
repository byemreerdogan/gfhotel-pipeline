"""Stage 2 decision engine using free-tier Gemini models with strict grounding (B8-B10, §4.3, §4.4).

Guarantees:
- MAX_BATCH_SIZE = 10 (primary), SECOND_BATCH_SIZE = 5 (flagged second opinion) (B9).
- Strict 1-to-1 batch ID integrity check; mismatched IDs invalidate batch and retry (B9).
- ZERO use of `confidence` in any decision (B10).
- Three explicit questions: `is_lodging`, `is_this_hotel`, `offers_gf` (§4.3).
- Distinct second model called ONLY when rule flags exist (§4.3 item 3).
- Disagreement between primary and second model -> `review` (§4.3 item 4).
- Timeout/connection/5xx -> 5x exponential backoff -> drop model -> `quota_wait` rc=0.
  Missing key, model-list failure, 400/401/403 -> ApiFatalError rc=1.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
from typing import Any

import requests

from gfcore.extract import EvidencePacket, packets_from_raw_snippets
from gfcore.rules import (
    collect_second_opinion_flags,
    enforce_cross_contamination,
    evaluate_pre_llm,
    ground_scope_tags,
    is_complete_quote,
    verify_verbatim_quote,
)

GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
DAILY_QUOTA_RE = re.compile(
    r"(PerDay|GenerateRequestsPerDay|requests\s+per\s+day|daily\s+quota|quota\s+exceeded.*day)",
    re.I,
)
MAX_BATCH_SIZE = 10
SECOND_BATCH_SIZE = 5
OK_EVIDENCE_TYPES = frozenset({"official_statement", "menu_items", "certification"})

JUDGE_SYS_PROMPT = """You verify hotels for travelers with celiac disease. One wrong "yes" can make someone sick, so be strict.
For each item you get the hotel identity (name, city, country, website) and up to 5 contextual evidence packets from pages read on that website (title, headings, zone, full paragraph, neighbors, FAQ Q&A).

Answer THREE separate questions for each item:
1. is_lodging: "yes" ONLY if this is an accommodation property (hotel, B&B, inn, resort, hostel, guesthouse, agriturismo, chalet, residence, vacation rental, lodge, campground). "no" for standalone restaurants, cafes, bars, pubs, bakeries, cheese shops, delis, tour operators, ski areas, beach clubs, dormitories, fashion shops, boardwalks.
2. is_this_hotel: "yes" ONLY if the evidence belongs to THIS exact property (not a nearby restaurant, not a sister hotel or different city on a chain site, not a chain-wide blog/article/event/wedding guide).
3. offers_gf: "yes" ONLY if the property ITSELF states it offers gluten-free / celiac-safe food or products (official statement, FAQ answer, breakfast/restaurant description, menu dishes, or celiac association certification). "On request" counts as "yes".
   - "no" for:
     * guest reviews/testimonials (first-person guest voice like "we stayed", "I am celiac"),
     * generic EU allergen info / allergy notice pages that do not explicitly confirm gluten-free food IS offered ("allergen_only"),
     * "we do not have a gluten-free/celiac menu, however we can evaluate requests" (no confirmed offer -> offers_gf="no"),
     * FAQ question mentioning gluten-free where the answer confirms ONLY vegetarian/vegan/lactose-free and omits gluten-free (offers_gf="no"),
     * pure negation ("Diet: No Gluten-free", "we do not offer gluten-free", "we do not have any gluten-free baked goods"),
     * beer/drinks/soft-drink UI filter labels only (e.g. "Fanta, Sprite, Coca-Cola", "mineral water", "Vegan Sugar free Lactose free Gluten free" applied to beverages -> offers_gf="no", evidence_type="beer_only"),
     * shampoo/cosmetics/pet food, unanswered FAQ questions, template/placeholder text, hacked/spam/parked pages,
     * generic food-culture, wedding/banquet-planning blog articles, third-person generic hotel/etiquette articles (e.g. "some hotels offer", "can typically be provided"), or past-tense one-off community event recaps (e.g. "was enjoyed by all") -> offers_gf="no", evidence_type="other_place".
   - "no" for is_lodging when:
     * farm-park cafes, wildlife attractions, pub chains without confirmed hotel rooms, or care communities without confirmed traveller accommodation.
   - "no" for is_this_hotel when:
     * supermarkets/mini-markets (e.g. "SUPER MARKET SPIROS ... Gluten Free products"), external partner pastry bars ("agreement with a pastry bar"), local delivery chains ("consegna in hotel", "delivery to the hotel"), external partner bars, or named local eateries (e.g. "Hugo's", "The Copper Pot", "Mott 32", third-person "They have..."),
     * a different branch/city of a hotel group, or an unrelated agency/retreat/guide domain.
   - "unclear" if ambiguous or insufficient context.
   - IMPORTANT: If a hotel says "we are not a gluten-free kitchen / cannot guarantee zero cross-contamination / do not have a separate kitchen, HOWEVER we offer gluten-free bread/options or can adapt our dishes" (e.g. "non abbiamo una cucina separata, ma possiamo adattare i nostri piatti"), then offers_gf="yes" AND cross_contamination="warning_stated" AND warning_quote=<exact warning sentence>. (This is distinct from "we do not have a gluten-free menu, we can evaluate requests", which is offers_gf="no".)

Field rules:
- quote: EXACT verbatim sentence copied character-for-character from a provided packet (>= 20 chars when available; never invent words, never give a lone question).
- warning_quote: EXACT verbatim cross-contamination warning sentence if present, else "".
- cross_contamination: "precautions_stated" | "warning_stated" | "not_mentioned".
- scope: list strictly from ["breakfast", "restaurant", "room_service", "packaged_products", "dedicated_gf_kitchen", "on_request"] ONLY if explicitly supported by the text.
- evidence_type: "official_statement" | "menu_items" | "certification" | "guest_review" | "other_place" | "allergen_only" | "negative" | "beer_only" | "cosmetic" | "faq_unanswered" | "template" | "hacked_spam" | "unclear".
- reason: one concise sentence explaining your verdict.
Return a JSON array with EXACTLY one object per input item and EXACTLY the same `id` values."""

JUDGE_SCHEMA: dict[str, Any] = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "id": {"type": "STRING"},
            "is_lodging": {"type": "STRING", "enum": ["yes", "no", "unclear"]},
            "is_this_hotel": {"type": "STRING", "enum": ["yes", "no", "unclear"]},
            "offers_gf": {"type": "STRING", "enum": ["yes", "no", "unclear"]},
            "evidence_type": {
                "type": "STRING",
                "enum": [
                    "official_statement", "menu_items", "certification", "guest_review",
                    "other_place", "allergen_only", "negative", "beer_only", "cosmetic",
                    "faq_unanswered", "template", "hacked_spam", "unclear",
                ],
            },
            "quote": {"type": "STRING"},
            "warning_quote": {"type": "STRING"},
            "cross_contamination": {"type": "STRING", "enum": ["precautions_stated", "warning_stated", "not_mentioned"]},
            "scope": {"type": "ARRAY", "items": {"type": "STRING"}},
            "reason": {"type": "STRING"},
        },
        "required": [
            "id", "is_lodging", "is_this_hotel", "offers_gf", "evidence_type",
            "quote", "warning_quote", "cross_contamination", "scope", "reason",
        ],
    },
}


class ApiFatalError(RuntimeError):
    """Non-transient API configuration/auth error (exits rc=1)."""


class DailyQuotaError(RuntimeError):
    """All models exhausted daily quota or suffered transient outages (exits rc=0 quota_wait)."""


def _is_daily_quota_text(txt: str) -> bool:
    if DAILY_QUOTA_RE.search(txt or ""):
        return True
    low = (txt or "").lower()
    return ("per_day" in low) or ("perday" in low) or ("requestsperday" in low)


def _probe_models(api_key: str) -> tuple[list[str], str]:
    if not api_key:
        raise ApiFatalError("GEMINI_API_KEY is missing")
    names: list[str] = []
    tok = ""
    while True:
        u = f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key={api_key}" + (
            f"&pageToken={tok}" if tok else ""
        )
        try:
            r = requests.get(u, timeout=30)
        except Exception as ex:
            raise ApiFatalError(f"Model list request failed: {ex}") from ex
        if r.status_code != 200:
            raise ApiFatalError(f"Model list returned HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        for m in j.get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                nm = m["name"].split("/")[-1]
                if re.match(r"gemini-[\d.]+-flash", nm) and not re.search(
                    r"preview|exp|image|tts|live|audio|thinking", nm
                ):
                    names.append(nm)
        tok = j.get("nextPageToken", "")
        if not tok:
            break
    if not names:
        raise ApiFatalError("No Gemini Flash/Flash-Lite models listed")

    def _ver(n: str) -> float:
        mv = re.search(r"(\d+(?:\.\d+)?)", n)
        return float(mv.group(1)) if mv else 0.0

    lites = sorted([n for n in names if "lite" in n], key=_ver, reverse=True)
    flashes = sorted([n for n in names if "lite" not in n], key=_ver, reverse=True)
    candidates = lites + flashes

    alive: list[str] = []
    quota: list[str] = []
    transient: list[str] = []
    fatal: list[str] = []
    for nm in candidates:
        body = {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 4}}
        try:
            rr = requests.post(GEMINI_API.format(m=nm), params={"key": api_key}, json=body, timeout=25)
        except Exception as ex:
            transient.append(f"{nm}:EXC:{str(ex)[:60]}")
            continue
        if rr.status_code == 200:
            alive.append(nm)
        elif rr.status_code == 429:
            if _is_daily_quota_text(rr.text) or "RESOURCE_EXHAUSTED" in rr.text:
                quota.append(nm)
            else:
                alive.append(nm)
        elif rr.status_code == 404:
            continue
        elif rr.status_code in (500, 502, 503, 504):
            transient.append(f"{nm}:HTTP_{rr.status_code}")
        else:
            fatal.append(f"{nm}:HTTP_{rr.status_code}:{rr.text[:100]}")

    if alive:
        return alive, "ok"
    if (quota or transient) and not fatal:
        return [], "daily_quota"
    raise ApiFatalError(f"No usable Gemini models. quota={quota} transient={transient} fatal={fatal}")


def _call_model_json(
    model: str,
    api_key: str,
    user_text: str,
    *,
    backoff_base: float = 2.0,
) -> tuple[Any, str]:
    body = {
        "systemInstruction": {"parts": [{"text": JUDGE_SYS_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": JUDGE_SCHEMA,
        },
    }
    last_status = ""
    for attempt in range(5):
        try:
            r = requests.post(GEMINI_API.format(m=model), params={"key": api_key}, json=body, timeout=120)
        except Exception as ex:
            last_status = f"EXC:{str(ex)[:80]}"
            if attempt < 4:
                time.sleep(min(60.0, backoff_base * (2 ** attempt)))
                continue
            return None, f"TRANSIENT:{last_status}"

        if r.status_code == 200:
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                m = re.search(r"(\[.*\])", txt, re.S)
                parsed = json.loads(m.group(1) if m else txt)
                return parsed, "ok"
            except Exception as ex:
                return None, f"BAD_JSON:{str(ex)[:80]}"

        if r.status_code == 429:
            if _is_daily_quota_text(r.text):
                return None, "DAILY_QUOTA"
            last_status = f"HTTP_429:{r.text[:100]}"
            if attempt < 4:
                md = re.search(r'"retryDelay":\s*"(\d+)', r.text)
                wait = min(60.0, (float(md.group(1)) + 2.0) if md else backoff_base * (2 ** attempt))
                time.sleep(wait)
                continue
            if "RESOURCE_EXHAUSTED" in r.text or "quota" in r.text.lower():
                return None, "DAILY_QUOTA"
            return None, f"TRANSIENT:{last_status}"

        if r.status_code in (500, 502, 503, 504):
            last_status = f"HTTP_{r.status_code}"
            if attempt < 4:
                time.sleep(min(60.0, backoff_base * (2 ** attempt)))
                continue
            return None, f"TRANSIENT:{last_status}"

        if r.status_code in (400, 401, 403):
            return None, f"FATAL_HTTP_{r.status_code}:{r.text[:120]}"
        if r.status_code == 404:
            return None, f"HTTP_404:{r.text[:120]}"
        return None, f"HTTP_{r.status_code}:{r.text[:120]}"

    return None, f"TRANSIENT:{last_status or 'RETRY_EXHAUSTED'}"


class JudgePool:
    """Manages primary and distinct second-opinion free-tier Gemini models."""

    def __init__(self, api_key: str, models: list[str], call_gap: float = 2.0) -> None:
        self.api_key = api_key
        self.models = list(models)
        self.dead: set[str] = set()
        self.drop_reasons: list[str] = []
        self.call_gap = call_gap
        self._last = 0.0

    def _pick_model(self, exclude: str = "") -> str | None:
        # Prefer lite first for primary, distinct model (preferring non-lite or another lite) for second opinion.
        cands = [m for m in self.models if m not in self.dead and m != exclude]
        if not cands:
            return None
        if exclude:
            # Prefer a different tier (e.g. flash over flash-lite) for genuine model diversity.
            diff_tier = [m for m in cands if ("lite" in m) != ("lite" in exclude)]
            return diff_tier[0] if diff_tier else cands[0]
        lites = [m for m in cands if "lite" in m]
        return lites[0] if lites else cands[0]

    def call_batch(self, items: list[dict[str, Any]], *, max_size: int = MAX_BATCH_SIZE, exclude_model: str = "") -> tuple[dict[str, dict[str, Any]], str]:
        """Validate batch size <= max_size and strict 1-to-1 ID integrity (B9)."""
        if len(items) > max_size:
            raise ValueError(f"Batch size {len(items)} exceeds limit {max_size}")
        expected_ids = [str(it["id"]) for it in items]
        prompt = format_batch_prompt(items)

        while True:
            model = self._pick_model(exclude=exclude_model)
            if not model:
                if exclude_model and len([m for m in self.models if m not in self.dead]) == 1:
                    # Only one model left alive: second-opinion cannot run right now -> pause cleanly or mark review.
                    raise DailyQuotaError(f"No distinct second model available ({self.drop_reasons})")
                raise DailyQuotaError(f"All Gemini models unavailable ({self.drop_reasons})")

            wait = self.call_gap - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)

            parsed, st = _call_model_json(model, self.api_key, prompt)
            self._last = time.monotonic()

            if st.startswith("FATAL_HTTP_"):
                raise ApiFatalError(f"Fatal Gemini API error: {model}:{st}")
            if st == "DAILY_QUOTA" or st.startswith("TRANSIENT:") or st.startswith("HTTP_404"):
                self.dead.add(model)
                self.drop_reasons.append(f"{model}:{st}")
                continue
            if st != "ok" or not isinstance(parsed, list):
                # Retry once on malformed JSON; if still bad, mark batch invalid.
                raise RuntimeError(f"Invalid batch response from {model}: {st}")

            by_id: dict[str, dict[str, Any]] = {}
            valid_integrity = True
            for obj in parsed:
                if not isinstance(obj, dict) or "id" not in obj:
                    valid_integrity = False
                    break
                oid = str(obj["id"])
                if oid in by_id:
                    valid_integrity = False
                    break
                by_id[oid] = obj

            if not valid_integrity or set(by_id.keys()) != set(expected_ids):
                raise ValueError(
                    f"Batch ID mismatch: expected {len(expected_ids)} got {len(by_id)}"
                )
            return by_id, model


def format_batch_prompt(items: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for it in items:
        pkts = it.get("packets") or []
        lines = [
            f"### id={it['id']}",
            f"hotel: {it.get('name', '')} | city: {it.get('city', '')} | country: {it.get('country_code', '')}",
            f"website: {it.get('website', '')}",
        ]
        for k, p in enumerate(pkts[:5], 1):
            lines.append(
                f"[packet {k}] zone={p.get('zone','')} lang={p.get('lang','')} url={str(p.get('page_url',''))[:180]} title={str(p.get('page_title',''))[:100]}"
            )
            if p.get("heading_path"):
                lines.append(f"headings: {str(p['heading_path'])[:200]}")
            if p.get("faq_question") or p.get("faq_answer"):
                lines.append(f"FAQ Q: {str(p.get('faq_question',''))[:300]}\nFAQ A: {str(p.get('faq_answer',''))[:700]}")
            elif p.get("prev_paragraph") or p.get("next_paragraph"):
                lines.append(
                    f"prev: {str(p.get('prev_paragraph',''))[:250]}\n"
                    f"main: {str(p.get('paragraph',''))[:1450]}\n"
                    f"next: {str(p.get('next_paragraph',''))[:250]}"
                )
            else:
                lines.append(f"main: {str(p.get('paragraph',''))[:1450]}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _llm_approves(res: dict[str, Any]) -> bool:
    """B10: Decision uses ONLY the 3 structured answers + evidence_type; NEVER confidence."""
    return (
        res.get("is_lodging") == "yes"
        and res.get("is_this_hotel") == "yes"
        and res.get("offers_gf") == "yes"
        and res.get("evidence_type") in OK_EVIDENCE_TYPES
    )


def _llm_rejects(res: dict[str, Any]) -> bool:
    return (
        res.get("is_lodging") == "no"
        or res.get("is_this_hotel") == "no"
        or res.get("offers_gf") == "no"
    )


def _apply_grounding(res: dict[str, Any], packets: list[EvidencePacket]) -> dict[str, Any]:
    """Enforce B1 (complete quote), B8 (verbatim quote), B14 (warning), B15 (scope grounding)."""
    stored_texts = [p.full_context_text() for p in packets] + [p.paragraph for p in packets] + [p.quote for p in packets]
    joined_all = " ".join(p.full_context_text() for p in packets)
    quote = str(res.get("quote") or "").strip()
    verbatim = verify_verbatim_quote(quote, stored_texts)
    faq_ans = next((p.faq_answer for p in packets if p.faq_answer), "")
    complete = is_complete_quote(quote, faq_answer=faq_ans)
    cc, wq = enforce_cross_contamination(joined_all, str(res.get("cross_contamination") or "not_mentioned"), str(res.get("warning_quote") or ""))
    scope, scope_proof = ground_scope_tags(res.get("scope") or [], joined_all)
    return {
        "quote": quote if verbatim else "",
        "quote_verbatim": verbatim,
        "quote_complete": complete,
        "cc": cc,
        "warning_quote": wq,
        "scope": scope,
        "scope_proof": scope_proof,
    }


def _call_batch_with_split(
    pool: JudgePool,
    batch: list[dict[str, Any]],
    *,
    max_size: int,
    exclude_model: str = "",
) -> tuple[dict[str, dict[str, Any]], str]:
    """Try batch; on ID-mismatch/invalid-JSON split once down to single items (B9)."""
    try:
        return pool.call_batch(batch, max_size=max_size, exclude_model=exclude_model)
    except (ValueError, RuntimeError):
        if len(batch) <= 1:
            raise
        mid = len(batch) // 2
        left, m1 = pool.call_batch(batch[:mid], max_size=max_size, exclude_model=exclude_model)
        right, m2 = pool.call_batch(batch[mid:], max_size=max_size, exclude_model=exclude_model)
        left.update(right)
        return left, m1 if m1 == m2 else f"{m1}+{m2}"


def _packet_objs(item: dict[str, Any]) -> list[EvidencePacket]:
    raw_pkts = item.get("packets") or []
    if raw_pkts:
        return [p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p) for p in raw_pkts]
    if item.get("items"):
        return packets_from_raw_snippets(
            item["items"],
            name=str(item.get("name") or ""),
            page_title=str(item.get("site_title") or ""),
        )
    return []


def judge_items(
    items: list[dict[str, Any]],
    pool: JudgePool,
    *,
    done_ids: set[str] | None = None,
    on_batch_done: Any = None,
    max_seconds: float = 7200.0,
) -> tuple[list[dict[str, Any]], str]:
    """Run full Stage-2 decision pipeline: rules -> primary(<=10) -> flagged second(<=5) -> ground."""
    t0 = time.monotonic()
    done = set(done_ids or set())
    results: list[dict[str, Any]] = []
    llm_queue: list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any]]] = []

    def _emit(rec: dict[str, Any]) -> None:
        results.append(rec)
        if on_batch_done:
            on_batch_done([rec])

    for it in items:
        iid = str(it["id"])
        if iid in done:
            continue
        pkts = _packet_objs(it)
        fetch_status = str(it.get("fetch_status") or "")
        badge = str(it.get("badge") or "")
        prior_checked = str(it.get("prior_checked") or "")

        # §4.4: Bot-blocked existing hotel with prior context
        if fetch_status == "blocked" and it.get("prior_quote") and not pkts:
            pkts = packets_from_raw_snippets(
                [{"url": str(it.get("evidence_url") or it.get("website") or ""), "snippet": str(it["prior_quote"])}],
                name=str(it.get("name") or ""),
            )
            it = {**it, "used_prior_blocked": True}
            # Check 12-month age
            if prior_checked:
                try:
                    dt = datetime.date.fromisoformat(prior_checked[:10])
                    if (datetime.date.today() - dt).days > 365:
                        _emit({"id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""), "decision": "hold", "reason": "blocked_stale_over_12m", "drop_website": False, "prior_checked": prior_checked})
                        continue
                except ValueError:
                    pass

        dec, rej_codes, rule_flags, extras = evaluate_pre_llm(it, pkts)
        if dec == "reject":
            _emit({
                "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                "decision": "rejected", "by": "rules", "reject_codes": rej_codes,
                "drop_website": bool(extras.get("drop_website")), "reason": ",".join(rej_codes),
            })
            continue
        if dec == "no_evidence":
            if badge in ("certified", "association") and not rej_codes:
                if it.get("assoc_verified") is True:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "published", "by": "association_only", "reject_codes": [],
                        "drop_website": False, "reason": "Verified association/certified badge with no contradicting site text",
                    })
                else:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "review", "by": "assoc_unverified", "reject_codes": ["assoc_unverified"],
                        "drop_website": False, "reason": "Association/certified hotel lacks verified own-site evidence or assoc_verified flag",
                    })
            elif fetch_status in ("temporary", "partial"):
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "hold", "by": "fetch_status", "reject_codes": [fetch_status],
                    "drop_website": False, "reason": f"Site status {fetch_status}; retry later",
                })
            elif fetch_status == "blocked":
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "review", "by": "fetch_status", "reject_codes": ["blocked_no_prior"],
                    "drop_website": False, "reason": "Site blocked; no fresh or prior text",
                })
            else:
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "rejected", "by": "no_evidence", "reject_codes": [fetch_status or "no_gf"],
                    "drop_website": False, "reason": f"No GF evidence ({fetch_status or 'no_gf'})",
                })
            continue

        surviving_pkts = extras.get("surviving_packets") or pkts
        llm_queue.append((it, surviving_pkts, rule_flags, extras))

    if not llm_queue:
        return results, "done"

    # Primary pass (batch <= 10, B9)
    flagged_for_second: list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any], str]] = []
    status = "done"

    try:
        for i in range(0, len(llm_queue), MAX_BATCH_SIZE):
            if (time.monotonic() - t0) >= max_seconds:
                status = "time_budget"
                break
            chunk = llm_queue[i : i + MAX_BATCH_SIZE]
            payload = [
                {
                    "id": str(it["id"]),
                    "name": it.get("name", ""),
                    "city": it.get("city", ""),
                    "country_code": it.get("country_code", ""),
                    "website": it.get("website", ""),
                    "packets": [p.to_dict() for p in pkts],
                }
                for it, pkts, _, _ in chunk
            ]
            by_id, prim_model = _call_batch_with_split(pool, payload, max_size=MAX_BATCH_SIZE)

            for it, pkts, pre_flags, extras in chunk:
                iid = str(it["id"])
                p_res = by_id[iid]
                ground = _apply_grounding(p_res, pkts)
                all_flags = sorted(set(pre_flags) | set(collect_second_opinion_flags(it, pkts, primary_res=p_res)))

                # Hard post-LLM grounding failures
                if _llm_approves(p_res) and not ground["quote_verbatim"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "rejected", "by": "verbatim_check", "reject_codes": ["quote_not_verbatim"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        "drop_website": False, "reason": "Quote did not appear verbatim in stored page text",
                    })
                    continue

                if _llm_approves(p_res) and not ground["quote_complete"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "review", "by": "quote_incomplete", "reject_codes": ["incomplete_quote"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        "quote": ground["quote"], "cc": ground["cc"], "warning_quote": ground["warning_quote"],
                        "scope": ground["scope"], "drop_website": False,
                        "reason": "Quote shorter than 20 chars or lone question",
                    })
                    continue

                # If flagged and primary did not give a clean rejection, queue for distinct second model (§4.3)
                if all_flags and not _llm_rejects(p_res):
                    flagged_for_second.append((it, pkts, all_flags, p_res, prim_model))
                    continue

                # Clean primary decision (unflagged approve, or clean reject)
                if _llm_approves(p_res):
                    final_dec = "published"
                elif _llm_rejects(p_res):
                    final_dec = "rejected"
                else:
                    final_dec = "review"
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": final_dec, "by": "primary", "primary_model": prim_model,
                    "second_model": "", "flags": all_flags, "primary": p_res,
                    "quote": ground["quote"], "quote_verbatim": ground["quote_verbatim"],
                    "cc": ground["cc"], "warning_quote": ground["warning_quote"],
                    "scope": ground["scope"], "scope_proof": ground["scope_proof"],
                    "evidence_url": pkts[0].page_url if pkts else "",
                    "checked": str(it.get("prior_checked") or "") if it.get("used_prior_blocked") else datetime.date.today().isoformat(),
                    "used_prior_blocked": bool(it.get("used_prior_blocked")),
                    "drop_website": p_res.get("evidence_type") == "hacked_spam",
                    "reason": str(p_res.get("reason") or ""),
                })

        # Second opinion pass for flagged items (batch <= 5, distinct model!)
        if status == "done" and flagged_for_second:
            # Group by primary model so exclude_model applies cleanly per batch
            by_pm: dict[str, list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any], str]]] = {}
            for row in flagged_for_second:
                by_pm.setdefault(row[4], []).append(row)

            for pm, group in by_pm.items():
                for i in range(0, len(group), SECOND_BATCH_SIZE):
                    if (time.monotonic() - t0) >= max_seconds:
                        status = "time_budget"
                        break
                    chunk = group[i : i + SECOND_BATCH_SIZE]
                    payload = [
                        {
                            "id": str(it["id"]),
                            "name": it.get("name", ""),
                            "city": it.get("city", ""),
                            "country_code": it.get("country_code", ""),
                            "website": it.get("website", ""),
                            "packets": [p.to_dict() for p in pkts],
                        }
                        for it, pkts, _, _, _ in chunk
                    ]
                    s_by_id, sec_model = _call_batch_with_split(
                        pool, payload, max_size=SECOND_BATCH_SIZE, exclude_model=pm
                    )
                    for it, pkts, all_flags, p_res, prim_model in chunk:
                        iid = str(it["id"])
                        s_res = s_by_id[iid]
                        p_yes = _llm_approves(p_res)
                        s_yes = _llm_approves(s_res)
                        p_no = _llm_rejects(p_res)
                        s_no = _llm_rejects(s_res)
                        ground = _apply_grounding(p_res if p_yes else s_res, pkts)

                        if p_yes and s_yes and ground["quote_verbatim"] and ground["quote_complete"]:
                            if "external_domain" in all_flags:
                                hname_low = str(it.get("name") or "").strip().lower()
                                hay_parts: list[str] = []
                                for p in pkts:
                                    hay_parts.append(p.paragraph)
                                    hay_parts.append(p.heading_path)
                                    hay_parts.append(p.page_url)
                                    if p.page_title.strip().lower() != hname_low:
                                        hay_parts.append(p.page_title)
                                hay = " ".join(hay_parts).lower()
                                _ext_generic = {
                                    "strandhotel", "meer", "grand", "park", "city", "beach", "royal",
                                    "palace", "central", "plaza", "hotel", "inn", "resort", "spa",
                                    "the", "and", "am", "von", "der", "des",
                                }
                                c_toks = [t for t in re.findall(r"[a-z0-9\u00c0-\u024f]{3,}", str(it.get("city") or "").lower())]
                                c_set = set(c_toks)
                                h_toks = [
                                    t for t in re.findall(r"[a-z0-9\u00c0-\u024f]{3,}", hname_low)
                                    if t not in _ext_generic and t not in c_set
                                ]
                                name_ok = bool(h_toks) and any(t in hay for t in h_toks)
                                city_ok = (not c_toks) or any(t in hay for t in c_toks)
                                final_dec = "published" if (name_ok and city_ok) else "review"
                            else:
                                final_dec = "published"
                        elif p_no and s_no:
                            final_dec = "rejected"
                        else:
                            final_dec = "review"
                        _emit({
                            "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                            "decision": final_dec, "by": "primary+second", "primary_model": prim_model,
                            "second_model": sec_model, "flags": all_flags, "primary": p_res, "second": s_res,
                            "quote": ground["quote"], "quote_verbatim": ground["quote_verbatim"],
                            "cc": ground["cc"], "warning_quote": ground["warning_quote"],
                            "scope": ground["scope"], "scope_proof": ground["scope_proof"],
                            "evidence_url": pkts[0].page_url if pkts else "",
                            "checked": str(it.get("prior_checked") or "") if it.get("used_prior_blocked") else datetime.date.today().isoformat(),
                            "used_prior_blocked": bool(it.get("used_prior_blocked")),
                            "drop_website": (p_res.get("evidence_type") == "hacked_spam") or (s_res.get("evidence_type") == "hacked_spam"),
                            "reason": f"p={p_res.get('reason','')[:120]} | s={s_res.get('reason','')[:120]}",
                        })
    except DailyQuotaError:
        status = "quota_wait"

    return results, status


def _read_jsonl(path: str) -> list[dict[str, Any]]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--status-out", default="")
    ap.add_argument("--max-minutes", type=float, default=120.0)
    args = ap.parse_args()

    items = _read_jsonl(args.inp)
    done_ids: set[str] = set()
    if os.path.exists(args.out):
        for r in _read_jsonl(args.out):
            done_ids.add(str(r["id"]))

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    try:
        models, pst = _probe_models(api_key)
    except ApiFatalError as ex:
        print(f"FATAL: {ex}", file=sys.stderr, flush=True)
        if args.status_out:
            open(args.status_out, "w", encoding="utf-8").write(json.dumps({"status": "api_error", "error": str(ex)[:200]}) + "\n")
        sys.exit(1)

    if pst == "daily_quota":
        summary = {"status": "quota_wait", "total": len(items), "done": len(done_ids)}
        if args.status_out:
            open(args.status_out, "w", encoding="utf-8").write(json.dumps(summary) + "\n")
        print(json.dumps(summary), flush=True)
        return

    pool = JudgePool(api_key, models)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "a", encoding="utf-8") as fo:
        def _flush(recs: list[dict[str, Any]]) -> None:
            for r in recs:
                fo.write(json.dumps(r, ensure_ascii=False) + "\n")
            fo.flush()

        try:
            new_recs, st = judge_items(items, pool, done_ids=done_ids, on_batch_done=_flush, max_seconds=args.max_minutes * 60.0)
        except ApiFatalError as ex:
            print(f"FATAL: {ex}", file=sys.stderr, flush=True)
            if args.status_out:
                open(args.status_out, "w", encoding="utf-8").write(json.dumps({"status": "api_error", "error": str(ex)[:200]}) + "\n")
            sys.exit(1)

    counts: dict[str, int] = {}
    all_done = _read_jsonl(args.out)
    for r in all_done:
        d = r.get("decision", "unknown")
        counts[d] = counts.get(d, 0) + 1

    def _sanitize_drop_reason(raw: str) -> str:
        s = re.sub(r"\s+", " ", raw or "").strip()
        parts = s.split(":")
        model = re.sub(r"[^A-Za-z0-9._\-]", "", parts[0])[:40]
        if len(parts) == 1:
            return model
        tag = re.sub(r"[^A-Za-z0-9_]", "", parts[1])[:24]
        if len(parts) >= 3:
            sub = re.sub(r"[^A-Za-z0-9_]", "", parts[2])[:24]
            if re.match(r"^(?:HTTP_\d{3}|EXC)$", sub):
                if sub == "EXC" and len(parts) >= 4:
                    exc = re.sub(r"[^A-Za-z0-9_]", "", parts[3])[:24]
                    return f"{model}:{tag}:{sub}:{exc}"
                return f"{model}:{tag}:{sub}"
        return f"{model}:{tag}"

    # Rule 0.7: numeric summary + model names/sanitized drop tags ONLY (never print hotel names/quotes/URLs in public logs!)
    summary = {
        "status": st,
        "total": len(items),
        "done": len(all_done),
        "processed_now": len(new_recs),
        "decisions": counts,
        "model_pool": pool.models,
        "models_alive": len(pool.models) - len(pool.dead),
        "models_dropped": len(pool.dead),
        "drop_codes": [_sanitize_drop_reason(r) for r in pool.drop_reasons],
    }
    if args.status_out:
        open(args.status_out, "w", encoding="utf-8").write(json.dumps(summary) + "\n")
    print(json.dumps(summary), flush=True)

    # Rule 0.7: if work was left undone for a non-quota non-budget error, fail loudly.
    if st not in ("done", "quota_wait", "time_budget"):
        sys.exit(1)


if __name__ == "__main__":
    main()
