#!/usr/bin/env python3
"""Comprehensive Live Audit Collector for gfhotel-test (D1-D11).

Subcommands:
  snapshot  - Collect sitemap counts, /api/points, 156 countries & covers, 14-lang health,
              /api/suggest (including held slugs), /api/v1/* APIs, and GeoNames cities500.zip.
  shard     - Audit assigned hotel shard (HTML, JSON-LD, Stay22 302 targets without OTA scraping,
              100% official websites, 100% source_url & quote/GF checks, 100% hotel gallery images).

Usage:
  python3 pipeline/deep_audit.py snapshot --base-url https://gfhotel-test.byemreerdogan.workers.dev --out-dir ./audit_tmp --shards 16
  python3 pipeline/deep_audit.py shard --base-url https://gfhotel-test.byemreerdogan.workers.dev --manifest ./audit_tmp/manifest.json --shard-idx 0 --num-shards 16 --out ./audit_tmp/shard_0.jsonl.gz
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime
import gzip
import hashlib
import html
import html.parser
import io
import json
import math
import os
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import requests
from PIL import Image
from requests.adapters import HTTPAdapter

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from quality_gate import (  # noqa: E402
    BAD_IMG_RE,
    BOILERPLATE_RE,
    COELIAC_ORG_RE,
    COUNTRY_BBOX,
    MOJIBAKE_RE,
    OTA_DIRECTORY_DOMAINS,
    OTA_SEARCH_URL_RE,
    PARKED_BODY_RE,
    PARKED_DOMAIN_HOSTS,
    RAW_HTML_ENT_RE,
    RAW_HTML_TAG_RE,
    REVERSE_MEANING_PATTERNS,
    STRAY_COELIAC_RE,
    _concat_overlap,
    _domain_of,
    _looks_like_pinyin_leakage,
    _tokens_overlap,
)

DEFAULT_BASE = "https://gfhotel-test.byemreerdogan.workers.dev"
GEONAMES_ZIP_URL = "https://download.geonames.org/export/dump/cities500.zip"
LANGS_14 = ["en", "tr", "de", "fr", "es", "it", "nl", "pt", "pl", "sv", "ru", "ar", "ja", "zh"]
CJK_COUNTRIES = {"JP", "TW", "CN", "HK", "MO", "KR"}
RASTER_MIMES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "image/avif"}

SITE_UA = "GFHotelIndexAudit/1.0 (+https://gfhotel-test.byemreerdogan.workers.dev)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_RE_CJK_KANA_HANGUL = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)
_RE_CJK_ADMIN_CHAR = re.compile(r"[郡県市町村区區縣省府都시군구읍면동]")
_RE_VAR_PLACEHOLDER = re.compile(r"\{(?:n|p|q|l|e|o|c|h)\}")

_RE_SUSPENDED = re.compile(
    r"(?:account\s+suspended|this\s+account\s+has\s+been\s+suspended|cgi-sys/suspendedpage|"
    r"website\s+is\s+unavailable|domain\s+is\s+expired|site\s+not\s+found|"
    r"coming\s+soon\s+by\s+hostgator|default\s+web\s+site\s+page)",
    re.I,
)
_RE_SOFT_404 = re.compile(
    r"(?:404\s*(?:not\s+found|error|page)|page\s+(?:not\s+found|cannot\s+be\s+found|doesn['’]?t\s+exist)|"
    r"p[áa]gina\s+no\s+encontrada|seite\s+nicht\s+gefunden|page\s+non\s+trouv[ée]e|"
    r"pagina\s+non\s+trovata|sayfa\s+bulunamad[ıi]|strona\s+nie\s+zosta[łl]a\s+znaleziona)",
    re.I,
)
_RE_HACKED_SPAM = re.compile(
    r"(?:slot\s+gacor|judi\s+online|bandar\s+togel|situs\s+slot|sbobet|maxwin|"
    r"buy\s+viagra\s+online|cheap\s+cialis|online\s+casino\s+bonus|poker\s+qq)",
    re.I,
)
_RE_CF_CHALLENGE = re.compile(
    r"(?:<title>\s*(?:just\s+a\s+moment|attention\s+required!\s*\|\s*cloudflare|"
    r"access\s+denied|are\s+you\s+a\s+robot)\s*</title>|"
    r"cf-browser-verification|challenge-platform|__cf_chl_)",
    re.I,
)

# Multi-language gluten-free / celiac presence keywords on live source pages
GF_LIVE_TERMS_RE = re.compile(
    r"(?:gluten[\s-]?free|glutenfree|without\s+gluten|free\s+of\s+gluten|c[oe]?liac|"
    r"glutenfrei|z[öo]liakie|sin\s+gluten|cel[ií]ac[oa]s?|sans\s+gluten|c[œo]liaque|"
    r"senza\s+glutine|glutensiz|[çc][öo]lyak|sem\s+gl[úu]ten|glutenvrij|coeliakie|"
    r"bezgluten|celiaki|glutenfri|безглютен|глютен|целиак|جلوتين|غلوتين|سيلياك|"
    r"グルテン|セリアック|無麩質|无麸质|乳糜瀉|乳糜泻|글루텐|셀리악)",
    re.I,
)

# Extra negative phrases (D7 extended reverse meaning across languages)
EXTRA_REVERSE_RE = [
    ("en_cannot_serve_celiac", re.compile(r"\b(?:not|never)\s+(?:celiac|coeliac)[-\s]?safe\b", re.I)),
    ("en_not_gf_kitchen", re.compile(r"\bnot\s+a\s+gluten[-\s]?free\s+(?:kitchen|facility|restaurant|hotel)\b", re.I)),
    ("es_no_garantiza", re.compile(r"\bno\s+(?:podemos|se\s+puede)\s+garantizar\s+(?:la\s+ausencia\s+de\s+gluten|sin\s+gluten)\b", re.I)),
    ("it_non_garantisce", re.compile(r"\bnon\s+(?:possiamo|è\s+possibile|si)\s+garant(?:ire|isce)\b[^.]{0,50}\bglutine\b", re.I)),
    ("de_nicht_garantiert", re.compile(r"\b(?:keine|nicht)\s+garantiert?\s+glutenfrei\b", re.I)),
    ("fr_ne_garantit_pas", re.compile(r"\bne\s+(?:pouvons|peut)\s+pas\s+garantir\s+sans\s+gluten\b", re.I)),
    ("tr_garanti_edilemez", re.compile(r"\bglutensiz\s+oldu[ğg]u\s+garanti\s+edil(?:e)?mez\b", re.I)),
]

# Cross-contamination warning indicators
CC_WARN_PHRASES_RE = re.compile(
    r"(?:cannot\s+guarantee|can['’]t\s+guarantee|unable\s+to\s+guarantee|no\s+guarantee|"
    r"shared\s+kitchen|shared\s+fryer|shared\s+equipment|not\s+(?:entirely\s+)?cross[-\s]?contamination\s+free|"
    r"may\s+contain\s+traces|traces\s+of\s+gluten|risk\s+of\s+cross[-\s]?contamination|"
    r"cross[-\s]?contamination\s+cannot\s+be\s+ruled\s+out|not\s+recommended\s+for\s+(?:severe\s+)?co?eliacs?|"
    r"non\s+(?:è\s+possibile|possiamo)\s+garantire|tracce\s+di\s+glutine|"
    r"no\s+podemos\s+garantizar|trazas\s+de\s+gluten|spuren\s+von\s+gluten|"
    r"nicht\s+ausgeschlossen|peut\s+contenir\s+des\s+traces|bula[şs]\s+riski|iz\s+miktarda\s+gluten)",
    re.I,
)

# Dedicated kitchen / strict GF evidence words
DEDICATED_EVIDENCE_RE = re.compile(
    r"(?:dedicated\s+(?:gluten[-\s]?free|gf|celiac|coeliac)?\s*kitchen|separate\s+kitchen|"
    r"100%\s*gluten[-\s]?free|completely\s+gluten[-\s]?free|entirely\s+gluten[-\s]?free|"
    r"separate\s+preparation\s+area|cucina\s+(?:separata|dedicata)|cocina\s+(?:separada|exclusiva)|"
    r"getrennte\s+k[üu]che|separate\s+keuken|cuisine\s+s[ée]par[ée]e|ayr[ıi]\s+mutfak|"
    r"\b(?:aic|coeliac\s+uk|face|dzg|smap|gffs)\b)",
    re.I,
)

# Trap patterns: beer-only, nearby, unanswered FAQ, shampoo/cosmetics
BEER_ONLY_RE = re.compile(r"\bgluten[-\s]?free\s+(?:beer|lager|ale|cider)\b", re.I)
FOOD_WORDS_RE = re.compile(
    r"\b(?:breakfast|dinner|lunch|menu|dish|dishes|food|meal|meals|bread|pasta|pizza|kitchen|restaurant|"
    r"frühstück|desayuno|colazione|petit[- ]d[ée]jeuner|kahvalt[ıi]|ontbijt|cena|speisen|options)\b",
    re.I,
)
NEARBY_PLACE_RE = re.compile(
    r"(?:within\s+\d+\s*(?:min|minute|minutes|km|m\b|miles?)\s+(?:walk|drive)|nearby\s+restaurants?|"
    r"restaurants?\s+in\s+(?:the\s+)?area|across\s+the\s+street|next\s+door\s+restaurant|"
    r"walking\s+distance\s+(?:to|from)\s+several\s+(?:restaurants|cafes|eateries))",
    re.I,
)
COSMETIC_GF_RE = re.compile(
    r"\b(?:shampoo|conditioner|lotion|soap|skincare|cosmetic|hair\s+product|gluten[-\s]?free\s+(?:dog|cat|pet)\s+food)\b",
    re.I,
)

# Non-lodging venue heuristics
LODGING_WORDS_RE = re.compile(
    r"\b(?:hotel|hotels|hoteli|hotell|inn|inns|resort|resorts|hostel|hostels|motel|motels|lodge|lodges|"
    r"b\s*&\s*b|bnb|bed\s*(?:&|and)\s*breakfast|guesthouse|guest\s*house|pension|pensione|pensiune|agriturismo|"
    r"agr[ií]tur|chambres?(?:\s*d['’]?h[ôo]tes?)?|g[îi]tes?|auberge|domaine|bastide|mas|hostal|parador|"
    r"finca|quinta|herdade|landhaus|schloss|rifugio|refugio|podere|casale|cascina|dimora|ostello|"
    r"aparthotel|apartahotel|rooms?|retreat|ranch|estate|maison|logis|kro|herberge|bauernhof|hof|"
    r"therme[n]?|surf\s*house|lodging|boathouse|treehouse|yurt|glamp\w*|holiday\s*(?:home|park|village|let)|"
    r"vacation\s*rental|arms|tavern|m[üu]hle|"
    r"riad|villa|villas|apart[\w-]*|suites?|relais|albergo|locanda|"
    r"casa\s+rural|posada|pousada|ryokan|onsen|manor|castle|palace|ch[âa]teau|chalet|chalets|cabin|cabins|"
    r"cottage|cottages|camp(?:ground|ing)?|farm\s*stay|residence|residencia|masseria|borgo|tenuta|"
    r"palazzo|herberg|gasthof|gasthaus|landgasthof|ferienwohnung|zimmer|accomodation|accommodation|stay)\b",
    re.I,
)
NON_LODGING_STRONG_RE = re.compile(
    r"\b(?:restaurant|ristorante|trattoria|osteria|pizzeria|bistro|brasserie|bakery|patisserie|p[âa]tisserie|"
    r"boulangerie|pastisseria|pasteler[ií]a|panetteria|forno|gelateria|ice\s*cream|caf[eé]|coffee\s*(?:house|shop)|"
    r"tea\s*room|tearoom|brewpub|brewery|taproom|winery|deli|delicatessen|supermarket|grocery|market\s*hall|"
    r"butcher|cheese\s*shop|bridal|wedding\s*venue|tour\s*operator|tours?|travel\s*agency|ski\s*school|"
    r"cooking\s*class|catering|food\s*truck|dormitory|student\s*housing|hospital|clinic|pharmacy|"
    r"fashion\s*boutique|bar\s*&\s*grill|steakhouse|sushi|taqueria|cantina|creperie|cr[êe]perie|waffle)\b",
    re.I,
)
ADMIN_CITY_PREFIX_RE = re.compile(
    r"^(?:municipal\s+district|county\s+of|province\s+of|district\s+of|municipality\s+of|"
    r"comune\s+di|commune\s+de|gemeinde|stadtkreis|landkreis|qu[aâ]n\s+|ph[uư][oơ]ng\s+)\b",
    re.I,
)
EMBEDDED_POSTAL_RE = re.compile(r"\b\d{4,6}\b")

CHAIN_DOMAINS = {
    "marriott.com", "hilton.com", "ihg.com", "accor.com", "all.accor.com", "hyatt.com",
    "wyndhamhotels.com", "choicehotels.com", "bestwestern.com", "radissonhotels.com",
    "nh-hotels.com", "melia.com", "barcelo.com", "iberostar.com", "riuhotels.com",
    "fourseasons.com", "scandichotels.com", "premierinn.com", "travelodge.co.uk",
    "omnihotels.com", "loewshotels.com", "fairmont.com", "sofitel.com", "novotel.com",
    "mercure.com", "ibis.com", "pestana.com", "h10hotels.com", "kempinski.com",
}

SOCIAL_EXPIRING_CDN_RE = re.compile(r"(?:cdninstagram\.com|fbcdn\.net|lookaside\.fbsbx\.com|pbs\.twimg\.com)", re.I)

# Extra curated bounding boxes for microstates / island states / territories missing from quality_gate.COUNTRY_BBOX
EXTRA_COUNTRY_BBOX: dict[str, list[tuple[float, float, float, float]]] = {
    "AW": [(12.4, 12.65, -70.1, -69.85)],
    "BM": [(32.24, 32.40, -64.90, -64.63)],
    "CK": [(-22.0, -8.9, -165.9, -157.3)],
    "CW": [(12.0, 12.4, -69.2, -68.7)],
    "FJ": [(-21.0, -12.4, 176.8, 180.0), (-21.0, -12.4, -180.0, -178.0)],
    "FO": [(61.3, 62.5, -7.7, -6.2)],
    "GI": [(36.10, 36.16, -5.37, -5.33)],
    "GG": [(49.40, 49.75, -2.70, -2.15)],
    "JE": [(49.16, 49.27, -2.27, -2.01)],
    "IM": [(54.04, 54.43, -4.85, -4.30)],
    "KY": [(19.25, 19.77, -81.45, -79.72)],
    "LI": [(47.04, 47.28, 9.46, 9.65)],
    "PR": [(17.9, 18.55, -67.3, -65.2)],
    "SM": [(43.88, 44.00, 12.40, 12.52)],
    "VA": [(41.89, 41.92, 12.44, 12.47)],
}

_tls = threading.local()
_host_lock = threading.Lock()
_host_last: dict[str, float] = {}
_wm_sem = threading.Semaphore(2)


def _get_session(kind: str = "browser") -> requests.Session:
    attr = f"sess_{kind}"
    s = getattr(_tls, attr, None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({
            "User-Agent": SITE_UA if kind == "site" else BROWSER_UA,
            "Accept-Language": "en-US,en;q=0.9",
        })
        setattr(_tls, attr, s)
    return s


def _polite_wait_host(host: str, gap: float = 0.22) -> None:
    if not host:
        return
    with _host_lock:
        now = time.monotonic()
        nxt = _host_last.get(host, 0.0) + gap
        if nxt > now:
            delay = min(nxt - now, 2.0)
            _host_last[host] = nxt
        else:
            delay = 0.0
            _host_last[host] = now
    if delay > 0:
        time.sleep(delay)


def _norm_txt(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("ı", "i")
    return re.sub(r"[^a-z0-9\s]", " ", s).strip()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _reg_domain(url: str) -> str:
    h = _domain_of(url)
    if not h:
        return ""
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "gov", "ac", "edu"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _dhash64(img: Image.Image) -> str:
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        off = row * 9
        for col in range(8):
            if px[off + col] > px[off + col + 1]:
                bits = (bits << 1) | 1
            else:
                bits <<= 1
    return f"{bits:016x}"


def _logo_likeness(img: Image.Image) -> dict[str, Any]:
    rgb = img.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
    px = list(rgb.getdata())
    border = []
    for y in range(64):
        for x in range(64):
            if y < 4 or y >= 60 or x < 4 or x >= 60:
                border.append(px[y * 64 + x])
    white_border = sum(1 for r, g, b in border if r >= 240 and g >= 240 and b >= 240) / max(1, len(border))
    c0 = border[0]
    uniform_border = sum(
        1 for r, g, b in border if abs(r - c0[0]) <= 10 and abs(g - c0[1]) <= 10 and abs(b - c0[2]) <= 10
    ) / max(1, len(border))
    qcolors = len({(r >> 4, g >> 4, b >> 4) for r, g, b in px[::4]})
    is_logo_like = (white_border >= 0.72 and qcolors <= 28) or (uniform_border >= 0.88 and qcolors <= 16)
    return {
        "white_border": round(white_border, 3),
        "uniform_border": round(uniform_border, 3),
        "qcolors": qcolors,
        "logo_like": is_logo_like,
    }


def fetch_image_metrics(url: str, timeout: int = 10) -> dict[str, Any]:
    """Fetch an image URL safely, verifying raster MIME, dimensions, sha256, dHash, and logo-likeness."""
    out: dict[str, Any] = {
        "url": url,
        "status": 0,
        "mime": "",
        "bytes": 0,
        "width": 0,
        "height": 0,
        "format": "",
        "sha256": "",
        "dhash": "",
        "logo_like": False,
        "white_border": 0.0,
        "qcolors": 0,
        "err": "",
    }
    dom = _domain_of(url)
    is_wm = "wikimedia.org" in dom or "wikipedia.org" in dom
    sess = _get_session("site" if is_wm else "browser")
    if is_wm:
        _wm_sem.acquire()
    try:
        for attempt in range(2 if is_wm else 1):
            _polite_wait_host(dom, 0.35 if is_wm else 0.10)
            hdrs: dict[str, str] = {}
            if is_wm and attempt > 0:
                hdrs["Connection"] = "close"
            elif not is_wm and not url.startswith(DEFAULT_BASE):
                pu = urllib.parse.urlparse(url)
                hdrs["Referer"] = f"{pu.scheme}://{pu.netloc}/"
            try:
                resp = sess.get(url, timeout=timeout, stream=True, headers=hdrs, allow_redirects=True)
                out["status"] = resp.status_code
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                out["mime"] = ct
                if not resp.ok:
                    resp.close()
                    if is_wm and attempt == 0 and resp.status_code in (429, 503):
                        time.sleep(0.8)
                        continue
                    out["err"] = f"http_{resp.status_code}"
                    return out
                if ct and ("svg" in ct or "html" in ct or (ct.startswith("text/"))):
                    resp.close()
                    out["err"] = f"bad_mime_{ct}"
                    return out
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > 4_500_000:
                        break
                resp.close()
                raw = bytes(buf)
                out["bytes"] = len(raw)
                if not raw:
                    out["err"] = "empty_body"
                    return out
                out["sha256"] = hashlib.sha256(raw).hexdigest()
                with Image.open(io.BytesIO(raw)) as im:
                    im.load()
                    out["width"], out["height"] = im.size
                    out["format"] = (im.format or "").upper()
                    out["dhash"] = _dhash64(im)
                    lm = _logo_likeness(im)
                    out.update(lm)
                out["err"] = ""
                return out
            except requests.exceptions.SSLError:
                out["err"] = "tls_err"
                return out
            except requests.exceptions.Timeout:
                if is_wm and attempt == 0:
                    time.sleep(0.8)
                    continue
                out["err"] = "timeout"
                return out
            except requests.exceptions.ConnectionError as ex:
                if is_wm and attempt == 0:
                    time.sleep(0.8)
                    continue
                s = str(ex).lower()
                out["err"] = "dns_err" if ("nameresolution" in s or "name or service" in s) else "conn_err"
                return out
            except Exception as ex:
                out["err"] = f"decode_err:{str(ex)[:60]}"
                return out
    finally:
        if is_wm:
            _wm_sem.release()
    return out


def fetch_site_url(url: str, max_bytes: int = 2_000_000, timeout: int = 10) -> dict[str, Any]:
    """Fetch external webpage carefully without bypassing blocks or Cloudflare challenges."""
    out: dict[str, Any] = {
        "url": url,
        "final_url": "",
        "status": 0,
        "klass": "",
        "title": "",
        "h1": "",
        "text": "",
        "text_len": 0,
        "has_gf_raw": False,
        "truncated": False,
        "err": "",
    }
    dom = _domain_of(url)
    sess = _get_session("browser")
    _polite_wait_host(dom, 0.22)
    try:
        resp = sess.get(url, timeout=timeout, stream=True, allow_redirects=True)
        out["status"] = resp.status_code
        out["final_url"] = str(resp.url or url)
        ct = (resp.headers.get("content-type") or "").lower()
        buf = bytearray()
        if "html" in ct or "text" in ct or "xml" in ct or not ct:
            for chunk in resp.iter_content(chunk_size=32768):
                buf.extend(chunk)
                if len(buf) >= max_bytes:
                    out["truncated"] = True
                    break
        resp.close()
        raw_html = buf.decode(resp.encoding or "utf-8", errors="replace")
        if _RE_CF_CHALLENGE.search(raw_html):
            out["klass"] = "BOT_BLOCK_CHALLENGE"
            return out
        out["has_gf_raw"] = bool(GF_LIVE_TERMS_RE.search(raw_html))
        tm = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
        out["title"] = html.unescape(re.sub(r"\s+", " ", tm.group(1)).strip())[:180] if tm else ""
        hm = re.search(r"<h1[^>]*>(.*?)</h1>", raw_html, re.I | re.S)
        h1_raw = re.sub(r"<[^>]+>", " ", hm.group(1)) if hm else ""
        out["h1"] = html.unescape(re.sub(r"\s+", " ", h1_raw).strip())[:160]
        # Strip scripts/styles for readable body text + preserve JSON-LD/hydration check via has_gf_raw
        cleaned = re.sub(r"<(?:script|style|noscript|svg)\b[^>]*>.*?</(?:script|style|noscript|svg)>", " ", raw_html, flags=re.I | re.S)
        cleaned = html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        out["text"] = cleaned
        out["text_len"] = len(cleaned)
        # Also include raw script JSON strings for GF keywords only on CSR sites
        st = resp.status_code
        if st in (403, 429):
            out["klass"] = "BOT_BLOCK_403_429"
        elif st in (404, 410):
            out["klass"] = "HTTP_404_410"
        elif st >= 500:
            out["klass"] = f"HTTP_{st}"
        elif st >= 400:
            out["klass"] = f"HTTP_{st}"
        elif st == 200:
            fin_dom = _domain_of(out["final_url"])
            if any(fin_dom == ota or fin_dom.endswith("." + ota) for ota in OTA_DIRECTORY_DOMAINS):
                out["klass"] = "REDIRECT_TO_OTA_OR_SOCIAL"
            elif any(fin_dom == pk or fin_dom.endswith("." + pk) for pk in PARKED_DOMAIN_HOSTS) or PARKED_BODY_RE.search(raw_html):
                out["klass"] = "PARKED_FOR_SALE"
            elif _RE_SUSPENDED.search(cleaned[:2500]) or "/suspendedpage" in out["final_url"].lower():
                out["klass"] = "SUSPENDED_ACCOUNT"
            elif _RE_HACKED_SPAM.search(out["title"] + " " + cleaned[:3000]):
                out["klass"] = "HACKED_SPAM"
            elif _RE_SOFT_404.search(out["title"] + " " + out["h1"]):
                out["klass"] = "SOFT_404"
            else:
                out["klass"] = "OK_200"
        else:
            out["klass"] = f"HTTP_{st}"
    except requests.exceptions.SSLError as ex:
        out["klass"] = "TLS_FAIL"
        out["err"] = str(ex)[:120]
    except requests.exceptions.Timeout:
        out["klass"] = "TIMEOUT"
        out["err"] = "timeout"
    except requests.exceptions.ConnectionError as ex:
        s = str(ex).lower()
        if "nameresolution" in s or "name or service" in s or "nodename nor servname" in s or "getaddrinfo" in s:
            out["klass"] = "DNS_FAIL"
        else:
            out["klass"] = "CONN_FAIL"
        out["err"] = str(ex)[:120]
    except Exception as ex:
        out["klass"] = "CONN_FAIL"
        out["err"] = str(ex)[:120]
    return out


class HotelPageParser(html.parser.HTMLParser):
    """Fast stdlib parser tailored to gfhotel-test v16c9 hotel HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html_lang = ""
        self.html_dir = ""
        self.canonical = ""
        self.hreflangs: list[str] = []
        self.og_img = ""
        self.title = ""
        self.meta_desc = ""
        self.h1 = ""
        self.badge = ""
        self.cc = "not_mentioned"
        self.gallery_urls: list[str] = []
        self.has_own_imgs = False
        self.city_photo_credit = ""
        self.quote_rendered = ""
        self.quote_orig = ""
        self.quote_lang = ""
        self.qmeta_text = ""
        self.source_url_full = ""
        self.last_checked = ""
        self.ota_links: dict[str, dict[str, Any]] = {}
        self.website = ""
        self.assoc_links: list[str] = []
        self.ccard_lang = ""
        self.msg_lang = ""
        self.json_ld_raw: list[str] = []

        self._cap: str | None = None
        self._buf: list[str] = []
        self._in_gfl = False
        self._in_gfl_li = False
        self._gfl_li_k = ""
        self._gfl_li_text: list[str] = []
        self._in_qmeta = False
        self._in_pic_info = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "").split()
        if tag == "html":
            self.html_lang = a.get("lang", "")
            self.html_dir = a.get("dir", "")
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if rel == "canonical":
                self.canonical = a.get("href", "")
            elif "alternate" in rel and a.get("hreflang"):
                self.hreflangs.append(a["hreflang"])
        elif tag == "meta":
            if a.get("property") == "og:image":
                self.og_img = a.get("content", "")
            elif a.get("name") == "description":
                self.meta_desc = a.get("content", "")
        elif tag == "title":
            self._cap = "title"
            self._buf = []
        elif tag == "script" and a.get("type") == "application/ld+json":
            self._cap = "ld"
            self._buf = []
        elif tag == "h1":
            self._cap = "h1"
            self._buf = []
        elif tag == "div":
            if "gal-wrap" in cls:
                self.has_own_imgs = "pic-wrap" not in cls
            if "gal" in cls and a.get("data-imgs"):
                try:
                    self.gallery_urls = json.loads(a["data-imgs"])
                except Exception:
                    self.gallery_urls = []
            if "qmeta" in cls and not self._in_qmeta:
                self._in_qmeta = True
            if "pic-info" in cls:
                self._in_pic_info = True
                self._cap = "picinfo"
                self._buf = []
            if "ccard-txt" in cls:
                self.ccard_lang = a.get("lang", "")
        elif tag == "span":
            for c in cls:
                if c.startswith("b-"):
                    self.badge = c[2:]
            if self._in_gfl_li and "k" in cls:
                for kc in ("ok", "no", "wa"):
                    if kc in cls:
                        self._gfl_li_k = kc
        elif tag == "ul" and "gfl" in cls:
            self._in_gfl = True
        elif tag == "li" and self._in_gfl:
            self._in_gfl_li = True
            self._gfl_li_k = ""
            self._gfl_li_text = []
        elif tag == "blockquote" and a.get("id") == "qtx":
            self.quote_lang = a.get("lang", "")
            self.quote_orig = a.get("data-o", "").strip("“”\" ")
            self._cap = "qtx"
            self._buf = []
        elif tag == "time" and self._in_qmeta and a.get("datetime"):
            self.last_checked = a["datetime"]
        elif tag == "pre" and a.get("id") == "hotel-msg-txt":
            self.msg_lang = a.get("lang", "")
        elif tag == "a":
            href = a.get("href", "")
            if a.get("data-ota"):
                self.ota_links[a["data-ota"]] = {
                    "href": href,
                    "direct": a.get("data-direct", ""),
                }
            if a.get("data-site") == "1" and href:
                self.website = href
            if self._in_qmeta and href and not self.source_url_full:
                self.source_url_full = href
            if self._in_gfl_li and href:
                self.assoc_links.append(href)

    def handle_data(self, data: str) -> None:
        if self._cap is not None:
            self._buf.append(data)
        if self._in_gfl_li:
            self._gfl_li_text.append(data)
        if self._in_qmeta:
            self.qmeta_text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._cap == "title":
            self.title = "".join(self._buf).strip()
            self._cap = None
        elif tag == "script" and self._cap == "ld":
            self.json_ld_raw.append("".join(self._buf))
            self._cap = None
        elif tag == "h1" and self._cap == "h1":
            self.h1 = "".join(self._buf).strip()
            self._cap = None
        elif tag == "blockquote" and self._cap == "qtx":
            self.quote_rendered = "".join(self._buf).strip().strip("“”")
            self._cap = None
        elif tag == "div":
            if self._in_qmeta:
                self._in_qmeta = False
            if self._in_pic_info and self._cap == "picinfo":
                self.city_photo_credit = "".join(self._buf).strip()
                self._in_pic_info = False
                self._cap = None
        elif tag == "li" and self._in_gfl_li:
            # Cross-contamination row is detectable either via FAQ or because it's not the badge/cert/assoc row
            txt = "".join(self._gfl_li_text).lower()
            if "cross-contamination" in txt or "traces" in txt or "separate kitchen" in txt or "precaution" in txt or "warn" in txt or "did not state" in txt or "not explicitly state" in txt:
                self.cc = {"ok": "precautions_stated", "no": "warning_stated", "wa": "not_mentioned"}.get(self._gfl_li_k, "not_mentioned")
            self._in_gfl_li = False
        elif tag == "ul" and self._in_gfl:
            self._in_gfl = False


