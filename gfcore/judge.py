"""Stage 2 decision engine using free-tier Gemini models with strict grounding (B8-B23, §4.3, §4.4).

Guarantees:
- MAX_BATCH_SIZE = 10 (primary), SECOND_BATCH_SIZE = 5 (flagged second opinion) (B9).
- Strict 1-to-1 batch ID integrity check; mismatched IDs invalidate batch and retry (B9).
- ZERO use of `confidence` in any decision (B10).
- Structured decision fields: `is_lodging`, `is_this_hotel`, `offers_gf`,
  `page_kind` (B16), `provider` (B17), `commitment` (B19), `location_match` (B20).
- Distinct second model called ONLY when rule flags exist (§4.3 item 3).
- Disagreement between primary and second model -> `review` (§4.3 item 4).
- `nearby_or_local_heading` (B17) and `country_mismatch` (B20) cannot be overridden by second model.
- B13 verified associations bypass the LLM unless own-site text contradicts them (B23).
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
from gfcore.keywords import KW
from gfcore.rules import (
    ALL_PAGE_KINDS,
    NEGATIVE_NO_OFFER_RE,
    NOT_SUITABLE_CELIAC_RE,
    PUBLISHABLE_PAGE_KINDS,
    REJECT_PAGE_KINDS,
    REVIEW_PAGE_KINDS,
    TECHNICAL_REVIEW_CODES,
    _domain_of,
    _has_pure_positive_gf,
    _norm_sub,
    _own_domains,
    _reg_domain,
    check_b24_post_llm_gate,
    check_b25_identity_gate,
    collect_second_opinion_flags,
    enforce_cross_contamination,
    ensure_quote_has_kw,
    evaluate_pre_llm,
    ground_scope_tags,
    is_b13_verified_association,
    is_complete_quote,
    snap_verbatim_quote,
    tidy_quote,
)

GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
DAILY_QUOTA_RE = re.compile(
    r"(PerDay|GenerateRequestsPerDay|requests\s+per\s+day|daily\s+quota|quota\s+exceeded.*day)",
    re.I,
)
MINUTE_QUOTA_RE = re.compile(
    r"(?:PerMinute|per_minute|RequestsPerMinute|TokensPerMinute|\bRPM\b|\bTPM\b)",
    re.I,
)
_GEMMA_PLAIN_MODELS: set[str] = set()
MAX_BATCH_SIZE = 10
SECOND_BATCH_SIZE = 5
OK_EVIDENCE_TYPES = frozenset({"official_statement", "menu_items", "certification"})
NON_OVERRIDABLE_REVIEW_FLAGS = frozenset({"nearby_or_local_heading", "country_mismatch"})
PROVIDER_VALUES = ("this_hotel", "other_business", "unclear")
COMMITMENT_VALUES = ("offers", "on_request_yes", "contact_only", "none")
LOCATION_MATCH_VALUES = ("yes", "different_city", "different_country", "unclear")

JUDGE_SYS_PROMPT = """You verify hotels for travelers with celiac disease. One wrong "yes" can make someone sick, so be strict.
For each item you get the hotel identity (name, city, country, website, optional final_url and site_addresses) and up to 5 contextual evidence packets from pages read on that website (title, headings, zone, full paragraph, neighbors, FAQ Q&A).

Answer ALL structured questions separately for each item:
1. is_lodging: "yes" ONLY if this is an accommodation property (hotel, B&B, inn, resort, hostel, guesthouse, agriturismo, chalet, residence, vacation rental, lodge, campground). "no" for standalone restaurants, cafes, bars, pubs, bakeries, cheese shops, delis, tour operators, ski areas, beach clubs, dormitories, fashion shops, boardwalks, farm-park cafes, wildlife attractions, care communities without confirmed traveller accommodation.
2. is_this_hotel: "yes" ONLY if the evidence belongs to THIS exact property (not a nearby restaurant, not a sister hotel or different city on a chain site, not a chain-wide blog/article/event/wedding guide, not an unrelated agency/retreat/guide domain).
3. offers_gf: "yes" ONLY if the property ITSELF states it offers gluten-free / celiac-safe food or products (official statement, FAQ answer, breakfast/restaurant description, menu dishes, or celiac association certification). Confirmed "on request" counts as "yes".
   - "no" for:
     * guest reviews/testimonials (first-person guest voice like "we stayed", "I am celiac"),
     * generic EU allergen info / allergy notice pages that do not explicitly confirm gluten-free food IS offered ("allergen_only"),
     * "we do not have a gluten-free/celiac menu, however we can evaluate requests" (no confirmed offer -> offers_gf="no", commitment="contact_only"),
     * "not suitable for celiacs / coeliacs" in any language -> offers_gf="no", commitment="none",
     * FAQ question mentioning gluten-free where the answer confirms ONLY vegetarian/vegan/lactose-free and omits gluten-free (offers_gf="no"),
     * pure negation ("Diet: No Gluten-free", "we do not offer gluten-free", "we do not have any gluten-free baked goods"),
     * beer/drinks/soft-drink UI filter labels only (e.g. "Fanta, Sprite, Coca-Cola", "mineral water", "Vegan Sugar free Lactose free Gluten free" applied to beverages -> offers_gf="no", evidence_type="beer_only"),
     * shampoo/cosmetics/pet food, unanswered FAQ questions, template/placeholder text, hacked/spam/parked pages,
     * generic food-culture, wedding/banquet-planning blog articles, third-person generic hotel/etiquette articles, or past-tense one-off community event recaps.
   - "unclear" if ambiguous or insufficient context.
   - A hotel restaurant/breakfast menu marking specific dishes with 'GF', 'GFO', 'Gluten-Free', 'Sin gluten', 'Senza glutine', 'Sem glúten', or similar dietary legend/tags IS valid evidence: set offers_gf="yes", commitment="offers", evidence_type="menu_items".
   - IMPORTANT: If a hotel says "we are not a gluten-free kitchen / cannot guarantee zero cross-contamination / do not have a separate kitchen, HOWEVER we offer gluten-free bread/options or can adapt our dishes", then offers_gf="yes", commitment="offers" (or "on_request_yes"), cross_contamination="warning_stated", warning_quote=<exact warning sentence>. (This is distinct from "not suitable for celiacs", which is offers_gf="no", commitment="none", and distinct from "contact us to discuss", which is commitment="contact_only".)
4. page_kind (pick the single best description of the evidence page):
   - "hotel_dining": this hotel's own regular restaurant, breakfast, dining, or menu page/PDF.
   - "faq": this hotel's official FAQ page/section.
   - "services": this hotel's own amenities/services/facilities/homepage/about/booking-info page.
   - "rooms": this hotel's rooms/packages/stays page describing its own food/breakfast.
   - "job": recruitment, jobs, careers, chef/staff vacancy listing.
   - "one_off_event": seasonal/holiday/Christmas/New Year/Easter/wedding/banquet/catering/special event menu or past event recap.
   - "article": blog post, news article, magazine/guide/tips/culture/etiquette essay.
   - "nearby_guide": local dining guide, nearby/surrounding restaurants or cafes list, things-to-do page.
   - "other_property": page belonging to a different branch, sister hotel, or different property/city on a chain or multi-property site.
   - "template": autogenerated placeholder or Booking/OTA-style template blurb.
   - "guest_review": guest review, testimonial, rating snippet, or forum comment.
   - "directory": aggregator or multi-property directory listing page.
