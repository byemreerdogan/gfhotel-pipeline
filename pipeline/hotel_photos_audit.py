#!/usr/bin/env python3
"""100% Real Hotel Photo Audit, Cleanup, Deep Recovery (enrich_v2 + Wikimedia) & Safe TEST D1 SQL Generator.

Subcommands:
  snapshot  - Fetch live sitemap hotel slugs & /api/points coordinates from gfhotel-test.
  shard     - Inspect 100% of existing hotel images via Pixel + OpenCLIP CPU Vision; run
              ethical robots.txt-compliant enrich_v2 (incl. polite SPA DOM render) for 0-photo hotels.
  aggregate - Global cross-hotel sha256/dhash clustering, polite Wikimedia Commons building matching,
              Gemini Vision referee (100% Wikimedia + 300 borderline + QA precision samples),
              SQLite schema clone dry-run & TEST D1 fix pack generation.

Zero AI-generated images. Zero OTA scraping. Zero bot/CAPTCHA bypass.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import datetime
import difflib
import gzip
import html
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

import requests
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from audit_aggregate import _gemini_json_call, _probe_gemini_models  # noqa: E402
from deep_audit import (  # noqa: E402
    DEFAULT_BASE,
    HotelPageParser,
    OTA_DIRECTORY_DOMAINS,
    _domain_of,
    _norm_txt,
    _reg_domain,
    parse_hotel_html,
)
from enrich import extract_jsonld_images, is_ota_host, origin_referer, parse_srcset  # noqa: E402
from photo_vision import (  # noqa: E402
    HARD_PIXEL_REJECTS,
    VisionClassifier,
    hamming_dhash,
    inspect_pixels,
)
from quality_gate import BAD_IMG_RE  # noqa: E402

SITE_BOT_UA = "GFHotelIndexBot/1.0 (+https://glutenfreehotelindex.com; hello@glutenfreehotelindex.com)"
BROWSER_IMG_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SOCIAL_EXPIRING_CDN_RE = re.compile(
    r"(?:cdninstagram\.com|fbcdn\.net|lookaside\.fbsbx\.com|pbs\.twimg\.com)", re.I
)

EXTENDED_BAD_CAND_RE = re.compile(
    r"(?:^|[/_\-.?=&])(?:staff|team|chef|owner|founder|portrait|headshot|avatar|wedding|couple|"
    r"coupon|discount|voucher|menu|flyer|poster|brochure|certificate|award|awards|tripadvisor|"
    r"michelin|qr|qrcode|floorplan|staticmap|gmap|maps?|marker|pin|logo|logos|icon|icons|"
    r"favicon|sprite|placeholder|blank|pixel|tracking|tracker|beacon|spinner|loader|spacer|1x1|"
    r"payment|visa|mastercard|amex|paypal|flag|flags|badge|badges)(?:$|[/_\-.?=&0-9])|"
    r"(?:staticmap|favicon|sprite|placeholder|tripadvisor|booking\.com|bstatic\.com|expediacdn|maps\.googleapis\.com)",
    re.I,
)
BAD_EXT_RE = re.compile(r"\.(?:svg|gif|ico|bmp)(?:$|[?#])|[?&](?:fm|format)=svg\b", re.I)

SUBPAGE_ALLOW_RE = re.compile(
    r"(?:gallery|photo|photos|foto|fotos|bilder|galerie|galleria|galeria|room|rooms|"
    r"zimmer|chambre|chambres|camere|camera|habitacion|habitaciones|suite|suites|"
    r"accommodation|accommodations|facilities|amenities|hotel|property|resort|pool|spa)",
    re.I,
)
SUBPAGE_EXCLUDE_RE = re.compile(
    r"(?:blog|news|press|team|staff|chef|about|career|careers|job|jobs|event|events|wedding|weddings|"
    r"menu|menus|\.pdf|contact|privacy|cookie|legal|terms|sitemap|login|signin|account|"
    r"gluten|celiac|coeliac|allerg|gift|shop|store|faq|review|reviews|javascript:|mailto:|tel:|#)",
    re.I,
)
CF_BLOCK_RE = re.compile(
    r"(?:<title>\s*(?:just\s+a\s+moment|attention\s+required!\s*\|\s*cloudflare|"
    r"access\s+denied|are\s+you\s+a\s+robot)\s*</title>|"
    r"cf-browser-verification|challenge-platform|__cf_chl_)",
    re.I,
)
WIKI_LIC_OK_RE = re.compile(r"^(?:cc0|pd|public\s+domain|cc[- ]by(?:-sa)?[- ]?[0-9.]*.*)$", re.I)
WIKI_BAD_FILE_RE = re.compile(
    r"(?:coat[_ -]?of[_ -]?arms|wappen|stemma|escudo|blason|flag[_ -]?of|"
    r"(?:^|[_\-\s])map(?:[_\-\s.]|$)|karte|carte|mapa|locator|logo|seal|emblem|\.svg|"
    r"portrait|headshot|plaque|grave|tomb|coin|stamp|signature|diagram|chart|plan|menu|poster|"
    r"church|sanctuary|basilica|cathedral|food[_ -]?court|shopping[_ -]?cent|(?:^|[_\-\s])mall(?:[_\-\s.]|$))",
    re.I,
)
GENERIC_LODGING_TOKENS = {
    "hotel", "hotels", "hotel", "hotell", "albergo", "hostal", "hostel", "resort", "resorts",
    "spa", "the", "and", "und", "et", "la", "le", "les", "el", "il", "di", "de", "du", "des",
    "da", "do", "bb", "inn", "inns", "suites", "suite", "apartments", "apartment", "aparthotel",
    "guesthouse", "guest", "house", "pension", "gasthof", "gasthaus", "pensione", "residence",
    "villa", "casa", "lodge", "motel", "boutique", "city", "centre", "center", "by", "an", "am",
    "im", "zum", "zur", "grand", "royal", "park", "palace", "collection", "premiere", "premier",
    "express", "holiday", "best", "western", "radisson", "blu", "red", "hilton", "marriott",
    "ihg", "hyatt", "nh", "accor", "mercure", "ibis", "novotel", "crowne", "plaza", "courtyard",
    "doubletree", "hampton", "garden", "fairfield", "sheraton", "westin", "fourseasons",
    "intercontinental", "indigo", "staybridge", "candlewood", "kimpton",
}

_tls = threading.local()
_host_lock = threading.Lock()
_host_last: dict[str, float] = {}
_robots_lock = threading.Lock()
_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}


def _sql_q(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _get_session(ua_kind: str = "bot") -> requests.Session:
    attr = f"sess_{ua_kind}"
    s = getattr(_tls, attr, None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({
            "User-Agent": SITE_BOT_UA if ua_kind == "bot" else BROWSER_IMG_UA,
            "Accept-Language": "en-US,en;q=0.9",
        })
        setattr(_tls, attr, s)
    return s


def _polite_wait_host(dom: str, min_gap: float = 0.15) -> None:
    if not dom:
        return
    with _host_lock:
        now = time.monotonic()
        nxt = _host_last.get(dom, 0.0) + min_gap
        sleep_s = max(0.0, nxt - now)
        _host_last[dom] = now + sleep_s
    if sleep_s > 0:
        time.sleep(min(sleep_s, 1.5))


def robots_allowed(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(url or "")
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        origin = f"{p.scheme}://{p.netloc}"
        with _robots_lock:
            rp = _robots_cache.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            try:
                _polite_wait_host(p.netloc, 0.15)
                resp = _get_session("bot").get(origin + "/robots.txt", timeout=6, allow_redirects=True)
                if resp.status_code == 200 and len(resp.text) < 500_000:
                    rp.parse(resp.text.splitlines())
                elif resp.status_code in (401, 403):
                    rp.disallow_all = True
                else:
                    rp.allow_all = True
            except Exception:
                rp.allow_all = True
            with _robots_lock:
                _robots_cache[origin] = rp
        return rp.can_fetch("GFHotelIndexBot", url) and rp.can_fetch("*", url)
    except Exception:
        return False


def download_image(url: str, referer: str | None = None, timeout: int = 12, max_bytes: int = 8_000_000) -> dict[str, Any]:
    """Download an image completely (up to 8 MB) for accurate decoding and pixel inspection."""
    out: dict[str, Any] = {
        "url": url,
        "status": 0,
        "mime": "",
        "bytes_len": 0,
        "raw": b"",
        "err": "",
    }
    dom = _domain_of(url)
    is_wm = "wikimedia.org" in dom or "wikipedia.org" in dom
    is_test_site = "gfhotel-test.byemreerdogan.workers.dev" in dom or url.startswith("http://localhost")
    sess = _get_session("bot")
    tries = 2 if (is_wm or is_test_site) else 1
    for attempt in range(tries):
        _polite_wait_host(dom, 0.28 if is_wm else (0.02 if is_test_site else 0.10))
        hdrs: dict[str, str] = {"Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
        if referer:
            hdrs["Referer"] = referer
        elif not is_wm and not is_test_site:
            ori = origin_referer(url)
            if ori:
                hdrs["Referer"] = ori
        try:
            resp = sess.get(url, timeout=timeout, stream=True, headers=hdrs, allow_redirects=True)
            out["status"] = resp.status_code
            ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            out["mime"] = ct
            if not resp.ok:
                resp.close()
                if attempt + 1 < tries and (is_test_site or resp.status_code in (429, 503)):
                    time.sleep(0.7)
                    continue
                out["err"] = f"http_{resp.status_code}"
                return out
            if ct and ("svg" in ct or "html" in ct or ct.startswith("text/")):
                resp.close()
                out["err"] = f"bad_mime_{ct}"
                return out
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    break
            resp.close()
            raw = bytes(buf)
            out["bytes_len"] = len(raw)
            if not raw:
                out["err"] = "empty_body"
                return out
            out["raw"] = raw
            out["err"] = ""
            return out
        except requests.exceptions.SSLError:
            out["err"] = "tls_err"
            return out
        except requests.exceptions.Timeout:
            if attempt + 1 < tries:
                time.sleep(0.6)
                continue
            out["err"] = "timeout"
            return out
        except requests.exceptions.ConnectionError as ex:
            if attempt + 1 < tries:
                time.sleep(0.6)
                continue
            s = str(ex).lower()
            out["err"] = "dns_err" if ("nameresolution" in s or "name or service" in s) else "conn_err"
            return out
        except Exception as ex:
            out["err"] = f"dl_err:{str(ex)[:60]}"
            return out
    return out


# ---------------- enrich_v2 HTML / JSON-LD / Subpage / Sitemap Extractor ----------------

def is_bad_candidate_url(url: str, alt: str = "", cls: str = "", elem_id: str = "") -> bool:
    u = (url or "").strip()
    if not u:
        return True
    lo = u.lower()
    if lo.startswith(("data:", "blob:", "javascript:", "cid:", "mailto:", "tel:")):
        return True
    if BAD_EXT_RE.search(lo):
        return True
    if EXTENDED_BAD_CAND_RE.search(u):
        return True
    if is_ota_host(u):
        return True
    if SOCIAL_EXPIRING_CDN_RE.search(u):
        return True
    attr_txt = " ".join(x for x in (alt, cls, elem_id) if x)
    if attr_txt and EXTENDED_BAD_CAND_RE.search(attr_txt):
        return True
    return False


class DeepCandidateParser(HTMLParser):
    """Extract ordered gallery candidates, subpage links, JSON-LD, __NEXT_DATA__, and meta og:image."""

    def __init__(self, base_url: str, reg_dom: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.reg_dom = reg_dom
        self.primary_urls: list[str] = []
        self.jsonld_urls: list[str] = []
        self.next_urls: list[str] = []
        self.meta_urls: list[str] = []
        self.subpages: list[tuple[int, str]] = []
        self.sitemap_hints: list[str] = []
        self._in_jsonld = False
        self._in_next = False
        self._buf: list[str] = []
        self._in_picture = False
        self._pic_sources: list[tuple[str, dict[str, str]]] = []
        self._pic_img: dict[str, str] | None = None
        self._cur_a_href: str | None = None
        self._cur_a_txt: list[str] = []

    @staticmethod
    def _dim(v: str | None) -> int:
        m = re.match(r"^\s*(\d+)", str(v or ""))
        return int(m.group(1)) if m else 0

    def _bad_img_attrs(self, a: dict[str, str], allow_ss: bool = False) -> bool:
        alt, cls, eid = a.get("alt", ""), a.get("class", ""), a.get("id", "")
        if EXTENDED_BAD_CAND_RE.search(" ".join(x for x in (alt, cls, eid) if x)):
            return True
        w, h = self._dim(a.get("width")), self._dim(a.get("height"))
        if (w and w <= 24) or (h and h <= 24):
            return True
        has_ss = allow_ss or bool(a.get("data-srcset") or a.get("srcset"))
        if not has_ss and ((w and w < 250) or (h and h < 160)):
            return True
        return False

    def _from_img_attrs(self, a: dict[str, str]) -> str:
        if self._bad_img_attrs(a):
            return ""
        alt, cls, eid = a.get("alt", ""), a.get("class", ""), a.get("id", "")
        ss = a.get("data-srcset") or a.get("srcset") or ""
        if ss:
            for u, _ in parse_srcset(ss):
                if not is_bad_candidate_url(u, alt=alt, cls=cls, elem_id=eid):
                    return u
        for k in ("data-src", "data-lazy-src", "data-original", "data-hi-res-src", "src"):
            v = (a.get(k) or "").strip()
            if v and not is_bad_candidate_url(v, alt=alt, cls=cls, elem_id=eid):
                return v
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs if k}
        if t == "a":
            href = (a.get("href") or "").strip()
            if href:
                self._cur_a_href = href
                self._cur_a_txt = []
        elif t == "meta":
            prop = (a.get("property") or a.get("name") or "").lower().strip()
            if prop in ("og:image", "og:image:secure_url", "og:image:url", "twitter:image", "twitter:image:src"):
                c = a.get("content", "").strip()
                if c:
                    self.meta_urls.append(c)
        elif t == "link":
            rel = {x.lower() for x in a.get("rel", "").split()}
            href = a.get("href", "").strip()
            if "sitemap" in rel and href:
                self.sitemap_hints.append(href)
        elif t == "script":
            st = a.get("type", "").lower()
            if "ld+json" in st:
                self._in_jsonld = True
                self._buf = []
            elif a.get("id") == "__NEXT_DATA__":
                self._in_next = True
                self._buf = []
        elif t == "picture":
            self._in_picture = True
            self._pic_sources = []
            self._pic_img = None
        elif t == "source" and self._in_picture:
            st = a.get("type", "").lower()
            if "svg" not in st and "gif" not in st:
                ss = a.get("data-srcset") or a.get("srcset") or ""
                if ss:
                    self._pic_sources.append((ss, a))
        elif t == "img":
            if self._in_picture:
                self._pic_img = a
            else:
                u = self._from_img_attrs(a)
                if u:
                    self.primary_urls.append(u)

    def handle_data(self, data: str) -> None:
        if self._in_jsonld or self._in_next:
            self._buf.append(data)
        if self._cur_a_href is not None:
            self._cur_a_txt.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._cur_a_href is not None:
            href = self._cur_a_href
            txt = " ".join(self._cur_a_txt).strip()
            self._cur_a_href = None
            self._cur_a_txt = []
            joined = urllib.parse.urljoin(self.base_url, href)
            pu = urllib.parse.urlparse(joined)
            if pu.scheme in ("http", "https") and _reg_domain(joined) == self.reg_dom:
                path_low = (pu.path or "").lower()
                if (
                    joined.rstrip("/") != self.base_url.rstrip("/")
                    and not SUBPAGE_EXCLUDE_RE.search(joined)
                    and (SUBPAGE_ALLOW_RE.search(path_low) or SUBPAGE_ALLOW_RE.search(txt))
                ):
                    sc = 2 if re.search(r"gallery|photo|foto|bilder|galerie|room|zimmer|chambre|camere|suite", path_low, re.I) else 1
                    self.subpages.append((sc, joined.split("#", 1)[0]))
        elif t == "script" and self._in_jsonld:
            self._in_jsonld = False
            raw = "".join(self._buf).strip()
            self._buf = []
            if raw:
                self.jsonld_urls.extend(extract_jsonld_images(raw))
        elif t == "script" and self._in_next:
            self._in_next = False
            raw = "".join(self._buf).strip()
            self._buf = []
            if raw and len(raw) < 2_500_000:
                for m in re.finditer(r'"(https?://[^"\\]+\.(?:jpe?g|webp|png)(?:\?[^"\\]*)?)"', raw, re.I):
                    self.next_urls.append(m.group(1))
        elif t == "picture" and self._in_picture:
            self._in_picture = False
            ia = self._pic_img or {}
            alt, cls, eid = ia.get("alt", ""), ia.get("class", ""), ia.get("id", "")
            if not self._bad_img_attrs(ia, allow_ss=bool(self._pic_sources)):
                for ss, sa in self._pic_sources:
                    for u, _ in parse_srcset(ss):
                        if not is_bad_candidate_url(u, alt=alt, cls=cls or sa.get("class", ""), elem_id=eid):
                            self.primary_urls.append(u)
                            break
                u = self._from_img_attrs(ia)
                if u:
                    self.primary_urls.append(u)
            self._pic_sources = []
            self._pic_img = None


def extract_page_candidates(raw_html: str, final_url: str, reg_dom: str) -> tuple[list[str], list[str], list[str]]:
    """Return (ordered_candidate_urls, top_subpage_urls, sitemap_hints)."""
    p = DeepCandidateParser(final_url, reg_dom)
    try:
        p.feed(raw_html or "")
        p.close()
    except Exception:
        pass
    bg_urls = [
        m.group(1)
        for m in re.finditer(
            r'background(?:-image)?\s*:\s*url\(["\']?([^"\')]+\.(?:jpe?g|webp|png|avif)[^"\')]*)',
            raw_html or "",
            re.I,
        )
    ]
    # Order: real <img>/<picture> + JSON-LD + NEXT_DATA + CSS bg FIRST; og:image/twitter:image LAST
    raw_list = p.primary_urls + p.jsonld_urls + p.next_urls + bg_urls + p.meta_urls
    seen: set[str] = set()
    clean: list[str] = []
    for u in raw_list:
        raw_u = (u or "").strip().replace("&amp;", "&")
        if not raw_u or raw_u.lower().startswith(("data:", "blob:", "javascript:")):
            continue
        joined = urllib.parse.urljoin(final_url, raw_u)
        if not joined.startswith(("http://", "https://")):
            continue
        if is_bad_candidate_url(joined) or joined in seen:
            continue
        seen.add(joined)
        clean.append(joined)

    # Deduplicate and rank subpages
    sub_best: dict[str, int] = {}
    for sc, su in p.subpages:
        sub_best[su] = max(sub_best.get(su, 0), sc)
    top_subs = [u for u, _ in sorted(sub_best.items(), key=lambda x: (-x[1], len(x[0])))]
    return clean, top_subs[:2], p.sitemap_hints[:2]


def polite_fetch_html(url: str, timeout: int = 12) -> tuple[int, str, str, str]:
    """Fetch HTML respecting robots.txt and GFHotelIndexBot identity; never bypass blocks."""
    if not url or is_ota_host(url) or not robots_allowed(url):
        return 403, url, "", "robots_disallowed"
    dom = _domain_of(url)
    _polite_wait_host(dom, 0.20)
    try:
        r = _get_session("bot").get(url, timeout=timeout, stream=True, allow_redirects=True)
        fin = str(r.url or url)
        st = r.status_code
        ct = (r.headers.get("content-type") or "").lower()
        if st in (403, 429):
            r.close()
            return st, fin, "", "bot_blocked"
        if st != 200 or ("html" not in ct and "xml" not in ct and ct):
            r.close()
            return st, fin, "", f"http_{st}"
        buf = bytearray()
        for ch in r.iter_content(chunk_size=32768):
            buf.extend(ch)
            if len(buf) >= 1_500_000:
                break
        r.close()
        txt = buf.decode(r.encoding or "utf-8", errors="replace")
        if CF_BLOCK_RE.search(txt):
            return 403, fin, "", "cf_challenge"
        return 200, fin, txt, "ok"
    except Exception as ex:
        return 0, url, "", f"conn:{str(ex)[:60]}"


def fetch_sitemap_images(base_url: str, hints: list[str]) -> list[str]:
    """Quick single check of robots-allowed sitemap.xml for <image:loc> tags."""
    out: list[str] = []
    parsed = urllib.parse.urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    targets = hints[:1] if hints else [origin + "/sitemap.xml"]
    for sm_url in targets:
        if not robots_allowed(sm_url):
            continue
        _polite_wait_host(_domain_of(sm_url), 0.2)
        try:
            r = _get_session("bot").get(sm_url, timeout=8, stream=True)
            if r.status_code != 200:
                r.close()
                continue
            buf = bytearray()
            for ch in r.iter_content(chunk_size=32768):
                buf.extend(ch)
                if len(buf) >= 600_000:
                    break
            r.close()
            xml_txt = buf.decode(r.encoding or "utf-8", errors="replace")
            for m in re.finditer(r"<image:loc>\s*(https?://[^<\s]+)\s*</image:loc>", xml_txt, re.I):
                u = html.unescape(m.group(1)).strip()
                if not is_bad_candidate_url(u):
                    out.append(u)
                if len(out) >= 15:
                    break
        except Exception:
            pass
    return out


class PolitePlaywrightPool:
    """Thread-local / single-worker lazy Chromium helper for 200-OK robots-allowed SPAs."""

    def __init__(self, enabled: bool = True, max_pages: int = 120) -> None:
        self.enabled = enabled
        self.max_pages = max_pages
        self.used = 0
        self._lock = threading.Lock()
        self._pw = None
        self._browser = None
        self._init_failed = False

    def _ensure_browser(self) -> Any:
        if not self.enabled or self._init_failed:
            return None
        if self._browser is None:
            try:
                from playwright.sync_api import sync_playwright

                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
            except Exception as ex:
                print(f"[playwright] disabled ({ex})", flush=True)
                self._init_failed = True
                return None
        return self._browser

    def render_candidates(self, url: str) -> list[str]:
        with self._lock:
            if not self.enabled or self._init_failed or self.used >= self.max_pages:
                return []
            if not robots_allowed(url):
                return []
            self.used += 1
            browser = self._ensure_browser()
            if not browser:
                return []
            out: list[str] = []
            ctx = None
            try:
                ctx = browser.new_context(
                    user_agent=SITE_BOT_UA,
                    viewport={"width": 1280, "height": 800},
                )
                page = ctx.new_page()
                page.set_default_timeout(8000)

                def handle_route(route: Any) -> None:
                    rt = route.request.resource_type
                    ru = route.request.url.lower()
                    if rt in ("font", "media") or any(
                        t in ru for t in ("googletagmanager", "google-analytics", "doubleclick", "hotjar", "clarity", "facebook")
                    ):
                        route.abort()
                    else:
                        route.continue_()

                page.route("**/*", handle_route)
                page.goto(url, wait_until="domcontentloaded", timeout=8000)
                page.wait_for_timeout(1600)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.45)")
                page.wait_for_timeout(700)
                urls = page.evaluate(
                    """() => {
                        const res = [];
                        for (const img of document.querySelectorAll('img')) {
                            const r = img.getBoundingClientRect();
                            if ((r.width && r.width < 220) || (r.height && r.height < 140)) continue;
                            const u = img.currentSrc || img.src || '';
                            if (u) res.push(u);
                        }
                        for (const el of document.querySelectorAll('[style*="background"]')) {
                            const bg = getComputedStyle(el).backgroundImage || '';
                            const m = bg.match(/url\\(["']?(https?:[^"')]+)["']?\\)/i);
                            if (m) res.push(m[1]);
                        }
                        return res;
                    }"""
                )
                seen: set[str] = set()
                for u in urls or []:
                    u_s = str(u or "").strip()
                    if u_s.startswith(("http://", "https://")) and not is_bad_candidate_url(u_s) and u_s not in seen:
                        seen.add(u_s)
                        out.append(u_s)
            except Exception:
                pass
            finally:
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
            return out[:20]

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


# ---------------- Subcommand: SNAPSHOT ----------------

def cmd_snapshot(args: argparse.Namespace) -> None:
    base = args.base_url.rstrip("/")
    os.makedirs(args.out_dir, exist_ok=True)
    s = _get_session("bot")
    t0 = time.time()

    print(f"[snapshot] Reading sitemap & points from {base}...", flush=True)
    sm_idx = s.get(f"{base}/sitemap.xml", timeout=30).text
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    sm_locs = [el.text for el in ET.fromstring(sm_idx).findall(".//s:loc", ns) if el.text]

    hotel_slugs: list[str] = []
    for u in sm_locs:
        if "sitemap-hotels" not in u:
            continue
        xml_txt = s.get(u, timeout=30).text
        root = ET.fromstring(xml_txt)
        for url_el in root.findall(".//s:url", ns):
            loc_el = url_el.find("s:loc", ns)
            if loc_el is not None and loc_el.text and "/hotel/" in loc_el.text:
                hotel_slugs.append(urllib.parse.unquote(loc_el.text.rsplit("/hotel/", 1)[1]))

    pts_all = s.get(f"{base}/api/points?scope=all", timeout=30).json()
    pts_by_slug = {
        p[2]: {"lat": p[0], "lon": p[1], "name": p[3], "b": p[4]}
        for p in pts_all
        if isinstance(p, list) and len(p) >= 5
    }

    manifest = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "base_url": base,
        "shards": args.shards,
        "hotel_count": len(hotel_slugs),
        "points_count": len(pts_by_slug),
        "hotel_slugs": hotel_slugs,
        "points_by_slug": pts_by_slug,
    }
    out_path = os.path.join(args.out_dir, "manifest.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False)
    print(f"[snapshot] Done in {time.time() - t0:.1f}s: hotels={len(hotel_slugs)}, points={len(pts_by_slug)}", flush=True)


# ---------------- Subcommand: SHARD ----------------

def cmd_shard(args: argparse.Namespace) -> None:
    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)
    base = args.base_url.rstrip("/")
    all_slugs: list[str] = manifest["hotel_slugs"]
    shard_slugs = [s for i, s in enumerate(all_slugs) if i % args.num_shards == args.shard_idx]
    if args.limit and args.limit > 0:
        shard_slugs = shard_slugs[: args.limit]
    pts_by_slug: dict[str, Any] = manifest.get("points_by_slug", {})

    threads = min(4, max(1, os.cpu_count() or 2))
    print(f"[shard {args.shard_idx}] Loading CPU OpenCLIP Vision model (threads={threads}) for {len(shard_slugs)} hotels...", flush=True)
    vc = VisionClassifier(num_threads=threads)
    print(f"[shard {args.shard_idx}] Model ready: {vc.model_name}/{vc.pretrained}", flush=True)

    enable_pw = str(args.enable_playwright).lower() in ("1", "true", "yes")
    pw_pool = PolitePlaywrightPool(enabled=enable_pw, max_pages=120)

    def fetch_parsed_hotel(slug: str) -> dict[str, Any]:
        url = f"{base}/hotel/{urllib.parse.quote(slug)}"
        pt = pts_by_slug.get(slug, {})
        for attempt in range(2):
            try:
                _polite_wait_host(_domain_of(base), 0.015)
                r = _get_session("bot").get(url, timeout=15)
                if r.status_code == 200:
                    parsed = parse_hotel_html(r.text)
                    imgs_meta = []
                    if parsed["has_own_imgs"] and parsed["gallery_urls"]:
                        for gi, gu in enumerate(parsed["gallery_urls"][:8]):
                            if gu.startswith("/img/"):
                                m = re.match(r"^/img/[^/]+/(\d+)$", gu)
                                imgs_meta.append({
                                    "slot": gi,
                                    "raw_gallery_url": gu,
                                    "display_url": f"{base}{gu}",
                                    "d1_url": None,
                                    "d1_index": int(m.group(1)) if m else gi,
                                    "is_proxied": True,
                                })
                            else:
                                imgs_meta.append({
                                    "slot": gi,
                                    "raw_gallery_url": gu,
                                    "display_url": gu,
                                    "d1_url": gu,
                                    "d1_index": None,
                                    "is_proxied": False,
                                })
                    return {
                        "slug": slug,
                        "status": 200,
                        "name": parsed["name"] or pt.get("name", ""),
                        "city": parsed["city"],
                        "city_slug": parsed["city_slug"],
                        "country_code": parsed["country_code"],
                        "website": parsed["website"],
                        "source_url": parsed["source_url"],
                        "badge": parsed["badge"],
                        "lat": parsed["lat"] if parsed["lat"] is not None else pt.get("lat"),
                        "lon": parsed["lon"] if parsed["lon"] is not None else pt.get("lon"),
                        "has_own_imgs": bool(imgs_meta),
                        "existing_imgs": imgs_meta,
                    }
                if r.status_code >= 500 and attempt == 0:
                    time.sleep(0.6)
                    continue
                return {"slug": slug, "status": r.status_code, "existing_imgs": [], "has_own_imgs": False}
            except Exception as ex:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                return {"slug": slug, "status": 0, "err": str(ex)[:80], "existing_imgs": [], "has_own_imgs": False}
        return {"slug": slug, "status": 0, "existing_imgs": [], "has_own_imgs": False}

    def run_vision_on_downloaded(dl_items: list[dict[str, Any]]) -> None:
        """Mutate dl_items in place with pixel stats + batched OpenCLIP classification."""
        pils: list[Image.Image] = []
        dims: list[tuple[int, int]] = []
        idxs: list[int] = []
        for idx, it in enumerate(dl_items):
            if it.get("err") or not it.get("raw"):
                continue
            px = inspect_pixels(it["raw"])
            it["px"] = {k: v for k, v in px.items()}
            if px["hard_bad"]:
                it["vision"] = None
                continue
            try:
                with Image.open(io.BytesIO(it["raw"])) as raw_im:
                    im = ImageOps.exif_transpose(raw_im).convert("RGB").copy()
                pils.append(im)
                dims.append((px["width"], px["height"]))
                idxs.append(idx)
            except Exception:
                it["px"]["hard_bad"] = True
                it["px"]["reject_reason"] = "decode_err"
                it["vision"] = None
        for it in dl_items:
            it.pop("raw", None)
        # Batched OpenCLIP inference
        bsz = 16
        for start in range(0, len(pils), bsz):
            sub_pils = pils[start : start + bsz]
            sub_dims = dims[start : start + bsz]
            sub_idxs = idxs[start : start + bsz]
            vres = vc.classify_batch(sub_pils, dims=sub_dims)
            for item_idx, v in zip(sub_idxs, vres):
                dl_items[item_idx]["vision"] = v

    def score_recovery_candidates(cands: list[str], fin_url: str, used_pw: bool) -> list[dict[str, Any]]:
        if not cands:
            return []

        def fetch_cand(cu: str) -> dict[str, Any]:
            if cu.startswith("http://"):
                hu = "https://" + cu[7:]
                dl_h = download_image(hu, referer=origin_referer(fin_url), timeout=10)
                if not dl_h["err"] and dl_h["raw"]:
                    return dl_h
            return download_image(cu, referer=origin_referer(fin_url), timeout=10)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as cex:
            dl_list = list(cex.map(fetch_cand, cands[:20]))

        run_vision_on_downloaded(dl_list)

        th = vc.thresholds
        qualified: list[dict[str, Any]] = []
        for dl in dl_list:
            px = dl.get("px") or {}
            v = dl.get("vision") or {}
            if not px.get("pixel_ok"):
                continue
            if px.get("rgb_std", 0) < 16.0 or px.get("gray_entropy", 0) < 3.8:
                continue
            if (
                v.get("verdict") == "keep"
                and v.get("p_good", 0) >= th["new_photo_min_good"]
                and v.get("p_bad", 1) < th["new_photo_max_bad"]
                and v.get("p_person", 1) < th["new_photo_max_person"]
                and v.get("p_logo", 1) < th["new_photo_max_logo"]
            ):
                qualified.append({
                    "url": dl["url"],
                    "w": px["width"],
                    "h": px["height"],
                    "sha256": px["sha256"],
                    "dhash": px["dhash"],
                    "hero_score": v["hero_score"],
                    "top_group": v["top_group"],
                    "p_good": v["p_good"],
                    "p_bad": v["p_bad"],
                    "source": "own_site_playwright" if used_pw else "own_site",
                })

        def _url_stem_key(u_str: str) -> str:
            pu = urllib.parse.urlparse(u_str or "")
            base = (pu.path or "").lower().rsplit("/", 1)[-1]
            base = re.sub(r"\.[a-z0-9]{2,5}$", "", base)
            base = re.sub(r"^(?:crp\d+x\d+-|\d+x\d+-)", "", base)
            base = re.sub(r"(?:-\d+x\d+|-scaled|-copy\d*|-e\d{10,}|_\d{3,4}x\d{3,4}|@\dx)+$", "", base)
            return f"{pu.netloc.lower()}/{base}" if base else u_str.lower()

        # Pick best resolution when same filename stem appears in multiple responsive crops
        best_by_stem: dict[str, dict[str, Any]] = {}
        for q in qualified:
            sk = _url_stem_key(q["url"])
            prev = best_by_stem.get(sk)
            if prev is None or (round(q["hero_score"], 1), q["w"] * q["h"], q["hero_score"]) > (
                round(prev["hero_score"], 1), prev["w"] * prev["h"], prev["hero_score"]
            ):
                best_by_stem[sk] = q

        deduped_stems = sorted(best_by_stem.values(), key=lambda x: (-x["hero_score"], -(x["w"] * x["h"])))
        kept_new: list[dict[str, Any]] = []
        for q in deduped_stems:
            if any(hamming_dhash(q["dhash"], x["dhash"]) <= 6 for x in kept_new):
                continue
            kept_new.append(q)
            if len(kept_new) >= 5:
                break
        return kept_new

    def recover_for_hotel_static(h: dict[str, Any]) -> dict[str, Any]:
        """Thread-safe ethical robots-compliant static/subpage/sitemap extraction for enrich_v2."""
        web = (h.get("website") or "").strip()
        rec: dict[str, Any] = {
            "recovery_status": "no_website",
            "used_playwright": False,
            "needs_playwright_url": "",
            "_static_cands": [],
            "_fin_url": "",
            "tried_candidates": 0,
            "accepted": [],
        }
        if not web or is_ota_host(web):
            rec["recovery_status"] = "ota_or_missing_website"
            return rec

        urls_to_try = [("https://" + web[7:], web) if web.startswith("http://") else (web, web)]
        st, fin_url, home_html, h_status = 0, "", "", ""
        for primary_u, orig_u in urls_to_try:
            st, fin_url, home_html, h_status = polite_fetch_html(primary_u)
            if st == 200 and home_html:
                break
            if primary_u != orig_u:
                st, fin_url, home_html, h_status = polite_fetch_html(orig_u)
                if st == 200 and home_html:
                    break
        if st != 200 or not home_html:
            rec["recovery_status"] = "bot_or_robots_blocked" if h_status in ("bot_blocked", "robots_disallowed", "cf_challenge") else h_status
            return rec

        rdom = _reg_domain(fin_url) or _reg_domain(web)
        cands, subs, sm_hints = extract_page_candidates(home_html, fin_url, rdom)

        # Fetch up to 2 gallery/rooms subpages if needed
        for su in subs:
            sst, sfin, shtml, _ = polite_fetch_html(su, timeout=10)
            if sst == 200 and shtml:
                scands, _, _ = extract_page_candidates(shtml, sfin, rdom)
                for cu in scands:
                    if cu not in cands:
                        cands.append(cu)
                if len(cands) >= 20:
                    break

        if len(cands) < 5:
            for cu in fetch_sitemap_images(fin_url, sm_hints):
                if cu not in cands:
                    cands.append(cu)

        # Also check hotel's official source_url if same domain and we still have few candidates
        src_u = (h.get("source_url") or "").strip()
        if len(cands) < 8 and src_u and _reg_domain(src_u) == rdom and src_u.rstrip("/") != fin_url.rstrip("/"):
            est, efin, ehtml, _ = polite_fetch_html(src_u, timeout=10)
            if est == 200 and ehtml:
                ecands, _, _ = extract_page_candidates(ehtml, efin, rdom)
                for cu in ecands:
                    if cu not in cands:
                        cands.append(cu)

        # Defer Playwright DOM render cleanly to main thread when < 3 static candidates found
        if len(cands) < 3 and enable_pw:
            rec["needs_playwright_url"] = fin_url
            rec["_static_cands"] = cands[:20]
            rec["_fin_url"] = fin_url
            rec["recovery_status"] = "pending_playwright"
            return rec

        cands = cands[:20]
        rec["tried_candidates"] = len(cands)
        if not cands:
            rec["recovery_status"] = "no_candidates_on_site"
            return rec

        kept_new = score_recovery_candidates(cands, fin_url, used_pw=False)
        rec["accepted"] = kept_new
        rec["recovery_status"] = f"recovered_{len(kept_new)}" if kept_new else "all_candidates_rejected"
        return rec

    t0 = time.time()
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    op = gzip.open if args.out.endswith(".gz") else open
    done = 0

    try:
        with op(args.out, "wt", encoding="utf-8") as fout:
            chunk_sz = 48
            for c_start in range(0, len(shard_slugs), chunk_sz):
                batch_slugs = shard_slugs[c_start : c_start + chunk_sz]
                with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                    hotels = list(ex.map(fetch_parsed_hotel, batch_slugs))

                # Phase A: download all existing gallery images concurrently
                all_existing_reqs: list[tuple[int, int, dict[str, Any]]] = []
                for h_i, h in enumerate(hotels):
                    for im_i, im in enumerate(h.get("existing_imgs", [])):
                        all_existing_reqs.append((h_i, im_i, im))

                def dl_existing(item: tuple[int, int, dict[str, Any]]) -> dict[str, Any]:
                    h_i, im_i, im = item
                    dl = download_image(im["display_url"], referer=origin_referer(im["display_url"]), timeout=12)
                    dl["h_i"] = h_i
                    dl["im_i"] = im_i
                    dl["meta"] = im
                    return dl

                with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                    dl_results = list(ex.map(dl_existing, all_existing_reqs))

                run_vision_on_downloaded(dl_results)

                by_hotel_dl: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
                for dl in dl_results:
                    by_hotel_dl[dl["h_i"]].append(dl)

                recovery_targets: list[int] = []
                for h_i, h in enumerate(hotels):
                    audited_ex: list[dict[str, Any]] = []
                    name_lo = (h.get("name") or "").lower()
                    for dl in sorted(by_hotel_dl.get(h_i, []), key=lambda x: x["meta"]["slot"]):
                        meta = dl["meta"]
                        err = dl.get("err", "")
                        st = dl.get("status", 0)
                        px = dl.get("px") or {}
                        vis = dl.get("vision") or {}

                        action = "keep"
                        reason = ""
                        if err in ("http_404", "http_410"):
                            action = "remove_hard"
                            reason = err
                        elif err:
                            action = "keep_net_err"
                            reason = err
                        elif px.get("hard_bad"):
                            action = "remove_hard"
                            reason = px.get("reject_reason", "pixel_bad")
                        else:
                            # Soft check: expiring social CDN or URL bad pattern if also non-keep
                            bad_m = BAD_IMG_RE.search(meta["raw_gallery_url"])
                            is_casino_ok = bad_m and "casino" in name_lo and "casino" in bad_m.group(0).lower()
                            if SOCIAL_EXPIRING_CDN_RE.search(meta["raw_gallery_url"]):
                                action = "remove_hard"
                                reason = "expiring_social_cdn"
                            elif vis.get("verdict") == "reject":
                                action = "remove_vision"
                                reason = f"{vis.get('top_bad_group')}(p_bad={vis.get('p_bad')},p_per={vis.get('p_person')},p_logo={vis.get('p_logo')})"
                            elif vis.get("verdict") == "borderline" or (bad_m and not is_casino_ok):
                                action = "borderline"
                                reason = f"borderline:{vis.get('top_group')}(p_bad={vis.get('p_bad')})"
                            elif not px.get("pixel_ok"):
                                # Keep moderate slightly smaller valid hotel photos in Phase A unless borderline
                                action = "keep" if px.get("width", 0) >= 360 and px.get("height", 0) >= 240 else "remove_hard"
                                reason = "" if action == "keep" else px.get("reject_reason", "small")

                        audited_ex.append({
                            "slot": meta["slot"],
                            "raw_gallery_url": meta["raw_gallery_url"],
                            "display_url": meta["display_url"],
                            "d1_url": meta["d1_url"],
                            "d1_index": meta["d1_index"],
                            "is_proxied": meta["is_proxied"],
                            "status": st,
                            "err": err,
                            "action": action,
                            "reason": reason,
                            "w": px.get("width", 0),
                            "h": px.get("height", 0),
                            "sha256": px.get("sha256", ""),
                            "dhash": px.get("dhash", ""),
                            "rgb_std": px.get("rgb_std", 0),
                            "gray_entropy": px.get("gray_entropy", 0),
                            "p_good": vis.get("p_good", 0),
                            "p_bad": vis.get("p_bad", 0),
                            "p_person": vis.get("p_person", 0),
                            "p_logo": vis.get("p_logo", 0),
                            "top_group": vis.get("top_group", ""),
                            "top_bad_group": vis.get("top_bad_group", ""),
                            "hero_score": vis.get("hero_score", 0),
                        })

                    h["audited_existing"] = audited_ex
                    # Trigger Phase B if zero clean non-removed images remain
                    surviving = sum(1 for x in audited_ex if x["action"] in ("keep", "keep_net_err", "borderline"))
                    if h.get("status") == 200 and surviving == 0:
                        recovery_targets.append(h_i)

                # Phase B: Parallel thread-safe static extraction, then main-thread-only Playwright DOM render
                if recovery_targets:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as rex:
                        recs = list(rex.map(recover_for_hotel_static, [hotels[i] for i in recovery_targets]))
                    for idx_t, rec_res in zip(recovery_targets, recs):
                        pw_url = rec_res.pop("needs_playwright_url", "")
                        static_cands = rec_res.pop("_static_cands", [])
                        fin_u = rec_res.pop("_fin_url", "") or pw_url
                        if pw_url:
                            cands_all = list(static_cands)
                            pw_urls = pw_pool.render_candidates(pw_url) if pw_pool.used < pw_pool.max_pages else []
                            if pw_urls:
                                rec_res["used_playwright"] = True
                                for cu in pw_urls:
                                    if cu not in cands_all:
                                        cands_all.append(cu)
                            cands_all = cands_all[:20]
                            rec_res["tried_candidates"] = len(cands_all)
                            if not cands_all:
                                rec_res["recovery_status"] = "no_candidates_on_site"
                            else:
                                kept_new = score_recovery_candidates(cands_all, fin_u, used_pw=bool(pw_urls))
                                rec_res["accepted"] = kept_new
                                rec_res["recovery_status"] = f"recovered_{len(kept_new)}" if kept_new else "all_candidates_rejected"
                        hotels[idx_t]["recovery"] = rec_res

                for h in hotels:
                    h.pop("existing_imgs", None)
                    fout.write(json.dumps(h, ensure_ascii=False) + "\n")
                    done += 1
                print(f"[shard {args.shard_idx}] {done}/{len(shard_slugs)} ({time.time() - t0:.1f}s) pw={pw_pool.used}", flush=True)
    finally:
        pw_pool.close()


# ---------------- Subcommand: AGGREGATE ----------------

def _wikimedia_match_for_hotel(h: dict[str, Any]) -> list[dict[str, Any]]:
    """Query Wikipedia & Wikimedia Commons strictly by coordinates + distinctive hotel tokens."""
    lat, lon = h.get("lat"), h.get("lon")
    name = h.get("name") or ""
    city = h.get("city") or ""
    if lat is None or lon is None or not name:
        return []
    city_toks = set(_norm_txt(city).split())
    raw_name_toks = [t for t in _norm_txt(name).split() if len(t) >= 3]
    distinctive = [t for t in raw_name_toks if t not in GENERIC_LODGING_TOKENS and t not in city_toks]
    if not distinctive:
        distinctive = [t for t in raw_name_toks if t not in {"the", "and", "hotel", "inn"}]
    if not distinctive:
        return []

    s = _get_session("bot")
    cands: list[tuple[str, str, str, str]] = []  # (thumburl, page_url, lic, title)

    def _wiki_api(host: str, **params: Any) -> dict[str, Any]:
        params.setdefault("format", "json")
        params.setdefault("formatversion", "2")
        for k in range(3):
            _polite_wait_host(host, 0.25)
            try:
                r = s.get(f"https://{host}/w/api.php", params=params, timeout=15)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(2.5 * (k + 1))
                    continue
                return r.json() if r.status_code == 200 else {}
            except Exception:
                time.sleep(1.5)
        return {}

    def _fetch_commons_info(titles: list[str]) -> list[dict[str, Any]]:
        if not titles:
            return []
        j = _wiki_api(
            "commons.wikimedia.org",
            action="query",
            titles="|".join(titles[:20]),
            prop="imageinfo",
            iiprop="url|size|mime|extmetadata",
            iiurlwidth=1280,
        )
        out = []
        for pg in (j.get("query") or {}).get("pages") or []:
            ii = (pg.get("imageinfo") or [None])[0]
            if not ii:
                continue
            fn = (pg.get("title") or "").split(":", 1)[-1]
            if WIKI_BAD_FILE_RE.search(fn):
                continue
            mime = (ii.get("mime") or "").lower()
            if mime not in ("image/jpeg", "image/webp", "image/png"):
                continue
            w, h_px = ii.get("width") or 0, ii.get("height") or 0
            if w < 800 or not h_px or not (0.9 <= w / h_px <= 2.5):
                continue
            tu = ii.get("thumburl") or ii.get("url") or ""
            if "wikimedia.org" not in tu:
                continue
            md = ii.get("extmetadata") or {}
            lic = re.sub(r"<[^>]+>", "", (md.get("LicenseShortName") or {}).get("value", "")).strip()
            if not WIKI_LIC_OK_RE.match(lic):
                continue
            out.append({
                "title": pg.get("title", ""),
                "fn": fn,
                "url": tu,
                "w": min(1280, w) if "/thumb/" in tu else w,
                "h": round(min(1280, w) * h_px / w) if "/thumb/" in tu else h_px,
                "page": ii.get("descriptionurl", ""),
                "lic": lic,
            })
        return out

    # 1) English Wikipedia article geosearch within 250m
    wj = _wiki_api(
        "en.wikipedia.org",
        action="query",
        list="geosearch",
        gscoord=f"{lat}|{lon}",
        gsradius=250,
        gslimit=10,
    )
    matched_titles = []
    for gp in (wj.get("query") or {}).get("geosearch") or []:
        t_str = str(gp.get("title") or "")
        tnorm = _norm_txt(t_str)
        ttoks = set(tnorm.split())
        hits = sum(1 for dt in distinctive if dt in ttoks or (len(dt) >= 5 and dt in tnorm))
        ratio = hits / max(1, len(distinctive))
        sim = difflib.SequenceMatcher(None, _norm_txt(name), tnorm).ratio()
        if (hits >= 1 and ratio >= 0.65) or sim >= 0.80:
            matched_titles.append(t_str)

    commons_files: list[str] = []
    if matched_titles:
        pj = _wiki_api(
            "en.wikipedia.org",
            action="query",
            titles="|".join(matched_titles[:2]),
            prop="pageimages|images",
            imlimit=20,
            piprop="name",
        )
        for pg in (pj.get("query") or {}).get("pages") or []:
            if pg.get("pageimage"):
                commons_files.append("File:" + str(pg["pageimage"]))
            for im in pg.get("images") or []:
                ft = str(im.get("title") or "")
                fn_low = _norm_txt(ft.split(":", 1)[-1])
                if any(dt in fn_low for dt in distinctive if len(dt) >= 4) and not WIKI_BAD_FILE_RE.search(ft):
                    commons_files.append("File:" + ft.split(":", 1)[-1])

    # 2) Commons file geosearch within 150m requiring distinctive hotel token in filename
    cj = _wiki_api(
        "commons.wikimedia.org",
        action="query",
        list="geosearch",
        gscoord=f"{lat}|{lon}",
        gsradius=150,
        gsnamespace=6,
        gslimit=25,
    )
    for gp in (cj.get("query") or {}).get("geosearch") or []:
        ft = str(gp.get("title") or "")
        fn_norm = _norm_txt(ft.split(":", 1)[-1])
        hits = sum(1 for dt in distinctive if len(dt) >= 4 and dt in fn_norm)
        if hits >= max(1, min(2, len([dt for dt in distinctive if len(dt) >= 4]))):
            commons_files.append(ft)

    uniq_files = list(dict.fromkeys(commons_files))[:12]
    if not uniq_files:
        return []
    infos = _fetch_commons_info(uniq_files)
    return infos[:3]


def _run_gemini_vision_batches(
    models: str | list[str],
    api_key: str,
    sys_txt: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    model_pool = [models] if isinstance(models, str) else list(models or [])
    if not model_pool:
        return []
    m_idx = 0
    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "id": {"type": "STRING"},
                "keep": {"type": "BOOLEAN"},
                "category": {
                    "type": "STRING",
                    "enum": ["hotel_real", "portrait_or_person", "logo_or_text", "solid_or_blank", "map_or_menu", "irrelevant"],
                },
                "reason": {"type": "STRING"},
            },
            "required": ["id", "keep", "category", "reason"],
        },
    }
    results: list[dict[str, Any]] = []
    bsz = 6
    i = 0
    while i < len(items):
        chunk = items[i : i + bsz]
        parts: list[dict[str, Any]] = [{"text": "Inspect each image strictly and return JSON list with exact id:"}]
        meta_map: dict[str, dict[str, Any]] = {}
        for it in chunk:
            dl = download_image(it["url"], referer=origin_referer(it["url"]), timeout=12, max_bytes=6_000_000)
            if dl["err"] or not dl["raw"]:
                continue
            try:
                with Image.open(io.BytesIO(dl["raw"])) as raw_im:
                    im = ImageOps.exif_transpose(raw_im).convert("RGB")
                    im.thumbnail((512, 512), Image.Resampling.BILINEAR)
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=75)
                    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            except Exception:
                continue
            meta_map[it["id"]] = it
            parts.append({"text": f"[{it['id']}] hotel={it.get('hotel', '')} city={it.get('city', '')}"})
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
        i += bsz
        if not meta_map:
            continue
        while m_idx < len(model_pool):
            res, st = _gemini_json_call(model_pool[m_idx], api_key, sys_txt, parts, schema)
            if isinstance(res, list):
                for r in res:
                    mid = r.get("id", "")
                    if mid in meta_map:
                        results.append({**meta_map[mid], **r})
                break
            if st in ("DAILY_QUOTA",) or (st and st.startswith("HTTP_403")):
                m_idx += 1
                continue
            break
        if m_idx >= len(model_pool):
            break
        time.sleep(4.2)
    return results


def _test_sql_against_sqlite_clone(
    sql_text: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Verify every SQL statement cleanly against an exact D1 SQLite schema clone."""
    con = sqlite3.connect(":memory:")
    errors: list[str] = []
    try:
        con.execute(
            """
            CREATE TABLE hotels(
              id TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, img TEXT, has_img INTEGER
            );
            """
        )
        for idx, r in enumerate(records):
            ex = r.get("audited_existing") or []
            # Reconstruct realistic D1 array matching slot/d1_index positions!
            max_idx = max([x["d1_index"] for x in ex if x.get("is_proxied") and x.get("d1_index") is not None] or [-1])
            arr_len = max(len(ex), max_idx + 1)
            arr: list[list[Any]] = []
            used_pos: dict[int, list[Any]] = {}
            unplaced: list[list[Any]] = []
            for x in ex:
                if x.get("is_proxied") and x.get("d1_index") is not None:
                    used_pos[x["d1_index"]] = [f"http://example.com/proxied_{x['d1_index']}.jpg", x.get("w") or 800, x.get("h") or 600]
                else:
                    unplaced.append([x["d1_url"] or x["display_url"], x.get("w") or 800, x.get("h") or 600])
            for pos in range(arr_len):
                if pos in used_pos:
                    arr.append(used_pos[pos])
                elif unplaced:
                    arr.append(unplaced.pop(0))
            while unplaced:
                arr.append(unplaced.pop(0))
            con.execute(
                "INSERT INTO hotels VALUES(?,?,?,?,?)",
                (f"id-{idx}", r["slug"], r.get("name", ""), json.dumps(arr), 1 if arr else 0),
            )

        con.executescript(sql_text)

        bad_json = 0
        img_loop_leaks = 0
        has_img_mismatch = 0
        rows_with_img = 0
        for slug, im_s, has_im in con.execute("SELECT slug, img, has_img FROM hotels"):
            try:
                parsed = json.loads(im_s or "[]")
                if not isinstance(parsed, list):
                    bad_json += 1
                    continue
                if len(parsed) > 0:
                    rows_with_img += 1
                if int(has_im or 0) != (1 if len(parsed) > 0 else 0):
                    has_img_mismatch += 1
                for el in parsed:
                    u = el[0] if isinstance(el, list) and el else ""
                    if str(u).startswith("/img/"):
                        img_loop_leaks += 1
            except Exception:
                bad_json += 1

        if bad_json:
            errors.append(f"bad_json={bad_json}")
        if img_loop_leaks:
            errors.append(f"img_loop_leaks={img_loop_leaks}")
        if has_img_mismatch:
            errors.append(f"has_img_mismatch={has_img_mismatch}")

        return {
            "errors": errors,
            "total_rows": len(records),
            "final_hotels_with_img": rows_with_img,
            "final_hotels_without_img": len(records) - rows_with_img,
        }
    except Exception as ex:
        errors.append(f"sqlite_exec_err: {ex}")
        return {"errors": errors}
    finally:
        con.close()


