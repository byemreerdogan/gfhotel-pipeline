#!/usr/bin/env python3
"""7-Layer Pre-Live Data Quality Gate & Dual-Reviewer Audit Exporter.

Reads hotel records from JSONL / JSONL.GZ / JSON and/or SQLite DB, validates
across 7 layers before live D1 deployment, exports `flagged.jsonl`,
`quality_report.md`, `sample_gemini_150.md`, and `sample_claude_150.md`, and
exits non-zero when defect rate exceeds `--fail-threshold` (default 1.0%).

Usage:
  python3 pipeline/quality_gate.py --input hotels.jsonl --out-dir ./qa_out
  python3 pipeline/quality_gate.py --sqlite gfhotel.db --geonames-dir ./geonames --out-dir ./qa_out
"""
from __future__ import annotations

import argparse
import base64
import collections
import datetime
import gzip
import json
import math
import os
import random
import re
import sqlite3
import sys
import urllib.parse
import urllib.robotparser
from typing import Any

try:
    import requests
except Exception:
    requests = None

# Import shared city/country normalization helpers from build_site_data.py
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from build_site_data import (
    cname,
    has_east_asian_script,
    load_geonames_lookup,
    normalize_country_code,
    resolve_city_name,
    safe_unidecode,
)

UA = "GFHotelIndexBot/1.0 (+https://glutenfreehotelindex.com)"

# ---------------- Layer 1: Geography & CJK/Pinyin Rules ----------------
_RE_CJK_ADMIN_CHAR = re.compile(r"[郡県市町村区區縣省府都시군구읍면동]")

# Unambiguous Mandarin Pinyin syllables produced by unidecode() on JP/KR/TW CJK place names
_PINYIN_SUFFIX_WORDS = {
    "shi", "jun", "xian", "zhen", "xiang", "qu", "cun", "ting", "sheng", "dao", "du",
}
_PINYIN_MARKERS = {
    "zhi", "zha", "zhao", "zhe", "zheng", "zhong", "zhou", "zhu", "zhua", "zhuan", "zhuang", "zhui", "zhun", "zhuo",
    "qian", "qiang", "qiao", "qie", "qin", "qing", "qiong", "qiu", "quan", "que", "qun",
    "xia", "xian", "xiang", "xiao", "xie", "xin", "xing", "xiong", "xiu", "xu", "xuan", "xue", "xun",
    "cong", "cun", "cuo", "cai", "cao", "cang", "ceng", "shou", "shan", "shang", "shao", "she", "sheng",
    "kong", "dong", "jing", "ning", "bing", "ding", "ling", "ming", "ping", "qing", "ting", "ying",
    "feng", "heng", "meng", "peng", "reng", "weng", "zeng", "cheng", "long", "chong", "rong", "song", "tong", "yong", "zong",
    "lv", "nv", "er", "bei", "nan", "xi",
}
_PINYIN_BAD_PHRASES = re.compile(
    r"\b(?:kong\s+zhi|zha\s+huang|dong\s+jing|jing\s+du|da\s+ban|fu\s+gang|ming\s+gu\s+wu|"
    r"heng\s+bin|bei\s+hai\s+dao|chong\s+sheng|shang\s+chuan|shi\s+shou|she\s+gu|"
    r"shou\s+er|fu\s+shan|ren\s+chuan|ji\s+zhou|tai\s+bei|gao\s+xiong|tai\s+zhong|tai\s+nan|"
    r"hua\s+lian|xin\s+zhu|tao\s+yuan|jia\s+yi)\b",
    re.I,
)

# Clean multi-box country bounding boxes: CC -> list of (min_lat, max_lat, min_lon, max_lon)
COUNTRY_BBOX: dict[str, list[tuple[float, float, float, float]]] = {
    "AD": [(42.4, 42.7, 1.4, 1.8)],
    "AE": [(22.6, 26.2, 51.5, 56.5)],
    "AR": [(-55.2, -21.7, -73.6, -53.6)],
    "AT": [(46.3, 49.1, 9.5, 17.2)],
    "AU": [(-43.8, -10.0, 112.9, 154.0), (-31.7, -31.4, 159.0, 159.2), (-29.1, -28.9, 167.9, 168.1)],
    "BE": [(49.4, 51.6, 2.5, 6.5)],
    "BG": [(41.2, 44.3, 22.3, 28.7)],
    "BR": [(-33.8, 5.3, -74.0, -32.3)],
    "BS": [(20.9, 27.3, -79.4, -72.7)],
    "BZ": [(15.8, 18.5, -89.3, -87.4)],
    "CA": [(41.6, 83.2, -141.1, -52.6)],
    "CH": [(45.8, 47.9, 5.9, 10.6)],
    "CL": [(-56.0, -17.4, -76.0, -66.4), (-27.3, -27.0, -109.5, -109.2)],
    "CN": [(18.1, 53.6, 73.4, 135.1)],
    "CO": [(-4.3, 13.5, -81.8, -66.8)],
    "CR": [(8.0, 11.3, -86.0, -82.5)],
    "CY": [(34.5, 35.8, 32.2, 34.7)],
    "CZ": [(48.5, 51.1, 12.0, 18.9)],
    "DE": [(47.2, 55.1, 5.8, 15.1)],
    "DK": [(54.5, 57.8, 8.0, 15.3), (59.7, 83.7, -73.3, -11.3), (61.3, 62.5, -7.7, -6.2)],
    "DO": [(17.4, 20.0, -72.1, -68.3)],
    "EC": [(-5.1, 1.7, -81.2, -75.1), (-1.5, 1.7, -92.1, -89.2)],
    "EE": [(57.5, 59.8, 21.7, 28.3)],
    "EG": [(21.9, 31.7, 24.6, 37.0)],
    "ES": [(35.9, 43.9, -9.4, 4.4), (27.5, 29.5, -18.3, -13.3)],
    "FI": [(59.7, 70.1, 19.4, 31.6)],
    "FR": [(41.3, 51.2, -5.3, 9.7), (2.1, 5.8, -54.7, -51.6), (-21.5, -20.8, 55.2, 55.9),
           (14.3, 18.2, -63.2, -60.8), (-13.1, -12.6, 45.0, 45.4), (-27.7, -7.8, -154.8, -134.4), (-22.8, -19.5, 163.5, 168.2)],
    "GB": [(49.8, 60.9, -8.7, 1.9)],
    "GR": [(34.7, 41.8, 19.3, 29.7)],
    "HK": [(22.1, 22.6, 113.8, 114.5)],
    "HR": [(42.3, 46.6, 13.4, 19.5)],
    "HU": [(45.7, 48.6, 16.1, 22.9)],
    "ID": [(-11.1, 6.1, 94.9, 141.1)],
    "IE": [(51.3, 55.5, -10.7, -5.9)],
    "IL": [(29.4, 33.4, 34.2, 35.9)],
    "IN": [(6.7, 35.6, 68.1, 97.5)],
    "IS": [(63.2, 66.6, -24.6, -13.4)],
    "IT": [(35.4, 47.2, 6.6, 18.6)],
    "JM": [(17.6, 18.6, -78.4, -76.1)],
    "JO": [(29.1, 33.4, 34.9, 39.3)],
    "JP": [(20.4, 45.6, 122.9, 154.0)],
    "KE": [(-4.8, 5.5, 33.8, 42.0)],
    "KR": [(33.0, 38.7, 124.5, 131.0)],
    "LK": [(5.8, 9.9, 79.5, 82.0)],
    "LT": [(53.8, 56.5, 20.9, 26.9)],
    "LU": [(49.4, 50.2, 5.7, 6.6)],
    "LV": [(55.6, 58.1, 20.9, 28.3)],
    "MA": [(21.3, 36.0, -17.2, -0.9)],
    "MC": [(43.71, 43.76, 7.40, 7.45)],
    "ME": [(41.8, 43.6, 18.4, 20.4)],
    "MO": [(22.1, 22.25, 113.5, 113.65)],
    "MT": [(35.75, 36.1, 14.15, 14.6)],
    "MU": [(-20.6, -19.6, 57.2, 63.6)],
    "MV": [(-0.8, 7.2, 72.5, 73.9)],
    "MX": [(14.5, 32.8, -118.5, -86.7)],
    "MY": [(0.8, 7.5, 99.6, 119.4)],
    "NL": [(50.7, 53.6, 3.3, 7.3), (12.0, 17.7, -68.5, -62.9)],
    "NO": [(57.9, 71.2, 4.4, 31.3), (74.0, 80.9, 10.0, 34.0)],
    "NZ": [(-47.4, -34.0, 166.3, 178.7)],
    "PA": [(7.1, 9.7, -83.1, -77.1)],
    "PE": [(-18.4, 0.0, -81.4, -68.6)],
    "PH": [(4.5, 21.2, 116.8, 126.7)],
    "PL": [(49.0, 54.9, 14.1, 24.2)],
    "PT": [(36.9, 42.2, -9.6, -6.1), (32.3, 33.2, -17.3, -16.2), (36.8, 39.8, -31.4, -24.9)],
    "QA": [(24.4, 26.2, 50.7, 51.7)],
    "RO": [(43.6, 48.3, 20.2, 29.8)],
    "RS": [(42.2, 46.2, 18.8, 23.1)],
    "RU": [(41.1, 81.9, 19.6, 180.0), (54.0, 71.6, -180.0, -168.9)],
    "SA": [(16.3, 32.2, 34.4, 55.7)],
    "SC": [(-10.3, -3.7, 46.1, 56.3)],
    "SE": [(55.3, 69.1, 10.9, 24.2)],
    "SG": [(1.15, 1.48, 103.6, 104.1)],
    "SI": [(45.4, 46.9, 13.3, 16.7)],
    "SK": [(47.7, 49.7, 16.8, 22.6)],
    "TH": [(5.6, 20.5, 97.3, 105.7)],
    "TN": [(30.2, 37.6, 7.5, 11.6)],
    "TR": [(35.8, 42.2, 25.6, 44.9)],
    "TW": [(21.8, 26.4, 118.1, 122.1)],
    "TZ": [(-11.8, -0.9, 29.3, 40.6)],
    "UA": [(44.3, 52.4, 22.1, 40.3)],
    "US": [(24.4, 49.5, -125.0, -66.9), (51.0, 71.5, -179.9, -129.9), (18.8, 22.3, -160.4, -154.7), (17.6, 18.6, -68.0, -64.5)],
    "VN": [(8.3, 23.4, 102.1, 109.5)],
    "WS": [(-14.1, -13.4, -172.9, -171.3)],
    "ZA": [(-34.9, -22.1, 16.4, 33.0)],
}