5. provider (who actually prepares/supplies the gluten-free food?):
   - "this_hotel": this exact hotel/accommodation itself.
   - "other_business": a separate/nearby restaurant, cafe, partner bakery/pastry bar, supermarket, external catering firm, or delivery chain (even when listed on the hotel's own dining page).
   - "unclear": text does not clearly establish who provides it.
6. commitment (how strongly does the hotel commit to offering gluten-free food?):
   - "offers": clearly states gluten-free options/menu/products are offered/available.
   - "on_request_yes": explicitly confirms gluten-free food IS available on request / with advance notice.
   - "contact_only": ONLY invites guests to contact/email/notify them ("ask us", "contact us in advance", "we can evaluate/check") WITHOUT confirming they actually provide gluten-free food.
   - "none": negation, "not suitable for celiacs", unrelated mention, or no offer at all.
7. location_match (compare page address, site_addresses, city, and final_url country TLD against the hotel's city and country):
   - "yes": matches this hotel's city and country (minor spelling, accents, exonyms like Rome/Roma or Krakow/Kraków, or same-municipality suburbs count as "yes").
   - "different_city": the page/address clearly identifies a different, unrelated city.
   - "different_country": the page/address or country-specific website clearly belongs to a different country.
   - "unclear": insufficient location info on the page to verify or contradict.

Field rules:
- quote: EXACT verbatim sentence copied character-for-character from a provided packet (>= 20 chars when available; include a gluten-free/celiac keyword; for FAQ answers lacking the keyword, copy both the question and answer).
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
            "page_kind": {"type": "STRING", "enum": list(ALL_PAGE_KINDS)},
            "provider": {"type": "STRING", "enum": list(PROVIDER_VALUES)},
            "commitment": {"type": "STRING", "enum": list(COMMITMENT_VALUES)},
            "location_match": {"type": "STRING", "enum": list(LOCATION_MATCH_VALUES)},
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
            "id", "is_lodging", "is_this_hotel", "offers_gf",
            "page_kind", "provider", "commitment", "location_match",
            "evidence_type", "quote", "warning_quote",
            "cross_contamination", "scope", "reason",
        ],
    },
}


class ApiFatalError(RuntimeError):
    """Non-transient API configuration/auth error (exits rc=1)."""


class DailyQuotaError(RuntimeError):
    """All eligible models exhausted daily quota (exits rc=0 quota_wait)."""


class ModelCooldownWait(RuntimeError):
    """All eligible non-dead models are currently cooling down after transient errors."""

    def __init__(self, wait_seconds: float, message: str = "") -> None:
        self.wait_seconds = float(wait_seconds)
        super().__init__(message or f"Eligible models cooling down ({wait_seconds:.1f}s)")


def _is_daily_quota_text(txt: str) -> bool:
    if DAILY_QUOTA_RE.search(txt or ""):
        return True
    low = (txt or "").lower()
    return ("per_day" in low) or ("perday" in low) or ("requestsperday" in low)


def _is_minute_quota_text(txt: str) -> bool:
    return bool(MINUTE_QUOTA_RE.search(txt or ""))


def _is_gemma_unsupported_param_text(txt: str) -> bool:
    low = (txt or "").lower()
    return any(
        tok in low
        for tok in (
            "developer instruction",
            "systeminstruction",
            "system instruction",
            "json mode",
            "responsemimetype",
            "responseschema",
            "response_schema",
            "response_mime_type",
        )
    )


def _strip_thought_blocks(txt: str) -> str:
    cleaned = re.sub(r"<\|thought\|>.*?<\|/thought\|>", "", txt, flags=re.S | re.I)
    cleaned = re.sub(r"<thought>.*?</thought>", "", cleaned, flags=re.S | re.I)
    return cleaned.strip()


def _probe_models_ex(api_key: str) -> tuple[list[str], list[str], str]:
    """Return (alive_models, transient_models, status). Transient models join on initial cooldown (G9)."""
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
    transient_names: list[str] = []
    transient_tags: list[str] = []
    fatal: list[str] = []
    for nm in candidates:
        body = {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 4}}
        try:
            rr = requests.post(GEMINI_API.format(m=nm), params={"key": api_key}, json=body, timeout=25)
        except Exception as ex:
            transient_names.append(nm)
            transient_tags.append(f"{nm}:EXC:{str(ex)[:60]}")
            continue
        if rr.status_code == 200:
            alive.append(nm)
        elif rr.status_code == 429:
            if _is_daily_quota_text(rr.text):
                quota.append(nm)
            elif _is_minute_quota_text(rr.text):
                alive.append(nm)
            elif "RESOURCE_EXHAUSTED" in rr.text:
                quota.append(nm)
            else:
                alive.append(nm)
        elif rr.status_code == 404:
            continue
        elif rr.status_code in (500, 502, 503, 504):
            transient_names.append(nm)
            transient_tags.append(f"{nm}:HTTP_{rr.status_code}")
        else:
            fatal.append(f"{nm}:HTTP_{rr.status_code}:{rr.text[:100]}")

    if alive:
        return alive, transient_names, "ok"
    if (quota or transient_tags) and not fatal:
        return [], [], "daily_quota"
    raise ApiFatalError(f"No usable Gemini models. quota={quota} transient={transient_tags} fatal={fatal}")


def _probe_models(api_key: str) -> tuple[list[str], str]:
    alive, _transient, st = _probe_models_ex(api_key)
    return alive, st