def parse_hotel_html(raw_html: str) -> dict[str, Any]:
    p = HotelPageParser()
    p.feed(raw_html)
    p.close()

    hotel_ld: dict[str, Any] = {}
    faq_ld: dict[str, Any] = {}
    crumb_ld: dict[str, Any] = {}
    ld_errors = 0
    for s in p.json_ld_raw:
        try:
            obj = json.loads(s)
            t = obj.get("@type")
            if t == "Hotel":
                hotel_ld = obj
            elif t == "FAQPage":
                faq_ld = obj
            elif t == "BreadcrumbList":
                crumb_ld = obj
        except Exception:
            ld_errors += 1

    # Recover city_slug, city_name, country_slug, country_name from BreadcrumbList
    city_slug, city_loc_name, kslug, country_name = "", "", "", ""
    for item in crumb_ld.get("itemListElement", []):
        pos = item.get("position")
        it_url = str(item.get("item") or "")
        nm = str(item.get("name") or "")
        if pos == 2:
            country_name = nm
            m = re.search(r"/country/([^/?#]+)", it_url)
            if m:
                kslug = urllib.parse.unquote(m.group(1))
        elif pos == 3:
            city_loc_name = nm
            m = re.search(r"/city/([^/?#]+)", it_url)
            if m:
                city_slug = urllib.parse.unquote(m.group(1))

    addr = hotel_ld.get("address") or {}
    geo = hotel_ld.get("geo") or {}
    amenities = [
        str(x.get("name") or "")
        for x in (hotel_ld.get("amenityFeature") or [])
        if isinstance(x, dict)
    ]
    website = p.website or str(hotel_ld.get("sameAs") or "")
    src_no_frag = p.source_url_full.split("#", 1)[0] if p.source_url_full else ""
    frag = p.source_url_full.split("#:~:text=", 1)[1] if "#:~:text=" in p.source_url_full else ""

    return {
        "html_lang": p.html_lang,
        "canonical": p.canonical,
        "hreflang_count": len(p.hreflangs),
        "title": p.title,
        "meta_desc": p.meta_desc,
        "og_img": p.og_img,
        "h1": p.h1,
        "name": str(hotel_ld.get("name") or p.h1 or ""),
        "city": str(addr.get("addressLocality") or city_loc_name),
        "city_loc": city_loc_name,
        "city_slug": city_slug,
        "country_code": str(addr.get("addressCountry") or "").upper(),
        "country_name": country_name,
        "kslug": kslug,
        "address": str(addr.get("streetAddress") or ""),
        "lat": geo.get("latitude"),
        "lon": geo.get("longitude"),
        "badge": p.badge,
        "cc": p.cc,
        "amenities": amenities,
        "assoc_links": p.assoc_links,
        "website": website,
        "source_url_full": p.source_url_full,
        "source_url": src_no_frag,
        "source_frag": urllib.parse.unquote(frag),
        "last_checked": p.last_checked,
        "quote_rendered": p.quote_rendered,
        "quote_orig": p.quote_orig,
        "quote_lang": p.quote_lang,
        "qmeta_text": re.sub(r"\s+", " ", p.qmeta_text).strip(),
        "ota_links": p.ota_links,
        "gallery_urls": p.gallery_urls,
        "has_own_imgs": p.has_own_imgs,
        "city_photo_credit": p.city_photo_credit,
        "ccard_lang": p.ccard_lang,
        "msg_lang": p.msg_lang,
        "ld_errors": ld_errors,
        "has_hotel_ld": bool(hotel_ld),
        "has_faq_ld": bool(faq_ld),
        "has_crumb_ld": bool(crumb_ld),
        "faq_answers": [
            str((q.get("acceptedAnswer") or {}).get("text") or "")
            for q in (faq_ld.get("mainEntity") or [])
            if isinstance(q, dict)
        ],
    }