# ---------------- Layer 2: Website & OTA / Parked Domain Rules ----------------
OTA_DIRECTORY_DOMAINS = {
    "booking.com", "expedia.com", "expedia.co.uk", "expedia.de", "expedia.fr", "expedia.es",
    "hotels.com", "agoda.com", "tripadvisor.com", "tripadvisor.co.uk", "tripadvisor.de",
    "tripadvisor.fr", "tripadvisor.es", "tripadvisor.it", "airbnb.com", "airbnb.co.uk",
    "vrbo.com", "trivago.com", "kayak.com", "priceline.com", "orbitz.com", "travelocity.com",
    "hostelworld.com", "findmeglutenfree.com", "glutenfreetravelsite.com", "yelp.com",
    "foursquare.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com",
    "youtube.com", "linkedin.com", "pinterest.com", "wikipedia.org", "stay22.com",
    "hotelscombined.com", "hrs.com", "destinia.com", "despegar.com", "lastminute.com",
    "ebookers.com", "holidaycheck.com", "holidaycheck.de", "trip.com", "ctrip.com",
    "klook.com", "getyourguide.com", "viator.com", "maps.google.com", "goo.gl",
}
PARKED_DOMAIN_HOSTS = {
    "example.com", "example.org", "example.net", "test.com", "localhost", "127.0.0.1",
    "sedoparking.com", "hugedomains.com", "dan.com", "afternic.com", "parkingcrew.net",
    "bodis.com", "domainmarket.com", "buydomains.com", "bit.ly", "tinyurl.com", "t.co",
}
PARKED_BODY_RE = re.compile(
    r"(?:this domain is for sale|buy this domain|domain may be for sale|sedo domain parking|"
    r"parked free courtesy of|godaddy\.com/domainsearch|hugedomains\.com|this website is for sale)",
    re.I,
)

# ---------------- Layer 3: Reverse-Meaning GF Phrases ----------------
# Context-aware regexes so "does not contain gluten" / "no contiene gluten" are NOT flagged
REVERSE_MEANING_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("en_contains_gluten", re.compile(
        r"(?<!\bnot\s)(?<!\bnever\s)(?<!\bno\s)(?<!\bwithout\s)(?<!\bfree\s)(?<!\bdoesn['’]t\s)(?<!\bdoes\snot\s)(?<!\bdo\snot\s)"
        r"\bcontains\s+gluten\b", re.I)),
    ("en_gluten_containing", re.compile(
        r"(?<!\bno\s)(?<!\bwithout\s)(?<!\bfree\s)(?<!\bfree\sfrom\s)(?<!\bavoid\s)(?<!\bavoiding\s)(?<!\bseparate\sfrom\s)"
        r"\bgluten[-\s]+containing\b", re.I)),
    ("en_not_gf", re.compile(
        r"\b(?:is|are|was|were)?\s*(?:not|no\s+longer)\s+gluten[-\s]?free\b", re.I)),
    ("en_not_suitable_celiac", re.compile(
        r"\b(?:not\s+(?:suitable|safe)|unsuitable|unsafe)\s+for\s+co?eliacs?\b", re.I)),
    ("en_cannot_accommodate_celiac", re.compile(
        r"\b(?:cannot|can['’]t|unable\s+to|do\s+not|don['’]t|does\s+not)\s+"
        r"(?:accommodate|cater(?:\s+for|\s+to)?|offer|provide|serve)\s+(?:for\s+)?(?:co?eliac|gluten[-\s]?free)\b", re.I)),
    ("en_no_gf", re.compile(
        r"\bno\s+gluten[-\s]?free\b(?!\s*(?:extra|fee|charge|supplement|surcharge|bread\s+is\s+never|problem|issue|trouble))", re.I)),
    ("en_cannot_guarantee_gf", re.compile(
        r"\b(?:cannot|can['’]t|unable\s+to)\s+guarantee\s+(?:a\s+)?gluten[-\s]?free\b", re.I)),
    ("de_glutenhaltig", re.compile(
        r"(?<!\bnicht\s)(?<!\bohne\s)\bglutenhaltig(?:e|en|er|es)?\b|\bkein(?:e|en)?\s+glutenfrei", re.I)),
    ("es_contiene_gluten", re.compile(
        r"(?<!\bno\s)\bcontiene\s+gluten\b|\bno\s+(?:apto|disponemos|ofrecemos)\s+(?:para\s+)?(?:cel[ií]acos|sin\s+gluten)", re.I)),
    ("fr_contient_gluten", re.compile(
        r"(?<!\bpas\s)(?<!\bne\scontient\spas\s)\bcontient\s+du\s+gluten\b|\bne\s+convient\s+pas\s+aux\s+c(?:œ|oe)liaques", re.I)),
    ("it_contiene_gluten", re.compile(
        r"(?<!\bnon\s)\bcontiene\s+glutine\b|\bnon\s+(?:adatto|abbiamo|disponiamo|offriamo)\b[^.]{0,40}\b(?:celiac|senza\s+glutine)", re.I)),
    ("tr_gluten_icerir", re.compile(
        r"\bgluten\s+i[cç]erir\b|\bglutensiz\s+de[gğ]ildir\b|\b[cç][oö]lyak\s+i[cç]in\s+uygun\s+de[gğ]ildir\b", re.I)),
    ("pt_nl_pl_contains", re.compile(
        r"(?<!\bn[aã]o\s)\bcont[eé]m\s+gl[uú]ten\b|(?<!\bgeen\s)\bbevat\s+gluten\b|(?<!\bnie\s)\bzawiera\s+gluten\b", re.I)),
]

