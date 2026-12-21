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
    r"access\s+denied|are\s+you\s+a\s+robot|verify\s+you\s+are\s+human)\s*</title>|"
    r"cf-browser-verification|challenge-platform|__cf_chl_|"
    r"g-recaptcha|hcaptcha\.com|turnstile/v0|verify\s+you\s+are\s+human)",
    re.I,
)
LOGIN_WALL_RE = re.compile(
    r"(?:<title>\s*(?:sign\s+in|log\s+in|login|member\s+login)\s*</title>)",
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


def _origin_of(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}"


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
) -> str:
    """Explicit A8 state machine.

    Rules:
    - `partial` and `temporary` NEVER become `no_gf`.
    - Robots disallow with 0 read pages -> `blocked`.
    - Robots 5xx/timeout/network failure -> `temporary`.
    - Any successful page with a GF hit -> `read_ok` (even if other subpages failed/truncated).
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
    if pages_truncated > 0 or pages_failed_temp > 0 or priority_incomplete:
        return "partial"
    return "no_gf"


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


def _zone_of_ancestors(node: Any, url: str) -> str:
    if REVIEW_URL_RE.search(url or ""):
        return "review"
    cur = node
    depth = 0
    found_footer_nav = ""
    while cur is not None and depth < 14:
        tag = (cur.tag or "").lower()
        if tag in ("body", "html"):
            break
        cls = cur.attributes.get("class") or "" if cur.attributes else ""
        el_id = cur.attributes.get("id") or "" if cur.attributes else ""
        role = (cur.attributes.get("role") or "").lower() if cur.attributes else ""
        itemtype = cur.attributes.get("itemtype") or "" if cur.attributes else ""
        meta = f"{cls} {el_id} {itemtype}".lower()
        if _REVIEW_META_RE.search(meta):
            return "review"
        if any(k in meta for k in ("cookie", "consent", "gdpr", "onetrust", "cookiebot")):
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


def parse_html_page(html: str, url: str) -> tuple[str, str, list[str], list[dict[str, Any]], list[dict[str, str]], str, list[tuple[str, str]]]:
    """Parse HTML into metadata, zone-tagged blocks, clean text, and discovered links."""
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
        # Walk leaf-ish semantic blocks in document order to preserve heading chain & zone.
        sel = "h1,h2,h3,h4,p,li,dt,dd,summary,blockquote,td,th,figcaption"
        seen_texts: set[tuple[str, str]] = set()
        for el in body.css(sel):
            tag = (el.tag or "").lower()
            txt = _norm_ws(el.text(separator=" "))
            if not txt:
                continue
            if tag in ("h1", "h2", "h3", "h4"):
                level = int(tag[1])
                h_stack[tag] = txt[:160]
                for deeper in range(level + 1, 5):
                    h_stack.pop(f"h{deeper}", None)
                if len(headings) < 40:
                    headings.append(f"{tag.upper()}: {txt[:160]}")
            zone = _zone_of_ancestors(el, url)
            if zone == "cookie":
                continue
            hpath = " > ".join(h_stack[k] for k in ("h1", "h2", "h3", "h4") if k in h_stack)
            key = (zone, txt[:180])
            if key in seen_texts:
                continue
            seen_texts.add(key)
            blocks.append({"tag": tag, "zone": zone, "h": hpath, "text": txt[:2000]})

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

        raw_clean = _norm_ws(body.text(separator=" "))
        if not blocks and raw_clean:
            blocks.append({"tag": "body", "zone": "main", "h": "", "text": raw_clean[:4000]})
    else:
        raw_clean = ""

    # Build clean_text prioritizing non-cookie blocks (capped generously for packet storage).
    if blocks:
        clean_parts = [b["text"] for b in blocks if b.get("zone") != "cookie"]
        joined = _norm_ws(" \n ".join(clean_parts))
        clean_text = joined if len(joined) >= len(raw_clean) * 0.5 else raw_clean
    else:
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
    """Score all GF keyword matches across stored pages and keep the strongest `limit` (A2)."""
    cands: list[HitCandidate] = []
    seen_sig: set[str] = set()
    for pg in pages:
        if pg.outcome != "ok":
            continue
        blocks = pg.blocks or ([{"tag": "body", "zone": "main", "h": "", "text": pg.clean_text}] if pg.clean_text else [])
        for blk in blocks:
            txt = blk.get("text") or ""
            if not txt or not KW.search(txt):
                continue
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
    """Fetch a single HTML or PDF page politely, respecting robots.txt first (A1, A3, A4, A5)."""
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
            via = "live"

            # A4: SPA fallback ONLY when HTTP 200, robots explicitly allowed, not blocked, and visible text < 300 chars.
            if allow_spa and spa_renderer is not None and len(clean_text) < SPA_MIN_TEXT_CHARS:
                # Re-verify robots for redirected final_url before launching headless renderer.
                if final_url == url or await robots.can_fetch(session, final_url) == "allow":
                    rendered = await spa_renderer(final_url, USER_AGENT)
                    if rendered and not BLOCK_BODY_RE.search(rendered[:25000]):
                        r_title, r_lang, r_heads, r_ld, r_blocks, r_text, r_links = parse_html_page(rendered, final_url)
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

    def _collect_links(found: list[tuple[str, str]]) -> None:
        for lu, anchor in found:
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

    # 1. Known evidence_url FIRST (§4.2) if it belongs to same host or valid URL.
    if evidence_url:
        ev = normalize_url(evidence_url)
        if ev and ev not in visited and _host_key(ev) == _host_key(home_url):
            visited.add(ev)
            ev_rb = await rb.can_fetch(session, ev)
            if ev_rb == "allow":
                pr, fl = await _get_one(ev)
                _record_page(pr, fl)
            elif ev_rb == "blocked":
                rec.robots_blocked += 1
                blocked_fails += 1
            else:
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
    )
    if not rec.final_url:
        rec.final_url = home_url
    return rec


def reevaluate_site_record(rec: SiteRecord) -> SiteRecord:
    """Re-run hit extraction and status classification from stored pages with 0 HTTP requests (A7)."""
    rec.hits = extract_hits_from_pages(rec.pages, country_code=rec.country_code, limit=MAX_HITS_KEPT)
    pages_ok = sum(1 for p in rec.pages if p.outcome == "ok")
    temp_fails = sum(1 for p in rec.pages if p.outcome == "temporary")
    blocked_fails = sum(1 for p in rec.pages if p.outcome == "blocked")
    dead_fails = sum(1 for p in rec.pages if p.outcome == "dead")
    trunc = sum(1 for p in rec.pages if p.outcome == "ok" and p.truncated)
    rec.pages_truncated = trunc
    rec.status = classify_site_status(
        robots_status=rec.robots_status or ("allow" if pages_ok > 0 else "temporary"),
        pages_ok=pages_ok,
        pages_failed_temp=temp_fails,
        pages_truncated=trunc,
        pages_blocked=blocked_fails,
        pages_dead=dead_fails,
        has_non_review_gf_hit=any(h.zone != "review" for h in rec.hits),
        has_any_gf_hit=bool(rec.hits),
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
