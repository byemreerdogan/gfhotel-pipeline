"""Structured evidence packet builder (B1, B2, B3, B4, B14, A6).

Eliminates legacy +-110 char mid-sentence slicing by building complete contextual packets:
page title + H1>H2>H3 chain + full paragraph + neighboring paragraphs + FAQ Q&A + menu section
+ JSON-LD lodging signals.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from gfcore.fetch import SiteRecord, _norm_ws
from gfcore.keywords import KW, NEG, lang_priority_score

LODGING_LD_TYPES = frozenset({
    "hotel", "resort", "bedandbreakfast", "hostel", "motel", "inn",
    "lodgingbusiness", "campground", "vacationrental", "guesthouse", "accommodation",
})
NON_LODGING_LD_TYPES = frozenset({
    "restaurant", "cafeorcoffeeshop", "bakery", "barorpub", "fastfoodrestaurant",
    "foodestablishment", "store", "grocerystore", "travelagency", "touristattraction",
})
LODGING_TEXT_RE = re.compile(
    r"\b(?:our\s+rooms|check[\s\-]?in|check[\s\-]?out|night(?:ly)?\s+rate|book\s+your\s+stay|"
    r"guest\s*rooms?|suites?\s+(?:and|&)\s+rooms|bed\s+(?:&|and)\s+breakfast|accommodation|"
    r"le\s+nostre\s+camere|prenota\s+il\s+tuo\s+soggiorno|nos\s+chambres|nuestras\s+habitaciones|"
    r"unsere\s+zimmer|odalar[ıi]m[ıi]z|konaklama|rezervasyon|check[\s\-]?in\s*\d{1,2}[:.]\d{2})\b",
    re.I,
)
SENT_SPLIT_RE = re.compile(r"(?<=[.!?…。！？])\s+(?=[A-ZÀ-ÖØ-Þ0-9\"'“„«(\u3040-\u9fff\uac00-\ud7af])|\n+")
MIN_QUOTE_CHARS = 20
MAX_PACKETS = 5
STANDALONE_DISTANCE_RE = re.compile(
    r"^(?:approx\.?\s*|about\s*|~\s*)?\d+(?:[.,]\d+)?\s*(?:km|mi|miles?|kilomet(?:er|re)s?|m|كم)\s*(?:away)?$",
    re.I,
)
NAMED_OTHER_VENUE_RE = re.compile(
    r"\b(?:cafe|caf[eé]|bistro|restaurant|ristorante|restaurante|trattoria|osteria|pizzeria|"
    r"bakery|patisserie|pasticceria|boulangerie|brasserie|tavern|pub|bar|grill|grille|diner|"
    r"eatery|steakhouse|deli|gelateria|coffee\s+shop|tea\s+room|taqueria|cantina|sushi|ramen|"
    r"creperie|supermarket|grocery|food\s+hall|vegetarian\s+friendly)\b",
    re.I,
)


@dataclass
class EvidencePacket:
    page_url: str
    page_title: str
    lang: str
    zone: str  # main | faq | menu | footer | nav | review | pdf
    heading_path: str
    prev_paragraph: str
    paragraph: str
    next_paragraph: str
    faq_question: str
    faq_answer: str
    menu_section: str
    quote: str
    quote_sha256: str
    strength: float
    is_negated: bool = False
    is_pdf: bool = False
    json_ld_types: list[str] = field(default_factory=list)
    lodging_text_signal: bool = False
    nearby_distance_signal: bool = False

    def full_context_text(self) -> str:
        parts = [self.heading_path, self.faq_question, self.faq_answer, self.prev_paragraph, self.paragraph, self.next_paragraph]
        return _norm_ws(" ".join(p for p in parts if p))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EvidencePacket":
        allowed = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in d.items() if k in allowed})


def _sha256(s: str) -> str:
    return hashlib.sha256(_norm_ws(s).lower().encode("utf-8", "ignore")).hexdigest()


def extract_json_ld_types(site_record: SiteRecord) -> list[str]:
    types: list[str] = []
    seen: set[str] = set()
    for pg in site_record.pages:
        for obj in pg.json_ld or []:
            if not isinstance(obj, dict):
                continue
            raw = obj.get("@type")
            vals = raw if isinstance(raw, list) else ([raw] if raw else [])
            for v in vals:
                s = str(v).strip()
                low = s.lower()
                if s and low not in seen:
                    seen.add(low)
                    types.append(s)
    return types


def extract_site_addresses(site_record: SiteRecord, limit: int = 5) -> list[dict[str, str]]:
    """Extract deduplicated JSON-LD PostalAddress objects from fetched pages (B20)."""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for pg in site_record.pages:
        if pg.outcome != "ok":
            continue
        for obj in pg.json_ld or []:
            if not isinstance(obj, dict):
                continue
            raw_t = obj.get("@type")
            parent_type = str(raw_t[0] if isinstance(raw_t, list) and raw_t else (raw_t or "")).strip()
            addr = obj.get("address")
            if isinstance(addr, list):
                addr_list = addr
            elif addr:
                addr_list = [addr]
            else:
                continue
            for a in addr_list:
                if isinstance(a, dict):
                    rec = {
                        "locality": _norm_ws(str(a.get("addressLocality") or "")),
                        "region": _norm_ws(str(a.get("addressRegion") or "")),
                        "country": _norm_ws(str(a.get("addressCountry") or "")),
                        "street": _norm_ws(str(a.get("streetAddress") or "")),
                        "parent_type": parent_type,
                    }
                elif isinstance(a, str) and a.strip():
                    rec = {
                        "locality": "",
                        "region": "",
                        "country": "",
                        "street": _norm_ws(a)[:200],
                        "parent_type": parent_type,
                    }
                else:
                    continue
                if not any((rec["locality"], rec["country"], rec["street"])):
                    continue
                key = (rec["locality"].lower(), rec["country"].lower(), rec["street"].lower()[:60])
                if key in seen:
                    continue
                seen.add(key)
                out.append(rec)
                if len(out) >= limit:
                    return out
    return out


def _collect_ld_identity(obj: Any, names: list[str], seen_n: set[str], types: list[str], seen_t: set[str]) -> None:
    if isinstance(obj, list):
        for el in obj:
            _collect_ld_identity(el, names, seen_n, types, seen_t)
        return
    if not isinstance(obj, dict):
        return
    raw_t = obj.get("@type")
    vals_t = raw_t if isinstance(raw_t, list) else ([raw_t] if raw_t else [])
    for v in vals_t:
        s = str(v).strip()
        low = s.lower()
        if s and low not in seen_t:
            seen_t.add(low)
            types.append(s)
    # Collect organization/lodging/entity names; skip breadcrumb item names to avoid nav noise
    top_types = {str(v).strip().lower() for v in vals_t}
    if "breadcrumblist" not in top_types and "listitem" not in top_types:
        nm = obj.get("name")
        if isinstance(nm, str):
            snm = _norm_ws(nm)
            if snm and snm.lower() not in seen_n:
                seen_n.add(snm.lower())
                names.append(snm)
    if "@graph" in obj:
        _collect_ld_identity(obj["@graph"], names, seen_n, types, seen_t)


def extract_site_identity(site_record: SiteRecord) -> dict[str, list[str]]:
    """Extract deduplicated site identity signals strictly from titles, JSON-LD names/types, headings, and URLs (B25).

    Intentionally excludes nav/body clean_text so sister-property links in navigation bars never spoof identity.
    """
    titles: list[str] = []
    seen_titles: set[str] = set()
    ld_names: list[str] = []
    seen_ld_names: set[str] = set()
    ld_types: list[str] = []
    seen_ld_types: set[str] = set()
    headings: list[str] = []
    seen_headings: set[str] = set()
    urls: list[str] = []
    seen_urls: set[str] = set()

    for pg in site_record.pages:
        if pg.outcome != "ok":
            continue
        t = _norm_ws(pg.title or "")
        if t and t.lower() not in seen_titles:
            seen_titles.add(t.lower())
            titles.append(t)
        for u in (pg.final_url, pg.url):
            su = (u or "").strip()
            if su and su.lower() not in seen_urls:
                seen_urls.add(su.lower())
                urls.append(su)
        for obj in pg.json_ld or []:
            _collect_ld_identity(obj, ld_names, seen_ld_names, ld_types, seen_ld_types)
        for h in pg.headings or []:
            sh = _norm_ws(str(h))
            if sh and sh.lower() not in seen_headings:
                seen_headings.add(sh.lower())
                headings.append(sh)

    return {
        "titles": titles[:20],
        "ld_names": ld_names[:20],
        "ld_types": ld_types[:20],
        "headings": headings[:40],
        "urls": urls[:30],
    }


def has_lodging_signal(site_record: SiteRecord) -> tuple[bool, bool]:
    """Returns (has_lodging_ld, has_lodging_text)."""
    ld_types = {t.lower() for t in extract_json_ld_types(site_record)}
    has_ld = bool(ld_types & LODGING_LD_TYPES)
    has_txt = False
    for pg in site_record.pages:
        if pg.outcome == "ok" and LODGING_TEXT_RE.search(pg.clean_text[:8000]):
            has_txt = True
            break
    return has_ld, has_txt


_CC_WARN_RE = re.compile(
    r"(?:cannot\s+(?:fully\s+)?guarantee|can['’]t\s+guarantee|unable\s+to\s+guarantee|no\s+guarantee|"
    r"not\s+a\s+(?:100%\s+)?(?:certified\s+)?gluten[\s\-]?free\s+(?:kitchen|facility|environment|restaurant)|"
    r"cross[\s\-]?contamination|traces?\s+of\s+gluten|"
    r"non\s+(?:è\s+possibile|possiamo|si\s+pu[òo])\s+garantire|non\s+abbiamo\s+una\s+cucina\s+(?:separata|dedicata)|"
    r"contaminazione\s+crociata|no\s+podemos\s+garantizar|contaminaci[óo]n\s+cruzada|kreuzkontamination)",
    re.I,
)


def _snap_window(txt: str, pos: int, max_len: int, lead: int = 250) -> tuple[int, int]:
    """Return word-boundary verbatim slice [lo, hi] centered near pos."""
    n = len(txt)
    if n <= max_len:
        return 0, n
    lo = max(0, pos - lead)
    if lo > 0:
        sp = txt.find(" ", lo)
        if sp != -1 and sp < pos:
            lo = sp + 1
    hi = min(n, lo + max_len)
    if hi < n:
        sp = txt.rfind(" ", pos, hi)
        if sp != -1 and sp > lo:
            hi = sp
    if hi <= lo:
        lo = max(0, pos - lead)
        hi = min(n, lo + max_len)
    return lo, hi


def _center_kw_window(txt: str, max_len: int = 1100) -> str:
    """Return verbatim KW-centered window (<= max_len), appending outside CC warning snippet if present."""
    if len(txt) <= max_len:
        return txt
    m = KW.search(txt)
    if not m:
        return txt[:max_len]
    lo, hi = _snap_window(txt, m.start(), max_len, lead=250)
    win = txt[lo:hi].strip()
    # Preserve cross-contamination warning elsewhere in long PDFs/blocks (B14).
    for wm in _CC_WARN_RE.finditer(txt):
        if wm.start() < lo or wm.end() > hi:
            wlo, whi = _snap_window(txt, wm.start(), 300, lead=80)
            wwin = txt[wlo:whi].strip()
            if wwin and wwin not in win:
                win = f"{win} | {wwin}"
            break
    return win


def _pick_complete_quote(text: str, faq_q: str = "", faq_a: str = "") -> str:
    """Choose a complete sentence containing a GF keyword (never cut mid-word, B1)."""
    if faq_q and faq_a:
        combined = _norm_ws(f"{faq_q} {faq_a}")
        if len(combined) >= MIN_QUOTE_CHARS and KW.search(combined):
            if len(combined) <= 450:
                return combined
            m = KW.search(combined)
            lo, hi = _snap_window(combined, m.start() if m else 0, 450, lead=150)
            return combined[lo:hi].strip()
    cleaned = _norm_ws(text)
    if not cleaned:
        return ""
    sents = [s.strip() for s in SENT_SPLIT_RE.split(cleaned) if s.strip()]
    matching = [s for s in sents if KW.search(s)]
    if not matching:
        return cleaned[:400]
    # Prefer the longest clear sentence >= 20 chars that isn't a lone question.
    best = sorted(
        matching,
        key=lambda s: (s.rstrip().endswith("?"), len(s) < MIN_QUOTE_CHARS, -min(len(s), 280)),
    )[0]
    if best.rstrip().endswith("?") and len(sents) > 1:
        idx = sents.index(best)
        if idx + 1 < len(sents):
            pair = _norm_ws(f"{best} {sents[idx + 1]}")
            if len(pair) <= 450:
                return pair
            m = KW.search(pair)
            lo, hi = _snap_window(pair, m.start() if m else 0, 450, lead=150)
            return pair[lo:hi].strip()
    if len(best) < MIN_QUOTE_CHARS and len(cleaned) >= MIN_QUOTE_CHARS:
        m = KW.search(cleaned)
        lo, hi = _snap_window(cleaned, m.start() if m else 0, 400, lead=140)
        return cleaned[lo:hi].strip()
    if len(best) > 450:
        m = KW.search(best)
        lo, hi = _snap_window(best, m.start() if m else 0, 450, lead=150)
        return best[lo:hi].strip()
    return best


def _score_packet(pkt: EvidencePacket, country_code: str) -> float:
    score = 0.0
    if pkt.zone == "faq" and pkt.faq_answer:
        score += 50.0
    elif pkt.zone == "menu":
        score += 44.0
    elif pkt.zone == "main":
        score += 40.0
    elif pkt.zone == "pdf":
        score += 42.0
    elif pkt.zone == "nav":
        score += 8.0
    elif pkt.zone == "footer":
        score += 5.0
    elif pkt.zone == "review":
        score += 1.0

    if pkt.is_pdf:
        score += 4.0
    if len(pkt.quote) >= MIN_QUOTE_CHARS and not (pkt.quote.rstrip().endswith("?") and not pkt.faq_answer):
        score += 12.0
    else:
        score -= 15.0
    if pkt.prev_paragraph or pkt.next_paragraph:
        score += 3.0
    if pkt.is_negated:
        score -= 2.0
    score += 5.0 * lang_priority_score(pkt.page_url, country_code, pkt.lang)
    return score


def build_evidence_packets(
    site_record: SiteRecord,
    hotel_meta: dict[str, Any] | None = None,
    *,
    limit: int = MAX_PACKETS,
) -> list[EvidencePacket]:
    """Build up to `limit` strongest EvidencePackets from a fetched SiteRecord (zero HTTP)."""
    cc = str((hotel_meta or {}).get("country_code") or site_record.country_code or "")
    ld_types = extract_json_ld_types(site_record)
    has_ld, has_txt = has_lodging_signal(site_record)
    lodging_any = has_ld or has_txt

    packets: list[EvidencePacket] = []
    seen_q: set[str] = set()

    for pg in site_record.pages:
        if pg.outcome != "ok":
            continue
        blocks = pg.blocks or ([{"tag": "body", "zone": "main", "h": "", "text": pg.clean_text}] if pg.clean_text else [])
        for idx, blk in enumerate(blocks):
            txt = _norm_ws(blk.get("text") or "")
            if not txt or not KW.search(txt):
                continue

            zone = blk.get("zone", "main")
            hpath = blk.get("h", "")
            tag = blk.get("tag", "")
            faq_q = _norm_ws(blk.get("q") or "")
            faq_a = _norm_ws(blk.get("a") or "")
            menu_section = hpath.split(">")[-1].strip() if zone == "menu" and hpath else ""

            prev_p = _norm_ws(blocks[idx - 1].get("text", ""))[:500] if idx > 0 else ""
            next_p = _norm_ws(blocks[idx + 1].get("text", ""))[:500] if idx + 1 < len(blocks) else ""
            nearby_dist = False
            for j in range(max(0, idx - 5), min(len(blocks), idx + 6)):
                if j == idx:
                    continue
                if STANDALONE_DISTANCE_RE.match(_norm_ws(blocks[j].get("text") or "")):
                    win_lo = max(0, min(idx, j) - 1)
                    win_hi = min(len(blocks), max(idx, j) + 2)
                    win_txt = " ".join(_norm_ws(blocks[k].get("text") or "") for k in range(win_lo, win_hi))
                    if NAMED_OTHER_VENUE_RE.search(win_txt):
                        nearby_dist = True
                        break

            # Pair question heading / <dt> / <summary> with following answer block (B1).
            if not faq_q and (tag in ("dt", "summary") or txt.rstrip().endswith("?")):
                if next_p and not next_p.rstrip().endswith("?"):
                    faq_q = txt[:400]
                    faq_a = next_p[:1200]
                    if zone not in ("review", "footer", "nav"):
                        zone = "faq"

            # Keep menu section label alongside menu item line (B1), and expand short GF items
            # on main/menu/faq/pdf with heading + up to 2 short same-section sibling items (B29).
            last_h = hpath.split(">")[-1].strip() if hpath else ""
            expanded_b29 = False
            if zone == "menu" and menu_section and menu_section.lower() not in txt.lower():
                quote_src = f"{menu_section}: {txt}"
            elif zone in ("main", "menu", "faq", "pdf") and len(txt) < MIN_QUOTE_CHARS and not txt.rstrip().endswith("?"):
                item_parts = [txt]
                if last_h and last_h.lower() not in txt.lower():
                    quote_src = f"{last_h}: {txt}"
                    expanded_b29 = True
                else:
                    quote_src = txt
                if len(quote_src) < MIN_QUOTE_CHARS:
                    sibs: list[str] = []
                    for step in (1, -1, 2, -2):
                        if len(sibs) >= 2:
                            break
                        j = idx + step
                        if j < 0 or j >= len(blocks):
                            continue
                        b_j = blocks[j]
                        if b_j.get("zone", "main") != zone or b_j.get("h", "") != hpath:
                            continue
                        stxt = _norm_ws(b_j.get("text") or "")
                        if (
                            not stxt
                            or len(stxt) > 120
                            or stxt.rstrip().endswith("?")
                            or STANDALONE_DISTANCE_RE.match(stxt)
                            or stxt == last_h
                        ):
                            continue
                        sibs.append(stxt)
                    if sibs:
                        combined_items = ", ".join(item_parts + sibs)
                        quote_src = f"{last_h}: {combined_items}" if (last_h and last_h.lower() not in combined_items.lower()) else combined_items
                        expanded_b29 = True
            else:
                quote_src = txt

            quote = _pick_complete_quote(quote_src, faq_q, faq_a)
            if not quote:
                continue
            q_sha = _sha256(quote)
            if q_sha in seen_q:
                continue
            seen_q.add(q_sha)

            pkt = EvidencePacket(
                page_url=pg.final_url or pg.url,
                page_title=pg.title,
                lang=pg.lang,
                zone=zone,
                heading_path=hpath,
                prev_paragraph=prev_p,
                paragraph=_center_kw_window(quote_src if expanded_b29 else txt),
                next_paragraph=next_p,
                faq_question=faq_q,
                faq_answer=faq_a,
                menu_section=menu_section,
                quote=quote,
                quote_sha256=q_sha,
                strength=0.0,
                is_negated=bool(NEG.search(f"{quote} {next_p}")),
                is_pdf=pg.is_pdf,
                json_ld_types=ld_types,
                lodging_text_signal=lodging_any,
                nearby_distance_signal=nearby_dist,
            )
            pkt.strength = round(_score_packet(pkt, cc), 2)
            packets.append(pkt)

    # Sort: non-review > review, strong > weak.
    # If non-review packets exist, return only non-review top `limit` (so reviews never crowd out real proof).
    non_review = [p for p in packets if p.zone != "review"]
    chosen = non_review if non_review else packets
    chosen.sort(key=lambda p: (-p.strength, p.zone in ("footer", "nav"), len(p.quote) < MIN_QUOTE_CHARS))
    return chosen[:limit]


def packets_from_raw_snippets(
    items: list[dict[str, str]],
    *,
    name: str = "",
    page_title: str = "",
    lang: str = "",
) -> list[EvidencePacket]:
    """Build EvidencePackets from legacy stored snippet arrays (for exam set / §4.4 blocked prior context)."""
    out: list[EvidencePacket] = []
    for it in items or []:
        url = str(it.get("url") or "")
        snip = _norm_ws(str(it.get("snippet") or ""))
        if not snip:
            continue
        zone = "main"
        if re.search(r"(review|testimonial|guestbook|recension|opinion|avis|bewertung)", url, re.I):
            zone = "review"
        elif re.search(r"(faq|domande|preguntas)", url, re.I):
            zone = "faq"
        elif re.search(r"(menu|men[uù]|carta|speise)", url, re.I):
            zone = "menu"
        faq_q = ""
        faq_a = ""
        if "?" in snip:
            m = re.match(r"^([^?]{5,240}\?)\s+(.+)$", snip)
            if m:
                faq_q, faq_a = m.group(1).strip(), m.group(2).strip()
        quote = _pick_complete_quote(snip, faq_q, faq_a)
        pkt = EvidencePacket(
            page_url=url,
            page_title=page_title,
            lang=lang,
            zone=zone,
            heading_path="",
            prev_paragraph="",
            paragraph=_center_kw_window(snip),
            next_paragraph="",
            faq_question=faq_q,
            faq_answer=faq_a,
            menu_section="",
            quote=quote,
            quote_sha256=_sha256(quote),
            strength=20.0 if zone != "review" else 1.0,
            is_negated=bool(NEG.search(snip)),
            is_pdf=url.lower().endswith(".pdf"),
            json_ld_types=[],
            lodging_text_signal=False,
        )
        out.append(pkt)
    return out[:MAX_PACKETS]
