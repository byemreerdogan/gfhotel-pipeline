"""Unified polite HTTP/PDF/SPA/archive reader and encrypted packet store (A1-A8).

Design guarantees:
- Single bot identity: GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com). Never spoofs Chrome.
- robots.txt is ALWAYS fetched and checked BEFORE any page request on that host (A5).
  robots.txt 5xx/timeout/network error -> host status `temporary`, 0 page requests.
  robots.txt disallow -> host status `blocked`, 0 page requests.
- Full chunked HTTP body read up to 4 MB HTML (12 MB PDF) setting `truncated=True` if capped (A1).
- Never stops at 3 raw hits; exhausts priority pages within budget and ranks strong-to-weak (A2).
- Reads dining/menu/breakfast/allergen PDFs up to 3 PDFs / 12 pages per site (A3).
- Optional headless SPA renderer invoked ONLY when static HTML=200, robots allowed, not blocked,
  and visible text < 300 chars (A4).
- Prioritizes country language and English; penalizes CJK paths on non-CJK countries (A6).
- Stores structured page records in `.jsonl`/`.gz`/`.zst`/`.age` packets for zero-HTTP re-eval (A7).
- Explicit site status state machine: `read_ok`, `no_gf`, `blocked`, `dead`, `temporary`, `partial` (A8).
  `partial` and `temporary` NEVER become `no_gf`.
"""
from __future__ import annotations

import asyncio
import datetime
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.robotparser
import zlib
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable

import aiohttp
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from gfcore.keywords import (
    KW,
    NEG,
    PDF_PRI,
    PRI,
    PRI0,
    SKIP_URL,
    accept_language_header,
    is_cjk_text,
    lang_priority_score,
    normalize_lang,
    url_lang_hint,
)

USER_AGENT = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"
ROBOTS_TOKEN = "GFHotelIndexBot"

MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_PDF_BYTES = 12 * 1024 * 1024
MAX_PAGES_PER_SITE = 12
MAX_PDFS_PER_SITE = 3
MAX_PDF_PAGES = 12
MAX_CONCURRENT_PER_HOST = 2
MAX_HITS_KEPT = 5
SPA_MIN_TEXT_CHARS = 300
DEFAULT_PAGE_TIMEOUT = 20.0
DEFAULT_ROBOTS_TIMEOUT = 10.0

VALID_STATUSES = frozenset({"read_ok", "no_gf", "blocked", "dead", "temporary", "partial"})

BLOCK_BODY_RE = re.compile(
    r"(?:<title>\s*(?:just\s+a\s+moment|attention\s+required!\s*\|\s*cloudflare|"
    r"access\s+denied|are\s+you\s+a\s+robot|verify\s+you\s+are\s+human|bot\s+verification)\s*</title>|"
    r"cf-browser-verification|challenge-platform|__cf_chl_|"
    r"g-recaptcha|hcaptcha\.com|turnstile/v0|verify\s+you\s+are\s+human|"
    r"verifying\s+(?:that\s+)?you\s+are\s+not\s+a\s+robot)",
    re.I,
)
LOGIN_WALL_RE = re.compile(
    r"(?:<title>\s*(?:sign\s+in|log\s+in|login|member\s+login)\s*</title>)",
    re.I,
)
# A13: 14+ language HTTP-200 challenge / security-verification page titles (never bypassed, classified blocked).
CHALLENGE_TITLE_RE = re.compile(
    r"(?:storm\s+root|"
    r"just\s+a\s+moment|attention\s+required|access\s+denied|checking\s+your\s+browser|"
    r"security\s+(?:check|verification)|bot\s+verification|human\s+verification|are\s+you\s+a\s+robot|"
    r"verify\s+you\s+are\s+human|please\s+wait|ddos[\s\-]?guard|captcha|cloudflare|"
    r"v[ée]rification\s+de\s+s[ée]curit[ée]|contr[ôo]le\s+de\s+s[ée]curit[ée]|un\s+instant|"
    r"sicherheits[üu]berpr[üu]fung|sicherheitspr[üu]fung|einen\s+moment|browser\s+[üu]berpr[üu]fung|"
    r"verifica\s+di\s+sicurezza|controllo\s+di\s+sicurezza|un\s+attimo|verifica\s+del\s+browser|"
    r"verificaci[óo]n\s+de\s+seguridad|comprobaci[óo]n\s+de\s+seguridad|un\s+momento|"
    r"verifica[çc][ãa]o\s+de\s+seguran[çc]a|verificando\s+seu\s+navegador|"
    r"beveiligingscontrole|veiligheidscontrole|een\s+ogenblik|"
    r"weryfikacja|sprawdzanie\s+przegl[ąa]darki|kontrola\s+bezpiecze[ńn]stwa|"
    r"g[üu]venlik\s+do[ğg]rulamas[ıi]|bir\s+dakika|robot\s+olmad[ıi][ğg][ıi]n[ıi]z[ıi]|"
    r"s[äa]kerhetskontroll|s[äa]kerhetsverifiering|ett\s+[öo]gonblick|"
    r"sikkerhetskontroll|sikkerhetssjekk|sikkerhedstjek|et\s+[øo]jeblik|"
    r"turvallisuustarkistus|hetki\s+vain|"
    r"bezpe[čc]nostn[íi]\s+kontrola|ov[ěe][řr]en[íi]\s+bezpe[čc]nosti|okam[žz]ik|"
    r"проверка\s+безопасности|подождите|вы\s+не\s+робот|"
    r"セキュリティ確認|しばらくお待ちください|安全验证|正在验证|请稍候)",
    re.I,
)
SOFT_404_RE = re.compile(
    r"<title>[^<]{0,60}(?:404\s*(?:not\s+found|error)?|page\s+not\s+found|pagina\s+non\s+trovata|"
    r"seite\s+nicht\s+gefunden|page\s+non\s+trouv[ée]e|p[áa]gina\s+no\s+encontrada|sayfa\s+bulunamad)",
    re.I,
)
REVIEW_URL_RE = re.compile(
    r"(?:review|testimonial|guestbook|gaestebuch|gästebuch|recensioni|opiniones|opinioni|avis|bewertung|"
    r"feedback|ospiti-dicono|livre-d-or|libro-de-visitas|what-guests|guests-say)",
    re.I,
)
FAQ_URL_RE = re.compile(r"(?:faq|domande|preguntas|häufig|questions)", re.I)
MENU_URL_RE = re.compile(r"(?:menu|men[uù]|carte|carta|speise|breakfast|colazion|desayun|dining|restaurant|ristorant|allerg)", re.I)

BLOCK_TAGS = ("p", "div", "li", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "section", "article", "dd", "dt", "blockquote", "figcaption", "summary")
FOOTER_NAV_SELECTOR = "nav,footer,[role='navigation'],[role='contentinfo']"
COOKIE_SELECTOR = "[id*='cookie' i],[class*='cookie' i],[id*='consent' i],[class*='consent' i],[id*='gdpr' i],[class*='gdpr' i]"
REVIEW_SELECTOR = (
    "[class*='review' i],[class*='testimonial' i],[class*='guestbook' i],[id*='review' i],"
    "[id*='testimonial' i],[id*='guestbook' i],[itemtype*='Review' i]"
)

SpaRenderer = Callable[[str, str], Awaitable[str | None]]


@dataclass
class HitCandidate:
    url: str
    page_title: str
    lang: str
    zone: str
    heading_path: str
    text: str
    strength: float
    is_negated: bool = False
    is_pdf: bool = False


@dataclass
class PageRecord:
    url: str
    final_url: str
    http_status: int
    outcome: str  # ok | blocked | dead | temporary
    content_type: str = ""
    lang: str = ""
    title: str = ""
    headings: list[str] = field(default_factory=list)
    json_ld: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, str]] = field(default_factory=list)
    clean_text: str = ""
    text_sha256: str = ""
    truncated: bool = False
    byte_len: int = 0
    is_pdf: bool = False
    via: str = "live"  # live | spa | pdf | archive
    error: str = ""
    fetched_at: str = ""


@dataclass
class SiteRecord:
    site_key: str
    website: str
    country_code: str = ""
    status: str = "temporary"
    pages_read: int = 0
    pages_failed: int = 0
    pages_truncated: int = 0
    pdfs_read: int = 0
    robots_blocked: int = 0
    robots_status: str = ""
    evidence_url: str = ""
    evidence_outcome: str = ""
    final_url: str = ""
    pages: list[PageRecord] = field(default_factory=list)
    hits: list[HitCandidate] = field(default_factory=list)
    fetched_at: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_key": self.site_key,
            "website": self.website,
            "country_code": self.country_code,
            "status": self.status,
            "pages_read": self.pages_read,
            "pages_failed": self.pages_failed,
            "pages_truncated": self.pages_truncated,
            "pdfs_read": self.pdfs_read,
            "robots_blocked": self.robots_blocked,
            "robots_status": self.robots_status,
            "evidence_url": self.evidence_url,
            "evidence_outcome": self.evidence_outcome,
            "final_url": self.final_url,
            "pages": [asdict(p) for p in self.pages],
            "hits": [asdict(h) for h in self.hits],
            "fetched_at": self.fetched_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SiteRecord":
        pages = [PageRecord(**p) for p in (d.get("pages") or [])]
        hits = [HitCandidate(**h) for h in (d.get("hits") or [])]
        return cls(
            site_key=d["site_key"],
            website=d.get("website", ""),
            country_code=d.get("country_code", ""),
            status=d.get("status", "temporary"),
            pages_read=int(d.get("pages_read", len(pages))),
            pages_failed=int(d.get("pages_failed", 0)),
            pages_truncated=int(d.get("pages_truncated", 0)),
            pdfs_read=int(d.get("pdfs_read", 0)),
            robots_blocked=int(d.get("robots_blocked", 0)),
            robots_status=d.get("robots_status", ""),
            evidence_url=d.get("evidence_url", ""),
            evidence_outcome=d.get("evidence_outcome", ""),
            final_url=d.get("final_url", ""),
            pages=pages,
            hits=hits,
            fetched_at=d.get("fetched_at", ""),
            error=d.get("error", ""),
        )


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()


