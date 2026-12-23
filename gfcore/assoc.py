"""Stage 5 association badge verification & matching (B13, B23, B27).

Matches `badge IN ('association','certified')` hotels against encrypted
`assoc_all.jsonl` (strict name + <=250m OR same domain [with city for chains]
OR same address; excludes `listing_only` and `recomendado por socio`), and
optionally fetches recorded association listing pages politely (`RobotsCache`,
limit 2/host, 0.5s gap) when list metadata lacks coordinates/website.

Zero hotel names/slugs/URLs are printed (public repo hygiene).
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import html as _html
import json
import math
import os
import re
import time
import unicodedata
from typing import Any

import aiohttp

from gfcore.fetch import CHALLENGE_TITLE_RE, USER_AGENT, RobotsCache, fetch_page, parse_html_page
from gfcore.master import DIRTY_CORE, _norm_domain, _now_iso, connect_master
from gfcore.rules import (
    ASSOC_DIRECTORY_DOMAINS,
    CHAIN_DOMAINS,
    DIRECTORY_PORTAL_DOMAINS,
    OTA_SOCIAL_SHORTENER_DOMAINS,
    RECOMMENDED_MEMBER_RE,
    _CITY_EXONYMS,
    _domain_of,
    _reg_domain,
    is_b13_verified_association,
)

_EXCLUDED_DOMAINS = DIRECTORY_PORTAL_DOMAINS | OTA_SOCIAL_SHORTENER_DOMAINS
_ASSOC_EVIDENCE_DOMAINS = ASSOC_DIRECTORY_DOMAINS | frozenset({
    "celiacos.org",
    "menubezglutenu.pl",
    "keliakialiitto.fi",
    "coeliac.org.au",
    "celiacos.org.pt",
})
_COLLIDING_BRAND_TOKENS = frozenset({
    "exe", "catalonia", "parador", "nh", "melia", "barcelo", "iberostar", "riu",
    "hilton", "marriott", "ibis", "novotel", "mercure", "sofitel", "vincci",
    "sercotel", "eurostars", "h10", "radisson", "hyatt", "pestana", "scandic",
    "sheraton", "westin",
})
_REGIONAL_CITY_EXONYMS: dict[str, set[str]] = {
    "figueres": {"figueres", "figueras"}, "figueras": {"figueres", "figueras"},
    "girona": {"girona", "gerona"}, "gerona": {"girona", "gerona"},
    "donostia": {"donostia", "san sebastian"}, "san sebastian": {"donostia", "san sebastian"},
    "a coruna": {"a coruna", "la coruna"}, "la coruna": {"a coruna", "la coruna"},
    "alicante": {"alicante", "alacant"}, "alacant": {"alicante", "alacant"},
    "palma": {"palma", "palma de mallorca"}, "palma de mallorca": {"palma", "palma de mallorca"},
    "lleida": {"lleida", "lerida"}, "lerida": {"lleida", "lerida"},
    "castellon": {"castellon", "castello"}, "castello": {"castellon", "castello"},
    "ibiza": {"ibiza", "eivissa"}, "eivissa": {"ibiza", "eivissa"},
    "mallorca": {"mallorca", "majorca"}, "majorca": {"mallorca", "majorca"},
    "menorca": {"menorca", "minorca"}, "minorca": {"menorca", "minorca"},
    "pamplona": {"pamplona", "iruna"}, "iruna": {"pamplona", "iruna"},
    "zaragoza": {"zaragoza", "saragossa"}, "saragossa": {"zaragoza", "saragossa"},
    "cordoba": {"cordoba", "cordova"}, "cordova": {"cordoba", "cordova"},
}
_FAIL_PRIORITY: dict[str, int] = {
    "member": 6,
    "city_missing": 5,
    "brand_only": 4,
    "name_missing": 3,
    "robots": 2,
    "http": 1,
}

# NOTE: "parador" is intentionally NOT in GENERIC so "Parador de X" != "Parador de Y".
_GENERIC_WORDS = frozenset({
    "hotel", "hotels", "hotell", "hotelli", "albergo", "hostal", "hostel",
    "resort", "resorts", "spa", "the", "and", "und", "et", "y", "e", "a", "an",
    "of", "de", "del", "la", "le", "les", "el", "los", "las", "das", "der",
    "die", "di", "da", "do", "dos", "by", "inn", "lodge", "bb", "guest",
    "house", "guesthouse", "apartments", "apartamentos", "aparthotel", "suites",
    "suite", "boutique", "wellness", "restaurant", "ristorante", "restauracja",
    "pensjonat", "penzion", "pension", "gasthof", "gasthaus", "garni", "country",
    "holidays", "club", "villa", "camping", "turismo", "nacional", "sl", "sa",
    "srl", "gmbh", "llc", "inc", "ltd",
})

_ADDR_GENERIC = frozenset({
    "calle", "c", "av", "avda", "avenida", "avenue", "street", "st", "road", "rd",
    "via", "viale", "piazza", "plaza", "square", "sq", "rue", "strasse", "str",
    "platz", "allee", "weg", "no", "num", "numero", "km", "s", "n", "sn", "cp",
    "de", "del", "la", "el", "los", "las", "di", "da", "du", "des",
})

_BRAND_ONLY_SETS = frozenset({
    frozenset({"parador"}),
    frozenset({"paradores"}),
    frozenset({"nh"}),
    frozenset({"nh", "collection"}),
    frozenset({"melia"}),
    frozenset({"barcelo"}),
    frozenset({"iberostar"}),
    frozenset({"riu"}),
    frozenset({"hilton"}),
    frozenset({"marriott"}),
    frozenset({"ibis"}),
    frozenset({"ibis", "budget"}),
    frozenset({"novotel"}),
    frozenset({"mercure"}),
    frozenset({"sofitel"}),
    frozenset({"pullman"}),
    frozenset({"ac"}),
    frozenset({"sercotel"}),
    frozenset({"eurostars"}),
    frozenset({"vincci"}),
    frozenset({"catalonia"}),
    frozenset({"h10"}),
    frozenset({"best", "western"}),
    frozenset({"holiday", "inn"}),
    frozenset({"radisson"}),
    frozenset({"hyatt"}),
    frozenset({"pestana"}),
    frozenset({"scandic"}),
    frozenset({"fairmont"}),
    frozenset({"wyndham"}),
    frozenset({"ramada"}),
    frozenset({"courtyard"}),
    frozenset({"sheraton"}),
    frozenset({"westin"}),
})

_SHARED_CHAIN_DOMAINS = CHAIN_DOMAINS | frozenset({"parador.es", "paradores.es", "eurostarshotels.com", "sercotelhoteles.com", "vinccihoteles.com", "cataloniahotels.com"})

_COUNTRY_NAME_TO_ISO: dict[str, str] = {
    "spain": "ES", "espana": "ES", "italy": "IT", "italia": "IT",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB",
    "ireland": "IE", "poland": "PL", "polska": "PL",
    "portugal": "PT", "finland": "FI", "suomi": "FI",
    "switzerland": "CH", "schweiz": "CH", "suisse": "CH",
    "germany": "DE", "deutschland": "DE", "austria": "AT", "osterreich": "AT",
    "france": "FR", "netherlands": "NL", "belgium": "BE",
    "sweden": "SE", "norway": "NO", "denmark": "DK",
    "australia": "AU", "new zealand": "NZ", "united states": "US", "usa": "US",
    "canada": "CA", "czechia": "CZ", "czech republic": "CZ",
    "hungary": "HU", "greece": "GR", "turkey": "TR", "turkiye": "TR",
    "argentina": "AR", "mexico": "MX", "brazil": "BR", "croatia": "HR",
    "slovenia": "SI", "slovakia": "SK", "romania": "RO", "bulgaria": "BG",
}


def _norm(s: str) -> str:
    txt = _html.unescape(s or "")
    txt = unicodedata.normalize("NFKD", txt.lower())
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    txt = txt.replace("&", " ")
    return re.sub(r"[^a-z0-9]+", " ", txt).strip()


def _distinct_toks(s: str) -> set[str]:
    return {t for t in _norm(s).split() if len(t) > 1 and t not in _GENERIC_WORDS}


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _norm_country_code(val: str, extra_map: dict[str, str] | None = None) -> str:
    raw = (val or "").strip()
    if not raw:
        return ""
    if len(raw) == 2 and raw.isalpha():
        return raw.upper()
    n = _norm(raw)
    if extra_map and n in extra_map:
        return extra_map[n]
    return _COUNTRY_NAME_TO_ISO.get(n, "")


def _name_tokens_match(hotel_name: str, entry_name: str) -> bool:
    ht = _distinct_toks(hotel_name)
    et = _distinct_toks(entry_name)
    if not ht or not et:
        hn, en = _norm(hotel_name), _norm(entry_name)
        return bool(hn) and hn == en
    inter = ht & et
    if not inter:
        return False
    if frozenset(inter) in _BRAND_ONLY_SETS and inter != ht:
        return False
    if frozenset(inter) in _BRAND_ONLY_SETS and len(et) > len(inter):
        return False
    if frozenset(inter) in _BRAND_ONLY_SETS and len(ht) == len(inter) and len(et) == len(inter):
        return False
    ov_h = len(inter) / len(ht)
    ov_e = len(inter) / len(et)
    return ov_h >= 0.70 and ov_e >= 0.70


def _city_matches(hotel_city: str, text_norm: str) -> bool:
    hc = _norm(hotel_city)
    if not hc or len(hc) < 2 or not text_norm:
        return False
    variants: set[str] = {hc}
    for src_map in (_CITY_EXONYMS, _REGIONAL_CITY_EXONYMS):
        if hc in src_map:
            variants.update(_norm(v) for v in src_map[hc] if v)
    for var in variants:
        if var and re.search(rf"(?<![a-z0-9]){re.escape(var)}(?![a-z0-9])", text_norm):
            return True
    ctoks = [t for t in hc.split() if len(t) >= 3 and t not in _GENERIC_WORDS]
    if len(ctoks) >= 2 and all(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text_norm) for t in ctoks):
        return True
    return False


def _same_address(h_addr: str, e_addr: str) -> bool:
    hn = _norm(h_addr)
    en = _norm(e_addr)
    if not hn or not en:
        return False
    h_nums = set(re.findall(r"\b\d{1,5}\b", hn))
    e_nums = set(re.findall(r"\b\d{1,5}\b", en))
    h_words = {t for t in hn.split() if len(t) >= 3 and not t.isdigit() and t not in _ADDR_GENERIC}
    e_words = {t for t in en.split() if len(t) >= 3 and not t.isdigit() and t not in _ADDR_GENERIC}
    if not h_words or not e_words:
        return False
    shared_words = h_words & e_words
    if not shared_words:
        return False
    if h_nums and e_nums:
        return bool(h_nums & e_nums) and len(shared_words) >= 1
    return len(shared_words) >= 2 and len(shared_words) / min(len(h_words), len(e_words)) >= 0.75


def _safe_float(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _is_member_entry(entry: dict[str, Any]) -> bool:
    lvl = str(entry.get("level") or "").lower()
    if lvl and lvl not in ("certified", "association"):
        return True
    kind = str(entry.get("kind") or "").lower()
    if "member" in kind or "listing_only" in kind:
        return True
    blob = " ".join(str(entry.get(k) or "") for k in ("name", "program", "note", "level"))
    return bool(RECOMMENDED_MEMBER_RE.search(blob))


def match_hotel_to_assoc_entries(
    hotel: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    country_map: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Return strict B27 match metadata dict or None."""
    badge = str(hotel.get("badge") or "").lower()
    if badge not in ("association", "certified"):
        return None
    if RECOMMENDED_MEMBER_RE.search(str(hotel.get("prior_quote") or "")):
        return None
    h_name = str(hotel.get("name") or "")
    h_city = str(hotel.get("city") or "")
    h_cc = _norm_country_code(str(hotel.get("country_code") or ""), country_map)
    h_addr = str(hotel.get("address") or "")
    h_lat = _safe_float(hotel.get("lat"))
    h_lon = _safe_float(hotel.get("lon"))
    h_reg = _reg_domain(_domain_of(str(hotel.get("website") or "")))
    if h_reg in _EXCLUDED_DOMAINS or h_reg in _ASSOC_EVIDENCE_DOMAINS:
        h_reg = ""

    best: tuple[float, dict[str, Any]] | None = None
    for e in entries:
        if _is_member_entry(e):
            continue
        e_cc = _norm_country_code(str(e.get("country_code") or e.get("country") or ""), country_map)
        if h_cc and e_cc and h_cc != e_cc:
            continue
        e_name = str(e.get("name") or "")
        if not _name_tokens_match(h_name, e_name):
            continue
        e_place_norm = _norm(f"{e.get('city') or ''} {e.get('address') or ''}")
        city_ok = _city_matches(h_city, e_place_norm)

        e_lat = _safe_float(e.get("lat"))
        e_lon = _safe_float(e.get("lng") if e.get("lng") is not None else e.get("lon"))
        dist_m: float | None = None
        if h_lat is not None and h_lon is not None and e_lat is not None and e_lon is not None:
            dist_m = _haversine_m(h_lat, h_lon, e_lat, e_lon)
        close = dist_m is not None and dist_m <= 250.0

        e_reg = _reg_domain(_domain_of(str(e.get("website") or "")))
        same_dom = False
        if h_reg and e_reg and h_reg == e_reg:
            if h_reg in _SHARED_CHAIN_DOMAINS:
                same_dom = city_ok
            else:
                same_dom = True

        addr_ok = _same_address(h_addr, str(e.get("address") or "")) and (city_ok or not h_city or not e.get("city"))
        if not (close or same_dom or addr_ok):
            continue
        score = (3.0 if close else 0.0) + (2.0 if same_dom else 0.0) + (1.5 if addr_ok else 0.0) + (0.5 if city_ok else 0.0)
        if dist_m is not None:
            score += max(0.0, (250.0 - dist_m) / 250.0) * 0.25
        meta = {
            "method": "assoc_list",
            "source": str(e.get("source") or ""),
            "program": str(e.get("program") or ""),
            "level": str(e.get("level") or ""),
            "name_match": True,
            "city_match": city_ok,
            "distance_m": round(dist_m, 1) if dist_m is not None else None,
            "same_domain": same_dom,
            "same_address": addr_ok,
            "assoc_url": str(e.get("url") or ""),
        }
        if best is None or score > best[0]:
            best = (score, meta)
    return best[1] if best else None