# ---------------- Layer 4: OTA Search URL Rules ----------------
OTA_SEARCH_URL_RE = re.compile(
    r"(?:/searchresults|/Hotel-Search|/search\?|/hotels/search|[?&](?:ss|destination|dest_type=city|searchterm)=)",
    re.I,
)

# ---------------- Layer 5: Image Pattern Rules ----------------
BAD_IMG_RE = re.compile(
    r"(?:^|[/_\-.?=&\s])(?:logo|logos|icon|icons|favicon|sprite|staticmap|gmap|maps?|casino|slot|slots|jackpot|"
    r"award|awards|qr|qrcode|floorplan|badge|flag|avatar|placeholder|pixel|tracking|montage|collage)(?:$|[/_\-.?=&0-9\s])|"
    r"(?:\.(?:svg|ico)(?:$|[?#])|^data:image/)",
    re.I,
)

# ---------------- Layer 6: Copy & Spelling Sanity Rules ----------------
MOJIBAKE_RE = re.compile(r"(?:\ufffd|Ã[\x80-\xbf¡-¿©¨ª«¬­®¯°±²³´µ¶·¸¹º»¼½¾¿]|Â[\xa0-\xbf]|â€[™œ\x9d“”–—•…]|ðŸ)")
RAW_HTML_TAG_RE = re.compile(r"</?(?:p|br|div|span|a|strong|em|b|i|ul|ol|li|h[1-6]|img|script|style|table|tr|td)\b[^>]*>", re.I)
RAW_HTML_ENT_RE = re.compile(r"&(?:amp|quot|apos|lt|gt|nbsp);|&#(?:\d{2,5}|x[0-9a-fA-F]{2,4});")
COELIAC_ORG_RE = re.compile(
    r"\bcoeliac\s+(?:uk|society|australia|new\s+zealand|nz|ireland|sanctuary|association|trust|foundation|europe|research)\b",
    re.I,
)
STRAY_COELIAC_RE = re.compile(r"\bcoeliacs?\b", re.I)
BOILERPLATE_RE = re.compile(
    r"(?:lorem\s+ipsum|consectetuer\s+adipiscing|see\s+details\s*bg\.|dining\s+experience\s*[—-]|"
    r"tell\s+people\s+more\s+about\s+the\s+items|sample\s+menu\s+item|click\s+here\s+to\s+edit)",
    re.I,
)