def load_or_download_geonames(geonames_dir: str) -> dict[str, Any]:
    os.makedirs(geonames_dir, exist_ok=True)
    zip_path = os.path.join(geonames_dir, "cities500.zip")
    txt_path = os.path.join(geonames_dir, "cities500.txt")
    if not os.path.exists(txt_path):
        if not os.path.exists(zip_path) or os.path.getsize(zip_path) < 1_000_000:
            s = _get_session("site")
            r = s.get(GEONAMES_ZIP_URL, timeout=60, stream=True)
            r.raise_for_status()
            with open(zip_path, "wb") as f:
                for ch in r.iter_content(65536):
                    f.write(ch)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extract("cities500.txt", geonames_dir)

    cc_bounds: dict[str, list[float]] = {}
    cities_by_cc: dict[str, dict[str, list[tuple[float, float, int]]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    with open(txt_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 15:
                continue
            cc = parts[8].upper()
            try:
                lat = float(parts[4])
                lon = float(parts[5])
                pop = int(parts[14] or 0)
            except ValueError:
                continue
            b = cc_bounds.get(cc)
            if b is None:
                cc_bounds[cc] = [lat, lat, lon, lon]
            else:
                if lat < b[0]: b[0] = lat
                if lat > b[1]: b[1] = lat
                if lon < b[2]: b[2] = lon
                if lon > b[3]: b[3] = lon
            for raw_n in {parts[1], parts[2]}:
                nn = _norm_txt(raw_n)
                if nn:
                    cities_by_cc[cc][nn].append((lat, lon, pop))
    return {"cc_bounds": cc_bounds, "cities_by_cc": cities_by_cc}


def _country_boxes(cc: str, empirical_bounds: dict[str, list[float]]) -> list[tuple[float, float, float, float]]:
    boxes = list(COUNTRY_BBOX.get(cc, [])) + list(EXTRA_COUNTRY_BBOX.get(cc, []))
    if not boxes and cc in empirical_bounds:
        mn_lat, mx_lat, mn_lon, mx_lon = empirical_bounds[cc]
        boxes = [(mn_lat, mx_lat, mn_lon, mx_lon)]
    return boxes


def _classify_ota_target(ota: str, target_url: str, hotel_name: str, cc: str, city: str, web_dom: str) -> tuple[str, list[tuple[str, str, str]]]:
    """Classify decoded OTA URL or Stay22 302 Location without touching OTA HTML."""
    flags: list[tuple[str, str, str]] = []
    # Expedia & Hotels.com partnernetwork Location wraps actual URL in /destination:<encoded>
    eff = target_url
    m_dest = re.search(r"/destination:(https?%3A.+)$", target_url, re.I)
    if m_dest:
        eff = urllib.parse.unquote(m_dest.group(1))

    low = eff.lower()
    if ota == "booking":
        if "searchresults" in low:
            has_hotel_dest = "dest_type=hotel" in low and "dest_id=" in low
            has_hotel_id = bool(re.search(r"[?&]highlighted_hotels=\d+", low))
            if not (has_hotel_dest or has_hotel_id):
                flags.append(("D4_BOOKING_PURE_SEARCH", "error", f"Booking search page without hotel dest_id: {eff[:180]}"))
                return "pure_search", flags
            return "booking_dest_hotel", flags
        m_b = re.search(r"booking\.com/hotel/([a-z]{2})/([^./?]+)", eff, re.I)
        if m_b:
            b_cc = m_b.group(1).upper()
            b_cc_cmp = "GB" if b_cc == "UK" else b_cc
            cc_cmp = "GB" if cc == "UK" else cc
            if cc_cmp and b_cc_cmp != cc_cmp and cc_cmp not in {"GP", "MQ", "RE", "GF", "YT", "PR", "VI", "BM", "CW", "AW", "GI"}:
                flags.append(("D4_BOOKING_COUNTRY_MISMATCH", "error", f"Booking path /{b_cc.lower()}/ mismatches {cc}: {eff[:140]}"))
            slug_words = m_b.group(2).replace("-", " ")
            ctx_words = f"{hotel_name} {city} {web_dom}"
            if not _tokens_overlap(ctx_words, slug_words) and not _concat_overlap(ctx_words, m_b.group(2)):
                flags.append(("D4_BOOKING_SLUG_MISMATCH", "warning", f"Booking slug {m_b.group(2)!r} low overlap with {hotel_name!r}"))
            return "direct_property", flags
        if OTA_SEARCH_URL_RE.search(eff):
            flags.append(("D4_BOOKING_PURE_SEARCH", "error", f"Booking search URL: {eff[:180]}"))
            return "pure_search", flags
        return "other", flags

    if ota == "expedia":
        if ".hotel-information" in low:
            return "direct_property", flags
        if "/hotel-search" in low or "/search?" in low:
            if "selected=" in low:
                return "search_with_selected", flags
            flags.append(("D4_OTA_PURE_SEARCH", "error", f"Expedia pure search URL without hotel ID: {eff[:180]}"))
            return "pure_search", flags
        return "other", flags

    if ota == "hotelscom":
        if re.search(r"hotels\.com/(?:ho\d+|[^/]+/h\d+|\.hotel-information)", low) or ".hotel-information" in low:
            return "direct_property", flags
        if "/hotel-search" in low or "/search?" in low:
            if "selected=" in low:
                return "search_with_selected", flags
            flags.append(("D4_OTA_PURE_SEARCH", "error", f"Hotels.com pure search URL without hotel ID: {eff[:180]}"))
            return "pure_search", flags
        return "other", flags

    if ota == "agoda":
        if "selectedproperty=" in low or "/hotel/" in low:
            return "direct_property", flags
        if "partnersearch.aspx" in low or "/search?" in low:
            flags.append(("D4_OTA_PURE_SEARCH", "error", f"Agoda search without selectedproperty: {eff[:180]}"))
            return "pure_search", flags
        return "other", flags

    return "other", flags


def _check_non_lodging(name: str, quote: str, web: str) -> tuple[str, str] | None:
    nl = (name or "").lower()
    if LODGING_WORDS_RE.search(nl):
        return None
    if NON_LODGING_STRONG_RE.search(nl):
        return ("D2_NON_LODGING_HIGH", f"Property name looks non-lodging: {name!r}")
    # Website path strictly restaurant/bakery/cafe without lodging indicator
    wp = urllib.parse.urlparse(web or "").path.lower()
    if re.search(r"/(?:restaurant|ristorante|pizzeria|bakery|cafe|bistro|tour|tours)/?$", wp) and not LODGING_WORDS_RE.search(nl):
        return ("D2_NON_LODGING_REVIEW", f"Name lacks lodging term and site path is {wp!r}")
    return None


def cmd_snapshot(args: argparse.Namespace) -> None:
    base = args.base_url.rstrip("/")
    os.makedirs(args.out_dir, exist_ok=True)
    sess = _get_session("site")
    t0 = time.time()

    print("[snapshot] Checking sitemap index, points, countries...", flush=True)
    sm_idx = sess.get(f"{base}/sitemap.xml", timeout=30).text
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "x": "http://www.w3.org/1999/xhtml"}
    sm_locs = [el.text for el in ET.fromstring(sm_idx).findall(".//s:loc", ns) if el.text]

    hotel_urls: list[tuple[str, str]] = []
    place_urls: list[str] = []
    sitemap_hotel_hreflang_sample = 0
    for u in sm_locs:
        xml_txt = sess.get(u, timeout=30).text
        root = ET.fromstring(xml_txt)
        for url_el in root.findall(".//s:url", ns):
            loc_el = url_el.find("s:loc", ns)
            lm_el = url_el.find("s:lastmod", ns)
            if loc_el is None or not loc_el.text:
                continue
            loc = loc_el.text
            if "/hotel/" in loc:
                if sitemap_hotel_hreflang_sample == 0:
                    sitemap_hotel_hreflang_sample = len(url_el.findall("x:link", ns))
                slug = urllib.parse.unquote(loc.rsplit("/hotel/", 1)[1])
                hotel_urls.append((slug, (lm_el.text or "") if lm_el is not None else ""))
            else:
                place_urls.append(loc)

    hotel_slugs = [s for s, _ in hotel_urls]
    sitemap_country_slugs = sorted({urllib.parse.unquote(u.rsplit("/country/", 1)[1]) for u in place_urls if "/country/" in u})
    sitemap_city_slugs = sorted({urllib.parse.unquote(u.rsplit("/city/", 1)[1]) for u in place_urls if "/city/" in u})

    pts_all = sess.get(f"{base}/api/points?scope=all", timeout=30).json()
    pts_by_slug = {p[2]: {"lat": p[0], "lon": p[1], "name": p[3], "b": p[4]} for p in pts_all if len(p) >= 5}
    pts_sum = sess.get(f"{base}/api/points?summary=countries", timeout=30).json()

    countries_html = sess.get(f"{base}/countries", timeout=30).text
    country_rows = re.findall(r'href="/country/([^"]+)"[^>]*>([^<]+)<small>([^<]+)</small>', countries_html)
    countries_list = []
    for c_slug, c_nm, c_cnt in country_rows:
        cnt_i = int(re.sub(r"[^\d]", "", c_cnt) or 0)
        countries_list.append({"slug": urllib.parse.unquote(c_slug), "name": html.unescape(c_nm).strip(), "hotel_count": cnt_i})

    llms_txt = sess.get(f"{base}/llms.txt", timeout=20).text
    llms_full = sess.get(f"{base}/llms-full.txt", timeout=20).text
    robots_txt = sess.get(f"{base}/robots.txt", timeout=20).text
    img_src_r = sess.get(f"{base}/image-sources", timeout=20)

    # GeoNames download + country bounds export (zip cached next to out_dir or --geonames-dir)
    gdir = args.geonames_dir or os.path.join(args.out_dir, "geonames")
    print("[snapshot] Loading GeoNames cities500...", flush=True)
    geo_info = load_or_download_geonames(gdir)

    # D9: Inspect ALL 156 country pages & their og:image covers
    print(f"[snapshot] Auditing {len(countries_list)} country pages & covers...", flush=True)
    country_audit: list[dict[str, Any]] = []

    def check_country(cobj: dict[str, Any]) -> dict[str, Any]:
        cslug = cobj["slug"]
        r = _get_session("site").get(f"{base}/country/{urllib.parse.quote(cslug)}", timeout=20)
        og_m = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', r.text)
        og = html.unescape(og_m.group(1)) if og_m else ""
        h1_m = re.search(r"<h1>(.*?)</h1>", r.text, re.S)
        rc_m = re.search(r'id="rcount">([^<]+)<', r.text)
        city_links = re.findall(r'href="/city/([^"]+)"', r.text)
        is_fallback_og = (not og) or og.endswith("/og.png")
        img_meta = fetch_image_metrics(og) if (og and not is_fallback_og) else None
        return {
            "slug": cslug,
            "name": cobj["name"],
            "list_hotel_count": cobj["hotel_count"],
            "status": r.status_code,
            "h1": html.unescape(re.sub(r"<[^>]+>", "", h1_m.group(1))).strip() if h1_m else "",
            "rcount": html.unescape(rc_m.group(1)).strip() if rc_m else "",
            "cover_url": "" if is_fallback_og else og,
            "cover_img": img_meta,
            "sample_cities": len(set(city_links)),
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        country_audit = list(ex.map(check_country, countries_list))

    # D10: Live 14-language probe across core pages + sample hotel & city
    print("[snapshot] Auditing 14 languages...", flush=True)
    i18n_checks: list[dict[str, Any]] = []
    sample_hotel = "rome-glam-hotel-rome" if "rome-glam-hotel-rome" in pts_by_slug else (hotel_slugs[0] if hotel_slugs else "")
    for lang in LANGS_14:
        pre = "" if lang == "en" else f"/{lang}"
        for subp in ["/", "/countries", "/about", "/privacy", "/city/rome-it", f"/hotel/{sample_hotel}"]:
            full_p = (pre + subp) if subp != "/" else (pre or "/")
            try:
                rr = sess.get(f"{base}{full_p}", timeout=20)
                body = rr.text
                hl = re.search(r'<html[^>]+lang="([^"]+)"', body)
                hdir = re.search(r'<html[^>]+dir="([^"]+)"', body)
                body_no_script = re.sub(r"<(?:script|style)[^>]*>.*?</(?:script|style)>", " ", body, flags=re.S | re.I)
                body_no_lmenu = re.sub(r'<div\s+class="lmenu"[^>]*>.*?</div>', " ", body_no_script, flags=re.S | re.I)
                plain = html.unescape(re.sub(r"<[^>]+>", " ", body_no_script))
                plain_ar = html.unescape(re.sub(r"<[^>]+>", " ", body_no_lmenu)).replace("日本語", " ").replace("中文", " ")
                var_hits = _RE_VAR_PLACEHOLDER.findall(plain)
                mo_hits = MOJIBAKE_RE.findall(plain)
                cjk_on_ar = bool(_RE_CJK_KANA_HANGUL.search(plain_ar)) if lang == "ar" and subp in ("/", "/countries", "/about") else False
                stray_coeliac = False
                if lang == "en" and subp in ("/", "/countries", "/about", "/privacy"):
                    scrub = COELIAC_ORG_RE.sub("", plain)
                    # Note: /about explains "celiac / coeliac" explicitly once, check / and /countries
                    if subp in ("/", "/countries") and STRAY_COELIAC_RE.search(scrub):
                        stray_coeliac = True
                i18n_checks.append({
                    "lang": lang,
                    "path": full_p,
                    "status": rr.status_code,
                    "html_lang": hl.group(1) if hl else "",
                    "html_dir": hdir.group(1) if hdir else "",
                    "var_placeholders": var_hits[:5],
                    "mojibake": mo_hits[:3],
                    "cjk_on_ar": cjk_on_ar,
                    "stray_coeliac": stray_coeliac,
                })
            except Exception as ex_i:
                i18n_checks.append({"lang": lang, "path": full_p, "status": 0, "err": str(ex_i)[:120]})

    # D11: Search (/api/suggest), Held slug 404 check, and /api/v1/* checks
    print("[snapshot] Auditing /api/suggest, /api/v1/*, and held guest_review slugs...", flush=True)
    held_path = args.held_slugs or os.path.join(_HERE, "fixtures", "held_guest_review_slugs.txt")
    held_slugs: list[str] = []
    if os.path.exists(held_path):
        held_slugs = [l.strip() for l in open(held_path, encoding="utf-8") if l.strip()]

    held_live_leaks: list[str] = []
    held_suggest_leaks: list[dict[str, Any]] = []
    if held_slugs:
        def check_held_url(hs: str) -> str | None:
            try:
                r = _get_session("site").get(f"{base}/hotel/{urllib.parse.quote(hs)}", timeout=15, allow_redirects=False)
                if r.status_code == 200:
                    return hs
            except Exception:
                pass
            return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
            for res in ex.map(check_held_url, held_slugs):
                if res:
                    held_live_leaks.append(res)

        held_set = set(held_slugs)
        sample_queries = []
        for hs in held_slugs[::5][:65]:
            # Convert held slug like "eden-krakow" -> "eden krakow" query
            q_s = " ".join(hs.split("-")[:3])
            if len(q_s) >= 3:
                sample_queries.append(q_s)
        for sq in sample_queries:
            try:
                res = sess.get(f"{base}/api/suggest", params={"q": sq, "lang": "en"}, timeout=15).json()
                for item in res:
                    u = str(item.get("u") or "")
                    if u.startswith("/hotel/") and u.split("/hotel/", 1)[1] in held_set:
                        held_suggest_leaks.append({"q": sq, "leaked_slug": u.split("/hotel/", 1)[1]})
            except Exception:
                pass

    suggest_probes = [
        ("en", "rome"), ("en", "tokyo"), ("en", "japan"), ("en", "paris"), ("en", "istanbul"),
        ("en", "marriott"), ("en", "hilton"), ("en", "barcelona"), ("en", "zürich"), ("en", "malaga"),
        ("tr", "roma"), ("tr", "japonya"), ("de", "münchen"), ("ar", "روما"), ("ja", "東京"),
    ]
    suggest_results = []
    for lq, qstr in suggest_probes:
        t_s = time.time()
        r = sess.get(f"{base}/api/suggest", params={"q": qstr, "lang": lq}, timeout=15)
        dt_ms = round((time.time() - t_s) * 1000)
        try:
            data = r.json()
        except Exception:
            data = []
        suggest_results.append({"lang": lq, "q": qstr, "status": r.status_code, "ms": dt_ms, "count": len(data), "top": data[:2]})

    v1_checks = {}
    for ep, params in [
        ("/api/v1/hotels", {"country": "IT", "limit": 50}),
        ("/api/v1/hotels", {"country": "JP", "limit": 50}),
        ("/api/v1/hotels", {"country": "US", "limit": 50}),
        ("/api/v1/hotels", {"evidence": "certified", "limit": 50}),
        ("/api/v1/hotels", {"q": "rome", "limit": 20}),
        ("/api/v1/destinations", {"q": "italy"}),
        ("/api/v1/destinations", {"q": "rome"}),
        ("/api/v1/destinations", {"q": "japan"}),
    ]:
        r = sess.get(f"{base}{ep}", params=params, timeout=20)
        j = r.json() if r.ok else {}
        gr_leak = 0
        if isinstance(j, dict) and isinstance(j.get("hotels"), list):
            gr_leak = sum(1 for x in j["hotels"] if x.get("evidence") == "guest_review")
        v1_checks[f"{ep}?{urllib.parse.urlencode(params)}"] = {
            "status": r.status_code,
            "total": j.get("total") if isinstance(j, dict) else len(j),
            "returned": len(j.get("hotels", [])) if isinstance(j, dict) else len(j),
            "guest_review_leak": gr_leak,
        }

    manifest = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "base_url": base,
        "shards": args.shards,
        "elapsed_sec": round(time.time() - t0, 1),
        "sitemap_counts": {
            "sitemap_hotels": len(hotel_slugs),
            "sitemap_hotel_hreflang_sample": sitemap_hotel_hreflang_sample,
            "sitemap_countries": len(sitemap_country_slugs),
            "sitemap_cities_ge2": len(sitemap_city_slugs),
            "points_all": len(pts_all),
            "points_summary_countries": len(pts_sum),
            "points_guest_review_badge_count": sum(1 for p in pts_all if len(p) >= 5 and p[4] == 4),
            "countries_page_count": len(countries_list),
            "countries_hotel_sum": sum(c["hotel_count"] for c in countries_list),
            "countries_zero_hotel": [c["slug"] for c in countries_list if c["hotel_count"] <= 0],
            "llms_mentions_guest_review": "guest_review" in llms_txt or "guest testimonial" in llms_txt.lower(),
            "llms_status": 200 if llms_txt else 0,
            "llms_full_status": 200 if llms_full else 0,
            "robots_has_noindex": "Disallow: /" in robots_txt,
            "image_sources_status": img_src_r.status_code,
        },
        "hotel_slugs": hotel_slugs,
        "hotel_lastmod": dict(hotel_urls),
        "points_by_slug": pts_by_slug,
        "sitemap_city_slugs": sitemap_city_slugs,
        "countries": country_audit,
        "i18n_checks": i18n_checks,
        "cc_bounds": geo_info["cc_bounds"],
        "api_audit": {
            "held_tested": len(held_slugs),
            "held_live_200_leaks": held_live_leaks,
            "held_suggest_leaks": held_suggest_leaks,
            "suggest_results": suggest_results,
            "v1_checks": v1_checks,
        },
    }
    out_path = os.path.join(args.out_dir, "manifest.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False)
    print(
        f"[snapshot] Done in {manifest['elapsed_sec']}s: hotels={len(hotel_slugs)} "
        f"points={len(pts_all)} countries={len(countries_list)} held_leaks={len(held_live_leaks)}/{len(held_suggest_leaks)}",
        flush=True,
    )


def cmd_shard(args: argparse.Namespace) -> None:
    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)
    base = args.base_url.rstrip("/")
    all_slugs: list[str] = manifest["hotel_slugs"]
    shard_slugs = [s for i, s in enumerate(all_slugs) if i % args.num_shards == args.shard_idx]
    if args.limit and args.limit > 0:
        shard_slugs = shard_slugs[: args.limit]
    pts_by_slug: dict[str, dict[str, Any]] = manifest.get("points_by_slug", {})
    emp_bounds: dict[str, list[float]] = manifest.get("cc_bounds", {})
    ref_date = datetime.date.today()

    stay22_lock = threading.Lock()
    stay22_state = {"non_bk_probed": 0, "streak_429": 0, "halted": False}
    img_cache_lock = threading.Lock()
    img_cache: dict[str, dict[str, Any]] = {}
    site_cache_lock = threading.Lock()
    site_cache: dict[str, dict[str, Any]] = {}

    def cached_site_fetch(u: str) -> dict[str, Any]:
        with site_cache_lock:
            hit = site_cache.get(u)
        if hit is not None:
            return hit
        res = fetch_site_url(u)
        with site_cache_lock:
            site_cache[u] = res
        return res

    def cached_img_fetch(u: str) -> dict[str, Any]:
        with img_cache_lock:
            hit = img_cache.get(u)
        if hit is not None:
            return hit
        res = fetch_image_metrics(u)
        with img_cache_lock:
            img_cache[u] = res
        return res

    def check_stay22(ota: str, href: str) -> tuple[int, str]:
        with stay22_lock:
            if stay22_state["halted"]:
                return 0, "SKIPPED_RATE_LIMIT"
            if ota != "booking":
                if stay22_state["non_bk_probed"] >= args.max_stay22:
                    return 0, "SKIPPED_CAP"
                stay22_state["non_bk_probed"] += 1
        _polite_wait_host("stay22.com", 0.30)
        sess = _get_session("browser")
        for attempt in range(3):
            try:
                r = sess.get(href, allow_redirects=False, timeout=12)
                if r.status_code == 429:
                    with stay22_lock:
                        stay22_state["streak_429"] += 1
                        if stay22_state["streak_429"] >= 10:
                            stay22_state["halted"] = True
                    ra = min(10, int(r.headers.get("retry-after", "3")) if str(r.headers.get("retry-after", "")).isdigit() else 3)
                    time.sleep(ra + attempt * 2)
                    continue
                with stay22_lock:
                    stay22_state["streak_429"] = 0
                return r.status_code, r.headers.get("location", "")
            except Exception as ex_s:
                return -1, f"ERR:{str(ex_s)[:80]}"
        return 429, "RATE_LIMITED"

    def audit_one(slug: str) -> dict[str, Any]:
        flags: list[dict[str, str]] = []

        def flag(dim: str, code: str, sev: str, detail: str) -> None:
            flags.append({"dim": dim, "code": code, "severity": sev, "detail": detail[:240]})

        sess = _get_session("site")
        r = None
        for attempt in range(3):
            try:
                r = sess.get(f"{base}/hotel/{urllib.parse.quote(slug)}", timeout=20)
                if r.status_code in (429, 502, 503):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
            except Exception:
                time.sleep(1.0 * (attempt + 1))
        if r is None or r.status_code != 200:
            st_c = r.status_code if r is not None else 0
            flag("D1", "D1_HOTEL_PAGE_ERROR", "error", f"Live hotel page HTTP {st_c}")
            return {"slug": slug, "http_status": st_c, "flags": flags}

        h = parse_hotel_html(r.text)
        name = h["name"]
        city = h["city"]
        cc = h["country_code"]
        web = h["website"]
        web_dom = _domain_of(web)
        quote = h["quote_orig"] or h["quote_rendered"]

        # D1: Structural page & JSON-LD checks
        if not (h["has_hotel_ld"] and h["has_faq_ld"] and h["has_crumb_ld"]) or h["ld_errors"] > 0:
            flag("D1", "D1_JSONLD_INVALID", "error", f"hotel={h['has_hotel_ld']} faq={h['has_faq_ld']} crumb={h['has_crumb_ld']} err={h['ld_errors']}")
        if not h["canonical"].endswith(f"/hotel/{urllib.parse.quote(slug)}") and not h["canonical"].endswith(f"/hotel/{slug}"):
            flag("D1", "D1_CANONICAL_MISMATCH", "warning", f"Canonical {h['canonical']!r} != {slug!r}")
        if 0 < h["hreflang_count"] < 15:
            flag("D1", "D1_HREFLANG_INCOMPLETE", "warning", f"hreflang count={h['hreflang_count']} < 15")
        if h["badge"] == "guest_review" or "guest testimonial" in h["qmeta_text"].lower():
            flag("D7", "D7_GUEST_REVIEW_LEAK", "error", f"guest_review leaked on {slug}: badge={h['badge']!r}")
        if slug in pts_by_slug:
            pt = pts_by_slug[slug]
            try:
                if abs(float(pt["lat"]) - float(h["lat"] or 0)) > 0.002 or abs(float(pt["lon"]) - float(h["lon"] or 0)) > 0.002:
                    flag("D3", "D3_POINT_PAGE_GEO_DRIFT", "error", f"/api/points geo ({pt['lat']},{pt['lon']}) != page ({h['lat']},{h['lon']})")
            except Exception:
                pass

        # D2: Non-lodging venue check
        nl_res = _check_non_lodging(name, quote, web)
        if nl_res:
            flag("D2", nl_res[0], "error" if nl_res[0].endswith("HIGH") else "warning", nl_res[1])

        # D3: Geography & city naming checks (per-hotel before global GeoNames distance)
        if not cc:
            flag("D3", "D3_EMPTY_COUNTRY", "error", "Missing country_code")
        if not city or city.lower() in {"unknown", "n/a", "none", "null", "-", "?"} or city.isdigit():
            flag("D3", "D3_INVALID_CITY", "error", f"Empty/invalid city {city!r}")
        else:
            if _RE_CJK_KANA_HANGUL.search(city) or _RE_CJK_ADMIN_CHAR.search(city):
                flag("D3", "D3_RAW_CJK_CITY", "error", f"Raw CJK/admin chars in city: {city!r}")
            elif _looks_like_pinyin_leakage(city, cc):
                flag("D3", "D3_PINYIN_LEAKAGE", "error", f"Mandarin Pinyin city leakage in {cc}: {city!r}")
            if ADMIN_CITY_PREFIX_RE.search(city):
                flag("D3", "D3_ADMIN_PREFIX_CITY", "warning", f"Administrative prefix in city: {city!r}")
            if EMBEDDED_POSTAL_RE.search(city):
                flag("D3", "D3_POSTAL_IN_CITY", "warning", f"Postal/number embedded in city: {city!r}")
            if re.search(r",\s*[A-Za-z]{2,}$|\([^)]+\)$", city):
                flag("D3", "D3_EMBEDDED_COUNTRY_OR_PAREN_CITY", "warning", f"Comma/parenthetical noise in city: {city!r}")

        lat, lon = h["lat"], h["lon"]
        coords_ok = False
        try:
            f_lat, f_lon = float(lat), float(lon)
            if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0) or (abs(f_lat) < 0.001 and abs(f_lon) < 0.001):
                flag("D3", "D3_INVALID_COORDS", "error", f"Invalid coords: ({lat}, {lon})")
            else:
                coords_ok = True
        except (TypeError, ValueError):
            flag("D3", "D3_MISSING_COORDS", "error", f"Missing/non-numeric coords: ({lat}, {lon})")

        if coords_ok and cc:
            boxes = _country_boxes(cc, emp_bounds)
            if boxes:
                pad = 0.75
                in_box = any((mn_la - pad) <= f_lat <= (mx_la + pad) and (mn_lo - pad) <= f_lon <= (mx_lo + pad) for mn_la, mx_la, mn_lo, mx_lo in boxes)
                if not in_box:
                    flag("D3", "D3_COUNTRY_BBOX_MISMATCH", "error", f"({f_lat:.4f}, {f_lon:.4f}) outside {cc} bounds")

        # D4: Stay22 OTA links
        ota_audit: dict[str, Any] = {}
        for ota, info in h["ota_links"].items():
            href = info["href"]
            q_params = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            link_val = (q_params.get("link") or [""])[0]
            if link_val:
                target_klass, t_flags = _classify_ota_target(ota, link_val, name, cc, city, web_dom)
                for c_code, sev, det in t_flags:
                    flag("D4", c_code, sev, det)
                ota_audit[ota] = {"mode": "direct_link", "target_klass": target_klass, "url": link_val[:220]}
            else:
                # Worker used via(...) fallback (expedia/hotelscom/agoda bare-id safeUrl bug OR booking bid fallback)
                if ota in ("expedia", "hotelscom", "agoda"):
                    flag("D4", "D4_WORKER_OTA_ID_DROPPED", "warning", f"{ota} used Stay22 via() name lookup instead of stored ID (worker.js safeUrl bug)")
                st22_code, st22_loc = check_stay22(ota, href)
                if st22_code in (301, 302, 303, 307, 308) and st22_loc:
                    target_klass, t_flags = _classify_ota_target(ota, st22_loc, name, cc, city, web_dom)
                    for c_code, sev, det in t_flags:
                        flag("D4", c_code, sev, det)
                    ota_audit[ota] = {"mode": "via_302", "stay22_status": st22_code, "target_klass": target_klass, "location": st22_loc[:220]}
                else:
                    if st22_code >= 400 or st22_code == -1:
                        flag("D4", "D4_STAY22_HTTP_ERR", "warning", f"Stay22 {ota} returned status={st22_code} ({st22_loc[:80]})")
                    ota_audit[ota] = {"mode": "via_probe", "stay22_status": st22_code, "target_klass": st22_loc}

        if not h["ota_links"]:
            flag("D4", "D4_NO_OTA_BUTTONS", "warning", "No Stay22 OTA links rendered on hotel page")

        # D5: Official website check
        site_res: dict[str, Any] = {}
        http_upgradeable = False
        if not web:
            if h["badge"] not in ("association", "association_member"):
                flag("D5", "D5_MISSING_WEBSITE", "warning", "Missing official website")
        else:
            pw = urllib.parse.urlparse(web)
            if pw.scheme not in ("http", "https") or "." not in web_dom:
                flag("D5", "D5_INVALID_WEBSITE_URL", "error", f"Malformed website: {web!r}")
            elif any(web_dom == ota or web_dom.endswith("." + ota) for ota in OTA_DIRECTORY_DOMAINS):
                flag("D5", "D5_OTA_OR_SOCIAL_AS_WEBSITE", "error", f"OTA/social directory used as official website: {web}")
            elif any(web_dom == pk or web_dom.endswith("." + pk) for pk in PARKED_DOMAIN_HOSTS):
                flag("D5", "D5_PARKED_HOST", "error", f"Parked/shortener website host: {web}")
            else:
                site_res = cached_site_fetch(web)
                kl = site_res["klass"]
                if kl in ("HTTP_404_410", "DNS_FAIL", "TLS_FAIL", "PARKED_FOR_SALE", "SUSPENDED_ACCOUNT", "HACKED_SPAM", "REDIRECT_TO_OTA_OR_SOCIAL", "SOFT_404"):
                    flag("D5", f"D5_WEBSITE_{kl}", "error", f"Website {kl} ({site_res['status']}): {web} | title={site_res['title'][:80]!r}")
                elif kl.startswith("HTTP_5") or kl in ("TIMEOUT", "CONN_FAIL"):
                    flag("D5", f"D5_WEBSITE_{kl}", "warning", f"Website unreachable {kl} ({site_res['status']}): {web}")
                elif kl == "BOT_BLOCK_403_429" or kl == "BOT_BLOCK_CHALLENGE":
                    flag("D5", "D5_WEBSITE_BOT_BLOCKED", "info", f"Website bot-protected ({site_res['status']}): {web}")
                elif kl == "OK_200":
                    t_and_h = f"{site_res['title']} {site_res['h1']}"
                    if t_and_h.strip() and not _tokens_overlap(name + " " + web_dom.replace(".", " "), t_and_h) and not any(cd in web_dom for cd in CHAIN_DOMAINS):
                        flag("D5", "D5_WEBSITE_TITLE_MISMATCH", "warning", f"HTML title {site_res['title'][:90]!r} mismatches {name!r}")
                if web.startswith("http://") and kl == "OK_200":
                    # Lightweight HTTPS availability check
                    try:
                        rh = _get_session("browser").head("https://" + web[7:], timeout=5, allow_redirects=True)
                        if rh.status_code < 400:
                            http_upgradeable = True
                    except Exception:
                        pass

        # D6: Proof source_url live fetch & text verification
        src = h["source_url"]
        src_res: dict[str, Any] = {}
        src_ownership = "missing"
        if not src:
            if h["badge"] == "official":
                flag("D6", "D6_MISSING_SOURCE_URL", "error", "Official hotel missing source_url")
        else:
            s_dom = _reg_domain(src)
            w_reg = _reg_domain(web)
            if w_reg and s_dom and (s_dom == w_reg or s_dom.split(".")[0] == w_reg.split(".")[0]):
                src_ownership = "own_domain"
            elif h["assoc_links"] and any(_reg_domain(al) == s_dom for al in h["assoc_links"]):
                src_ownership = "association"
            elif any(s_dom == ota or s_dom.endswith("." + ota) for ota in OTA_DIRECTORY_DOMAINS):
                src_ownership = "third_party_ota_or_social"
                flag("D6", "D6_SOURCE_IS_OTA_OR_SOCIAL", "error", f"Evidence source is OTA/social URL: {src}")
            else:
                src_ownership = "third_party_or_alt_domain"

            src_res = site_res if (web and src.rstrip("/") == web.rstrip("/")) else cached_site_fetch(src)
            skl = src_res["klass"]
            if skl in ("HTTP_404_410", "DNS_FAIL", "TLS_FAIL", "PARKED_FOR_SALE", "SUSPENDED_ACCOUNT", "HACKED_SPAM", "SOFT_404"):
                flag("D6", f"D6_SOURCE_{skl}", "error", f"Source URL {skl} ({src_res['status']}): {src}")
            elif skl.startswith("HTTP_5") or skl in ("TIMEOUT", "CONN_FAIL"):
                flag("D6", f"D6_SOURCE_{skl}", "warning", f"Source URL error {skl}: {src}")
            elif skl in ("BOT_BLOCK_403_429", "BOT_BLOCK_CHALLENGE"):
                flag("D6", "D6_SOURCE_BOT_BLOCKED", "info", f"Source URL bot-protected ({src_res['status']}): {src}")
            elif skl == "OK_200":
                txt = src_res["text"]
                has_gf_live = bool(GF_LIVE_TERMS_RE.search(txt)) or bool(src_res.get("has_gf_raw"))
                q_toks = [t for t in _norm_txt(quote).split() if len(t) >= 4]
                frag_toks = [t for t in _norm_txt(h["source_frag"]).split() if len(t) >= 4]
                ref_toks = q_toks or frag_toks
                low_txt = _norm_txt(txt)
                overlap = (sum(1 for t in ref_toks if t in low_txt) / len(ref_toks)) if ref_toks else 1.0
                if src_res["text_len"] >= 600 and not has_gf_live and overlap < 0.25:
                    sev_gf = "warning" if src_res.get("truncated") else "error"
                    flag("D6", "D6_GF_REMOVED_FROM_LIVE_PAGE", sev_gf, f"Live source page (len={src_res['text_len']}, trunc={src_res.get('truncated')}) has NO GF keywords & quote overlap={overlap:.0%}: {src}")
                elif ref_toks and src_res["text_len"] >= 600 and overlap < 0.30 and not src_res.get("truncated"):
                    flag("D6", "D6_QUOTE_NOT_FOUND_ON_PAGE", "warning", f"Quote tokens overlap only {overlap:.0%} on live source URL (GF terms still present): {src}")
                # Chain cross-city/other-property check
                if s_dom in CHAIN_DOMAINS or (src_ownership == "own_domain" and len(urllib.parse.urlparse(src).path) > 15):
                    pt_url_low = _norm_txt(urllib.parse.urlparse(src).path)
                    page_head = _norm_txt(f"{src_res['title']} {src_res['h1']}")
                    city_n = _norm_txt(city)
                    name_n = _norm_txt(name)
                    # Only flag if path specifies a specific hotel slug containing a different place AND misses both city & hotel unique tokens
                    if (
                        city_n
                        and len(city_n) >= 4
                        and city_n not in pt_url_low
                        and city_n not in page_head
                        and not _tokens_overlap(name, f"{pt_url_low} {page_head}")
                        and not re.search(r"/(?:dietary|allergy|allergen|gluten|celiac|coeliac|sustainability|policy|dining|faq|menus?)\b", urllib.parse.urlparse(src).path, re.I)
                    ):
                        flag("D6", "D6_POSSIBLE_CHAIN_OTHER_PROPERTY", "warning", f"Source path/title lacks hotel name/city: title={src_res['title'][:70]!r} url={src[:120]}")

        lc = h["last_checked"]
        if not lc:
            flag("D6", "D6_MISSING_LAST_CHECKED", "warning", "Missing checked date")
        else:
            try:
                if (ref_date - datetime.date.fromisoformat(lc[:10])).days > 365:
                    flag("D6", "D6_STALE_LAST_CHECKED", "warning", f"Stale checked date: {lc}")
            except ValueError:
                flag("D6", "D6_BAD_LAST_CHECKED", "warning", f"Unparseable checked date: {lc!r}")

        # D7: GF Statement, CC contradiction, traps, dedicated_gf_kitchen, D10 CJK quote leak & copy
        q_rend = h["quote_rendered"]
        q_orig = h["quote_orig"]
        ev_text = " ".join(x for x in (quote, q_rend) if x).strip()
        if not ev_text and not h["assoc_links"] and h["badge"] in ("certified", "official", "association"):
            flag("D7", "D7_EMPTY_EVIDENCE", "error", f"Empty evidence text for badge={h['badge']}")

        for rcode, pat in list(REVERSE_MEANING_PATTERNS) + EXTRA_REVERSE_RE:
            m = pat.search(ev_text)
            if m:
                sev = "error" if rcode in ("en_not_gf", "en_not_suitable_celiac", "en_cannot_serve_celiac", "en_not_gf_kitchen", "es_no_garantiza") else "warning"
                flag("D7", "D7_REVERSE_MEANING", sev, f"{rcode}: {m.group(0)!r} in {ev_text[:130]!r}")
                break

        if CC_WARN_PHRASES_RE.search(ev_text):
            if h["cc"] == "precautions_stated":
                flag("D7", "D7_CC_PRECAUTIONS_CONTRADICTION", "error", f"Cross-contamination warning in quote conflicts with cc=precautions_stated: {ev_text[:130]!r}")
            elif h["cc"] == "not_mentioned":
                flag("D7", "D7_CC_SHOULD_BE_WARNING", "warning", f"Warning phrasing in quote while cc=not_mentioned: {ev_text[:130]!r}")

        if BEER_ONLY_RE.search(ev_text) and not FOOD_WORDS_RE.search(ev_text):
            flag("D7", "D7_BEER_ONLY_TRAP", "error", f"Mentions GF beer without food: {ev_text[:130]!r}")
        if NEARBY_PLACE_RE.search(ev_text) and not re.search(r"\b(?:our\s+restaurant|hotel['’]?s\s+restaurant|on[-\s]?site|we\s+serve|our\s+breakfast)\b", ev_text, re.I):
            flag("D7", "D7_NEARBY_RESTAURANT_TRAP", "error", f"Quote may describe nearby restaurants, not the hotel: {ev_text[:130]!r}")
        if COSMETIC_GF_RE.search(ev_text) and not FOOD_WORDS_RE.search(ev_text):
            flag("D7", "D7_COSMETIC_OR_PET_TRAP", "error", f"Cosmetic/pet GF instead of guest food: {ev_text[:130]!r}")
        if quote and quote.rstrip().endswith("?") and len(quote) < 160:
            flag("D7", "D7_UNANSWERED_FAQ_TRAP", "error", f"Quote ends with question mark (unanswered FAQ?): {quote[:130]!r}")
        if "Dedicated GF kitchen" in h["amenities"] and not DEDICATED_EVIDENCE_RE.search(ev_text) and h["badge"] != "certified":
            flag("D7", "D7_DEDICATED_KITCHEN_UNVERIFIED", "warning", f"Dedicated GF kitchen chip without separate-kitchen phrase in quote: {ev_text[:120]!r}")
        if BOILERPLATE_RE.search(ev_text):
            flag("D7", "D7_BOILERPLATE_COPY", "error", f"Template/boilerplate text in quote: {ev_text[:120]!r}")
        if ev_text and (MOJIBAKE_RE.search(ev_text + h["name"] + city) or RAW_HTML_TAG_RE.search(ev_text) or RAW_HTML_ENT_RE.search(ev_text)):
            flag("D10", "D10_MOJIBAKE_OR_RAW_HTML", "error", f"Mojibake/HTML tag in page copy: {ev_text[:100]!r}")
        if q_rend and len(q_rend) < 12:
            flag("D7", "D7_TINY_QUOTE", "warning", f"Quote shorter than 12 chars: {q_rend!r}")

        # D10: CJK quote leakage on non-CJK countries & stray coeliac in generated UI
        if cc and cc not in CJK_COUNTRIES and _RE_CJK_KANA_HANGUL.search(f"{q_rend} {q_orig}"):
            flag("D10", "D10_NON_CJK_COUNTRY_CJK_QUOTE", "error", f"CJK/Kana/Hangul characters inside quote for non-CJK country {cc}: {q_rend[:80]!r}")
        for fa in h["faq_answers"]:
            scrub = COELIAC_ORG_RE.sub("", fa)
            if STRAY_COELIAC_RE.search(scrub):
                # FAQ answer templates are our UI text, must use American 'celiac' on /
                flag("D10", "D10_UI_COELIAC_SPELLING", "warning", f"Stray UK 'coeliac' in EN FAQ copy: {fa[:100]!r}")
                break

        # D8: Gallery images live audit (skip city cover fallback; aggregate verifies city covers once)
        img_results: list[dict[str, Any]] = []
        if h["has_own_imgs"] and h["gallery_urls"]:
            seen_u = set()
            for idx, iu in enumerate(h["gallery_urls"][:5]):
                iu_abs = f"{base}{iu}" if iu.startswith("/") else iu
                if iu in seen_u:
                    flag("D8", "D8_DUPLICATE_IMG_IN_HOTEL", "error", f"Duplicate image in gallery: {iu}")
                seen_u.add(iu)
                if SOCIAL_EXPIRING_CDN_RE.search(iu):
                    flag("D8", "D8_EXPIRING_SOCIAL_CDN", "error", f"Expiring social CDN image: {iu}")
                if iu.startswith("http://"):
                    flag("D8", "D8_INSECURE_HTTP_IMG", "warning", f"Insecure http:// image (not proxied?): {iu}")
                bad_m = BAD_IMG_RE.search(iu)
                if bad_m and not ("casino" in name.lower() and "casino" in bad_m.group(0).lower()):
                    flag("D8", "D8_BAD_IMG_PATTERN", "error", f"Bad image URL pattern {bad_m.group(0)!r}: {iu}")
                im = cached_img_fetch(iu_abs)
                im["idx"] = idx
                im["orig_url"] = iu
                img_results.append(im)
                if im["err"] or im["status"] != 200:
                    sev = "warning" if im["status"] in (403, 429) else "error"
                    flag("D8", f"D8_IMAGE_{im['err'] or im['status']}", sev, f"Gallery image failed ({im['status']} {im['err']}): {iu_abs}")
                else:
                    if im["width"] < 300 or im["height"] < 200:
                        flag("D8", "D8_IMAGE_TOO_SMALL", "error", f"Tiny gallery image {im['width']}x{im['height']}: {iu}")
                    elif im["height"] > 0 and (im["width"] / im["height"] > 4.5 or im["width"] / im["height"] < 0.22):
                        flag("D8", "D8_IMAGE_EXTREME_ASPECT", "warning", f"Extreme aspect {im['width']}x{im['height']}: {iu}")
                    if im["logo_like"]:
                        flag("D8", "D8_LOGO_LIKE_IMAGE", "warning", f"Logo/graphic-like gallery image (wb={im['white_border']}, col={im['qcolors']}): {iu}")
        else:
            flag("D8", "D8_NO_OWN_PHOTOS", "info", "Hotel has no own photos (city fallback or empty)")

        return {
            "slug": slug,
            "http_status": 200,
            "name": name,
            "city": city,
            "city_loc": h["city_loc"],
            "city_slug": h["city_slug"],
            "country_code": cc,
            "kslug": h["kslug"],
            "address": h["address"],
            "lat": h["lat"],
            "lon": h["lon"],
            "badge": h["badge"],
            "cc": h["cc"],
            "amenities": h["amenities"],
            "website": web,
            "web_dom": web_dom,
            "http_upgradeable": http_upgradeable,
            "website_klass": site_res.get("klass", ""),
            "website_status": site_res.get("status", 0),
            "source_url": src,
            "source_ownership": src_ownership,
            "source_klass": src_res.get("klass", ""),
            "source_status": src_res.get("status", 0),
            "last_checked": lc,
            "quote": quote,
            "quote_rendered": q_rend,
            "quote_lang": h["quote_lang"],
            "city_cover_url": h["gallery_urls"][0] if (not h["has_own_imgs"] and h["gallery_urls"]) else "",
            "city_photo_credit": h["city_photo_credit"],
            "has_own_imgs": h["has_own_imgs"],
            "images": [
                {
                    "idx": x["idx"],
                    "url": x["orig_url"],
                    "status": x["status"],
                    "w": x["width"],
                    "h": x["height"],
                    "sha256": x["sha256"],
                    "dhash": x["dhash"],
                    "logo_like": x["logo_like"],
                    "wb": x["white_border"],
                    "err": x["err"],
                }
                for x in img_results
            ],
            "ota": ota_audit,
            "flags": flags,
        }

    t0 = time.time()
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    op = gzip.open if args.out.endswith(".gz") else open
    done = 0
    with op(args.out, "wt", encoding="utf-8") as fout:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            for row in ex.map(audit_one, shard_slugs):
                fout.write(json.dumps(row, ensure_ascii=False) + "\n")
                done += 1
                if done % 100 == 0 or done == len(shard_slugs):
                    print(f"[shard {args.shard_idx}] {done}/{len(shard_slugs)} ({time.time() - t0:.1f}s)", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Live Comprehensive Audit Collector")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("snapshot")
    ps.add_argument("--base-url", default=DEFAULT_BASE)
    ps.add_argument("--out-dir", required=True)
    ps.add_argument("--shards", type=int, default=16)
    ps.add_argument("--geonames-dir", default="")
    ps.add_argument("--held-slugs", default="")

    pw = sub.add_parser("shard")
    pw.add_argument("--base-url", default=DEFAULT_BASE)
    pw.add_argument("--manifest", required=True)
    pw.add_argument("--shard-idx", type=int, required=True)
    pw.add_argument("--num-shards", type=int, default=16)
    pw.add_argument("--out", required=True)
    pw.add_argument("--limit", type=int, default=0)
    pw.add_argument("--workers", type=int, default=12)
    pw.add_argument("--max-stay22", type=int, default=250)

    args = p.parse_args()
    if args.cmd == "snapshot":
        cmd_snapshot(args)
    else:
        cmd_shard(args)


if __name__ == "__main__":
    main()