def _sha256_text(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8", "ignore")).hexdigest()


def normalize_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def _host_key(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


_TWO_LEVEL_TLDS = frozenset({
    "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "org.au", "co.nz",
    "co.jp", "ne.jp", "or.jp", "com.br", "com.tr", "com.mx", "com.ar",
    "co.za", "co.in", "com.cn", "com.sg", "com.hk", "co.il", "co.kr",
})
_NON_HOTEL_EVIDENCE_HOST_RE = re.compile(
    r"(?:booking\.com|tripadvisor\.|expedia\.|agoda\.|hotels\.com|yelp\.|"
    r"facebook\.|instagram\.|google\.|youtube\.|findmeglutenfree\.|trip\.com|"
    r"celiachia\.|celiac\.|coeliac\.|aic\.)",
    re.I,
)


def _base_domain(host: str) -> str:
    parts = [p for p in (host or "").lower().split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    if ".".join(parts[-2:]) in _TWO_LEVEL_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _should_fetch_evidence(ev_url: str, home_url: str) -> bool:
    eh = _host_key(ev_url)
    hh = _host_key(home_url)
    if not eh:
        return False
    if eh == hh or _base_domain(eh) == _base_domain(hh):
        return True
    if re.search(r"\.pdf(?:\?|$)", ev_url, re.I) and not _NON_HOTEL_EVIDENCE_HOST_RE.search(eh):
        return True
    return False


_MULTI_PROP_RE = re.compile(
    r"^(?:/[a-z]{2}(?:[-_][a-z]{2})?)?"
    r"(/(?:obiekt|obiekty|noclegi|hotel|hotels|hoteles|hotelli|alberghi|property|properties|"
    r"listing|listings|place|places|establecimientos|venues|accommodations?|unterkunft|"
    r"hebergement|alloggi|alojamiento|locations|resorts|inns|pubs|vara-hotell|vara-pubar)/)"
    r"(\d+/[a-z0-9_\-]+|\d+|[a-z0-9_\-]{3,})(?:/|$)",
    re.I,
)


def multi_property_prefix(url: str) -> tuple[str, str]:
    """Return (root_section, property_prefix) normalized without locale segment (B20).

    Example:
      http://holiday.pl/obiekt/781/noclegi_u_adama/ -> ('/obiekt/', '/obiekt/781/noclegi_u_adama')
      https://chain.com/es/hotel/hotel-alpha/dining -> ('/hotel/', '/hotel/hotel-alpha')
    Returns ('', '') when URL is not a multi-property path.
    """
    try:
        pth = urllib.parse.urlparse(url or "").path.lower()
    except Exception:
        return "", ""
    if not pth or pth == "/":
        return "", ""
    m = _MULTI_PROP_RE.match(pth)
    if not m:
        return "", ""
    root = m.group(1).lower()
    prop_seg = m.group(2).lower().rstrip("/")
    # Ignore pure locale/category/single-hotel page tokens that aren't specific properties
    _generic_mp = {
        "all", "en", "es", "de", "fr", "it", "pt", "nl", "pl", "sv", "no", "da", "fi",
        "cs", "sk", "hu", "el", "tr", "ru", "ja", "zh", "ko", "ar",
        "index", "search", "overview", "list",
        "travel", "hotel-information", "home", "welcome", "willkommen", "about", "info",
        "dining", "restaurant", "restaurants", "breakfast", "food", "menu",
        "rooms", "suites", "zimmer", "chambres", "habitaciones", "camere",
        "faq", "faqs", "contact", "kontakt", "contacto", "contatti",
        "services", "facilities", "amenities", "spa", "wellness",
        "offers", "deals", "booking", "book", "reservations",
        "gallery", "photos", "location", "map",
        "events", "meetings", "weddings", "reviews", "blog", "news", "careers", "jobs",
    }
    if prop_seg in _generic_mp:
        return "", ""
    # For numeric ID + slug portals (e.g., /obiekt/781/slug), match on numeric ID root '/obiekt/781'
    if "/" in prop_seg and prop_seg.split("/", 1)[0].isdigit():
        prop_seg = prop_seg.split("/", 1)[0]
    return root, root + prop_seg


def _origin_of(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def _norm_final_url(url: str) -> str:
    return (url or "").split("#", 1)[0].rstrip("/").lower()


def _detect_dup_shell_and_thin(pages: list[PageRecord]) -> tuple[int, bool, list[PageRecord]]:
    """A13 helper: return (readable_ok_count, dup_shell_detected, dup_html_pages)."""
    readable_ok = 0
    hash_urls: dict[str, set[str]] = {}
    ok_html: list[PageRecord] = []
    for p in pages:
        if p.outcome != "ok":
            continue
        tlen = len(_norm_ws(p.clean_text))
        if p.is_pdf:
            if tlen >= 50:
                readable_ok += 1
        else:
            ok_html.append(p)
            if tlen >= SPA_MIN_TEXT_CHARS:
                readable_ok += 1
            h = (p.text_sha256 or "").strip()
            if h:
                nu = _norm_final_url(p.final_url or p.url)
                if nu:
                    hash_urls.setdefault(h, set()).add(nu)
    dup_hashes = {h for h, us in hash_urls.items() if len(us) >= 2}
    dup_shell = bool(dup_hashes)
    dup_pages = [p for p in ok_html if (p.text_sha256 or "").strip() in dup_hashes] if dup_shell else []
    return readable_ok, dup_shell, dup_pages


def classify_site_status(
    *,
    robots_status: str,
    pages_ok: int,
    pages_failed_temp: int,
    pages_truncated: int,
    pages_blocked: int,
    pages_dead: int,
    has_non_review_gf_hit: bool,
    has_any_gf_hit: bool,
    priority_incomplete: bool = False,
    evidence_outcome: str = "",
    readable_ok: int | None = None,
    dup_shell_detected: bool = False,
) -> str:
    """Explicit A8/A11/A13 state machine.

    Rules:
    - `partial` and `temporary` NEVER become `no_gf`.
    - Robots disallow with 0 read pages -> `blocked`.
    - Robots 5xx/timeout/network failure -> `temporary`.
    - Any successful page with a GF hit -> `read_ok` (even if other subpages failed/truncated).
    - Zero GF hits with recorded evidence_url unreadable (A11/A13):
        - evidence_outcome == 'blocked' -> `blocked` (never `no_gf`).
        - evidence_outcome in ('temporary', 'dead', 'cross_domain_redirect', 'thin') -> `partial` (never `no_gf`).
    - Zero GF hits with duplicate-hash shell across 2+ distinct final URLs or 0 readable pages -> `partial` (A13).
    - Zero GF hits with ANY truncated page, temporary failure, or unfinished priority pages -> `partial`.
    - Zero GF hits with zero read pages:
        - if any temporary failure -> `temporary`
        - elif any blocked -> `blocked`
        - else -> `dead`
    - Zero GF hits with all intended pages cleanly read and zero truncation/temp failures -> `no_gf`.
    """
    if robots_status == "temporary" and pages_ok == 0:
        return "temporary"
    if robots_status == "blocked" and pages_ok == 0:
        return "blocked"
    if pages_ok > 0 and (has_non_review_gf_hit or has_any_gf_hit):
        return "read_ok"
    if pages_ok == 0:
        if pages_failed_temp > 0:
            return "temporary"
        if pages_blocked > 0:
            return "blocked"
        return "dead"
    if evidence_outcome == "blocked":
        return "blocked"
    if evidence_outcome in ("temporary", "dead", "cross_domain_redirect", "thin"):
        return "partial"
    if dup_shell_detected or (readable_ok is not None and readable_ok == 0):
        return "partial"
    if pages_truncated > 0 or pages_failed_temp > 0 or priority_incomplete:
        return "partial"
    return "no_gf"


def check_prior_quote_in_full_text(rec: SiteRecord, prior_quote: str) -> bool:
    """A11 self-check: if a live hotel is classified `no_gf`, verify prior_quote[:40] is NOT in full clean_text."""
    if rec.status != "no_gf":
        return False
    needle = _norm_ws(prior_quote).lower()[:40].strip()
    if len(needle) < 12:
        return False
    return any(p.outcome == "ok" and needle in _norm_ws(p.clean_text).lower() for p in rec.pages)


def extract_pdf_text(raw: bytes, max_pages: int = MAX_PDF_PAGES) -> tuple[str, bool]:
    """Extract text from first `max_pages` PDF pages (A3). Returns (text, truncated)."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw))
        total = len(reader.pages)
        chunks = [(pg.extract_text() or "") for pg in reader.pages[:max_pages]]
        return _norm_ws(" ".join(chunks)), total > max_pages
    except Exception:
        return "", False


def _detect_page_lang(html_tree: HTMLParser, url: str, text: str) -> str:
    html_el = html_tree.css_first("html")
    raw_lang = ""
    if html_el is not None:
        raw_lang = html_el.attributes.get("lang") or html_el.attributes.get("xml:lang") or ""
    lang = normalize_lang(raw_lang)
    if not lang:
        lang = url_lang_hint(url)
    if not lang and is_cjk_text(text[:2000]):
        if re.search(r"[\u3040-\u30ff]", text[:2000]):
            lang = "ja"
        elif re.search(r"[\uac00-\ud7af]", text[:2000]):
            lang = "ko"
        else:
            lang = "zh"
    return lang


def _extract_json_ld(tree: HTMLParser) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for node in tree.css("script[type='application/ld+json']"):
        raw = (node.text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if isinstance(data, dict):
            if isinstance(data.get("@graph"), list):
                for item in data["@graph"]:
                    if isinstance(item, dict):
                        out.append(item)
            else:
                out.append(data)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    out.append(item)
    return out


_REVIEW_META_RE = re.compile(
    r"(?:^|[\s\-_])(?:reviews?|testimonials?|guestbook|recensioni?|gaestebuch|gästebuch)(?:$|[\s\-_])",
    re.I,
)
_COOKIE_TOKENS = ("cookie", "consent", "gdpr", "onetrust", "cookiebot")
_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "br", "cite", "code", "data", "del", "dfn",
    "em", "font", "i", "ins", "kbd", "label", "mark", "q", "ruby", "rt", "rp",
    "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "wbr",
})
_SEMANTIC_LEAF_TAGS = frozenset({"p", "li", "dt", "dd", "summary", "blockquote", "td", "th", "figcaption"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_PANEL_CAND_TAGS = frozenset({"div", "section", "p", "dd", "article", "ul", "ol", "span"})
_PANEL_CLASS_RE = re.compile(r"(?:panel|collapse|accordion|content|body|answer|faq|drawer|detail|expand|toggle)", re.I)


def _node_meta(node: Any) -> str:
    attrs = node.attributes or {}
    cls = attrs.get("class") or ""
    el_id = attrs.get("id") or ""
    itemtype = attrs.get("itemtype") or ""
    return f"{cls} {el_id} {itemtype}".lower()


def _is_small_cookie_node(node: Any, body_text_len: int) -> bool:
    """A10: cookie zone applies ONLY when element text is < 30% of full page text."""
    tag = (node.tag or "").lower()
    if tag in ("body", "html") or tag.startswith("-"):
        return False
    meta = _node_meta(node)
    if not any(k in meta for k in _COOKIE_TOKENS):
        return False
    ntxt_len = len(_norm_ws(node.text(separator=" ")))
    if body_text_len > 0:
        return ntxt_len < body_text_len * 0.30
    return ntxt_len < 1500


_NON_REVIEW_HEADING_RE = re.compile(
    r"(?:\bfaq\b|frequently\s+asked|domande|preguntas|fragen|questions\s+fr[ée]quent|veeljgestelde|\bsss\b|"
    r"\bmenu\b|\bmen[uù]\b|\bcarta\b|speisekarte|\bbreakfast\b|colazion|desayun|fr[üu]hst[üu]ck|petit[\s\-]?d[ée]jeuner|"
    r"kahvalt|ontbijt|frukost|śniadani|sniadani|\bdining\b|\brestaurant\b|ristorante|restaurante|"
    r"\bservices?\b|servizi|servicios|leistungen|facilit|amenit|dietary|allergen|allergy|co?eliac|gluten)",
    re.I,
)
_REVIEW_HEADING_RE = re.compile(
    r"(?:reviews?|testimonials?|recension|opinion|bewertung|\bavis\b|guestbook|guests?\s+say|g[äa]stebuch)",
    re.I,
)


def _is_false_review_wrapper(node: Any, body_text_len: int, heading_path: str) -> bool:
    """B28: suppress review zone on page-level wrappers (>50% body) or FAQ/menu/service headings."""
    if body_text_len > 0:
        ntxt_len = len(_norm_ws(node.text(separator=" ")))
        if ntxt_len > body_text_len * 0.50:
            return True
    if heading_path and _NON_REVIEW_HEADING_RE.search(heading_path) and not _REVIEW_HEADING_RE.search(heading_path):
        return True
    return False


def _zone_of_ancestors(node: Any, url: str, body_text_len: int = 0, heading_path: str = "") -> str:
    if REVIEW_URL_RE.search(url or ""):
        return "review"
    cur = node
    depth = 0
    found_footer_nav = ""
    while cur is not None and depth < 16:
        tag = (cur.tag or "").lower()
        if tag in ("body", "html"):
            break
        attrs = cur.attributes or {}
        role = (attrs.get("role") or "").lower()
        meta = _node_meta(cur)
        if _REVIEW_META_RE.search(meta):
            if not _is_false_review_wrapper(cur, body_text_len, heading_path):
                return "review"
        if _is_small_cookie_node(cur, body_text_len):
            return "cookie"
        if tag == "footer" or role == "contentinfo" or re.search(r"\bfooter\b", meta):
            found_footer_nav = found_footer_nav or "footer"
        elif tag == "nav" or role == "navigation" or re.search(r"\b(?:navbar|main-nav|nav-menu|site-nav)\b", meta):
            found_footer_nav = found_footer_nav or "nav"
        cur = cur.parent
        depth += 1
    if found_footer_nav:
        return found_footer_nav
    if FAQ_URL_RE.search(url or ""):
        return "faq"
    if MENU_URL_RE.search(url or ""):
        return "menu"
    return "main"


def _chunk_text(txt: str, max_len: int = 2000, step: int = 1800) -> list[str]:
    """Split long text blocks on whitespace boundaries with ~200-char overlap (never silently truncate)."""
    if len(txt) <= max_len:
        return [txt]
    chunks: list[str] = []
    start = 0
    n = len(txt)
    while start < n:
        if n - start <= max_len:
            chunks.append(txt[start:].strip())
            break
        end = txt.rfind(" ", start + step, start + max_len)
        if end == -1 or end <= start:
            end = start + max_len
        chunk = txt[start:end].strip()
        if chunk:
            chunks.append(chunk)
        next_start = max(start + 1, end - (max_len - step))
        ws = txt.find(" ", next_start)
        start = ws + 1 if (ws != -1 and ws < end) else next_start
    return [c for c in chunks if c]


def _has_non_inline_descendant(node: Any) -> bool:
    stack: list[Any] = []
    c = node.child
    while c is not None:
        stack.append(c)
        c = c.next
    while stack:
        cur = stack.pop()
        tag = (cur.tag or "").lower()
        if tag.startswith("-"):
            continue
        if tag not in _INLINE_TAGS:
            return True
        ch = cur.child
        while ch is not None:
            stack.append(ch)
            ch = ch.next
    return False


def _is_accordion_trigger(node: Any) -> bool:
    tag = (node.tag or "").lower()
    attrs = node.attributes or {}
    if tag == "button":
        return True
    if (attrs.get("role") or "").lower() == "button":
        return True
    if any(k in attrs for k in ("aria-controls", "aria-expanded", "data-bs-target", "data-target")):
        return True
    return False


def _next_elem_sib(node: Any) -> Any:
    sib = node.next
    while sib is not None:
        t = (sib.tag or "").lower()
        if not t.startswith("-"):
            return sib
        sib = sib.next
    return None


def _is_ancestor(maybe_anc: Any, node: Any) -> bool:
    anc_id = maybe_anc.mem_id
    cur = node.parent
    while cur is not None:
        if cur.mem_id == anc_id:
            return True
        cur = cur.parent
    return False


def _find_accordion_panel(
    trigger: Any,
    q_txt: str,
    id_map: dict[str, Any],
    claimed_nodes: set[int],
) -> Any:
    attrs = trigger.attributes or {}
    # 1. Explicit target ID via aria-controls / data-bs-target / data-target.
    for k in ("aria-controls", "data-bs-target", "data-target"):
        val = (attrs.get(k) or "").strip()
        if val:
            target_id = val.lstrip("#").split()[0]
            cand = id_map.get(target_id)
            if cand is not None and cand.mem_id != trigger.mem_id and cand.mem_id not in claimed_nodes and not _is_ancestor(cand, trigger):
                ptxt = _norm_ws(cand.text(separator=" "))
                if 0 < len(ptxt) <= 3000:
                    return cand

    def _looks_like_panel(sib: Any) -> bool:
        if sib is None:
            return False
        st = (sib.tag or "").lower()
        if st not in _PANEL_CAND_TAGS or sib.mem_id in claimed_nodes:
            return False
        sattrs = sib.attributes or {}
        if "hidden" in sattrs or "aria-hidden" in sattrs or "aria-labelledby" in sattrs:
            return True
        if _PANEL_CLASS_RE.search(_node_meta(sib)):
            return True
        if "aria-expanded" in attrs or q_txt.rstrip().endswith("?"):
            return True
        return False

    # 2. Direct next element sibling.
    sib = _next_elem_sib(trigger)
    if _looks_like_panel(sib):
        ptxt = _norm_ws(sib.text(separator=" "))
        if 0 < len(ptxt) <= 3000:
            return sib

    # 3. Parent's next element sibling when trigger is sole text-bearing child of header wrapper.
    parent = trigger.parent
    if parent is not None and (parent.tag or "").lower() not in ("body", "html"):
        par_txt = _norm_ws(parent.text(separator=" "))
        if len(par_txt) <= len(q_txt) + 4:
            psib = _next_elem_sib(parent)
            if _looks_like_panel(psib):
                ptxt = _norm_ws(psib.text(separator=" "))
                if 0 < len(ptxt) <= 3000:
                    return psib
    return None


def _heading_accordion_trigger(heading_node: Any, h_txt: str) -> Any:
    c = heading_node.child
    found = None
    while c is not None:
        t = (c.tag or "").lower()
        if t.startswith("-"):
            if (c.text(deep=False) or "").strip():
                return None
        elif _is_accordion_trigger(c) and found is None:
            if len(_norm_ws(c.text(separator=" "))) + 4 >= len(h_txt):
                found = c
            else:
                return None
        else:
            return None
        c = c.next
    return found


def parse_html_page(html: str, url: str) -> tuple[str, str, list[str], list[dict[str, Any]], list[dict[str, str]], str, list[tuple[str, str]]]:
    """Parse HTML into metadata, zone-tagged blocks, full clean text, and discovered links (A9, A10)."""
    tree = HTMLParser(html or "")
    json_ld = _extract_json_ld(tree)
    title_el = tree.css_first("title")
    title = _norm_ws(title_el.text()) if title_el else ""

    base_host = _host_key(url)
    links: list[tuple[str, str]] = []
    for a in tree.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urllib.parse.urljoin(url, href).split("#")[0]
        parsed = urllib.parse.urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if _host_key(full) == base_host and not SKIP_URL.search(full):
            links.append((full, _norm_ws(a.text())[:120]))

    for n in tree.css("script,style,noscript,svg,iframe,template"):
        n.decompose()

    headings: list[str] = []
    blocks: list[dict[str, str]] = []
    h_stack: dict[str, str] = {}
    body = tree.body
    if body is not None:
        raw_clean = _norm_ws(body.text(separator=" "))
        body_text_len = len(raw_clean)

        # Pre-index id -> node for accordion aria-controls / data-target pairing.
        id_map: dict[str, Any] = {}
        for el in body.css("[id]"):
            eid = (el.attributes.get("id") or "").strip()
            if eid and eid not in id_map:
                id_map[eid] = el

        claimed_nodes: set[int] = set()
        seen_keys: set[tuple[str, str]] = set()

        def _hpath() -> str:
            return " > ".join(h_stack[k] for k in ("h1", "h2", "h3", "h4") if k in h_stack)

        def _emit(tag: str, zone: str, txt: str, extra: dict[str, str] | None = None) -> None:
            txt = _norm_ws(txt)
            if not txt or zone == "cookie":
                return
            hp = _hpath()
            for chunk in _chunk_text(txt):
                key = (zone, _sha256_text(chunk))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                blk: dict[str, str] = {"tag": tag, "zone": zone, "h": hp, "text": chunk}
                if extra and len(txt) <= 2000:
                    blk.update(extra)
                blocks.append(blk)

        def _emit_heading_meta(htag: str, txt: str) -> None:
            if htag in ("h1", "h2", "h3", "h4"):
                level = int(htag[1])
                h_stack[htag] = txt[:160]
                for deeper in range(level + 1, 5):
                    h_stack.pop(f"h{deeper}", None)
                if len(headings) < 40:
                    headings.append(f"{htag.upper()}: {txt[:160]}")

        def _emit_accordion(trigger_node: Any, q_txt: str, panel_txt: str, panel_node: Any | None = None) -> None:
            if panel_node is not None:
                claimed_nodes.add(panel_node.mem_id)
            z = _zone_of_ancestors(trigger_node, url, body_text_len, heading_path=_hpath())
            acc_zone = z if z in ("review", "footer", "nav") else "faq"
            combined = _norm_ws(f"{q_txt} {panel_txt}")
            _emit(
                "accordion",
                acc_zone,
                combined,
                extra={"q": q_txt[:500], "a": panel_txt[:1500]},
            )

        def _walk(container: Any) -> None:
            inline_buf: list[str] = []
            c_tag_default = (container.tag or "div").lower()

            def _flush_inline() -> None:
                if not inline_buf:
                    return
                txt = _norm_ws("".join(inline_buf))
                inline_buf.clear()
                if not txt:
                    return
                z = _zone_of_ancestors(container, url, body_text_len, heading_path=_hpath())
                _emit(c_tag_default, z, txt)

            c = container.child
            while c is not None:
                ctag = (c.tag or "").lower()
                if ctag == "-comment":
                    c = c.next
                    continue
                if ctag == "-text":
                    raw_t = c.text(deep=False) or ""
                    if raw_t:
                        inline_buf.append(raw_t)
                    c = c.next
                    continue
                if c.mem_id in claimed_nodes:
                    _flush_inline()
                    c = c.next
                    continue
                if _is_small_cookie_node(c, body_text_len):
                    _flush_inline()
                    c = c.next
                    continue

                if ctag == "br":
                    inline_buf.append(" ")
                    c = c.next
                    continue

                # Native <details><summary>...</summary>...</details> accordion.
                if ctag == "details":
                    _flush_inline()
                    sum_parts: list[str] = []
                    ans_parts: list[str] = []
                    dc = c.child
                    while dc is not None:
                        dt = (dc.tag or "").lower()
                        if dt == "-comment":
                            dc = dc.next
                            continue
                        if dt == "summary":
                            sum_parts.append(_norm_ws(dc.text(separator=" ")))
                        elif dt == "-text":
                            t = _norm_ws(dc.text(deep=False) or "")
                            if t:
                                ans_parts.append(t)
                        elif not _is_small_cookie_node(dc, body_text_len):
                            t = _norm_ws(dc.text(separator=" "))
                            if t:
                                ans_parts.append(t)
                        dc = dc.next
                    q_txt = _norm_ws(" ".join(sum_parts))
                    a_txt = _norm_ws(" ".join(ans_parts))
                    if q_txt or a_txt:
                        _emit_accordion(c, q_txt, a_txt)
                    c = c.next
                    continue

                # Heading h1-h6 (also handle heading wrapping an accordion <button>).
                if ctag in _HEADING_TAGS:
                    _flush_inline()
                    h_txt = _norm_ws(c.text(separator=" "))
                    if h_txt:
                        _emit_heading_meta(ctag, h_txt)
                        trig = _heading_accordion_trigger(c, h_txt)
                        if trig is not None:
                            panel = _find_accordion_panel(trig, h_txt, id_map, claimed_nodes)
                            if panel is not None:
                                p_txt = _norm_ws(panel.text(separator=" "))
                                _emit_accordion(trig, h_txt, p_txt, panel)
                                c = c.next
                                continue
                        z = _zone_of_ancestors(c, url, body_text_len, heading_path=_hpath())
                        _emit(ctag, z, h_txt)
                    c = c.next
                    continue

                # Explicit accordion trigger (<button>, [role=button], [aria-controls], [aria-expanded], etc.).
                if _is_accordion_trigger(c):
                    q_txt = _norm_ws(c.text(separator=" "))
                    panel = _find_accordion_panel(c, q_txt, id_map, claimed_nodes) if q_txt else None
                    if panel is not None:
                        _flush_inline()
                        p_txt = _norm_ws(panel.text(separator=" "))
                        _emit_accordion(c, q_txt, p_txt, panel)
                        c = c.next
                        continue
                    if ctag == "button":
                        _flush_inline()
                        if q_txt:
                            z = _zone_of_ancestors(c, url, body_text_len, heading_path=_hpath())
                            _emit("button", z, q_txt)
                        c = c.next
                        continue

                # Pure inline elements (without non-inline descendants or distinct review zone).
                if ctag in _INLINE_TAGS and not _has_non_inline_descendant(c):
                    meta_c = _node_meta(c)
                    if _REVIEW_META_RE.search(meta_c) and not _is_false_review_wrapper(c, body_text_len, _hpath()):
                        _flush_inline()
                        t = _norm_ws(c.text(separator=" "))
                        if t:
                            _emit(ctag, "review", t)
                        c = c.next
                        continue
                    t = _norm_ws(c.text(separator=" "))
                    if t:
                        if inline_buf and not inline_buf[-1][-1:].isspace() and t[:1] not in ",.;:!?)]}":
                            inline_buf.append(" ")
                        inline_buf.append(t)
                    c = c.next
                    continue

                # Semantic leaf blocks (only when they have no nested block-level children).
                _flush_inline()
                if ctag in _SEMANTIC_LEAF_TAGS and not _has_non_inline_descendant(c):
                    txt = _norm_ws(c.text(separator=" "))
                    if txt:
                        z = _zone_of_ancestors(c, url, body_text_len, heading_path=_hpath())
                        _emit(ctag, z, txt)
                    c = c.next
                    continue

                # Generic container (div, section, article, non-leaf li/td/span/a, etc.): recurse.
                _walk(c)
                c = c.next

            _flush_inline()

        _walk(body)

        # Add JSON-LD FAQPage Q&A pairs as explicit FAQ blocks.
        for obj in json_ld:
            otypes = obj.get("@type")
            tlist = otypes if isinstance(otypes, list) else [otypes]
            if "FAQPage" in tlist:
                for qobj in obj.get("mainEntity") or []:
                    if not isinstance(qobj, dict):
                        continue
                    q_txt = _norm_ws(str(qobj.get("name") or ""))
                    acc = qobj.get("acceptedAnswer") or {}
                    a_txt = _norm_ws(str(acc.get("text") or "")) if isinstance(acc, dict) else ""
                    if q_txt or a_txt:
                        blocks.append({
                            "tag": "faq_ld",
                            "zone": "faq",
                            "h": q_txt[:160],
                            "q": q_txt[:500],
                            "a": a_txt[:1500],
                            "text": _norm_ws(f"{q_txt} {a_txt}")[:2000],
                        })

        if not blocks and raw_clean:
            blocks.append({"tag": "body", "zone": "main", "h": "", "text": raw_clean[:4000]})
    else:
        raw_clean = ""

    # A9: clean_text is ALWAYS the full visible page text (never sliced from partial selectors).
    clean_text = raw_clean
    lang = _detect_page_lang(tree, url, clean_text)
    return title, lang, headings, json_ld, blocks, clean_text, links


def _score_hit(block: dict[str, str], page: PageRecord, country_code: str) -> float:
    """Strong-to-weak hit scorer (A2, A6). Body/FAQ/menu >> generic >> footer/nav."""
    zone = block.get("zone", "main")
    txt = block.get("text", "")
    score = 0.0
    if zone == "faq":
        score += 45.0
    elif zone == "menu":
        score += 42.0
    elif zone == "main":
        score += 38.0
    elif zone == "nav":
        score += 6.0
    elif zone == "footer":
        score += 4.0
    elif zone == "review":
        score += 1.0

    if page.is_pdf:
        score += 5.0
    if PRI0.search(page.final_url or page.url):
        score += 20.0
    elif PRI.search(page.final_url or page.url):
        score += 8.0

    # Reward complete informative statements (CJK conveys equivalent info in ~1/3 char length).
    eff_len = len(txt) * 2.5 if is_cjk_text(txt) else len(txt)
    if 35 <= eff_len <= 600:
        score += 8.0
    elif eff_len >= 20:
        score += 3.0
    else:
        score -= 10.0

    if txt.rstrip().endswith("?") and not block.get("a"):
        score -= 12.0

    # Penalize purely negative mentions slightly relative to clear offers, while keeping them visible.
    if re.search(r"\b(?:breakfast|restaurant|kitchen|menu|dinner|lunch|colazione|desayuno|frühstück|kahvaltı|option|available|serve|offer|proponiamo|ofrecemos|bietet)\b|早餐|朝食|조식|提供|菜单|メニュー", txt, re.I):
        score += 10.0
    if NEG.search(txt):
        score -= 2.0

    # Language preference (A6).
    score += 5.0 * lang_priority_score(page.final_url or page.url, country_code, page.lang)
    return score


def extract_hits_from_pages(pages: list[PageRecord], country_code: str = "", limit: int = MAX_HITS_KEPT) -> list[HitCandidate]:
    """Score all GF keyword matches across stored pages and keep the strongest `limit` (A2, A9)."""
    cands: list[HitCandidate] = []
    seen_sig: set[str] = set()
    for pg in pages:
        if pg.outcome != "ok":
            continue
        blocks = pg.blocks or ([{"tag": "body", "zone": "main", "h": "", "text": pg.clean_text}] if pg.clean_text else [])
        page_hits = 0
        for blk in blocks:
            txt = blk.get("text") or ""
            if not txt or not KW.search(txt):
                continue
            page_hits += 1
            sig = re.sub(r"\W+", "", txt.lower())[:100]
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            cands.append(
                HitCandidate(
                    url=pg.final_url or pg.url,
                    page_title=pg.title,
                    lang=pg.lang,
                    zone=blk.get("zone", "main"),
                    heading_path=blk.get("h", ""),
                    text=txt[:1600],
                    strength=round(_score_hit(blk, pg, country_code), 2),
                    is_negated=bool(NEG.search(txt)),
                    is_pdf=pg.is_pdf,
                )
            )
        # A9 safety fallback: catch KW spanning adjacent non-cookie blocks.
        if page_hits == 0 and pg.blocks:
            joined = _norm_ws(" ".join(b.get("text", "") for b in pg.blocks if b.get("zone") != "cookie"))
            m = KW.search(joined)
            if m:
                start = max(0, m.start() - 250)
                end = min(len(joined), m.end() + 350)
                snip = joined[start:end].strip()
                sig = re.sub(r"\W+", "", snip.lower())[:100]
                if sig not in seen_sig:
                    seen_sig.add(sig)
                    fb_blk = {"tag": "fallback", "zone": "main", "h": "", "text": snip}
                    cands.append(
                        HitCandidate(
                            url=pg.final_url or pg.url,
                            page_title=pg.title,
                            lang=pg.lang,
                            zone="main",
                            heading_path="",
                            text=snip[:1600],
                            strength=round(_score_hit(fb_blk, pg, country_code), 2),
                            is_negated=bool(NEG.search(snip)),
                            is_pdf=pg.is_pdf,
                        )
                    )
    cands.sort(key=lambda h: (-h.strength, h.zone == "review", h.zone in ("footer", "nav"), len(h.text)))
    return cands[:limit]


class RobotsCache:
    """Fetches and caches robots.txt per origin BEFORE any page request (A5)."""

    def __init__(self, timeout: float = DEFAULT_ROBOTS_TIMEOUT) -> None:
        self._timeout = timeout
        self._cache: dict[str, tuple[str, urllib.robotparser.RobotFileParser | None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, session: aiohttp.ClientSession, url: str) -> tuple[str, urllib.robotparser.RobotFileParser | None]:
        """Returns ('allow_all' | 'parsed' | 'temporary', parser_or_None)."""
        origin = _origin_of(url)
        if origin in self._cache:
            return self._cache[origin]
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin in self._cache:
                return self._cache[origin]
            robots_url = origin + "/robots.txt"
            try:
                async with session.get(
                    robots_url,
                    timeout=aiohttp.ClientTimeout(total=self._timeout),
                    allow_redirects=True,
                    headers={"User-Agent": USER_AGENT},
                ) as resp:
                    if resp.status == 200:
                        raw = await _read_body_chunked(resp, 512 * 1024)
                        text = raw[0].decode(resp.charset or "utf-8", "ignore")
                        rp = urllib.robotparser.RobotFileParser()
                        rp.parse(text.splitlines())
                        res: tuple[str, urllib.robotparser.RobotFileParser | None] = ("parsed", rp)
                    elif resp.status in (404, 410):
                        res = ("allow_all", None)
                    elif resp.status in (401, 403, 429):
                        # Treat forbidden robots.txt conservatively as blocked/temp? If 403/429 on robots, do not crawl.
                        res = ("blocked", None)
                    elif resp.status >= 500:
                        res = ("temporary", None)
                    else:
                        res = ("temporary", None)
            except Exception:
                res = ("temporary", None)
            self._cache[origin] = res
            return res

    async def can_fetch(self, session: aiohttp.ClientSession, url: str) -> str:
        """Returns 'allow' | 'blocked' | 'temporary'."""
        state, rp = await self.get(session, url)
        if state == "temporary":
            return "temporary"
        if state == "blocked":
            return "blocked"
        if state == "allow_all" or rp is None:
            return "allow"
        try:
            ok_full = rp.can_fetch(USER_AGENT, url)
            ok_tok = rp.can_fetch(ROBOTS_TOKEN, url)
            return "allow" if (ok_full and ok_tok) else "blocked"
        except Exception:
            return "blocked"


async def _read_body_chunked(resp: aiohttp.ClientResponse, max_bytes: int) -> tuple[bytes, bool]:
    """Read full HTTP body chunk-by-chunk up to `max_bytes` (A1). Never uses `content.read(n)`."""
    buf = bytearray()
    truncated = False
    async for chunk in resp.content.iter_chunked(65536):
        if not chunk:
            continue
        remaining = max_bytes - len(buf)
        if len(chunk) > remaining:
            buf.extend(chunk[:remaining])
            truncated = True
            break
        buf.extend(chunk)
    return bytes(buf), truncated


async def default_playwright_spa_renderer(url: str, user_agent: str = USER_AGENT) -> str | None:
    """Polite headless Chromium renderer (A4). Always sends GFHotelIndexBot UA, never Chrome."""
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(user_agent=user_agent)
            page = await ctx.new_page()
            await page.goto(url, wait_until="networkidle", timeout=20000)
            html = await page.content()
            await ctx.close()
            await browser.close()
            return html
    except Exception:
        return None


class PlaywrightSpaPool:
    """Single lazy Chromium browser pool reused across a shard (A14, max 2 concurrent pages)."""

    def __init__(self, max_concurrency: int = 2, timeout_ms: int = 20000) -> None:
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._timeout_ms = int(timeout_ms)
        self._lock = asyncio.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._unavailable = False

    async def _ensure_browser(self) -> Any:
        if self._browser is not None:
            return self._browser
        if self._unavailable:
            return None
        async with self._lock:
            if self._browser is not None:
                return self._browser
            if self._unavailable:
                return None
            try:
                from playwright.async_api import async_playwright

                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(headless=True)
                return self._browser
            except Exception:
                self._unavailable = True
                return None

    async def render(self, url: str, user_agent: str = USER_AGENT) -> str | None:
        async with self._sem:
            browser = await self._ensure_browser()
            if browser is None:
                return None
            ctx = None
            try:
                ctx = await browser.new_context(user_agent=user_agent)
                page = await ctx.new_page()
                await page.goto(url, wait_until="networkidle", timeout=self._timeout_ms)
                return await page.content()
            except Exception:
                return None
            finally:
                if ctx is not None:
                    try:
                        await ctx.close()
                    except Exception:
                        pass

    async def aclose(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


async def fetch_page(
    session: aiohttp.ClientSession,
    url: str,
    robots: RobotsCache,
    *,
    country_code: str = "",
    timeout: float = DEFAULT_PAGE_TIMEOUT,
    spa_renderer: SpaRenderer | None = None,
    allow_spa: bool = False,
) -> tuple[PageRecord, list[tuple[str, str]]]:
    """Fetch a single HTML or PDF page politely, respecting robots.txt first (A1, A3, A4, A5, A13)."""
    now = _utc_now()
    url = normalize_url(url)
    if not url:
        return PageRecord(url="", final_url="", http_status=0, outcome="dead", error="empty_url", fetched_at=now), []

    rb_state = await robots.can_fetch(session, url)
    if rb_state == "blocked":
        return PageRecord(url=url, final_url=url, http_status=0, outcome="blocked", error="robots_disallow", fetched_at=now), []
    if rb_state == "temporary":
        return PageRecord(url=url, final_url=url, http_status=0, outcome="temporary", error="robots_unavailable", fetched_at=now), []

    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": accept_language_header(country_code),
    }
    try:
        async with session.get(
            url,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
            headers=headers,
        ) as resp:
            final_url = str(resp.url)
            status = resp.status
            ct = (resp.headers.get("content-type") or "").lower()

            if status in (401, 403, 429):
                return PageRecord(
                    url=url, final_url=final_url, http_status=status, outcome="blocked",
                    content_type=ct, error=f"http_{status}", fetched_at=now,
                ), []
            if status in (404, 410):
                return PageRecord(
                    url=url, final_url=final_url, http_status=status, outcome="dead",
                    content_type=ct, error=f"http_{status}", fetched_at=now,
                ), []
            if status >= 500 or status in (202, 408):
                return PageRecord(
                    url=url, final_url=final_url, http_status=status, outcome="temporary",
                    content_type=ct, error=f"http_{status}", fetched_at=now,
                ), []
            if status != 200:
                return PageRecord(
                    url=url, final_url=final_url, http_status=status, outcome="temporary",
                    content_type=ct, error=f"http_{status}", fetched_at=now,
                ), []

            is_pdf = ("application/pdf" in ct) or bool(re.search(r"\.pdf(?:\?|$)", final_url, re.I))
            max_b = MAX_PDF_BYTES if is_pdf else MAX_HTML_BYTES
            raw, truncated = await _read_body_chunked(resp, max_b)

            if is_pdf or raw[:5] == b"%PDF-":
                pdf_txt, pdf_trunc = extract_pdf_text(raw, max_pages=MAX_PDF_PAGES)
                lang = url_lang_hint(final_url)
                rec = PageRecord(
                    url=url, final_url=final_url, http_status=200, outcome="ok",
                    content_type=ct or "application/pdf", lang=lang,
                    title=os.path.basename(urllib.parse.urlparse(final_url).path)[:120],
                    blocks=[{"tag": "pdf", "zone": "menu" if PDF_PRI.search(final_url) else "main", "h": "", "text": pdf_txt[:16000]}] if pdf_txt else [],
                    clean_text=pdf_txt,
                    text_sha256=_sha256_text(pdf_txt),
                    truncated=truncated or pdf_trunc,
                    byte_len=len(raw),
                    is_pdf=True,
                    via="pdf",
                    fetched_at=now,
                )
                return rec, []

            html = raw.decode(resp.charset or "utf-8", "ignore")
            if "html" not in ct and "<html" not in html[:1000].lower() and "<body" not in html[:1000].lower():
                return PageRecord(
                    url=url, final_url=final_url, http_status=200, outcome="dead",
                    content_type=ct, error="not_html", fetched_at=now,
                ), []

            if BLOCK_BODY_RE.search(html[:25000]) or (len(html) < 8000 and LOGIN_WALL_RE.search(html)):
                return PageRecord(
                    url=url, final_url=final_url, http_status=200, outcome="blocked",
                    content_type=ct, error="challenge_or_login", fetched_at=now,
                ), []

            if SOFT_404_RE.search(html[:4000]):
                return PageRecord(
                    url=url, final_url=final_url, http_status=404, outcome="dead",
                    content_type=ct, error="soft_404", fetched_at=now,
                ), []

            title, lang, headings, json_ld, blocks, clean_text, links = parse_html_page(html, final_url)
            if title and CHALLENGE_TITLE_RE.search(title):
                return PageRecord(
                    url=url, final_url=final_url, http_status=200, outcome="blocked",
                    content_type=ct, title=title, error="challenge_title", fetched_at=now,
                ), []
            via = "live"

            # A4/A14: SPA fallback ONLY when HTTP 200, robots explicitly allowed, not blocked, and visible text < 300 chars.
            if allow_spa and spa_renderer is not None and len(clean_text) < SPA_MIN_TEXT_CHARS:
                if final_url == url or await robots.can_fetch(session, final_url) == "allow":
                    rendered = await spa_renderer(final_url, USER_AGENT)
                    if rendered and not BLOCK_BODY_RE.search(rendered[:25000]):
                        r_title, r_lang, r_heads, r_ld, r_blocks, r_text, r_links = parse_html_page(rendered, final_url)
                        if r_title and CHALLENGE_TITLE_RE.search(r_title):
                            return PageRecord(
                                url=url, final_url=final_url, http_status=200, outcome="blocked",
                                content_type=ct, title=r_title, error="challenge_title", fetched_at=now,
                            ), []
                        if len(r_text) > len(clean_text):
                            title, lang, headings, json_ld, blocks, clean_text, links = (
                                r_title, r_lang, r_heads, r_ld, r_blocks, r_text, r_links
                            )
                            via = "spa"

            rec = PageRecord(
                url=url,
                final_url=final_url,
                http_status=200,
                outcome="ok",
                content_type=ct,
                lang=lang,
                title=title,
                headings=headings,
                json_ld=json_ld,
                blocks=blocks,
                clean_text=clean_text,
                text_sha256=_sha256_text(clean_text),
                truncated=truncated,
                byte_len=len(raw),
                is_pdf=False,
                via=via,
                fetched_at=now,
            )
            return rec, links

    except aiohttp.ClientConnectorDNSError as ex:
        return PageRecord(url=url, final_url=url, http_status=0, outcome="dead", error=f"dns:{ex}"[:100], fetched_at=now), []
    except (aiohttp.ClientConnectorError, aiohttp.ClientOSError) as ex:
        msg = str(ex).lower()
        if "name or service not known" in msg or "nodename nor servname" in msg or "nxdomain" in msg or "temporary failure in name" not in msg and "dns" in msg:
            return PageRecord(url=url, final_url=url, http_status=0, outcome="dead", error=f"dns:{type(ex).__name__}", fetched_at=now), []
        return PageRecord(url=url, final_url=url, http_status=0, outcome="temporary", error=f"conn:{type(ex).__name__}", fetched_at=now), []
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as ex:
        return PageRecord(url=url, final_url=url, http_status=0, outcome="temporary", error=f"temp:{type(ex).__name__}", fetched_at=now), []


def _link_sort_key(url: str, anchor: str, country_code: str) -> tuple[int, int, int, int]:
    """Order internal links: PRI0 food/dining > PRI FAQ/services > other, language match (A6), shorter URL."""
    combined = f"{url} {anchor}"
    if PRI0.search(combined):
        p = 0
    elif PRI.search(combined):
        p = 1
    else:
        p = 2
    lp = -lang_priority_score(url, country_code)
    is_review = 1 if REVIEW_URL_RE.search(url) else 0
    return (is_review, lp, p, len(url))


async def _fetch_sitemap_links(
    session: aiohttp.ClientSession,
    root_origin: str,
    robots: RobotsCache,
    country_code: str,
) -> list[tuple[str, str]]:
    sm_url = root_origin + "/sitemap.xml"
    if await robots.can_fetch(session, sm_url) != "allow":
        return []
    found: list[tuple[str, str]] = []
    try:
        async with session.get(
            sm_url,
            timeout=aiohttp.ClientTimeout(total=10),
            headers={"User-Agent": USER_AGENT, "Accept-Language": accept_language_header(country_code)},
        ) as resp:
            if resp.status != 200:
                return []
            raw, _ = await _read_body_chunked(resp, 1_500_000)
            xml = raw.decode("utf-8", "ignore")
            locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
            sub_xmls = [l for l in locs if l.lower().endswith(".xml")][:2]
            for l in locs:
                if not l.lower().endswith(".xml") and not SKIP_URL.search(l):
                    found.append((l, ""))
            for sx in sub_xmls:
                if await robots.can_fetch(session, sx) != "allow":
                    continue
                async with session.get(sx, timeout=aiohttp.ClientTimeout(total=8), headers={"User-Agent": USER_AGENT}) as r2:
                    if r2.status == 200:
                        raw2, _ = await _read_body_chunked(r2, 1_000_000)
                        for l2 in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", raw2.decode("utf-8", "ignore")):
                            if not l2.lower().endswith(".xml") and not SKIP_URL.search(l2):
                                found.append((l2, ""))
    except Exception:
        return found
    return found


async def fetch_site(
    session: aiohttp.ClientSession,
    site_key: str,
    website: str,
    *,
    country_code: str = "",
    evidence_url: str = "",
    max_pages: int = MAX_PAGES_PER_SITE,
    max_pdfs: int = MAX_PDFS_PER_SITE,
    robots: RobotsCache | None = None,
    spa_renderer: SpaRenderer | None = None,
    allow_spa: bool = False,
    use_sitemap: bool = True,
) -> SiteRecord:
    """Crawl one hotel website politely following §4.2 and A1-A8 rules."""
    rb = robots or RobotsCache()
    now = _utc_now()
    home_url = normalize_url(website)
    rec = SiteRecord(site_key=site_key, website=home_url, country_code=country_code, fetched_at=now)
    if not home_url:
        rec.status = "dead"
        rec.error = "no_website"
        return rec

    # A5: ALWAYS check robots.txt BEFORE opening homepage or evidence_url!
    rb_check = await rb.can_fetch(session, home_url)
    rec.robots_status = rb_check
    if rb_check in ("blocked", "temporary"):
        rec.status = rb_check
        rec.error = f"robots_{rb_check}"
        if rb_check == "blocked":
            rec.robots_blocked += 1
        return rec

    visited: set[str] = set()
    pages: list[PageRecord] = []
    temp_fails = 0
    blocked_fails = 0
    dead_fails = 0
    html_links: list[tuple[str, str]] = []
    pdf_links: list[tuple[str, str]] = []
    host_sem = asyncio.Semaphore(MAX_CONCURRENT_PER_HOST)

    async def _get_one(target: str) -> tuple[PageRecord, list[tuple[str, str]]]:
        async with host_sem:
            return await fetch_page(
                session,
                target,
                rb,
                country_code=country_code,
                spa_renderer=spa_renderer,
                allow_spa=allow_spa,
            )

    home_mp_root, home_mp_prop = multi_property_prefix(home_url)

    def _is_sibling_property(lu: str) -> bool:
        if not home_mp_root:
            return False
        l_root, l_prop = multi_property_prefix(lu)
        return bool(l_root and l_root == home_mp_root and l_prop != home_mp_prop)

    def _collect_links(found: list[tuple[str, str]]) -> None:
        for lu, anchor in found:
            if _is_sibling_property(lu):
                continue
            if re.search(r"\.pdf(?:\?|$)", lu, re.I):
                if PDF_PRI.search(lu) or PDF_PRI.search(anchor):
                    pdf_links.append((lu, anchor))
            else:
                html_links.append((lu, anchor))

    def _record_page(pr: PageRecord, found: list[tuple[str, str]]) -> None:
        nonlocal temp_fails, blocked_fails, dead_fails
        pages.append(pr)
        if pr.outcome == "ok":
            if pr.is_pdf:
                rec.pdfs_read += 1
            else:
                rec.pages_read += 1
            if pr.truncated:
                rec.pages_truncated += 1
            _collect_links(found)
        elif pr.outcome == "temporary":
            rec.pages_failed += 1
            temp_fails += 1
        elif pr.outcome == "blocked":
            blocked_fails += 1
            if pr.error == "robots_disallow":
                rec.robots_blocked += 1
        elif pr.outcome == "dead":
            dead_fails += 1

    # 1. Known evidence_url FIRST (§4.2, A11) if same host, base domain, or hotel PDF.
    if evidence_url:
        ev = normalize_url(evidence_url)
        if ev and ev not in visited and _should_fetch_evidence(ev, home_url):
            rec.evidence_url = ev
            visited.add(ev)
            ev_rb = await rb.can_fetch(session, ev)
            if ev_rb == "allow":
                pr, fl = await _get_one(ev)
                rec.evidence_outcome = pr.outcome
                _record_page(pr, fl)
            elif ev_rb == "blocked":
                rec.evidence_outcome = "blocked"
                rec.robots_blocked += 1
                blocked_fails += 1
            else:
                rec.evidence_outcome = "temporary"
                temp_fails += 1

    # 2. Homepage (if not already visited as evidence_url).
    if home_url not in visited:
        visited.add(home_url)
        pr, fl = await _get_one(home_url)
        _record_page(pr, fl)
        if pr.outcome == "ok":
            rec.final_url = pr.final_url
            visited.add(pr.final_url)
            if pr.final_url and _host_key(pr.final_url) != _host_key(home_url):
                # Redirected to a new host: honor its robots.txt for sitemap/subpages.
                home_origin = _origin_of(pr.final_url)
            else:
                home_origin = _origin_of(pr.final_url or home_url)
            if use_sitemap:
                sm_links = await _fetch_sitemap_links(session, home_origin, rb, country_code)
                _collect_links(sm_links)
    elif pages and pages[0].outcome == "ok":
        rec.final_url = pages[0].final_url

    # 3. Exhaust priority internal pages within budget (DO NOT stop at 3 raw hits — A2!).
    dedup_html: dict[str, str] = {}
    for lu, anchor in html_links:
        if lu not in visited and (lu not in dedup_html or (not dedup_html[lu] and anchor)):
            dedup_html[lu] = anchor

    ordered_html = sorted(
        dedup_html.items(),
        key=lambda kv: _link_sort_key(kv[0], kv[1], country_code),
    )

    priority_queue = [(u, a) for u, a in ordered_html if PRI.search(u) or PRI.search(a)]
    other_queue = [(u, a) for u, a in ordered_html if not (PRI.search(u) or PRI.search(a))]
    queue = priority_queue + other_queue

    priority_incomplete = False
    to_fetch_html: list[str] = []
    budget_left = max(0, max_pages - rec.pages_read)
    for u, _ in queue:
        if len(to_fetch_html) >= budget_left:
            if any(PRI.search(pu) or PRI.search(pa) for pu, pa in queue[len(to_fetch_html) :]):
                # Note: hitting max_pages cap cleanly does NOT mean partial unless truncated/temp error,
                # except when priority pages were skipped purely because of a hard cap.
                priority_incomplete = False
            break
        if u not in visited:
            visited.add(u)
            to_fetch_html.append(u)

    if to_fetch_html:
        results = await asyncio.gather(*(_get_one(u) for u in to_fetch_html))
        for pr, fl in results:
            _record_page(pr, fl)

    # 4. Read up to `max_pdfs` dining/menu/breakfast/allergen PDFs (A3).
    dedup_pdfs: list[str] = []
    seen_pdf: set[str] = set()
    for pu, pa in sorted(pdf_links, key=lambda kv: _link_sort_key(kv[0], kv[1], country_code)):
        if pu not in visited and pu not in seen_pdf:
            seen_pdf.add(pu)
            dedup_pdfs.append(pu)
        if len(dedup_pdfs) >= max_pdfs:
            break

    if dedup_pdfs:
        pdf_results = await asyncio.gather(*(_get_one(u) for u in dedup_pdfs))
        for pr, fl in pdf_results:
            _record_page(pr, fl)

    rec.pages = pages
    rec.hits = extract_hits_from_pages(pages, country_code=country_code, limit=MAX_HITS_KEPT)

    # A13: Cross-domain evidence redirect (e.g., mantrasharks -> all.accor.com) and thin evidence page
    if rec.evidence_url:
        ev_norm = normalize_url(rec.evidence_url)
        ev_pg = next((p for p in pages if _norm_final_url(p.url) == _norm_final_url(ev_norm)), None)
        if ev_pg is not None and ev_pg.outcome == "ok":
            if _base_domain(_host_key(ev_pg.final_url)) != _base_domain(_host_key(ev_norm)):
                rec.evidence_outcome = "cross_domain_redirect"
            elif (not ev_pg.is_pdf) and len(_norm_ws(ev_pg.clean_text)) < SPA_MIN_TEXT_CHARS and not rec.hits:
                rec.evidence_outcome = "thin"

    readable_ok, dup_shell, dup_pages = _detect_dup_shell_and_thin(pages)

    # A14: If duplicate-hash shell detected with 0 GF hits, try SPA on up to 2 robots-allowed priority URLs.
    # A17: also render the known evidence page when no page shows a gluten word: FAQ answers and menus are often added by a
    # script, and a hotel must not leave the site because of that (28 Dec 2026 re-check).
    ev_key = _norm_final_url(rec.evidence_url) if rec.evidence_url else ""
    ev_pages = [p for p in pages if ev_key and p.outcome == "ok" and not p.is_pdf and p.via != "spa" and _norm_final_url(p.url) == ev_key]
    if not dup_shell:
        dup_pages = []
    if allow_spa and spa_renderer is not None and not rec.hits and (dup_pages or ev_pages):
        spa_targets: list[PageRecord] = []
        seen_t: set[str] = set()
        for cand_u in (rec.evidence_url, home_url):
            if not cand_u:
                continue
            cn = _norm_final_url(cand_u)
            pg = next((p for p in [*dup_pages, *ev_pages] if _norm_final_url(p.url) == cn or _norm_final_url(p.final_url) == cn), None)
            if pg is not None and cn not in seen_t:
                seen_t.add(cn)
                spa_targets.append(pg)
        for pg in dup_pages:
            if len(spa_targets) >= 2:
                break
            pn = _norm_final_url(pg.final_url or pg.url)
            if pn not in seen_t:
                seen_t.add(pn)
                spa_targets.append(pg)
        for pg in spa_targets[:2]:
            target_url = pg.final_url or pg.url
            if await rb.can_fetch(session, target_url) != "allow":
                continue
            rendered = await spa_renderer(target_url, USER_AGENT)
            if not rendered or BLOCK_BODY_RE.search(rendered[:25000]):
                continue
            r_title, r_lang, r_heads, r_ld, r_blocks, r_text, _ = parse_html_page(rendered, target_url)
            if r_title and CHALLENGE_TITLE_RE.search(r_title):
                pg.outcome = "blocked"
                pg.title = r_title
                pg.error = "challenge_title"
                blocked_fails += 1
                rec.pages_read = max(0, rec.pages_read - 1)
                continue
            if len(_norm_ws(r_text)) >= SPA_MIN_TEXT_CHARS and _sha256_text(r_text) != pg.text_sha256:
                pg.title = r_title
                pg.lang = r_lang
                pg.headings = r_heads
                pg.json_ld = r_ld
                pg.blocks = r_blocks
                pg.clean_text = r_text
                pg.text_sha256 = _sha256_text(r_text)
                pg.via = "spa"
        rec.hits = extract_hits_from_pages(pages, country_code=country_code, limit=MAX_HITS_KEPT)
        readable_ok, dup_shell, _ = _detect_dup_shell_and_thin(pages)
        if rec.evidence_url and rec.evidence_outcome == "thin":
            ev_norm = normalize_url(rec.evidence_url)
            ev_pg = next((p for p in pages if _norm_final_url(p.url) == _norm_final_url(ev_norm)), None)
            if ev_pg is not None and ev_pg.outcome == "ok" and len(_norm_ws(ev_pg.clean_text)) >= SPA_MIN_TEXT_CHARS:
                rec.evidence_outcome = "ok"

    pages_ok = rec.pages_read + rec.pdfs_read
    has_non_rev = any(h.zone != "review" for h in rec.hits)
    rec.status = classify_site_status(
        robots_status=rec.robots_status,
        pages_ok=pages_ok,
        pages_failed_temp=temp_fails,
        pages_truncated=rec.pages_truncated,
        pages_blocked=blocked_fails,
        pages_dead=dead_fails,
        has_non_review_gf_hit=has_non_rev,
        has_any_gf_hit=bool(rec.hits),
        priority_incomplete=priority_incomplete,
        evidence_outcome=rec.evidence_outcome,
        readable_ok=readable_ok,
        dup_shell_detected=dup_shell,
    )
    if not rec.final_url:
        rec.final_url = home_url
    return rec


def reevaluate_site_record(rec: SiteRecord) -> SiteRecord:
    """Re-run hit extraction and status classification from stored pages with 0 HTTP requests (A7, A11, A13)."""
    rec.hits = extract_hits_from_pages(rec.pages, country_code=rec.country_code, limit=MAX_HITS_KEPT)
    pages_ok = sum(1 for p in rec.pages if p.outcome == "ok")
    temp_fails = sum(1 for p in rec.pages if p.outcome == "temporary")
    blocked_fails = sum(1 for p in rec.pages if p.outcome == "blocked")
    dead_fails = sum(1 for p in rec.pages if p.outcome == "dead")
    trunc = sum(1 for p in rec.pages if p.outcome == "ok" and p.truncated)
    rec.pages_truncated = trunc
    ev_out = rec.evidence_outcome
    if rec.evidence_url:
        ev_norm = normalize_url(rec.evidence_url)
        ev_pg = next((p for p in rec.pages if _norm_final_url(p.url) == _norm_final_url(ev_norm)), None)
        if ev_pg is not None and ev_pg.outcome == "ok":
            if _base_domain(_host_key(ev_pg.final_url)) != _base_domain(_host_key(ev_norm)):
                ev_out = "cross_domain_redirect"
            elif (not ev_pg.is_pdf) and len(_norm_ws(ev_pg.clean_text)) < SPA_MIN_TEXT_CHARS and not rec.hits:
                ev_out = "thin"
            rec.evidence_outcome = ev_out
    readable_ok, dup_shell, _ = _detect_dup_shell_and_thin(rec.pages)
    rec.status = classify_site_status(
        robots_status=rec.robots_status or ("allow" if pages_ok > 0 else "temporary"),
        pages_ok=pages_ok,
        pages_failed_temp=temp_fails,
        pages_truncated=trunc,
        pages_blocked=blocked_fails,
        pages_dead=dead_fails,
        has_non_review_gf_hit=any(h.zone != "review" for h in rec.hits),
        has_any_gf_hit=bool(rec.hits),
        evidence_outcome=ev_out,
        readable_ok=readable_ok,
        dup_shell_detected=dup_shell,
    )
    return rec


def save_packet(records: list[SiteRecord], path: str, recipients: list[str] | None = None) -> None:
    """Save SiteRecords to `.jsonl`, `.jsonl.gz`, `.jsonl.zst`, or `.age` packet (A7)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    payload = "\n".join(json.dumps(r.to_dict(), ensure_ascii=False) for r in records) + ("\n" if records else "")
    raw = payload.encode("utf-8")

    is_age = path.endswith(".age")
    inner = path[:-4] if is_age else path
    if inner.endswith(".zst"):
        import zstandard as zstd

        data = zstd.ZstdCompressor(level=6).compress(raw)
    elif inner.endswith(".gz"):
        data = gzip.compress(raw)
    else:
        data = raw

    if is_age:
        if not recipients:
            raise ValueError("recipients required for .age packet")
        cmd = ["age"]
        for r in recipients:
            cmd.extend(["-r", r])
        cmd.extend(["-o", path])
        subprocess.run(cmd, input=data, check=True)
    else:
        with open(path, "wb") as f:
            f.write(data)


def load_packet(path: str, identity: str | None = None) -> list[SiteRecord]:
    """Load SiteRecords from `.jsonl`, `.jsonl.gz`, `.jsonl.zst`, or `.age` packet (A7)."""
    is_age = path.endswith(".age")
    inner = path[:-4] if is_age else path
    if is_age:
        if not identity:
            raise ValueError("identity file required to decrypt .age packet")
        data = subprocess.check_output(["age", "-d", "-i", identity, path])
    else:
        with open(path, "rb") as f:
            data = f.read()

    if inner.endswith(".zst"):
        import zstandard as zstd

        raw = zstd.ZstdDecompressor().decompress(data)
    elif inner.endswith(".gz"):
        raw = gzip.decompress(data)
    else:
        raw = data

    return [SiteRecord.from_dict(json.loads(line)) for line in raw.decode("utf-8").split("\n") if line.strip()]


def parse_warc_record(raw_gz: bytes) -> tuple[str, str | bytes]:
    """Port of Common Crawl WARC record extractor from pipeline/fetch_shard.py."""
    data = gzip.decompress(raw_gz)
    parts = data.split(b"\r\n\r\n", 2)
    if len(parts) < 3:
        return "html", ""
    headers, body = parts[1], parts[2]
    if body[:5] == b"%PDF-":
        return "pdf", body
    m = re.search(rb"charset=([\w\-]+)", headers, re.I)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        return "html", body.decode(enc, "ignore")
    except LookupError:
        return "html", body.decode("utf-8", "ignore")