def verify_assoc_page_fields(
    hotel_name: str,
    hotel_city: str,
    *,
    title: str,
    text: str,
) -> tuple[bool, str]:
    """Verify fetched association page title+full text against name + city with colliding-brand guard (A15)."""
    if title and CHALLENGE_TITLE_RE.search(title):
        return False, "http"
    if len((text or "").strip()) < 100:
        return False, "http"
    if RECOMMENDED_MEMBER_RE.search(text):
        return False, "member"
    tnorm = _norm(f"{title} {text}")
    h_toks = _distinct_toks(hotel_name)
    if not h_toks:
        return False, "name_missing"
    c_toks = _distinct_toks(hotel_city)
    h_check = (h_toks - c_toks) or h_toks
    matched_toks = {t for t in h_check if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", tnorm)}
    if frozenset(matched_toks) in _BRAND_ONLY_SETS:
        if matched_toks != h_check:
            return False, "brand_only"
        city_vars = {_norm(hotel_city)}
        for src_map in (_CITY_EXONYMS, _REGIONAL_CITY_EXONYMS):
            cn = _norm(hotel_city)
            if cn in src_map:
                city_vars.update(_norm(v) for v in src_map[cn] if v)
        b_alt = "|".join(re.escape(t) for t in sorted(matched_toks))
        c_alt = "|".join(re.escape(v) for v in sorted(v for v in city_vars if v))
        filler = r"(?:\s+(?:de|del|la|el|los|las|di|da|turismo|nacional|hotel|hotels|gran|grand|collection|city|centro|plaza|placa)){0,3}"
        if not c_alt or not re.search(rf"(?<![a-z0-9])(?:(?:{b_alt}){filler}\s+(?:{c_alt})|(?:{c_alt}){filler}\s+(?:{b_alt}))(?![a-z0-9])", tnorm):
            return False, "brand_only"
    if any(b not in matched_toks for b in (h_check & _COLLIDING_BRAND_TOKENS)):
        return False, "name_missing"
    if len(matched_toks) / len(h_check) < 0.75:
        return False, "name_missing"
    if not _city_matches(hotel_city, tnorm):
        return False, "city_missing"
    return True, "ok"


def verify_assoc_page_text(hotel_name: str, hotel_city: str, page_html: str) -> tuple[bool, str]:
    """Verify a fetched association listing page matches name + city without member-only recommendation."""
    if not page_html or len(page_html) < 50:
        return False, "http"
    title, _lang, _headings, _ld, _blocks, text, _links = parse_html_page(page_html, "")
    return verify_assoc_page_fields(hotel_name, hotel_city, title=title, text=text)


def _candidate_assoc_urls(hotel: dict[str, Any]) -> list[str]:
    h_reg = _reg_domain(_domain_of(str(hotel.get("website") or "")))
    seen: set[str] = set()
    urls: list[str] = []
    assoc_list = hotel.get("assoc") if isinstance(hotel.get("assoc"), list) else []
    for a in assoc_list:
        if not isinstance(a, dict):
            continue
        if "member" in str(a.get("kind") or "").lower():
            continue
        if RECOMMENDED_MEMBER_RE.search(str(a.get("name") or "") + " " + str(a.get("note") or "")):
            continue
        for k in ("url", "assoc_url", "source_url"):
            u = str(a.get(k) or "").strip()
            if u.startswith(("http://", "https://")) and u not in seen:
                reg = _reg_domain(_domain_of(u))
                if reg and reg != h_reg and reg not in _EXCLUDED_DOMAINS:
                    seen.add(u)
                    urls.append(u)
    ev_u = str(hotel.get("evidence_url") or "").strip()
    if ev_u.startswith(("http://", "https://")) and ev_u not in seen:
        reg = _reg_domain(_domain_of(ev_u))
        if reg in _ASSOC_EVIDENCE_DOMAINS:
            seen.add(ev_u)
            urls.append(ev_u)
    return urls


def _pick_higher_fail(cur: str, nxt: str) -> str:
    if not cur:
        return nxt
    return nxt if _FAIL_PRIORITY.get(nxt, 0) > _FAIL_PRIORITY.get(cur, 0) else cur


async def _fetch_assoc_pages(
    candidates: list[tuple[str, dict[str, Any]]],
    *,
    timeout_s: float = 15.0,
    gap_per_host: float = 0.5,
    max_fetch: int = 600,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    candidates = candidates[:max_fetch]
    rb = RobotsCache()
    conn = aiohttp.TCPConnector(limit=8, limit_per_host=2, ssl=False, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=timeout_s, connect=8, sock_read=10)
    host_locks: dict[str, asyncio.Lock] = {}
    host_last: dict[str, float] = {}
    sem = asyncio.Semaphore(6)
    verified: dict[str, dict[str, Any]] = {}
    fail_reasons: dict[str, str] = {}

    async with aiohttp.ClientSession(connector=conn, timeout=timeout, headers={"User-Agent": USER_AGENT}) as sess:
        async def _one(hid: str, h: dict[str, Any]) -> None:
            best_fail = ""
            for u in _candidate_assoc_urls(h):
                dom = _domain_of(u)
                if not dom:
                    continue
                async with sem:
                    lock = host_locks.setdefault(dom, asyncio.Lock())
                    async with lock:
                        wait = gap_per_host - (time.monotonic() - host_last.get(dom, 0.0))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        pr, _links = await fetch_page(
                            sess,
                            u,
                            rb,
                            country_code=str(h.get("country_code") or ""),
                            timeout=timeout_s,
                        )
                        host_last[dom] = time.monotonic()
                if pr.error in ("robots_disallow", "robots_unavailable"):
                    best_fail = _pick_higher_fail(best_fail, "robots")
                    continue
                if pr.outcome != "ok":
                    best_fail = _pick_higher_fail(best_fail, "http")
                    continue
                ok, reason = verify_assoc_page_fields(
                    str(h.get("name") or ""),
                    str(h.get("city") or ""),
                    title=pr.title,
                    text=pr.clean_text,
                )
                if ok:
                    verified[hid] = {
                        "method": "assoc_page",
                        "name_match": True,
                        "city_match": True,
                        "source_url": pr.final_url or u,
                        "same_domain": False,
                        "same_address": False,
                        "distance_m": None,
                    }
                    return
                best_fail = _pick_higher_fail(best_fail, reason)
                if reason == "member":
                    fail_reasons[hid] = "member"
                    return
            fail_reasons[hid] = best_fail or "http"

        await asyncio.gather(*(_one(hid, h) for hid, h in candidates))
    return verified, fail_reasons


def load_assoc_list(path: str) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    out: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and not _is_member_entry(obj):
                    out.append(obj)
            except Exception:
                continue
    return out


def run_assoc_checks(
    master_path: str,
    *,
    assoc_list_path: str = "",
    fetch_missing: bool = False,
    run_id: str = "",
) -> dict[str, int]:
    """Audit and strictly verify badge/assoc hotels against assoc_all.jsonl and live assoc pages (B13/B27)."""
    entries = load_assoc_list(assoc_list_path) if assoc_list_path else []
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    matched_list = 0
    matched_page = 0
    recovered_live_review = 0
    try:
        country_map: dict[str, str] = {}
        for pr in conn.execute("SELECT code, name FROM places WHERE place_type IN ('country','country_hold')"):
            cc = str(pr["code"] or "").strip().upper()
            nm = _norm(str(pr["name"] or ""))
            if cc and nm:
                country_map[nm] = cc

        rows = conn.execute(
            """SELECT h.id, h.name, h.city, h.country_code, h.address, h.lat, h.lon,
                      h.website, h.evidence_url, h.badge, h.quote, h.raw_assoc_json,
                      h.state, h.baseline_state, h.assoc_verified, h.assoc_match_json
               FROM hotels h
               WHERE h.badge IN ('association','certified','association_member')"""
        ).fetchall()

        hard_locked_ids: set[str] = set()
        for dr in conn.execute(
            """SELECT hotel_id FROM decisions
               WHERE field IN ('state','evidence') AND COALESCE(liftable, 0) = 0
                 AND LOWER(decision) IN ('hold','rejected')"""
        ):
            hard_locked_ids.add(str(dr["hotel_id"]))

        # Bucket entries by ISO country code for fast matching
        entries_by_cc: dict[str, list[dict[str, Any]]] = {}
        all_entries_no_cc: list[dict[str, Any]] = []
        for e in entries:
            ecc = _norm_country_code(str(e.get("country_code") or e.get("country") or ""), country_map)
            if ecc:
                entries_by_cc.setdefault(ecc, []).append(e)
            else:
                all_entries_no_cc.append(e)

        missing_for_fetch: list[tuple[str, dict[str, Any]]] = []
        hotel_by_id: dict[str, dict[str, Any]] = {}
        verified_updates: dict[str, dict[str, Any]] = {}

        for r in rows:
            hid = str(r["id"])
            try:
                assoc = json.loads(r["raw_assoc_json"]) if r["raw_assoc_json"] else []
            except Exception:
                assoc = []
            hotel = {
                "id": hid,
                "name": r["name"] or "",
                "city": r["city"] or "",
                "country_code": r["country_code"] or "",
                "address": r["address"] or "",
                "lat": r["lat"],
                "lon": r["lon"],
                "website": r["website"] or "",
                "evidence_url": r["evidence_url"] or "",
                "badge": r["badge"] or "",
                "prior_quote": r["quote"] or "",
                "assoc": assoc if isinstance(assoc, list) else [],
                "state": r["state"] or "",
                "baseline_state": r["baseline_state"] or "",
            }
            hotel_by_id[hid] = hotel
            if entries and str(hotel["badge"]).lower() in ("association", "certified"):
                hcc = _norm_country_code(hotel["country_code"], country_map)
                pool = (entries_by_cc.get(hcc, []) + all_entries_no_cc) if hcc else entries
                m = match_hotel_to_assoc_entries(hotel, pool, country_map=country_map)
                if m is not None:
                    verified_updates[hid] = m
                    hotel["assoc_verified"] = True
                    hotel["assoc_match"] = m
                    matched_list += 1
                    continue
            if int(r["assoc_verified"] or 0) == 1 and r["assoc_match_json"]:
                try:
                    prev_m = json.loads(r["assoc_match_json"])
                    if isinstance(prev_m, dict):
                        hotel["assoc_verified"] = True
                        hotel["assoc_match"] = prev_m
                        continue
                except Exception:
                    pass
            if fetch_missing and str(hotel["badge"]).lower() in ("association", "certified"):
                if not RECOMMENDED_MEMBER_RE.search(hotel["prior_quote"]) and _candidate_assoc_urls(hotel):
                    missing_for_fetch.append((hid, hotel))

        fetch_fail_reasons: dict[str, str] = {}
        page_fail_reasons: collections.Counter[str] = collections.Counter()
        live_review_unverified_reasons: collections.Counter[str] = collections.Counter()
        no_url_ids: set[str] = set()
        for hid, hotel in hotel_by_id.items():
            if hotel.get("assoc_verified") is True:
                continue
            if str(hotel["badge"]).lower() not in ("association", "certified"):
                continue
            if RECOMMENDED_MEMBER_RE.search(hotel["prior_quote"]):
                fetch_fail_reasons[hid] = "member"
                continue
            if not _candidate_assoc_urls(hotel):
                no_url_ids.add(hid)
                fetch_fail_reasons[hid] = "no_url"

        if fetch_missing and missing_for_fetch:
            fetched_map, fetched_fails = asyncio.run(_fetch_assoc_pages(missing_for_fetch))
            for hid, m in fetched_map.items():
                verified_updates[hid] = m
                hotel_by_id[hid]["assoc_verified"] = True
                hotel_by_id[hid]["assoc_match"] = m
                matched_page += 1
            for hid, rsn in fetched_fails.items():
                fetch_fail_reasons[hid] = rsn
                page_fail_reasons[rsn] += 1
        for hid in no_url_ids:
            page_fail_reasons["no_url"] += 1

        for hid, hotel in hotel_by_id.items():
            if hid in verified_updates:
                conn.execute(
                    """UPDATE hotels SET assoc_verified=1, assoc_match_json=?, updated_at=? WHERE id=?""",
                    (json.dumps(verified_updates[hid], ensure_ascii=False), now, hid),
                )
            ok, reason = is_b13_verified_association(hotel, None)
            counts[reason] += 1
            if reason in ("member_recommendation", "assoc_mismatch"):
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'identity', 'review', 'b13', ?, ?)""",
                    (hid, reason, now),
                )
            elif ok and hotel["baseline_state"] == "published" and hid not in hard_locked_ids:
                # B27: recover live hotels previously parked in review/hold due to assoc_unverified
                ev_row = conn.execute(
                    "SELECT decision, decision_by, reject_codes_json FROM evidence WHERE hotel_id=? AND is_current=1",
                    (hid,),
                ).fetchone()
                chk_row = conn.execute(
                    "SELECT status, detail FROM checks WHERE hotel_id=? AND field='evidence'", (hid,)
                ).fetchone()
                rc_raw = ev_row["reject_codes_json"] if ev_row else ""
                ev_by = str(ev_row["decision_by"] or "") if ev_row else ""
                det = str(chk_row["detail"] or "") if chk_row else ""
                chk_st = str(chk_row["status"] or "") if chk_row else ""
                is_assoc_drop = (
                    ev_by == "assoc_unverified"
                    or "assoc_unverified" in str(rc_raw or "")
                    or "assoc_unverified" in det
                    or (hotel["state"] == "review" and chk_st == "review" and not str(rc_raw or "").strip("[]"))
                )
                if is_assoc_drop and (hotel["state"] != "published" or chk_st == "review"):
                    conn.execute(
                        """UPDATE hotels SET state='published', hold_reason=NULL, held_at=NULL,
                                  dirty_mask=dirty_mask|?, updated_at=? WHERE id=?""",
                        (DIRTY_CORE, now, hid),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'evidence', 'pending', 'b27_assoc', 'assoc_verified', NULL)""",
                        (hid,),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                           VALUES(?, 'identity', 'ok', 'b27_assoc', 'assoc_verified', ?)""",
                        (hid, now),
                    )
                    recovered_live_review += 1
            elif (
                not ok
                and hotel["baseline_state"] == "published"
                and hotel["state"] == "review"
                and str(hotel["badge"]).lower() in ("association", "certified")
            ):
                bucket = fetch_fail_reasons.get(hid)
                if not bucket:
                    bucket = "member" if reason == "member_recommendation" else ("http" if fetch_missing else "not_fetched")
                live_review_unverified_reasons[bucket] += 1

        summary = {
            "total_badged": len(rows),
            "assoc_list_entries": len(entries),
            "matched_list": matched_list,
            "matched_page": matched_page,
            "fetch_attempted": len(missing_for_fetch) if fetch_missing else 0,
            "recovered_live_review": recovered_live_review,
            "page_fail_reasons": dict(sorted(page_fail_reasons.items())),
            "live_review_unverified_reasons": dict(sorted(live_review_unverified_reasons.items())),
            **dict(counts),
        }
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'enrich_assoc', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(rows), len(rows), json.dumps(summary)),
            )
        conn.commit()
        return summary
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.assoc")
    ap.add_argument("--master", required=True)
    ap.add_argument("--assoc-list", default="")
    ap.add_argument("--fetch-missing", action="store_true")
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    print(
        json.dumps(
            run_assoc_checks(
                args.master,
                assoc_list_path=args.assoc_list,
                fetch_missing=args.fetch_missing,
                run_id=args.run_id,
            )
        ),
        flush=True,
    )


if __name__ == "__main__":
    _cli()