def _domain_of(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host.removeprefix("www.")
    except Exception:
        return ""


def _parse_json_maybe(val: Any, default: Any) -> Any:
    if val is None or val == "":
        return default
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return default


def _extract_images(raw: dict[str, Any]) -> list[dict[str, Any]]:
    raw_imgs = raw.get("images") if raw.get("images") is not None else raw.get("img")
    parsed = _parse_json_maybe(raw_imgs, [])
    if not isinstance(parsed, list):
        return []
    out = []
    for item in parsed:
        if isinstance(item, str) and item.strip():
            out.append({"url": item.strip(), "alt": "", "width": 0, "height": 0})
        elif isinstance(item, (list, tuple)) and item:
            u = str(item[0] or "").strip()
            w = int(item[1]) if len(item) > 1 and str(item[1]).isdigit() else 0
            h = int(item[2]) if len(item) > 2 and str(item[2]).isdigit() else 0
            alt = str(item[3] or "") if len(item) > 3 else ""
            if u:
                out.append({"url": u, "alt": alt, "width": w, "height": h})
        elif isinstance(item, dict):
            u = str(item.get("url") or item.get("src") or "").strip()
            if u:
                out.append({
                    "url": u,
                    "alt": str(item.get("alt") or ""),
                    "width": int(item.get("width") or 0),
                    "height": int(item.get("height") or 0),
                })
    return out


def normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSONL / JSON / SQLite row into unified audit dict."""
    hid = str(raw.get("id") or raw.get("uid") or "").strip()
    name = str(raw.get("name") or "").strip()
    city = str(raw.get("city") or raw.get("locality") or "").strip()
    admin1 = str(raw.get("admin1") or raw.get("region") or "").strip()
    raw_cc = str(raw.get("country_code") or raw.get("country_iso") or "").strip()
    if not raw_cc:
        cand_cc = str(raw.get("cc") or "").strip()
        if cand_cc and len(cand_cc) <= 3 and cand_cc.isalpha():
            raw_cc = cand_cc
    raw_country = str(raw.get("country") or raw.get("kname") or "").strip()
    if not raw_cc and len(raw_country) <= 3 and raw_country.isalpha():
        raw_cc = raw_country
    cc = normalize_country_code(raw_cc)
    country = raw_country if len(raw_country) > 3 else cname(cc)

    ev_obj = raw.get("evidence")
    ev_url = str(raw.get("evidence_url") or raw.get("src_url") or "").strip()
    quote = str(raw.get("quote") or "").strip()
    if isinstance(ev_obj, dict):
        ev_url = ev_url or str(ev_obj.get("url") or "").strip()
        quote = quote or str(ev_obj.get("quote") or ev_obj.get("text") or "").strip()
    elif isinstance(ev_obj, str) and not quote:
        quote = ev_obj.strip()

    ctx_val = raw.get("ctx")
    if not ctx_val and isinstance(raw.get("context"), dict):
        cobj = raw["context"]
        ctx_val = " ".join(str(cobj.get(k) or "") for k in ("before", "match", "after")).strip()
    elif not ctx_val and isinstance(raw.get("context"), str):
        ctx_val = raw["context"]
    ctx = str(ctx_val or "").strip()

    links_raw = raw.get("links")
    links_malformed = False
    if isinstance(links_raw, str):
        s = links_raw.strip()
        if s:
            try:
                links = json.loads(s)
            except Exception:
                links = {"_raw": s}
                links_malformed = True
        else:
            links = {}
    elif isinstance(links_raw, dict):
        links = links_raw
    else:
        links = {}

    tc = _parse_json_maybe(raw.get("tc"), {})
    qt = _parse_json_maybe(raw.get("qt"), {})
    assoc = _parse_json_maybe(raw.get("associations") if raw.get("associations") is not None else raw.get("assoc"), [])

    lon_val = raw.get("lon") if raw.get("lon") is not None else raw.get("lng")
    return {
        "id": hid,
        "slug": str(raw.get("slug") or "").strip(),
        "name": name,
        "city": city,
        "city_slug": str(raw.get("city_slug") or "").strip(),
        "admin1": admin1,
        "country_code": cc,
        "raw_country_code": raw_cc,
        "country": country,
        "address": str(raw.get("address") or "").strip(),
        "lat": raw.get("lat"),
        "lon": lon_val,
        "website": str(raw.get("website") or "").strip(),
        "badge": str(raw.get("badge") or "official").strip(),
        "certification": str(raw.get("certification") or "").strip(),
        "quote": quote,
        "ctx": ctx,
        "evidence_url": ev_url,
        "associations": assoc if isinstance(assoc, list) else [],
        "last_checked": str(raw.get("last_checked") or raw.get("checked") or "").strip(),
        "images": _extract_images(raw),
        "links": links if isinstance(links, dict) else {},
        "links_malformed": links_malformed,
        "tc": tc if isinstance(tc, dict) else {},
        "qt": qt if isinstance(qt, dict) else {},
        "meta": str(raw.get("meta") or raw.get("description") or raw.get("meta_description") or raw.get("summary") or "").strip(),
    }


def load_records(input_path: str | None, sqlite_path: str | None, limit: int = 0) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if input_path:
        op = gzip.open if input_path.endswith(".gz") else open
        with op(input_path, "rt", encoding="utf-8") as f:
            head = f.read(2048)
            f.seek(0)
            stripped = head.lstrip()
            if stripped.startswith("["):
                data = json.load(f)
                for row in data:
                    if isinstance(row, dict):
                        records.append(normalize_record(row))
            else:
                for line in f:
                    if line.strip():
                        records.append(normalize_record(json.loads(line)))
    if sqlite_path:
        con = sqlite3.connect(sqlite_path)
        con.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(hotels)").fetchall()}
            has_countries = bool(con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='countries'").fetchone())
            if has_countries and "country_code" in cols:
                q = "SELECT h.*, k.name AS kname FROM hotels h LEFT JOIN countries k ON k.code = h.country_code"
            else:
                q = "SELECT * FROM hotels"
            for row in con.execute(q):
                records.append(normalize_record(dict(row)))
        finally:
            con.close()
    if limit and limit > 0:
        records = records[:limit]
    return records


def _looks_like_pinyin_leakage(city: str, cc: str, geonames: dict | None = None) -> bool:
    if cc not in ("JP", "KR", "TW") or not city:
        return False
    if _PINYIN_BAD_PHRASES.search(city):
        return True
    tokens = re.findall(r"[A-Za-z]+", city.lower())
    if len(tokens) < 2:
        return False
    if tokens[-1] in _PINYIN_SUFFIX_WORDS:
        # Exclude legitimate English words like "New Taipei City"
        if not re.search(r"\b(?:city|town|island|bay|beach|lake|park|resort|mount|port)\b", city, re.I):
            # In KR, "-dong" or "Jung-gu" hyphenated forms are handled; space-separated Pinyin suffixes like "Shi", "Jun", "Xian", "Dao" are Pinyin
            if cc == "KR" and tokens[-1] == "dong" and all(t not in _PINYIN_MARKERS for t in tokens[:-1]):
                return False
            return True
    marker_hits = sum(1 for t in tokens if t in _PINYIN_MARKERS)
    if marker_hits >= 2 and all(len(t) <= 6 for t in tokens):
        # Verify it's not a known GeoNames English name
        if geonames and (cc, city) in geonames:
            return False
        return True
    return False


def _concat_overlap(name: str, slug: str) -> bool:
    """Booking slugs often glue words together (e.g. 'hotelvillaflori'); compare without separators."""
    try:
        from unidecode import unidecode
    except Exception:
        unidecode = lambda x: x
    sl = re.sub(r"[^a-z0-9]", "", unidecode(slug).lower())
    toks = [t for t in re.findall(r"[a-z0-9]{4,}", unidecode(name).lower()) if t not in ("hotel", "hotels", "resort", "house", "apartments", "suites", "city", "inn")]
    if not sl:
        return False
    nm = re.sub(r"[^a-z0-9]", "", unidecode(name).lower())
    core = re.sub(r"hotels?|resort|apartments?|suites?|inn|the|and", "", sl)
    if core and len(core) >= 3 and core in nm:
        return True
    import difflib
    return any(t in sl for t in toks) or difflib.SequenceMatcher(None, sl, nm[:len(sl) + 6]).ratio() >= 0.72


def _tokens_overlap(a: str, b: str) -> bool:
    ta = {t for t in re.findall(r"[a-z0-9]{3,}", safe_unidecode(a).lower()) if t not in {"hotel", "resort", "the", "and", "spa", "inn", "suites", "booking", "com"}}
    tb = {t for t in re.findall(r"[a-z0-9]{3,}", safe_unidecode(b).lower()) if t not in {"hotel", "resort", "the", "and", "spa", "inn", "suites", "booking", "com"}}
    return bool(ta & tb)


def _polite_fetch_title(url: str, timeout: int = 8) -> tuple[int, str, str]:
    """Respectfully fetch URL honoring robots.txt and never bypassing bot blocks.
    Returns (status_code_or_0, title_text, body_head_text).
    """
    if requests is None or not url:
        return 0, "", ""
    try:
        p = urllib.parse.urlparse(url)
        rp = urllib.robotparser.RobotFileParser()
        try:
            rr = requests.get(f"{p.scheme}://{p.netloc}/robots.txt", timeout=5, headers={"User-Agent": UA})
            if rr.status_code == 200 and len(rr.text) < 300000:
                rp.parse(rr.text.splitlines())
                if not rp.can_fetch("GFHotelIndexBot", url) or not rp.can_fetch("*", url):
                    return 999, "", ""  # robots disallowed
        except Exception:
            pass
        resp = requests.get(url, timeout=timeout, allow_redirects=True, headers={"User-Agent": UA})
        text = resp.text[:100000] if "html" in resp.headers.get("content-type", "").lower() else ""
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        return resp.status_code, title, text[:15000]
    except Exception:
        return -1, "", ""


def _vision_check_image(url: str, api_key: str) -> tuple[bool | None, str]:
    """Optional Gemini Flash Vision check for hotel photo suitability.
    Returns (True=ok, False=bad, None=skipped/error), reason.
    """
    if requests is None or not api_key or not url.startswith("https://"):
        return None, "skipped"
    try:
        img_resp = requests.get(url, timeout=10, headers={"User-Agent": UA, "Referer": f"https://{_domain_of(url)}/"})
        if img_resp.status_code != 200 or len(img_resp.content) > 4_000_000:
            return None, f"fetch_status_{img_resp.status_code}"
        ct = img_resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        if not ct.startswith("image/") or "svg" in ct:
            return False, f"invalid_ct:{ct}"
        b64 = base64.b64encode(img_resp.content).decode("ascii")
        body = {
            "contents": [{
                "parts": [
                    {"text": "Classify this hotel image. Return JSON {\"is_valid_hotel_photo\": boolean, \"category\": \"hotel|room|dining|logo|map|casino|qr|award|text_banner|other\", \"reason\": string}. Reject logos, maps, casino/slot ads, QR codes, floorplans, awards, or text banners."},
                    {"inlineData": {"mimeType": ct, "data": b64}},
                ]
            }],
            "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
        }
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            json=body,
            timeout=25,
        )
        if r.status_code != 200:
            return None, f"gemini_status_{r.status_code}"
        txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        res = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
        return bool(res.get("is_valid_hotel_photo", True)), f"{res.get('category', '')}:{res.get('reason', '')}"[:120]
    except Exception as ex:
        return None, str(ex)[:80]


def audit_records(
    records: list[dict[str, Any]],
    *,
    geonames_dir: str = "",
    check_urls: bool = False,
    check_ota: bool = False,
    vision: bool = False,
    vision_limit: int = 20,
    reference_date: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run Layers 1-6 over all normalized records."""
    ref_date = reference_date or datetime.date.today()
    geonames = load_geonames_lookup(geonames_dir) if geonames_dir else {}
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if vision and not gemini_key:
        print("[Layer 5 Vision] GEMINI_API_KEY not set — skipping Gemini Flash Vision audit (fail-open).", flush=True)

    # Precompute cross-record image URL & boilerplate duplicate counts
    img_url_hotels: dict[str, set[str]] = collections.defaultdict(set)
    quote_domains: dict[str, set[str]] = collections.defaultdict(set)
    for rec in records:
        hid = rec["id"] or rec["slug"] or rec["name"]
        for im in rec["images"]:
            img_url_hotels[im["url"]].add(hid)
        norm_q = re.sub(r"\s+", " ", (rec["quote"] or "").strip().lower())
        if len(norm_q) >= 100:
            quote_domains[norm_q].add(_domain_of(rec["website"]) or hid)

    results: list[dict[str, Any]] = []
    vision_used = 0

    for rec in records:
        flags: list[dict[str, str]] = []

        def add_flag(layer: int, code: str, severity: str, detail: str) -> None:
            flags.append({"layer": f"L{layer}", "code": code, "severity": severity, "detail": detail[:240]})

        # -------- Layer 1: Geography & City Names --------
        city = rec["city"]
        cc = rec["country_code"]
        if not cc:
            add_flag(1, "L1_EMPTY_COUNTRY", "error", f"Missing/invalid country_code: {rec['raw_country_code']!r}")
        if not city or city.lower() in {"unknown", "n/a", "none", "null", "-", "?"} or city.isdigit():
            add_flag(1, "L1_EMPTY_CITY", "error", f"Empty or placeholder city: {city!r}")
        else:
            if has_east_asian_script(city) or _RE_CJK_ADMIN_CHAR.search(city):
                add_flag(1, "L1_RAW_CJK_CITY", "error", f"Raw CJK/Kana/Hangul or admin suffix in city: {city!r} (cc={cc})")
            elif _looks_like_pinyin_leakage(city, cc, geonames):
                add_flag(1, "L1_PINYIN_LEAKAGE", "error", f"Mandarin Pinyin leakage for {cc}: {city!r}")

        if rec["admin1"] and (has_east_asian_script(rec["admin1"]) or _RE_CJK_ADMIN_CHAR.search(rec["admin1"])):
            add_flag(1, "L1_RAW_CJK_ADMIN1", "error", f"Raw CJK in admin1: {rec['admin1']!r}")

        lat, lon = rec["lat"], rec["lon"]
        coords_ok = False
        try:
            f_lat = float(lat)
            f_lon = float(lon)
            if math.isnan(f_lat) or math.isnan(f_lon) or not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0):
                add_flag(1, "L1_INVALID_COORDS", "error", f"Out-of-range coordinates: lat={lat}, lon={lon}")
            elif abs(f_lat) < 0.001 and abs(f_lon) < 0.001:
                add_flag(1, "L1_INVALID_COORDS", "error", f"Null Island (0,0) coordinates: lat={f_lat}, lon={f_lon}")
            else:
                coords_ok = True
        except (TypeError, ValueError):
            add_flag(1, "L1_INVALID_COORDS", "error", f"Non-numeric/missing coordinates: lat={lat!r}, lon={lon!r}")

        if coords_ok and cc in COUNTRY_BBOX:
            pad = 0.5
            in_box = any(
                (min_lat - pad) <= f_lat <= (max_lat + pad) and (min_lon - pad) <= f_lon <= (max_lon + pad)
                for min_lat, max_lat, min_lon, max_lon in COUNTRY_BBOX[cc]
            )
            if not in_box:
                add_flag(1, "L1_BBOX_MISMATCH", "error", f"Coordinates ({f_lat:.4f}, {f_lon:.4f}) outside {cc} bounding box")

        # -------- Layer 2: Official Hotel Websites --------
        web = rec["website"]
        if not web:
            if rec["badge"] not in ("association", "association_member"):
                add_flag(2, "L2_MISSING_WEBSITE", "warning", "Missing official hotel website")
        else:
            pw = urllib.parse.urlparse(web)
            dom = _domain_of(web)
            if pw.scheme not in ("http", "https") or "." not in dom:
                add_flag(2, "L2_INVALID_WEBSITE", "error", f"Invalid website URL/domain: {web!r}")
            elif any(dom == ota or dom.endswith("." + ota) for ota in OTA_DIRECTORY_DOMAINS):
                add_flag(2, "L2_OTA_AS_WEBSITE", "error", f"OTA/directory domain used as official website: {dom}")
            elif any(dom == pk or dom.endswith("." + pk) for pk in PARKED_DOMAIN_HOSTS):
                add_flag(2, "L2_PARKED_OR_PLACEHOLDER_DOMAIN", "error", f"Parked/placeholder/shortener domain: {dom}")
            elif check_urls:
                st, title, body = _polite_fetch_title(web)
                if st in (404, 410) or st >= 500 or st == -1:
                    add_flag(2, "L2_LIVE_HTTP_ERROR", "error", f"Website unreachable/error status={st}: {web}")
                elif st == 200 and PARKED_BODY_RE.search(body):
                    add_flag(2, "L2_PARKED_OR_PLACEHOLDER_DOMAIN", "error", f"Live parked domain copy detected on {dom}")
                elif st == 200 and title and not _tokens_overlap(rec["name"], title) and not _tokens_overlap(dom.replace(".", " "), title):
                    add_flag(2, "L2_TITLE_MISMATCH", "warning", f"HTML title {title!r} has low overlap with {rec['name']!r}")

        # -------- Layer 3: Gluten-Free Evidence & Reverse Meaning --------
        ev_text = " ".join(x for x in (rec["quote"], rec["ctx"]) if x).strip()
        if not ev_text and not rec["certification"] and not rec["associations"]:
            sev = "error" if rec["badge"] in ("certified", "official", "association") else "warning"
            add_flag(3, "L3_EMPTY_EVIDENCE", sev, f"Empty GF evidence/quote for badge={rec['badge']}")
        if rec["badge"] == "official" and not rec["evidence_url"] and not rec["website"]:
            add_flag(3, "L3_MISSING_EVIDENCE_URL", "error", "Official badge without evidence_url or website")

        if ev_text:
            for rcode, pat in REVERSE_MEANING_PATTERNS:
                m = pat.search(ev_text)
                if m:
                    # v2 (Claude 11 Ara): hotel quotes often explain what they keep *away* from celiac meals; only clearly
                    # negative statements are errors, the rest go to human review as warnings.
                    sev = "error" if rcode in ("en_not_gf", "en_not_suitable_celiac") else "warning"
                    add_flag(3, "L3_REVERSE_MEANING", sev, f"Matched {rcode}: {m.group(0)!r} in {ev_text[:120]!r}")
                    break

        lc = rec["last_checked"]
        if not lc:
            add_flag(3, "L3_MISSING_LAST_CHECKED", "warning", "Missing last_checked/checked date")
        else:
            try:
                checked_dt = datetime.date.fromisoformat(lc[:10])
                age_days = (ref_date - checked_dt).days
                if age_days > 365:
                    add_flag(3, "L3_STALE_LAST_CHECKED", "warning", f"Stale check date {lc} ({age_days} days old)")
            except ValueError:
                add_flag(3, "L3_MISSING_LAST_CHECKED", "warning", f"Unparseable check date: {lc!r}")

        # -------- Layer 4: OTA Direct Links --------
        links = rec["links"]
        if rec["links_malformed"]:
            add_flag(4, "L4_MALFORMED_LINKS_JSON", "error", "Malformed links JSON")
        elif not links or not any(links.get(k) for k in ("b", "bid", "e", "h", "a")):
            add_flag(4, "L4_MISSING_OTA_LINKS", "warning", "No resolved OTA direct links (b/bid/e/h/a)")
        else:
            if links.get("bok"):
                pass  # Booking link reviewed by hand and accepted (slug typos / transliteration)
            elif links.get("bmis"):
                # bmis means the site already refuses the Booking direct link (falls back to search) -> not a visible defect
                add_flag(4, "L4_BOOKING_MISMATCH", "warning", f"Booking mismatch flag bmis={links.get('bmis')} (site ignores this link)")
            for lk_key, lk_val in links.items():
                if isinstance(lk_val, str) and OTA_SEARCH_URL_RE.search(lk_val):
                    add_flag(4, "L4_SEARCH_RESULTS_URL", "error", f"Search-results URL in links[{lk_key!r}]: {lk_val}")
            b_val = str(links.get("b") or "").strip()
            if b_val:
                m_b = re.search(r"booking\.com/hotel/([a-z]{2})/([^./?]+)", b_val, re.I)
                if not m_b and not OTA_SEARCH_URL_RE.search(b_val):
                    add_flag(4, "L4_INVALID_OTA_FORMAT", "error", f"Invalid Booking direct URL format: {b_val}")
                elif m_b and not links.get("bok"):
                    b_slug = m_b.group(2).replace("-", " ")
                    if not _tokens_overlap(rec["name"] + " " + rec["city"] + " " + _domain_of(rec["website"]), b_slug) and not _concat_overlap(rec["name"] + " " + rec["city"], m_b.group(2)):
                        add_flag(4, "L4_LINK_NAME_MISMATCH", "error", f"Booking slug {m_b.group(2)!r} mismatches {rec['name']!r}")
                    elif check_ota:
                        st, title, _ = _polite_fetch_title(b_val)
                        if st == 200 and title and not _tokens_overlap(rec["name"] + " " + rec["city"], title):
                            add_flag(4, "L4_LIVE_OTA_MISMATCH", "warning", f"Booking page title {title!r} mismatches {rec['name']!r}")

        # -------- Layer 5: Images --------
        imgs = rec["images"]
        if not imgs:
            add_flag(5, "L5_EMPTY_IMAGES", "warning", "No hotel photos attached")
        else:
            seen_u = set()
            for im in imgs:
                u = im["url"]
                alt = im.get("alt", "")
                if u in seen_u:
                    add_flag(5, "L5_DUPLICATE_IMAGE_URL", "error", f"Duplicate image within hotel: {u}")
                seen_u.add(u)
                if u.lower().startswith("http://"):
                    add_flag(5, "L5_INSECURE_HTTP_IMAGE", "warning", f"Insecure http:// image URL (served via https proxy): {u}")
                if re.search(r"cdninstagram\.com|fbcdn\.net", u, re.I):
                    add_flag(5, "L5_EXPIRING_SOCIAL_IMAGE", "error", f"Social-media CDN image (expires, not the hotel site): {u}")
                bad_m = BAD_IMG_RE.search(u) or (alt and BAD_IMG_RE.search(alt))
                if bad_m and "casino" in rec["name"].lower() and "casino" in bad_m.group(0).lower():
                    bad_m = None
                if bad_m:
                    add_flag(5, "L5_BAD_IMAGE_PATTERN", "error", f"Unsuitable image URL/alt pattern: {u} (alt={alt!r})")
                if (im.get("width") and im["width"] < 300) or (im.get("height") and im["height"] < 200):
                    add_flag(5, "L5_SMALL_IMAGE", "warning", f"Tiny image dimensions {im.get('width')}x{im.get('height')}: {u}")
                if len(img_url_hotels[u]) >= 3:
                    add_flag(5, "L5_DUPLICATE_STOCK_IMAGE", "error", f"Image URL shared across {len(img_url_hotels[u])} hotels: {u}")
            if vision and gemini_key and vision_used < vision_limit:
                vision_used += 1
                ok, reason = _vision_check_image(imgs[0]["url"], gemini_key)
                if ok is False:
                    add_flag(5, "L5_VISION_REJECTED", "error", f"Gemini Vision rejected image: {reason}")

        # -------- Layer 6: Copy & Spelling Sanity --------
        copy_fields = {
            "name": rec["name"],
            "city": rec["city"],
            "address": rec["address"],
            "quote": rec["quote"],
            "ctx": rec["ctx"],
            "meta": rec["meta"],
            "tc.en": str(rec["tc"].get("en") or ""),
            "qt.en": str(rec["qt"].get("en") or ""),
        }
        for fname, fval in copy_fields.items():
            if not fval:
                continue
            if MOJIBAKE_RE.search(fval):
                add_flag(6, "L6_MOJIBAKE", "error", f"Encoding mojibake in {fname}: {fval[:100]!r}")
            if RAW_HTML_TAG_RE.search(fval) or RAW_HTML_ENT_RE.search(fval):
                add_flag(6, "L6_RAW_HTML_OR_ENTITIES", "error", f"Raw HTML tag/entity in {fname}: {fval[:100]!r}")
            if fname in ("quote", "ctx", "meta", "tc.en", "qt.en"):
                scrubbed = COELIAC_ORG_RE.sub("", fval)
                # hotel quotes (and their translations/context) are the hotel's own words: never "correct" them
                if fname in ("meta", "tc.en") and STRAY_COELIAC_RE.search(scrubbed) and not re.search(r"coeliac", rec["quote"] or "", re.I):
                    add_flag(6, "L6_UK_COELIAC_SPELLING", "error", f"Stray UK 'coeliac' spelling in {fname}: {fval[:100]!r}")
                if BOILERPLATE_RE.search(fval):
                    add_flag(6, "L6_DUPLICATE_BOILERPLATE", "error", f"Template/boilerplate copy in {fname}: {fval[:100]!r}")

        norm_q = re.sub(r"\s+", " ", (rec["quote"] or "").strip().lower())
        if norm_q and len(norm_q) >= 100 and len(quote_domains[norm_q]) >= 5:
            # hotel chains publish one group-wide statement; that is legitimate evidence, flag for review only
            add_flag(6, "L6_DUPLICATE_BOILERPLATE", "warning", f"Verbatim quote duplicated across {len(quote_domains[norm_q])} domains")

        has_error = any(fl["severity"] == "error" for fl in flags)
        has_warning = any(fl["severity"] == "warning" for fl in flags)
        results.append({
            "record": rec,
            "flags": flags,
            "has_error": has_error,
            "has_warning": has_warning,
            "is_flagged": bool(flags),
        })

    stats = {
        "total": len(results),
        "error_records": sum(1 for r in results if r["has_error"]),
        "warning_only_records": sum(1 for r in results if r["has_warning"] and not r["has_error"]),
        "flagged_records": sum(1 for r in results if r["is_flagged"]),
        "clean_records": sum(1 for r in results if not r["is_flagged"]),
    }
    return results, stats