def cmd_aggregate(args: argparse.Namespace) -> None:
    import glob

    t0 = time.time()
    os.makedirs(args.out_dir, exist_ok=True)
    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)

    records: list[dict[str, Any]] = []
    for sf in sorted(glob.glob(args.shards_glob)):
        op = gzip.open if sf.endswith(".gz") else open
        with op(sf, "rt", encoding="utf-8") as fin:
            for line in fin:
                if line.strip():
                    records.append(json.loads(line))
    by_slug = {r["slug"]: r for r in records}
    records = list(by_slug.values())
    print(f"[aggregate] Loaded {len(records)} audited hotel records", flush=True)

    # 0) Normalize shard records (rescue datacenter WAF/ModSec/AVIF false errors & low-confidence map removals, apply QA keep exclusions)
    excl_pairs: set[tuple[str, str]] = set()
    excl_urls: set[str] = set()
    excl_path = (getattr(args, "exclude_removal_urls_json", "") or "").strip()
    if excl_path and os.path.exists(excl_path):
        with open(excl_path, encoding="utf-8") as ef:
            ex_raw = json.load(ef)
        for item in ex_raw or []:
            if isinstance(item, dict):
                s_k = (item.get("slug") or "").strip()
                u_k = (item.get("url") or "").strip()
                if s_k and u_k:
                    excl_pairs.add((s_k, u_k))
                elif u_k:
                    excl_urls.add(u_k)
            elif isinstance(item, str) and item.strip():
                excl_urls.add(item.strip())

    waf_decode_prefixes = ("bad_mime", "http_406", "http_401", "http_405", "http_400", "decode_err", "dl_err:")
    norm_rescued = 0
    norm_map = 0
    norm_excl = 0
    for r in records:
        slug = r["slug"]
        for im in r.get("audited_existing", []):
            disp = im.get("display_url") or ""
            if (slug, disp) in excl_pairs or disp in excl_urls:
                if im.get("action") != "keep":
                    im["action"] = "keep"
                    im["reason"] = "qa_verified_keep"
                    norm_excl += 1
                continue
            if im.get("action") == "remove_hard" and str(im.get("reason") or "").startswith(waf_decode_prefixes):
                im["action"] = "keep_net_err"
                norm_rescued += 1
            elif (
                im.get("action") == "remove_vision"
                and im.get("top_bad_group") == "BAD_MAP_DIAGRAM"
                and float(im.get("p_bad") or 0.0) < 0.90
            ):
                im["action"] = "borderline"
                im["reason"] = f"borderline:BAD_MAP_DIAGRAM(p_bad={im.get('p_bad')})"
                norm_map += 1
    if norm_rescued or norm_map or norm_excl:
        print(f"[aggregate] Normalized existing records: waf_decode_rescued={norm_rescued}, map_downgraded={norm_map}, qa_excluded={norm_excl}", flush=True)

    # 1) Global Cross-Hotel sha256 & dhash clustering
    sha_hotels: dict[str, set[str]] = collections.defaultdict(set)
    sha_doms: dict[str, set[str]] = collections.defaultdict(set)
    dh_hotels: dict[str, set[str]] = collections.defaultdict(set)
    dh_doms: dict[str, set[str]] = collections.defaultdict(set)

    for r in records:
        wdom = _reg_domain(r.get("website", "")) or r["slug"]
        for im in r.get("audited_existing", []):
            if im.get("action") in ("keep", "borderline"):
                if im.get("sha256"):
                    sha_hotels[im["sha256"]].add(r["slug"])
                    sha_doms[im["sha256"]].add(wdom)
                if im.get("dhash"):
                    dh_hotels[im["dhash"]].add(r["slug"])
                    dh_doms[im["dhash"]].add(wdom)
        for nm in (r.get("recovery") or {}).get("accepted", []):
            if nm.get("sha256"):
                sha_hotels[nm["sha256"]].add(r["slug"])
                sha_doms[nm["sha256"]].add(wdom)
            if nm.get("dhash"):
                dh_hotels[nm["dhash"]].add(r["slug"])
                dh_doms[nm["dhash"]].add(wdom)

    bad_shas = {h for h, hs in sha_hotels.items() if (len(hs) >= 3 and len(sha_doms[h]) >= 2) or len(hs) >= 5}
    bad_dhashes = {h for h, hs in dh_hotels.items() if (len(hs) >= 3 and len(dh_doms[h]) >= 2) or len(hs) >= 5}

    shared_removed = 0
    for r in records:
        for im in r.get("audited_existing", []):
            if im.get("action") in ("keep", "borderline") and (
                im.get("sha256") in bad_shas or im.get("dhash") in bad_dhashes
            ):
                im["action"] = "remove_global_shared"
                im["reason"] = "global_shared_hash"
                shared_removed += 1
        rec = r.get("recovery") or {}
        if rec.get("accepted"):
            kept_acc = []
            for nm in rec["accepted"]:
                if nm.get("sha256") in bad_shas or nm.get("dhash") in bad_dhashes:
                    continue
                kept_acc.append(nm)
            rec["accepted"] = kept_acc

    # Identify hotels currently at 0 surviving photos -> try polite Wikimedia Commons match
    def surviving_existing(h: dict[str, Any]) -> list[dict[str, Any]]:
        return [x for x in h.get("audited_existing", []) if x.get("action") in ("keep", "keep_net_err", "borderline")]

    zero_after_web = [
        r for r in records
        if r.get("status") == 200
        and not surviving_existing(r)
        and not (r.get("recovery") or {}).get("accepted")
    ]
    zero_slugs = {r["slug"] for r in zero_after_web}

    gkey = os.environ.get("GEMINI_API_KEY", "").strip()
    run_ref = str(args.run_vision_referee).lower() in ("1", "true", "yes") and bool(gkey)
    gemini_report: dict[str, Any] = {
        "enabled": False,
        "model": "",
        "wikimedia_checked": 0,
        "wikimedia_confirmed": 0,
        "borderline_checked": 0,
        "borderline_removed": 0,
        "qa_removals_checked": 0,
        "qa_removals_false_positive": 0,
        "qa_recovery_checked": 0,
        "qa_recovery_good": 0,
        "qa_recovery_bad": [],
        "qa_removal_false_items": [],
        "wikimedia_confirmed_items": [],
    }
    wm_confirmed_by_slug: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    wm_prefiltered: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []

    wm_verified_path = (getattr(args, "wikimedia_verified_json", "") or "").strip()
    if wm_verified_path and os.path.exists(wm_verified_path):
        with open(wm_verified_path, encoding="utf-8") as wf:
            wm_verified_list = json.load(wf) or []
        for w_it in wm_verified_list:
            slug_w = w_it.get("slug", "")
            if slug_w not in zero_slugs:
                continue
            wm_confirmed_by_slug[slug_w].append({
                "url": w_it["url"],
                "w": int(w_it.get("w") or 1280),
                "h": int(w_it.get("h") or 850),
                "page": w_it.get("page", ""),
                "lic": w_it.get("lic", ""),
            })
            gemini_report["wikimedia_confirmed_items"].append({
                "slug": slug_w,
                "hotel": w_it.get("hotel", ""),
                "url": w_it["url"],
                "page": w_it.get("page", ""),
                "lic": w_it.get("lic", ""),
            })
        gemini_report["wikimedia_checked"] = len(gemini_report["wikimedia_confirmed_items"])
        gemini_report["wikimedia_confirmed"] = len(gemini_report["wikimedia_confirmed_items"])
        print(f"[aggregate] Loaded {gemini_report['wikimedia_confirmed']} pre-verified Wikimedia photos across {len(wm_confirmed_by_slug)} zero-photo hotels", flush=True)
    else:
        print(f"[aggregate] Checking Wikimedia Commons for {len(zero_after_web)} remaining 0-photo hotels...", flush=True)
        threads = min(4, max(1, os.cpu_count() or 2))
        vc = VisionClassifier(num_threads=threads)

        wm_candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        wm_done = 0
        t_wm = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as wex:
            for h, infos in zip(zero_after_web, wex.map(_wikimedia_match_for_hotel, zero_after_web)):
                wm_done += 1
                for inf in infos:
                    wm_candidates.append((h, inf))
                if wm_done % 100 == 0 or wm_done == len(zero_after_web):
                    print(f"[aggregate] Wikimedia lookup {wm_done}/{len(zero_after_web)} ({time.time() - t_wm:.1f}s) matches={len(wm_candidates)}", flush=True)

        print(f"[aggregate] Downloaded metadata for {len(wm_candidates)} Wikimedia candidates; running Pixel + Vision prefilter...", flush=True)
        if wm_candidates:
            def _dl_wm(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
                h, inf = pair
                dl = download_image(inf["url"], timeout=12, max_bytes=6_000_000)
                return h, inf, dl

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as wex:
                dls = list(wex.map(_dl_wm, wm_candidates))

            pils, dims, kept_idx = [], [], []
            for idx, (h, inf, dl) in enumerate(dls):
                if dl["err"] or not dl["raw"]:
                    continue
                px = inspect_pixels(dl["raw"])
                if not px["pixel_ok"]:
                    continue
                try:
                    with Image.open(io.BytesIO(dl["raw"])) as raw_im:
                        pils.append(ImageOps.exif_transpose(raw_im).convert("RGB").copy())
                    dims.append((px["width"], px["height"]))
                    kept_idx.append((idx, px))
                except Exception:
                    pass
            for idx_i in range(0, len(pils), 16):
                vres = vc.classify_batch(pils[idx_i : idx_i + 16], dims=dims[idx_i : idx_i + 16])
                for (orig_i, px), v in zip(kept_idx[idx_i : idx_i + 16], vres):
                    h, inf, _ = dls[orig_i]
                    if v["top_group"] in ("GOOD_EXTERIOR", "GOOD_INTERIOR") and v["p_good"] >= 0.70 and v["p_bad"] < 0.20:
                        inf["w"] = px["width"]
                        inf["h"] = px["height"]
                        wm_prefiltered.append((h, inf, v))

    # 2) Gemini Vision Referee & Statistical QA
    if run_ref:
        models = _probe_gemini_models(gkey)
        vis_models = (models.get("lite") or []) + (models.get("flash") or [])
        if vis_models:
            gemini_report["enabled"] = True
            gemini_report["model"] = ",".join(vis_models[:3])
            print(f"[gemini] Vision referee active via {vis_models}...", flush=True)

            # A. 100% of Wikimedia matches (unless pre-verified list provided)
            if wm_prefiltered and not wm_verified_path:
                wm_items = [
                    {"id": f"wm|{h['slug']}|{idx}", "hotel": h["name"], "city": h.get("city", ""), "url": inf["url"], "inf": inf, "slug": h["slug"]}
                    for idx, (h, inf, _) in enumerate(wm_prefiltered)
                ]
                wm_res = _run_gemini_vision_batches(
                    vis_models, gkey,
                    "Verify whether this photo genuinely shows the hotel/building interior or exterior for the named hotel. Set keep=true ONLY for real hotel building/interior photos; reject random street scenes, monuments, people, logos, maps, signs.",
                    wm_items,
                )
                gemini_report["wikimedia_checked"] = len(wm_res)
                for r_w in wm_res:
                    if r_w.get("keep") and r_w.get("category") == "hotel_real":
                        wm_confirmed_by_slug[r_w["slug"]].append(r_w["inf"])
                        gemini_report["wikimedia_confirmed"] += 1
                        gemini_report["wikimedia_confirmed_items"].append({
                            "slug": r_w["slug"], "hotel": r_w["hotel"], "url": r_w["url"], "page": r_w["inf"].get("page", ""), "lic": r_w["inf"].get("lic", "")
                        })

            import random

            rng = random.Random(20261212)

            # B. QA Sample of 100 remove_vision removals FIRST (preserve quota for QA gate)
            vis_rem_pool = [
                {
                    "id": f"qar|{r['slug']}|{im['slot']}",
                    "slug": r["slug"],
                    "slot": im["slot"],
                    "hotel": r.get("name", ""),
                    "city": r.get("city", ""),
                    "url": im["display_url"],
                    "reason_local": im.get("reason", ""),
                }
                for r in records
                for im in r.get("audited_existing", [])
                if im.get("action") == "remove_vision"
            ]
            if vis_rem_pool:
                sample_r = rng.sample(vis_rem_pool, min(100, len(vis_rem_pool)))
                qar_res = _run_gemini_vision_batches(
                    vis_models, gkey,
                    "Audit whether this rejected hotel image should actually be KEPT (keep=true if it is a genuine hotel building, room, pool, garden, scenic view, interior, or food photo) or REMOVED (keep=false if person portrait, logo, menu, text, blank, map, clipart).",
                    sample_r,
                )
                gemini_report["qa_removals_checked"] = len(qar_res)
                for row_q in qar_res:
                    if row_q.get("keep"):
                        gemini_report["qa_removals_false_positive"] += 1
                        gemini_report["qa_removal_false_items"].append({
                            "slug": row_q["slug"], "url": row_q["url"], "local_reason": row_q.get("reason_local", ""), "gemini_reason": row_q.get("reason", "")
                        })

            # C. QA Sample of 120 newly recovered enrich_v2 photos SECOND
            rec_pool = [
                {
                    "id": f"qan|{r['slug']}|{ni}",
                    "slug": r["slug"],
                    "hotel": r.get("name", ""),
                    "city": r.get("city", ""),
                    "url": nm["url"],
                    "top_group": nm.get("top_group", ""),
                }
                for r in records
                for ni, nm in enumerate((r.get("recovery") or {}).get("accepted", []))
            ]
            if rec_pool:
                sample_n = rng.sample(rec_pool, min(120, len(rec_pool)))
                qan_res = _run_gemini_vision_batches(
                    vis_models, gkey,
                    "Verify whether this newly added hotel gallery photo genuinely shows a real hotel building, room, pool, interior, view, or food (keep=true). Reject portraits/people, logos, banners, menus, blank screens, maps, clipart (keep=false).",
                    sample_n,
                )
                gemini_report["qa_recovery_checked"] = len(qan_res)
                for row_q in qan_res:
                    if row_q.get("keep"):
                        gemini_report["qa_recovery_good"] += 1
                    else:
                        gemini_report["qa_recovery_bad"].append({
                            "slug": row_q["slug"], "url": row_q["url"], "category": row_q.get("category"), "reason": row_q.get("reason")
                        })

            # D. Up to 300 prioritized borderline existing images LAST
            border_items: list[dict[str, Any]] = []
            for r in records:
                for im in r.get("audited_existing", []):
                    if im.get("action") == "borderline":
                        border_items.append({
                            "id": f"bd|{r['slug']}|{im['slot']}",
                            "slug": r["slug"],
                            "slot": im["slot"],
                            "hotel": r.get("name", ""),
                            "city": r.get("city", ""),
                            "url": im["display_url"],
                            "prio": max(im.get("p_person", 0), im.get("p_logo", 0)) + im.get("p_bad", 0),
                        })
            border_items.sort(key=lambda x: -x["prio"])
            if border_items:
                bd_res = _run_gemini_vision_batches(
                    vis_models, gkey,
                    "Audit existing hotel gallery photos. Set keep=true ONLY for genuine photos of hotel architecture, rooms, pool, lobby, grounds, dining, or food. Set keep=false for portraits/people/staff, logos/banners/menus/certificates, blank/solid backgrounds, maps, clipart, or completely irrelevant graphics.",
                    border_items[:300],
                )
                gemini_report["borderline_checked"] = len(bd_res)
                bd_lookup = {(x["slug"], x["slot"]): x for x in bd_res}
                for r in records:
                    for im in r.get("audited_existing", []):
                        hit = bd_lookup.get((r["slug"], im["slot"]))
                        if hit:
                            if hit.get("keep"):
                                im["action"] = "keep"
                                im["reason"] = f"gemini_keep:{hit.get('category')}"
                            else:
                                im["action"] = "remove_gemini"
                                im["reason"] = f"gemini_{hit.get('category')}:{hit.get('reason', '')[:80]}"
                                gemini_report["borderline_removed"] += 1

    # 3) Build Non-Destructive TEST D1 SQL + Summary Metrics
    sql_lines = [
        "-- Gemini 100% Real Hotel Photo Cleanup & Recovery Pack for TEST D1 (NON-DESTRUCTIVE)",
        f"-- Generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        "-- Rules: Zero AI images, zero OTA scraping, zero /img/ URLs persisted in hotels.img.",
    ]

    stats = collections.Counter()
    changes_log: list[dict[str, Any]] = []
    remaining_zero: list[dict[str, Any]] = []

    for r in sorted(records, key=lambda x: x["slug"]):
        slug = r["slug"]
        if r.get("status") != 200:
            stats["hotel_non_200"] += 1
            continue
        ex = r.get("audited_existing", [])
        kept = [x for x in ex if x["action"] in ("keep", "keep_net_err", "borderline")]
        removed = [x for x in ex if x["action"] in ("remove_hard", "remove_vision", "remove_global_shared", "remove_gemini")]

        if ex:
            stats["orig_with_img"] += 1
            stats["orig_total_img"] += len(ex)
        else:
            stats["orig_without_img"] += 1

        for x in removed:
            stats[f"removed_{x['action']}"] += 1
            if x["action"] in ("remove_vision", "remove_gemini") and "BAD_PERSON" in (x.get("reason") or ""):
                stats["removed_person"] += 1
            elif "BAD_LOGO" in (x.get("reason") or "") or "transparent_logo" in (x.get("reason") or ""):
                stats["removed_logo"] += 1
            elif "solid" in (x.get("reason") or "") or "entropy" in (x.get("reason") or "") or "flat" in (x.get("reason") or "") or "BLANK" in (x.get("reason") or ""):
                stats["removed_solid_blank"] += 1

        new_web = (r.get("recovery") or {}).get("accepted", [])
        new_wm = wm_confirmed_by_slug.get(slug, [])

        if kept and removed:
            # Partial removal from existing hotels.img JSON array
            bad_urls = sorted({x["d1_url"] for x in removed if not x["is_proxied"] and x.get("d1_url")})
            bad_idxs = sorted({int(x["d1_index"]) for x in removed if x["is_proxied"] and x.get("d1_index") is not None})
            conds = []
            if bad_urls:
                conds.append("json_extract(je.value,'$[0]') NOT IN (" + ", ".join(_sql_q(u) for u in bad_urls) + ")")
            if bad_idxs:
                conds.append("CAST(je.key AS INTEGER) NOT IN (" + ", ".join(str(i) for i in bad_idxs) + ")")
            if conds:
                sql_lines.append(
                    f"UPDATE hotels SET img=COALESCE((SELECT json_group_array(json(je.value)) FROM json_each(img) AS je "
                    f"WHERE {' AND '.join(conds)}),'[]') WHERE slug={_sql_q(slug)};"
                )
                stats["sql_partial_cleanups"] += 1
                changes_log.append({"slug": slug, "op": "partial_remove", "removed": len(removed), "kept": len(kept), "items": [{"u": x["display_url"], "reason": x["reason"]} for x in removed]})
        elif not kept and (new_web or new_wm):
            chosen = new_web if new_web else new_wm
            payload = [
                [it["url"], int(it.get("w") or 800), int(it.get("h") or 600)]
                for it in chosen[:5]
                if str(it.get("url", "")).startswith("http") and "/img/" not in str(it.get("url", ""))
            ]
            if payload:
                sql_lines.append(f"UPDATE hotels SET img={_sql_q(json.dumps(payload, ensure_ascii=False))}, has_img=1 WHERE slug={_sql_q(slug)};")
                src_k = "recovered_wikimedia" if (not new_web and new_wm) else "recovered_own_site"
                stats[src_k] += 1
                stats["recovered_total_hotels"] += 1
                stats["recovered_total_images"] += len(payload)
                changes_log.append({"slug": slug, "op": src_k, "had_removed": len(removed), "added": len(payload), "items": [{"u": p[0], "w": p[1], "h": p[2]} for p in payload]})
            elif ex:
                sql_lines.append(f"UPDATE hotels SET img='[]', has_img=0 WHERE slug={_sql_q(slug)};")
                stats["wiped_to_zero"] += 1
                remaining_zero.append({"slug": slug, "name": r.get("name"), "city": r.get("city"), "cc": r.get("country_code"), "website": r.get("website"), "status": "all_removed_unrecovered"})
        elif not kept and ex and removed:
            # All existing images were invalid and nothing recovered -> clean to [] instead of garbage/broken photo
            sql_lines.append(f"UPDATE hotels SET img='[]', has_img=0 WHERE slug={_sql_q(slug)};")
            stats["wiped_to_zero"] += 1
            changes_log.append({"slug": slug, "op": "wiped_to_zero", "removed": len(removed), "items": [{"u": x["display_url"], "reason": x["reason"]} for x in removed]})
            remaining_zero.append({"slug": slug, "name": r.get("name"), "city": r.get("city"), "cc": r.get("country_code"), "website": r.get("website"), "status": (r.get("recovery") or {}).get("recovery_status", "wiped")})
        elif not kept:
            remaining_zero.append({"slug": slug, "name": r.get("name"), "city": r.get("city"), "cc": r.get("country_code"), "website": r.get("website"), "status": (r.get("recovery") or {}).get("recovery_status", "missing")})

    sql_lines.append(
        "UPDATE hotels SET has_img = CASE WHEN COALESCE(json_array_length(NULLIF(img,'')),0) > 0 THEN 1 ELSE 0 END "
        "WHERE has_img != (CASE WHEN COALESCE(json_array_length(NULLIF(img,'')),0) > 0 THEN 1 ELSE 0 END);"
    )
    sql_text = "\n".join(sql_lines) + "\n"
    clone_res = _test_sql_against_sqlite_clone(sql_text, records)
    print(f"[aggregate] SQLite dry-run: {clone_res}", flush=True)

    # Write outputs
    with open(os.path.join(args.out_dir, "gemini_photos_2026-12-12.sql"), "w", encoding="utf-8") as f:
        f.write(sql_text)

    with gzip.open(os.path.join(args.out_dir, "photo_changes.jsonl.gz"), "wt", encoding="utf-8") as f:
        for ch in changes_log:
            f.write(json.dumps(ch, ensure_ascii=False) + "\n")

    dom_blocks = collections.Counter(_domain_of(x.get("website", "")) for x in remaining_zero if x.get("website"))
    rev_md = [
        "# Kalan Fotoğrafsız Oteller İnceleme ve API Hazırlık Listesi",
        "",
        f"Temizlik + kurtarma sonrası fotoğrafı kalan gerçek otel sayısı: **{clone_res.get('final_hotels_with_img', 0)}** / **{len(records)}**",
        f"Kalan gerçek fotoğrafsız otel (yapay zekâ görseli eklenmedi): **{len(remaining_zero)}**",
        "",
        "## Kalan Fotoğrafsız Otellerde En Sık Alan Adları (Bot Korumalı Zincirler / İstatistik)",
        "",
    ]
    for d_nm, d_cnt in dom_blocks.most_common(30):
        if d_nm:
            rev_md.append(f"- `{d_nm}`: **{d_cnt}** otel")
    rev_md.extend(["", "## Gemini Vision Referee & Wikimedia Öne Çıkanlar", ""])
    for witem in gemini_report["wikimedia_confirmed_items"][:40]:
        rev_md.append(f"- Wikimedia doğrulandı: `{witem['slug']}` ({witem['hotel']}) — {witem['url']} ({witem['lic']})")
    with open(os.path.join(args.out_dir, "gemini_photos_2026-12-12_review.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(rev_md) + "\n")

    worker_notes = [
        "# Worker (`web/worker.js`) Görsel İyileştirme Notları (Claude için)",
        "",
        "1. **`imgProxy()` (`Referer` başlığı):** `web/worker.js` içinde `/img/<slug>/<i>` proxy isteği atılırken hedef otel sunucusunun `Referer` başlığı beklemesi nedeniyle bazı görseller `403` veriyor. `imgProxy` içine `Referer: new URL(u).origin + '/'` eklenmesi önerilir.",
        "2. **Wikimedia Commons Görsel Atfı (`hotelPage()`):** Yeni kurtarılan bazı bot-engelli zincir otel fotoğrafları `commons.wikimedia.org` / `upload.wikimedia.org` (`CC0`/`PD`/`CC BY`/`CC BY-SA`) kaynaklıdır. Galeri ilk fotoğraf URL'si `wikimedia.org` içeriyorsa `t('photos')` (`Photos: hotel's own website`) yerine `Wikimedia Commons` + `filePage(u)` bağlantısı gösterilmelidir.",
        "3. **Kapak Seçimi (`bestImgs()`):** `worker.js` şu an görselleri yalnızca `w * h` piksel alanına göre sıralıyor; oysa dış cephe / havuz / oda fotoğrafını en başa alan yeni Vision sıralaması sayesinde temizlenen ve yeni eklenen fotoğraflar otomatik doğru sıra (index 0 kapak) ile gelir.",
    ]
    with open(os.path.join(args.out_dir, "gemini_photos_2026-12-12_worker_notes.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(worker_notes) + "\n")

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "hotels_audited": len(records),
        "stats": dict(stats),
        "remaining_zero_count": len(remaining_zero),
        "remaining_zero_top_domains": dom_blocks.most_common(25),
        "gemini_vision_referee": gemini_report,
        "sqlite_clone_verification": clone_res,
    }
    with open(os.path.join(args.out_dir, "photo_audit_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print(f"[aggregate] Complete in {summary['elapsed_sec']}s | recovered={stats['recovered_total_hotels']} | partial_clean={stats['sql_partial_cleanups']} | wiped={stats['wiped_to_zero']}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="100% Real Hotel Photo Audit & Deep Recovery")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("snapshot")
    ps.add_argument("--base-url", default=DEFAULT_BASE)
    ps.add_argument("--out-dir", required=True)
    ps.add_argument("--shards", type=int, default=16)

    pw = sub.add_parser("shard")
    pw.add_argument("--base-url", default=DEFAULT_BASE)
    pw.add_argument("--manifest", required=True)
    pw.add_argument("--shard-idx", type=int, required=True)
    pw.add_argument("--num-shards", type=int, default=16)
    pw.add_argument("--out", required=True)
    pw.add_argument("--limit", type=int, default=0)
    pw.add_argument("--enable-playwright", default="true")

    pa = sub.add_parser("aggregate")
    pa.add_argument("--base-url", default=DEFAULT_BASE)
    pa.add_argument("--manifest", required=True)
    pa.add_argument("--shards-glob", required=True)
    pa.add_argument("--out-dir", required=True)
    pa.add_argument("--run-vision-referee", default="true")
    pa.add_argument("--wikimedia-verified-json", default="")
    pa.add_argument("--exclude-removal-urls-json", default="")

    args = p.parse_args()
    if args.cmd == "snapshot":
        cmd_snapshot(args)
    elif args.cmd == "shard":
        cmd_shard(args)
    else:
        cmd_aggregate(args)


if __name__ == "__main__":
    main()