def _call_model_json(
    model: str,
    api_key: str,
    user_text: str,
    *,
    backoff_base: float = 2.0,
) -> tuple[Any, str]:
    use_plain = model in _GEMMA_PLAIN_MODELS

    def _build_body(plain: bool) -> dict[str, Any]:
        if plain:
            combined = (
                f"{JUDGE_SYS_PROMPT}\n\n"
                "IMPORTANT: Return ONLY a valid JSON array matching the required fields "
                "(no markdown commentary, no extra keys).\n\n"
                f"{user_text}"
            )
            return {
                "contents": [{"role": "user", "parts": [{"text": combined}]}],
                "generationConfig": {"temperature": 0},
            }
        return {
            "systemInstruction": {"parts": [{"text": JUDGE_SYS_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "responseSchema": JUDGE_SCHEMA,
            },
        }

    body = _build_body(use_plain)
    last_status = ""
    plain_retried = False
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
                txt = _strip_thought_blocks(txt)
                m = re.search(r"(\[.*\])", txt, re.S)
                parsed = json.loads(m.group(1) if m else txt)
                return parsed, "ok"
            except Exception as ex:
                return None, f"BAD_JSON:{str(ex)[:80]}"

        if r.status_code == 429:
            if _is_daily_quota_text(r.text):
                return None, "DAILY_QUOTA"
            if _is_minute_quota_text(r.text):
                last_status = "HTTP_429_RPM"
                if attempt < 4:
                    md = re.search(r'"retryDelay":\s*"(\d+)', r.text)
                    wait = min(60.0, (float(md.group(1)) + 2.0) if md else backoff_base * (2 ** attempt))
                    time.sleep(wait)
                    continue
                return None, "TRANSIENT:HTTP_429_RPM"
            md = re.search(r'"retryDelay":\s*"(\d+)', r.text)
            has_short_delay = bool(md and float(md.group(1)) <= 120.0)
            last_status = f"HTTP_429:{r.text[:100]}"
            if attempt < 4:
                wait = min(60.0, (float(md.group(1)) + 2.0) if md else backoff_base * (2 ** attempt))
                time.sleep(wait)
                continue
            if "RESOURCE_EXHAUSTED" in r.text and not has_short_delay:
                return None, "DAILY_QUOTA"
            return None, f"TRANSIENT:{last_status}"

        if r.status_code in (500, 502, 503, 504):
            last_status = f"HTTP_{r.status_code}"
            if attempt < 4:
                time.sleep(min(60.0, backoff_base * (2 ** attempt)))
                continue
            return None, f"TRANSIENT:{last_status}"

        if r.status_code == 400 and model.lower().startswith("gemma") and not use_plain and not plain_retried:
            if _is_gemma_unsupported_param_text(r.text):
                _GEMMA_PLAIN_MODELS.add(model)
                use_plain = True
                plain_retried = True
                body = _build_body(True)
                continue

        if r.status_code in (400, 401, 403):
            return None, f"FATAL_HTTP_{r.status_code}:{r.text[:120]}"
        if r.status_code == 404:
            return None, f"HTTP_404:{r.text[:120]}"
        return None, f"HTTP_{r.status_code}:{r.text[:120]}"

    return None, f"TRANSIENT:{last_status or 'RETRY_EXHAUSTED'}"


class JudgePool:
    """Manages primary and distinct second-opinion free-tier models with G9 transient cooldown."""

    def __init__(
        self,
        api_key: str,
        models: list[str],
        call_gap: float = 2.0,
        *,
        cooldown_schedule: tuple[float, ...] = (120.0, 300.0, 600.0),
        initial_cooldown: list[str] | None = None,
        clock: Any = time.monotonic,
        sleep_fn: Any = time.sleep,
        preferred_primary: str = "",
    ) -> None:
        self.api_key = api_key
        self.models = list(models)
        self.dead: set[str] = set()
        self.drop_reasons: list[str] = []
        self.transient_events: list[str] = []
        self.transient_strikes: dict[str, int] = {}
        self.cooldown_until: dict[str, float] = {}
        self.cooldown_schedule = tuple(cooldown_schedule) if cooldown_schedule else (120.0, 300.0, 600.0)
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.call_gap = call_gap
        self.preferred_primary = preferred_primary.strip()
        self._last = 0.0

        now = self.clock()
        for nm in initial_cooldown or []:
            if nm and nm not in self.models:
                self.models.append(nm)
            if nm:
                self.transient_strikes[nm] = 1
                self.cooldown_until[nm] = now + self.cooldown_schedule[0]
                self.transient_events.append(f"{nm}:PROBE_TRANSIENT")

    def record_success(self, model: str) -> None:
        self.transient_strikes[model] = 0
        self.cooldown_until.pop(model, None)

    def record_transient(self, model: str, reason: str) -> float:
        strikes = self.transient_strikes.get(model, 0) + 1
        self.transient_strikes[model] = strikes
        idx = min(strikes - 1, len(self.cooldown_schedule) - 1)
        delay = float(self.cooldown_schedule[idx])
        self.cooldown_until[model] = self.clock() + delay
        self.transient_events.append(f"{model}:{reason}")
        return delay

    def record_daily_dead(self, model: str, reason: str) -> None:
        self.dead.add(model)
        self.cooldown_until.pop(model, None)
        self.drop_reasons.append(f"{model}:{reason}")

    def next_ready_wait(self, exclude: str = "") -> float | None:
        """Return 0.0 if an eligible model is ready now, seconds until earliest recovery, or None if all dead."""
        eligible = [m for m in self.models if m not in self.dead and m != exclude]
        if not eligible:
            return None
        now = self.clock()
        waits = [max(0.0, self.cooldown_until.get(m, 0.0) - now) for m in eligible]
        return min(waits)

    def _pick_model(self, exclude: str = "") -> str | None:
        now = self.clock()
        cands = [
            m for m in self.models
            if m not in self.dead and m != exclude and self.cooldown_until.get(m, 0.0) <= now
        ]
        if not cands:
            return None
        if exclude:
            # Prefer a different model family/tier for genuine second-opinion diversity.
            diff_tier = [
                m for m in cands
                if (("gemma" in m.lower()) != ("gemma" in exclude.lower()))
                or (("lite" in m.lower()) != ("lite" in exclude.lower()))
            ]
            return diff_tier[0] if diff_tier else cands[0]
        if self.preferred_primary and self.preferred_primary in cands:
            return self.preferred_primary
        lites = [m for m in cands if "lite" in m.lower()]
        return lites[0] if lites else cands[0]

    def call_batch(
        self,
        items: list[dict[str, Any]],
        *,
        max_size: int = MAX_BATCH_SIZE,
        exclude_model: str = "",
        deadline: float | None = None,
        allow_wait: bool = True,
    ) -> tuple[dict[str, dict[str, Any]], str]:
        """Validate batch size <= max_size and strict 1-to-1 ID integrity (B9) with G9 transient cooldown."""
        if len(items) > max_size:
            raise ValueError(f"Batch size {len(items)} exceeds limit {max_size}")
        expected_ids = [str(it["id"]) for it in items]
        prompt = format_batch_prompt(items)

        while True:
            model = self._pick_model(exclude=exclude_model)
            if not model:
                wait_sec = self.next_ready_wait(exclude=exclude_model)
                if wait_sec is None:
                    if exclude_model and len([m for m in self.models if m not in self.dead]) >= 1:
                        raise DailyQuotaError(f"No distinct second model available ({self.drop_reasons})")
                    raise DailyQuotaError(f"All Gemini models unavailable ({self.drop_reasons})")
                if not allow_wait:
                    raise ModelCooldownWait(wait_sec)
                if deadline is not None and (self.clock() + wait_sec) >= deadline:
                    raise ModelCooldownWait(wait_sec, f"Cooldown {wait_sec:.1f}s exceeds deadline")
                if wait_sec > 0:
                    self.sleep_fn(wait_sec)
                continue

            wait = self.call_gap - (self.clock() - self._last)
            if wait > 0:
                self.sleep_fn(wait)

            parsed, st = _call_model_json(model, self.api_key, prompt)
            self._last = self.clock()

            if st.startswith("FATAL_HTTP_"):
                raise ApiFatalError(f"Fatal Gemini API error: {model}:{st}")
            if st == "DAILY_QUOTA" or st.startswith("HTTP_404"):
                self.record_daily_dead(model, st)
                continue
            if st.startswith("TRANSIENT:"):
                self.record_transient(model, st)
                continue
            if st != "ok" or not isinstance(parsed, list):
                raise RuntimeError(f"Invalid batch response from {model}: {st}")

            self.record_success(model)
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
        furl = str(it.get("final_url") or "").strip()
        if furl and furl.rstrip("/") != str(it.get("website") or "").strip().rstrip("/"):
            lines.append(f"final_url: {furl[:200]}")
        addrs = it.get("site_addresses") or []
        if isinstance(addrs, list) and addrs:
            parts = []
            for a in addrs[:3]:
                if not isinstance(a, dict):
                    continue
                bits = [str(a.get(k) or "").strip() for k in ("locality", "region", "country") if str(a.get(k) or "").strip()]
                if bits:
                    pt = str(a.get("parent_type") or "").strip()
                    parts.append(f"{', '.join(bits)}" + (f" [{pt}]" if pt else ""))
            if parts:
                lines.append("site_addresses: " + " | ".join(parts))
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


def _structured_meta(res: dict[str, Any]) -> dict[str, str]:
    return {
        "page_kind": str(res.get("page_kind") or ""),
        "provider": str(res.get("provider") or ""),
        "commitment": str(res.get("commitment") or ""),
        "location_match": str(res.get("location_match") or ""),
    }


def _classify_llm_verdict(res: dict[str, Any]) -> tuple[str, list[str]]:
    """B10, B16, B17, B19, B20: Deterministic code decision from structured fields ONLY."""
    pk = str(res.get("page_kind") or "").strip().lower()
    prov = str(res.get("provider") or "").strip().lower()
    comm = str(res.get("commitment") or "").strip().lower()
    loc = str(res.get("location_match") or "").strip().lower()
    ev = str(res.get("evidence_type") or "").strip().lower()

    rej_reasons: list[str] = []
    if res.get("is_lodging") == "no":
        rej_reasons.append("is_lodging_no")
    if res.get("is_this_hotel") == "no":
        rej_reasons.append("is_this_hotel_no")
    if res.get("offers_gf") == "no":
        rej_reasons.append("offers_gf_no")
    if pk in REJECT_PAGE_KINDS:
        rej_reasons.append(f"page_kind:{pk}")
    if prov == "other_business":
        rej_reasons.append("provider:other_business")
    if comm == "none":
        rej_reasons.append("commitment:none")
    if ev not in OK_EVIDENCE_TYPES and ev != "unclear":
        rej_reasons.append(f"evidence_type:{ev}")
    # B26: hotel menu explicitly classified as menu_items but model toggled offers_gf=no/commitment=none -> review
    if (
        ev == "menu_items"
        and res.get("is_lodging") == "yes"
        and res.get("is_this_hotel") == "yes"
        and pk in PUBLISHABLE_PAGE_KINDS
        and prov != "other_business"
        and res.get("offers_gf") == "no"
        and set(rej_reasons) <= {"offers_gf_no", "commitment:none"}
    ):
        return "review", ["menu_items_contradiction"]
    if rej_reasons:
        return "rejected", rej_reasons

    rev_reasons: list[str] = []
    if pk in REVIEW_PAGE_KINDS:
        rev_reasons.append(f"page_kind:{pk}")
    if comm == "contact_only":
        rev_reasons.append("commitment:contact_only")
    if prov == "unclear":
        rev_reasons.append("provider:unclear")
    if loc in ("different_city", "different_country"):
        rev_reasons.append(f"location_match:{loc}")
    if res.get("is_lodging") == "unclear":
        rev_reasons.append("is_lodging_unclear")
    if res.get("is_this_hotel") == "unclear":
        rev_reasons.append("is_this_hotel_unclear")
    if res.get("offers_gf") == "unclear":
        rev_reasons.append("offers_gf_unclear")
    if ev == "unclear":
        rev_reasons.append("evidence_type:unclear")
    if pk not in PUBLISHABLE_PAGE_KINDS:
        rev_reasons.append(f"page_kind_invalid:{pk}")
    if comm not in ("offers", "on_request_yes"):
        rev_reasons.append(f"commitment_invalid:{comm}")
    if prov != "this_hotel":
        rev_reasons.append(f"provider_invalid:{prov}")
    if loc not in ("yes", "unclear"):
        rev_reasons.append(f"location_match_invalid:{loc}")
    if rev_reasons:
        return "review", rev_reasons

    return "publish_candidate", []


def _apply_grounding(res: dict[str, Any], packets: list[EvidencePacket]) -> dict[str, Any]:
    """Enforce B1 (complete), B8/B23 (verbatim snap >=90%), B14 (warning), B15 (scope), B18 (not suitable), B22 (KW)."""
    stored_texts = (
        [p.full_context_text() for p in packets]
        + [p.paragraph for p in packets]
        + [p.quote for p in packets]
        + [f"{p.faq_question} {p.faq_answer}".strip() for p in packets if p.faq_question or p.faq_answer]
    )
    joined_all = " ".join(p.full_context_text() for p in packets)
    raw_quote = str(res.get("quote") or "").strip()
    snapped_q, verbatim = snap_verbatim_quote(raw_quote, stored_texts, min_ratio=0.90)
    if verbatim:
        kw_q, has_kw = ensure_quote_has_kw(snapped_q, packets)
        final_q = tidy_quote(kw_q if has_kw else snapped_q, packets)  # B32
    else:
        has_kw = False
        final_q = ""
    faq_ans = next((p.faq_answer for p in packets if p.faq_answer), "")
    complete = is_complete_quote(final_q, faq_answer=faq_ans) if verbatim else False
    raw_wq = str(res.get("warning_quote") or "")
    cc, wq = enforce_cross_contamination(joined_all, str(res.get("cross_contamination") or "not_mentioned"), raw_wq)
    not_suitable = bool(NOT_SUITABLE_CELIAC_RE.search(f"{joined_all} {final_q} {wq}"))
    scope, scope_proof = ground_scope_tags(res.get("scope") or [], joined_all)
    return {
        "quote": final_q,
        "quote_verbatim": verbatim,
        "quote_has_kw": has_kw,
        "quote_complete": complete,
        "not_suitable_celiac": not_suitable,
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
    deadline: float | None = None,
    allow_wait: bool = True,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Try batch; on ID-mismatch/invalid-JSON split once down to single items (B9)."""
    try:
        return pool.call_batch(
            batch,
            max_size=max_size,
            exclude_model=exclude_model,
            deadline=deadline,
            allow_wait=allow_wait,
        )
    except (DailyQuotaError, ModelCooldownWait, ApiFatalError):
        raise
    except (ValueError, RuntimeError):
        if len(batch) <= 1:
            raise
        mid = len(batch) // 2
        left, m1 = pool.call_batch(
            batch[:mid],
            max_size=max_size,
            exclude_model=exclude_model,
            deadline=deadline,
            allow_wait=allow_wait,
        )
        right, m2 = pool.call_batch(
            batch[mid:],
            max_size=max_size,
            exclude_model=exclude_model,
            deadline=deadline,
            allow_wait=allow_wait,
        )
        left.update(right)
        return left, m1 if m1 == m2 else f"{m1}+{m2}"


def _packet_objs(item: dict[str, Any]) -> list[EvidencePacket]:
    raw_pkts = item.get("packets") or []
    if raw_pkts:
        return [p if isinstance(p, EvidencePacket) else EvidencePacket.from_dict(p) for p in raw_pkts]
    # B21: NEVER fall back to legacy `items` whenever a crawl ran (fetch_status != "").
    if str(item.get("fetch_status") or "") == "" and item.get("items"):
        return packets_from_raw_snippets(
            item["items"],
            name=str(item.get("name") or ""),
            page_title=str(item.get("site_title") or ""),
        )
    return []


def _pick_evidence_packet(pkts: list[EvidencePacket], quote: str) -> EvidencePacket | None:
    if not pkts:
        return None
    nq = _norm_sub(quote)[:60]
    if nq:
        for p in pkts:
            if nq in _norm_sub(p.full_context_text()) or nq in _norm_sub(p.quote):
                return p
    return pkts[0]


def _prefer_prior_quote(ground: dict[str, Any], it: dict[str, Any], pkts: list[EvidencePacket]) -> dict[str, Any]:
    """B30: model said yes but its own quote is unusable -> fall back to the still-verbatim prior quote.

    Only for existing live hotels and never when a not-suitable statement was found.
    """
    if ground["not_suitable_celiac"] or not it.get("is_live_hotel"):
        return ground
    if ground["quote_verbatim"] and ground["quote_has_kw"] and ground["quote_complete"]:
        return ground
    from gfcore.rules import should_preserve_prior_quote

    pq = str(it.get("prior_quote") or "").strip()
    if not pq or not should_preserve_prior_quote(pq, pkts):
        return ground
    out = dict(ground)
    out.update(quote=pq, quote_verbatim=True, quote_has_kw=True, quote_complete=True)
    return out


def _apply_b24_b25_gate(
    it: dict[str, Any],
    pkts: list[EvidencePacket],
    quote: str,
    decision_by: str,
) -> list[str]:
    ev_pkt = _pick_evidence_packet(pkts, quote)
    ev_url = ev_pkt.page_url if ev_pkt else str(it.get("evidence_url") or "")
    hpath = ev_pkt.heading_path if ev_pkt else ""
    ctx = ev_pkt.full_context_text() if ev_pkt else ""
    b24 = check_b24_post_llm_gate(ev_url, hpath, quote, ctx)
    b25 = check_b25_identity_gate(
        it, pkts, it.get("site_identity"), evidence_url=ev_url, decision_by=decision_by
    )
    return sorted(set(b24) | set(b25))


def judge_items(
    items: list[dict[str, Any]],
    pool: JudgePool,
    *,
    done_ids: set[str] | None = None,
    on_batch_done: Any = None,
    max_seconds: float = 7200.0,
    primary_batch_size: int = MAX_BATCH_SIZE,
) -> tuple[list[dict[str, Any]], str]:
    """Run full Stage-2 decision pipeline: rules -> B13 assoc bypass -> primary(<=10) -> flagged second(<=5) -> ground."""
    t0 = pool.clock()
    deadline = t0 + max_seconds
    primary_bs = max(1, min(MAX_BATCH_SIZE, int(primary_batch_size)))
    done = set(done_ids or set())
    results: list[dict[str, Any]] = []
    llm_queue: list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any]]] = []

    def _emit(rec: dict[str, Any]) -> None:
        results.append(rec)
        if on_batch_done:
            on_batch_done([rec])

    def _payload_row(it: dict[str, Any], pkts: list[EvidencePacket]) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": str(it["id"]),
            "name": it.get("name", ""),
            "city": it.get("city", ""),
            "country_code": it.get("country_code", ""),
            "website": it.get("website", ""),
            "packets": [p.to_dict() for p in pkts],
        }
        if it.get("final_url"):
            row["final_url"] = it.get("final_url")
        if it.get("site_addresses"):
            row["site_addresses"] = it.get("site_addresses")
        return row

    for it in items:
        iid = str(it["id"])
        if iid in done:
            continue
        pkts = _packet_objs(it)
        fetch_status = str(it.get("fetch_status") or "")
        badge = str(it.get("badge") or "")
        prior_checked = str(it.get("prior_checked") or "")

        # B21 + A12 + §4.4: Legacy prior_quote fallback for blocked live hotels, or temporary/partial live hotels after >=3 attempts.
        site_attempts = int(it.get("site_attempts") or 1)
        allow_prior = bool(it.get("is_live_hotel", False)) and (
            fetch_status == "blocked"
            or (fetch_status in ("temporary", "partial") and site_attempts >= 3)
        )
        if allow_prior and it.get("prior_quote") and not pkts:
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
                        _emit({
                            "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                            "decision": "hold", "by": "fetch_status", "reason": "blocked_stale_over_12m",
                            "drop_website": False, "prior_checked": prior_checked,
                        })
                        continue
                except ValueError:
                    pass

        dec, rej_codes, rule_flags, extras = evaluate_pre_llm(it, pkts)
        fatal_rej = bool(
            {"hacked_spam", "ota_or_social_website", "non_lodging", "member_recommendation", "assoc_mismatch"}
            & set(rej_codes)
        )

        # B23: Verified B13 association records bypass the LLM unless own-site text contradicts them.
        assoc_ok, _ = is_b13_verified_association(it, pkts)
        if assoc_ok and not fatal_rej:
            own_doms = _own_domains(it)
            own_pkts = [p for p in pkts if _reg_domain(_domain_of(p.page_url)) in own_doms] if own_doms else []
            has_contra = any(
                NOT_SUITABLE_CELIAC_RE.search(p.full_context_text())
                or (
                    NEGATIVE_NO_OFFER_RE.search(p.full_context_text())
                    and not _has_pure_positive_gf(p.full_context_text())
                )
                for p in own_pkts
            )
            if has_contra:
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "review", "by": "assoc_site_contradiction",
                    "reject_codes": ["assoc_site_contradiction"],
                    "drop_website": False,
                    "reason": "Verified association/certified hotel has contradicting own-site text",
                })
            else:
                aq_raw = str(it.get("prior_quote") or "")
                aq, aq_ok = ensure_quote_has_kw(aq_raw, own_pkts or pkts) if aq_raw else ("", False)
                if not aq_ok and own_pkts:
                    aq, aq_ok = ensure_quote_has_kw(own_pkts[0].quote, own_pkts)
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "published", "by": "association_b13", "reject_codes": [],
                    "quote": aq if aq_ok else "",
                    "evidence_url": str(it.get("evidence_url") or (own_pkts[0].page_url if own_pkts else it.get("website") or "")),
                    "checked": datetime.date.today().isoformat(),
                    "used_prior_blocked": False,
                    "drop_website": False,
                    "reason": "Verified B13 association/certified badge with no contradicting own-site text",
                })
            continue

        # B18 defense-in-depth: if ANY non-review own-site packet states "not suitable for celiacs", reject hotel.
        if dec == "pass_to_llm" and pkts:
            own_doms = _own_domains(it)
            check_pkts = [
                p for p in pkts
                if p.zone != "review" and (not own_doms or _reg_domain(_domain_of(p.page_url)) in own_doms)
            ]
            if any(NOT_SUITABLE_CELIAC_RE.search(p.full_context_text()) for p in check_pkts):
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "rejected", "by": "rules", "reject_codes": ["not_suitable_celiac"],
                    "drop_website": False, "reason": "not_suitable_celiac",
                })
                continue

        if dec == "reject":
            # B26 (§4.4): live blocked hotel failing ONLY tiny_quote keeps old checked date
            if (
                it.get("used_prior_blocked")
                and set(rej_codes) == {"tiny_quote"}
                and KW.search(str(it.get("prior_quote") or ""))
            ):
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "published", "by": "blocked_prior_b26", "reject_codes": [],
                    "quote": str(it.get("prior_quote") or "").strip(),
                    "evidence_url": str(it.get("evidence_url") or it.get("website") or ""),
                    "checked": prior_checked,
                    "used_prior_blocked": True,
                    "drop_website": False,
                    "reason": "Blocked live hotel with short prior quote preserved under old check date (B26)",
                })
                continue
            # B26: technical failure codes emit review, never silent reject
            if rej_codes and set(rej_codes) <= TECHNICAL_REVIEW_CODES:
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "review", "by": "rules_technical", "reject_codes": rej_codes,
                    "drop_website": bool(extras.get("drop_website")), "reason": ",".join(rej_codes),
                })
                continue
            _emit({
                "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                "decision": "rejected", "by": "rules", "reject_codes": rej_codes,
                "drop_website": bool(extras.get("drop_website")), "reason": ",".join(rej_codes),
            })
            continue
        if dec == "no_evidence":
            if badge in ("certified", "association") and not rej_codes:
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "review", "by": "assoc_unverified", "reject_codes": ["assoc_unverified"],
                    "drop_website": False, "reason": "Association/certified hotel lacks verified own-site evidence or B13 verification",
                })
            elif fetch_status in ("temporary", "partial"):
                if it.get("is_live_hotel", False) and site_attempts < 3:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "retry", "by": "fetch_status_retry", "reject_codes": [fetch_status],
                        "drop_website": False, "reason": f"Live site {fetch_status} (attempt {site_attempts}/3); retry later",
                    })
                else:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "hold", "by": "fetch_status", "reject_codes": [fetch_status],
                        "drop_website": False, "reason": f"Site status {fetch_status}; retry later",
                    })
            elif fetch_status == "blocked":
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": "review", "by": "fetch_status", "reject_codes": ["blocked_no_prior"],
                    "drop_website": False, "reason": "Site blocked; no fresh or eligible prior text",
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

    # G15: Order LLM queue by risk tier (Tier 1 risky -> Tier 2 US/CA/GB & dense cities -> Tier 3 other live -> Tier 4 hold)
    from gfcore.rules import g15_priority_key

    llm_queue.sort(key=lambda tup: g15_priority_key(tup[0], pre_llm_decided=False, rule_flags=tup[2]))

    # Primary pass (batch <= primary_bs, B9) with opportunistic distinct second-opinion flushes (G9)
    flagged_by_pm: dict[str, list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any], str]]] = {}
    second_opinion_deferred = False
    status = "done"

    def _run_second_batch(
        chunk: list[tuple[dict[str, Any], list[EvidencePacket], list[str], dict[str, Any], str]],
        pm: str,
        *,
        allow_wait: bool,
    ) -> None:
        payload = [_payload_row(it, pkts) for it, pkts, _, _, _ in chunk]
        s_by_id, sec_model = _call_batch_with_split(
            pool,
            payload,
            max_size=SECOND_BATCH_SIZE,
            exclude_model=pm,
            deadline=deadline,
            allow_wait=allow_wait,
        )
        for it, pkts, all_flags, p_res, prim_model in chunk:
            iid = str(it["id"])
            s_res = s_by_id[iid]
            p_cls, p_reasons = _classify_llm_verdict(p_res)
            s_cls, s_reasons = _classify_llm_verdict(s_res)
            ground = _apply_grounding(p_res if p_cls == "publish_candidate" else s_res, pkts)
            if p_cls == "publish_candidate" and s_cls == "publish_candidate":
                ground = _prefer_prior_quote(ground, it, pkts)
            meta = _structured_meta(p_res)
            cap_codes: list[str] = []

            if ground["not_suitable_celiac"]:
                final_dec = "rejected"
                cap_codes = ["not_suitable_celiac"]
            elif p_cls == "publish_candidate" and s_cls == "publish_candidate":
                locked_flags = sorted(NON_OVERRIDABLE_REVIEW_FLAGS & set(all_flags))
                if not ground["quote_verbatim"]:
                    final_dec = "review"
                    cap_codes = ["quote_not_verbatim"]
                elif not ground["quote_has_kw"]:
                    final_dec = "review"
                    cap_codes = ["quote_missing_kw"]
                elif not ground["quote_complete"]:
                    final_dec = "review"
                    cap_codes = ["incomplete_quote"]
                elif locked_flags:
                    # B17 & B20: nearby_or_local_heading and country_mismatch CANNOT be overridden.
                    final_dec = "review"
                    cap_codes = locked_flags
                else:
                    gate_codes = _apply_b24_b25_gate(it, pkts, ground["quote"], "primary+second")
                    if gate_codes:
                        # B24 & B25: non-overridable code gate after both models agree
                        final_dec = "review"
                        cap_codes = gate_codes
                    elif "external_domain" in all_flags:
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
                        if final_dec == "review":
                            cap_codes = ["external_domain"]
                    else:
                        final_dec = "published"
                    if final_dec == "published":
                        from gfcore.rules import BLOG_NEWS_POST_URL_RE

                        _ev_tmp = _pick_evidence_packet(pkts, ground["quote"])
                        _ev_path = (_ev_tmp.page_url if _ev_tmp else str(it.get("evidence_url") or "")).lower()
                        if "b28_blog_news_post" in all_flags or BLOG_NEWS_POST_URL_RE.search(_ev_path):
                            final_dec = "review"
                            cap_codes = ["b28_blog_news_post"]
            elif p_cls == "rejected" and s_cls == "rejected":
                final_dec = "rejected"
                cap_codes = sorted(set(p_reasons) | set(s_reasons))
            else:
                final_dec = "review"
                cap_codes = sorted(set(p_reasons) | set(s_reasons)) or ["model_disagreement"]

            ev_pkt = _pick_evidence_packet(pkts, ground["quote"])
            out_q = ground["quote"]
            out_ev_url = ev_pkt.page_url if ev_pkt else ""
            if final_dec == "published":
                from gfcore.rules import should_preserve_prior_quote

                _pq = str(it.get("prior_quote") or "").strip()
                if _pq and should_preserve_prior_quote(_pq, pkts):
                    out_q = _pq
                    _pq_pkt = _pick_evidence_packet([p for p in pkts if p.zone != "review"], _pq)
                    out_ev_url = _pq_pkt.page_url if _pq_pkt else str(it.get("evidence_url") or out_ev_url)
            _emit({
                "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                "decision": final_dec, "by": "primary+second", "primary_model": prim_model,
                "second_model": sec_model, "flags": all_flags,
                "reject_codes": cap_codes if final_dec != "published" else [],
                "primary": p_res, "second": s_res, **meta,
                "quote": out_q, "quote_verbatim": ground["quote_verbatim"],
                "quote_has_kw": ground["quote_has_kw"],
                "cc": ground["cc"], "warning_quote": ground["warning_quote"],
                "scope": ground["scope"], "scope_proof": ground["scope_proof"],
                "evidence_url": out_ev_url,
                "checked": str(it.get("prior_checked") or "") if it.get("used_prior_blocked") else datetime.date.today().isoformat(),
                "used_prior_blocked": bool(it.get("used_prior_blocked")),
                "drop_website": (p_res.get("evidence_type") == "hacked_spam") or (s_res.get("evidence_type") == "hacked_spam"),
                "reason": f"p={p_res.get('reason','')[:120]} | s={s_res.get('reason','')[:120]}",
            })

    try:
        for i in range(0, len(llm_queue), primary_bs):
            if pool.clock() >= deadline:
                status = "time_budget"
                break
            chunk = llm_queue[i : i + primary_bs]
            payload = [_payload_row(it, pkts) for it, pkts, _, _ in chunk]
            by_id, prim_model = _call_batch_with_split(
                pool, payload, max_size=primary_bs, deadline=deadline, allow_wait=True
            )

            for it, pkts, pre_flags, extras in chunk:
                iid = str(it["id"])
                p_res = by_id[iid]
                p_cls, p_reasons = _classify_llm_verdict(p_res)
                ground = _apply_grounding(p_res, pkts)
                if p_cls == "publish_candidate":
                    ground = _prefer_prior_quote(ground, it, pkts)
                all_flags = sorted(set(pre_flags) | set(collect_second_opinion_flags(it, pkts, primary_res=p_res)))
                meta = _structured_meta(p_res)

                # B18 unconditional post-LLM guard
                if ground["not_suitable_celiac"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "rejected", "by": "not_suitable_celiac",
                        "reject_codes": ["not_suitable_celiac"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        **meta, "drop_website": False,
                        "reason": "Evidence contains unconditional not-suitable-for-celiacs statement",
                    })
                    continue

                # Hard post-LLM grounding failures for publish candidates (B26: technical -> review)
                if p_cls == "publish_candidate" and not ground["quote_verbatim"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "review", "by": "verbatim_check", "reject_codes": ["quote_not_verbatim"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        **meta, "drop_website": False,
                        "reason": "Quote did not appear verbatim or >=90% similar in stored page text",
                    })
                    continue

                if p_cls == "publish_candidate" and not ground["quote_has_kw"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "review", "by": "quote_missing_kw", "reject_codes": ["quote_missing_kw"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        **meta, "quote": ground["quote"], "cc": ground["cc"],
                        "warning_quote": ground["warning_quote"], "scope": ground["scope"],
                        "drop_website": False,
                        "reason": "Quote lacked a gluten-free/celiac keyword even after Q+A pairing",
                    })
                    continue

                if p_cls == "publish_candidate" and not ground["quote_complete"]:
                    _emit({
                        "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                        "decision": "review", "by": "quote_incomplete", "reject_codes": ["incomplete_quote"],
                        "primary_model": prim_model, "primary": p_res, "flags": all_flags,
                        **meta, "quote": ground["quote"], "cc": ground["cc"],
                        "warning_quote": ground["warning_quote"], "scope": ground["scope"],
                        "drop_website": False,
                        "reason": "Quote shorter than 20 chars or lone question",
                    })
                    continue

                # If flagged and primary did not give a clean rejection, buffer for distinct second model (§4.3)
                if all_flags and p_cls != "rejected":
                    flagged_by_pm.setdefault(prim_model, []).append((it, pkts, all_flags, p_res, prim_model))
                    continue

                out_by = "primary"
                out_codes = p_reasons
                if p_cls == "publish_candidate":
                    gate_codes = _apply_b24_b25_gate(it, pkts, ground["quote"], "primary")
                    if gate_codes:
                        final_dec = "review"
                        out_by = "b24_b25_gate"
                        out_codes = gate_codes
                    else:
                        final_dec = "published"
                elif p_cls == "rejected":
                    final_dec = "rejected"
                else:
                    final_dec = "review"
                ev_pkt = _pick_evidence_packet(pkts, ground["quote"])
                out_q = ground["quote"]
                out_ev_url = ev_pkt.page_url if ev_pkt else ""
                if final_dec == "published":
                    from gfcore.rules import should_preserve_prior_quote

                    _pq = str(it.get("prior_quote") or "").strip()
                    if _pq and should_preserve_prior_quote(_pq, pkts):
                        out_q = _pq
                        _pq_pkt = _pick_evidence_packet([p for p in pkts if p.zone != "review"], _pq)
                        out_ev_url = _pq_pkt.page_url if _pq_pkt else str(it.get("evidence_url") or out_ev_url)
                _emit({
                    "id": iid, "slug": it.get("slug", ""), "cohort": it.get("cohort", ""),
                    "decision": final_dec, "by": out_by, "primary_model": prim_model,
                    "second_model": "", "flags": all_flags, "reject_codes": out_codes if final_dec != "published" else [],
                    "primary": p_res, **meta,
                    "quote": out_q, "quote_verbatim": ground["quote_verbatim"],
                    "quote_has_kw": ground["quote_has_kw"],
                    "cc": ground["cc"], "warning_quote": ground["warning_quote"],
                    "scope": ground["scope"], "scope_proof": ground["scope_proof"],
                    "evidence_url": out_ev_url,
                    "checked": str(it.get("prior_checked") or "") if it.get("used_prior_blocked") else datetime.date.today().isoformat(),
                    "used_prior_blocked": bool(it.get("used_prior_blocked")),
                    "drop_website": p_res.get("evidence_type") == "hacked_spam",
                    "reason": str(p_res.get("reason") or (",".join(out_codes))),
                })

            # Opportunistically flush ready full second-opinion batches while both models are healthy
            for pm, bucket in list(flagged_by_pm.items()):
                while len(bucket) >= SECOND_BATCH_SIZE and pool.clock() < deadline:
                    if pool.next_ready_wait(exclude=pm) != 0.0:
                        break
                    sec_chunk = bucket[:SECOND_BATCH_SIZE]
                    try:
                        _run_second_batch(sec_chunk, pm, allow_wait=False)
                    except ModelCooldownWait:
                        break
                    except DailyQuotaError:
                        second_opinion_deferred = True
                        break
                    del bucket[:SECOND_BATCH_SIZE]

        # Drain remaining flagged items (waiting for transient cooldown recovery within deadline)
        if status == "done":
            for pm, bucket in list(flagged_by_pm.items()):
                while bucket:
                    if pool.clock() >= deadline:
                        status = "time_budget"
                        break
                    if pool.next_ready_wait(exclude=pm) is None:
                        second_opinion_deferred = True
                        break
                    sec_chunk = bucket[:SECOND_BATCH_SIZE]
                    try:
                        _run_second_batch(sec_chunk, pm, allow_wait=True)
                    except DailyQuotaError:
                        second_opinion_deferred = True
                        break
                    del bucket[:len(sec_chunk)]
                if status != "done":
                    break
    except ModelCooldownWait:
        status = "time_budget"
    except DailyQuotaError:
        status = "quota_wait"

    if status == "done" and second_opinion_deferred and (len(pool.models) - len(pool.dead) < 2):
        # Leave deferred flagged items un-emitted (pending in master.sqlite) and report quota_wait cleanly.
        status = "quota_wait"

    return results, status


def _read_jsonl(path: str) -> list[dict[str, Any]]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main() -> None:
    t_start = time.monotonic()
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--status-out", default="")
    ap.add_argument("--max-minutes", type=float, default=120.0)
    ap.add_argument("--primary-model", default="")
    ap.add_argument("--primary-batch-size", type=int, default=MAX_BATCH_SIZE)
    args = ap.parse_args()

    items = _read_jsonl(args.inp)
    done_ids: set[str] = set()
    if os.path.exists(args.out):
        for r in _read_jsonl(args.out):
            done_ids.add(str(r["id"]))

    remaining = [it for it in items if str(it["id"]) not in done_ids]
    if not remaining:
        summary = {"status": "done", "total": len(items), "done": len(done_ids), "processed_now": 0}
        if args.status_out:
            os.makedirs(os.path.dirname(os.path.abspath(args.status_out)), exist_ok=True)
            open(args.status_out, "w", encoding="utf-8").write(json.dumps(summary) + "\n")
        print(json.dumps(summary), flush=True)
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    try:
        models, transient_models, pst = _probe_models_ex(api_key)
    except ApiFatalError as ex:
        print(f"FATAL: {ex}", file=sys.stderr, flush=True)
        if args.status_out:
            os.makedirs(os.path.dirname(os.path.abspath(args.status_out)), exist_ok=True)
            open(args.status_out, "w", encoding="utf-8").write(json.dumps({"status": "api_error", "error": str(ex)[:200]}) + "\n")
        sys.exit(1)

    pref_primary = args.primary_model.strip()
    if pref_primary and pref_primary not in models and pref_primary not in transient_models:
        models = [pref_primary] + models
        pst = "ok"

    if pst == "daily_quota":
        summary = {"status": "quota_wait", "total": len(items), "done": len(done_ids), "processed_now": 0}
        if args.status_out:
            os.makedirs(os.path.dirname(os.path.abspath(args.status_out)), exist_ok=True)
            open(args.status_out, "w", encoding="utf-8").write(json.dumps(summary) + "\n")
        print(json.dumps(summary), flush=True)
        return

    pool = JudgePool(
        api_key,
        models,
        initial_cooldown=transient_models,
        preferred_primary=pref_primary,
    )
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "a", encoding="utf-8") as fo:
        def _flush(recs: list[dict[str, Any]]) -> None:
            for r in recs:
                fo.write(json.dumps(r, ensure_ascii=False) + "\n")
            fo.flush()

        try:
            WAVE_SIZE = 300
            deadline = time.monotonic() + args.max_minutes * 60.0
            new_recs = []
            st = "done"
            p_bs = max(1, min(MAX_BATCH_SIZE, int(args.primary_batch_size)))
            if len(remaining) <= WAVE_SIZE:
                new_recs, st = judge_items(
                    remaining, pool, done_ids=done_ids, on_batch_done=_flush,
                    max_seconds=max(1.0, deadline - time.monotonic()),
                    primary_batch_size=p_bs,
                )
            else:
                for w_start in range(0, len(remaining), WAVE_SIZE):
                    left_sec = deadline - time.monotonic()
                    if left_sec <= 5.0:
                        st = "time_budget"
                        break
                    wave = remaining[w_start : w_start + WAVE_SIZE]
                    w_recs, w_st = judge_items(
                        wave, pool, done_ids=done_ids, on_batch_done=_flush,
                        max_seconds=left_sec, primary_batch_size=p_bs,
                    )
                    new_recs.extend(w_recs)
                    for rr in w_recs:
                        done_ids.add(str(rr["id"]))
                    if w_st != "done":
                        alive_now = len(pool.models) - len(pool.dead)
                        if w_st == "quota_wait" and alive_now >= 1 and len(w_recs) > 0:
                            st = w_st
                            continue
                        st = w_st
                        break
        except ApiFatalError as ex:
            print(f"FATAL: {ex}", file=sys.stderr, flush=True)
            if args.status_out:
                os.makedirs(os.path.dirname(os.path.abspath(args.status_out)), exist_ok=True)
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
            if re.match(r"^(?:HTTP_\d{3}(?:_RPM)?|EXC)$", sub):
                if sub == "EXC" and len(parts) >= 4:
                    exc = re.sub(r"[^A-Za-z0-9_]", "", parts[3])[:24]
                    return f"{model}:{tag}:{sub}:{exc}"
                return f"{model}:{tag}:{sub}"
        return f"{model}:{tag}"

    elapsed_sec = max(1.0, time.monotonic() - t_start)
    # Rule 0.7: numeric summary + model names/sanitized drop tags ONLY (never print hotel names/quotes/URLs in public logs!)
    summary = {
        "status": st,
        "total": len(items),
        "done": len(all_done),
        "processed_now": len(new_recs),
        "elapsed_sec": round(elapsed_sec, 1),
        "hotels_per_hour": round(len(new_recs) * 3600.0 / elapsed_sec, 1),
        "decisions": counts,
        "model_pool": pool.models,
        "models_alive": len(pool.models) - len(pool.dead),
        "models_dropped": len(pool.dead),
        "drop_codes": [_sanitize_drop_reason(r) for r in pool.drop_reasons],
        "transient_cooldowns": len(pool.transient_events),
        "transient_codes": [_sanitize_drop_reason(r) for r in pool.transient_events[-20:]],
    }
    if args.status_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.status_out)), exist_ok=True)
        open(args.status_out, "w", encoding="utf-8").write(json.dumps(summary) + "\n")
    print(json.dumps(summary), flush=True)

    # Rule 0.7: if work was left undone for a non-quota non-budget error, fail loudly.
    if st not in ("done", "quota_wait", "time_budget"):
        sys.exit(1)


if __name__ == "__main__":
    main()