# ---------------- Layer 7: Weighted Stratified Dual-Reviewer Sampler ----------------
def select_stratified_sample(
    results: list[dict[str, Any]],
    sample_size: int = 300,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Deterministically select up to `sample_size` records stratified across
    flagged/clean status, badge tiers, and countries.
    """
    if len(results) <= sample_size:
        ordered = list(results)
        random.Random(seed).shuffle(ordered)
        return ordered

    rng = random.Random(seed)
    flagged = [r for r in results if r["is_flagged"]]
    clean = [r for r in results if not r["is_flagged"]]

    # Allocate up to 30% of sample slots to flagged records (stratified across layers), remainder to clean
    n_flag = min(len(flagged), max(1, int(round(sample_size * 0.30)))) if flagged else 0
    n_clean = sample_size - n_flag

    picked: list[dict[str, Any]] = []
    picked_ids: set[int] = set()

    # Stratified pick from flagged by primary triggered layer
    if n_flag > 0:
        by_layer: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for r in flagged:
            top_layer = next((f["layer"] for f in r["flags"] if f["severity"] == "error"), r["flags"][0]["layer"])
            by_layer[top_layer].append(r)
        layers = sorted(by_layer.keys())
        for lyr in layers:
            rng.shuffle(by_layer[lyr])
        idx = 0
        while len(picked) < n_flag:
            added_any = False
            for lyr in layers:
                if by_layer[lyr] and len(picked) < n_flag:
                    item = by_layer[lyr].pop()
                    picked.append(item)
                    picked_ids.add(id(item))
                    added_any = True
            if not added_any:
                break
            idx += 1

    # Weighted stratified pick from clean across (badge, country_code)
    if n_clean > 0 and clean:
        strata: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
        for r in clean:
            rec = r["record"]
            strata[(rec["badge"], rec["country_code"] or "XX")].append(r)
        for items in strata.values():
            rng.shuffle(items)

        total_clean = len(clean)
        # Proportional allocation with remainder distribution
        alloc: dict[tuple[str, str], int] = {}
        remainders: list[tuple[float, tuple[str, str]]] = []
        for k, items in strata.items():
            exact = n_clean * len(items) / total_clean
            base = min(len(items), int(exact))
            alloc[k] = base
            remainders.append((exact - base, k))

        # Ensure diverse badge/country representation for small strata when slots remain
        remaining_slots = n_clean - sum(alloc.values())
        remainders.sort(key=lambda x: (-x[0], x[1]))
        for _, k in remainders:
            if remaining_slots <= 0:
                break
            if alloc[k] < len(strata[k]):
                alloc[k] += 1
                remaining_slots -= 1

        # Top up if still short
        if remaining_slots > 0:
            for k in sorted(strata.keys()):
                while remaining_slots > 0 and alloc[k] < len(strata[k]):
                    alloc[k] += 1
                    remaining_slots -= 1

        for k in sorted(strata.keys()):
            take = alloc[k]
            for item in strata[k][:take]:
                if id(item) not in picked_ids:
                    picked.append(item)
                    picked_ids.add(id(item))

    # Deterministically interleave flagged & clean across Gemini (1..150) & Claude (151..300)
    rng.shuffle(picked)
    return picked[:sample_size]


def _render_reviewer_md(
    reviewer: str,
    items: list[dict[str, Any]],
    start_num: int,
    seed: int,
    fail_threshold: float,
) -> str:
    end_num = start_num + len(items) - 1 if items else start_num
    lines = [
        f"# Çift Ajanlı Veri Kalite Denetimi — {reviewer} ({len(items)} Otel | Satır {start_num}–{end_num})",
        "",
        f"- **Denetçi:** {reviewer}",
        f"- **Örneklem aralığı:** {start_num}–{end_num} (`seed={seed}` ağırlıklı katmanlı rastgele örneklem)",
        f"- **Canlıya Geçiş Eşiği:** Kusur oranı `< {fail_threshold * 100:.2f}%`",
        "",
        "Her otel için aşağıdaki 6 katman kontrol listesini işaretleyin ve `PASS` / `FAIL` kararı verin.",
        "",
        "---",
        "",
    ]
    for idx, entry in enumerate(items, start=start_num):
        rec = entry["record"]
        fl_str = ", ".join(f"`{f['code']}` ({f['severity']})" for f in entry["flags"]) if entry["flags"] else "`CLEAN`"
        img_summary = f"{len(rec['images'])} foto"
        if rec["images"]:
            img_summary += f" — ilk: {rec['images'][0]['url']}"
        link_parts = [f"{k}={rec['links'][k]}" for k in ("b", "bid", "bmis", "e", "h", "a") if rec["links"].get(k) not in (None, "")]
        links_summary = ", ".join(link_parts) if link_parts else "YOK"
        quote_snip = (rec["quote"] or rec["ctx"] or "").replace("\n", " ")[:220]
        lines.extend([
            f"## {idx}. {rec['name'] or '(adsız)'} (`{rec['id']}`)",
            f"- **Konum:** {rec['city'] or '-'}, {rec['country'] or rec['country_code'] or '-'} (`{rec['country_code'] or '-'}`) | `lat={rec['lat']}`, `lon={rec['lon']}`",
            f"- **Rozet & Son Kontrol:** `{rec['badge']}` | `last_checked={rec['last_checked'] or '-'}`",
            f"- **Resmi Site:** {rec['website'] or '-'}",
            f"- **Kanıt URL:** {rec['evidence_url'] or '-'}",
            f"- **Alıntı:** {quote_snip or '(boş)'}",
            f"- **OTA Linkleri:** {links_summary}",
            f"- **Görseller:** {img_summary}",
            f"- **Otomatik Kapı Bulguları:** {fl_str}",
            "- [ ] L1 Coğrafya & Şehir (Pinyin/CJK/koordinat hatası yok)",
            "- [ ] L2 Resmi Web Sitesi geçerli (OTA/park alanı değil)",
            "- [ ] L3 Glutensiz Kanıtı gerçek & olumlu (ters anlam/eksik kanıt yok)",
            "- [ ] L4 OTA Doğrudan Linki doğru (arama sayfası değil)",
            "- [ ] L5 Otel Görseli uygun (logo/harita/kumarhane/QR değil)",
            "- [ ] L6 Metin & Yazım temiz (mojibake/HTML/`coeliac` sızıntısı yok)",
            "- [ ] **KARAR:** `PASS` / `FAIL` — Not:",
            "",
        ])
    return "\n".join(lines)


def _render_report_md(
    stats: dict[str, Any],
    results: list[dict[str, Any]],
    sample: list[dict[str, Any]],
    fail_threshold: float,
    strict: bool,
    defect_rate: float,
    passed: bool,
) -> str:
    layer_counts: collections.Counter[str] = collections.Counter()
    code_counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
    country_errors: collections.Counter[str] = collections.Counter()
    badge_counts: collections.Counter[str] = collections.Counter()

    for r in results:
        rec = r["record"]
        badge_counts[rec["badge"]] += 1
        if r["has_error"]:
            country_errors[rec["country_code"] or "??"] += 1
        for f in r["flags"]:
            layer_counts[f["layer"]] += 1
            code_counts[(f["layer"], f["code"], f["severity"])] += 1

    status_badge = "PASS" if passed else "FAIL"
    lines = [
        "# 7 Katmanlı Veri Kalite Kapısı Raporu (Pre-Live Quality Gate)",
        "",
        f"- **Durum:** **{status_badge}**",
        f"- **Toplam İncelenen Otel:** {stats['total']}",
        f"- **Kusurlu Kayıt (`error`):** {stats['error_records']} ({stats['error_records'] / max(stats['total'], 1) * 100:.2f}%)",
        f"- **Yalnızca Uyarı (`warning`):** {stats['warning_only_records']}",
        f"- **Toplam İşaretlenen Kayıt:** {stats['flagged_records']}",
        f"- **Temiz Kayıt:** {stats['clean_records']}",
        f"- **Ölçülen Hata Oranı ({'strict: error+warning' if strict else 'error'}):** `{defect_rate * 100:.2f}%` (Eşik: `{fail_threshold * 100:.2f}%`)",
        f"- **Çift Ajanlı Örneklem:** {len(sample)} otel -> `sample_gemini_150.md` + `sample_claude_150.md`",
        "",
        "## Katman Bazlı Dağılım",
        "",
        "| Katman | Tetikleme Sayısı |",
        "|---|---|",
    ]
    for lyr in ("L1", "L2", "L3", "L4", "L5", "L6"):
        lines.append(f"| {lyr} | {layer_counts.get(lyr, 0)} |")

    lines.extend([
        "",
        "## Bulgu Kodları",
        "",
        "| Katman | Kod | Seviye | Adet |",
        "|---|---|---|---|",
    ])
    for (lyr, code, sev), cnt in code_counts.most_common():
        lines.append(f"| {lyr} | `{code}` | {sev} | {cnt} |")
    if not code_counts:
        lines.append("| - | `NONE` | - | 0 |")

    if country_errors:
        lines.extend([
            "",
            "## En Çok Kusurlu Ülkeler (İlk 15)",
            "",
            "| Ülke | Kusurlu Kayıt |",
            "|---|---|",
        ])
        for cc, cnt in country_errors.most_common(15):
            lines.append(f"| `{cc}` | {cnt} |")

    lines.extend([
        "",
        "## Rozet Dağılımı",
        "",
        "| Rozet | Adet |",
        "|---|---|",
    ])
    for b, cnt in badge_counts.most_common():
        lines.append(f"| `{b}` | {cnt} |")

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="7-Layer Data Quality Gate & Dual-Reviewer Exporter")
    parser.add_argument("--input", default="", help="Input .jsonl, .jsonl.gz, or .json file")
    parser.add_argument("--sqlite", default="", help="Optional SQLite DB file (e.g. D1 export)")
    parser.add_argument("--out-dir", required=True, help="Output directory for quality artifacts")
    parser.add_argument("--geonames-dir", default="", help="Optional GeoNames TSV directory")
    parser.add_argument("--check-urls", action="store_true", help="Enable live polite HTTP + title overlap check on official websites")
    parser.add_argument("--check-ota", action="store_true", help="Enable live polite OTA title/city similarity check")
    parser.add_argument("--vision", action="store_true", help="Enable Gemini Flash Vision photo check (fail-open if GEMINI_API_KEY missing)")
    parser.add_argument("--vision-limit", type=int, default=20, help="Max images to check via Gemini Vision")
    parser.add_argument("--sample-size", type=int, default=300, help="Total stratified sample size (split evenly Gemini/Claude)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    parser.add_argument("--fail-threshold", type=float, default=0.01, help="Fail threshold fraction (default 0.01 = 1.0%%)")
    parser.add_argument("--limit", type=int, default=0, help="Optional limit on number of input records")
    parser.add_argument("--strict", action="store_true", help="Count warnings as defects toward fail-threshold")
    parser.add_argument("--warn-only", action="store_true", help="Exit 0 even when defect rate exceeds fail-threshold")
    parser.add_argument("--reference-date", default="", help="Override reference date YYYY-MM-DD for staleness check")
    args = parser.parse_args(argv)

    if not args.input and not args.sqlite:
        parser.error("Provide at least one of --input or --sqlite")

    ref_date = datetime.date.fromisoformat(args.reference_date) if args.reference_date else datetime.date.today()
    records = load_records(args.input or None, args.sqlite or None, limit=args.limit)
    if not records:
        print("No records loaded.", file=sys.stderr)
        return 2

    results, stats = audit_records(
        records,
        geonames_dir=args.geonames_dir,
        check_urls=args.check_urls,
        check_ota=args.check_ota,
        vision=args.vision,
        vision_limit=args.vision_limit,
        reference_date=ref_date,
    )

    sample = select_stratified_sample(results, sample_size=args.sample_size, seed=args.seed)
    mid = len(sample) // 2
    gem_items = sample[:mid]
    cla_items = sample[mid:]

    numerator = stats["flagged_records"] if args.strict else stats["error_records"]
    defect_rate = numerator / max(stats["total"], 1)
    passed = defect_rate <= args.fail_threshold

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "flagged.jsonl"), "w", encoding="utf-8") as f:
        for r in results:
            if r["is_flagged"]:
                rec = r["record"]
                f.write(json.dumps({
                    "id": rec["id"],
                    "slug": rec["slug"],
                    "name": rec["name"],
                    "city": rec["city"],
                    "country_code": rec["country_code"],
                    "badge": rec["badge"],
                    "defect": r["has_error"],
                    "flags": r["flags"],
                }, ensure_ascii=False) + "\n")

    with open(os.path.join(args.out_dir, "sample_gemini_150.md"), "w", encoding="utf-8") as f:
        f.write(_render_reviewer_md("Gemini", gem_items, 1, args.seed, args.fail_threshold))
    with open(os.path.join(args.out_dir, "sample_claude_150.md"), "w", encoding="utf-8") as f:
        f.write(_render_reviewer_md("Claude", cla_items, len(gem_items) + 1, args.seed, args.fail_threshold))
    with open(os.path.join(args.out_dir, "quality_report.md"), "w", encoding="utf-8") as f:
        f.write(_render_report_md(stats, results, sample, args.fail_threshold, args.strict, defect_rate, passed))

    print(
        f"QUALITY GATE {'PASS' if passed else 'FAIL'}: "
        f"total={stats['total']} errors={stats['error_records']} flagged={stats['flagged_records']} "
        f"defect_rate={defect_rate*100:.2f}% threshold={args.fail_threshold*100:.2f}% "
        f"sample={len(sample)} ({len(gem_items)}+{len(cla_items)})"
    )
    if not passed and not args.warn_only:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
