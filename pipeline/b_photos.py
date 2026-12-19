#!/usr/bin/env python3
"""Section B: Real Hotel Photo Recovery for Photo-less & All-Dead Hotels.

Subcommands:
  b0-snapshot   - Fetch live sitemap slugs, /api/cards split (no_img vs has_img),
                  and /api/v1/hotel/{slug} metadata for no_img hotels.
  b0-dead-shard - Politely probe cover (and all slots if cover fails) both direct
                  and via Worker /img/ proxy to separate GitHub-IP blocks from
                  truly all-dead hotels, while recording sha256/dhash of alive covers.
  b0-aggregate  - Merge B0 shards into b0_targets.json.gz, b0_existing_hashes.json.gz,
                  fotografsiz_b0.csv, and b0_summary.json.
  b12-shard     - Ethical robots.txt-compliant B1 (independent) & B2 (chain) website
                  recovery (deep HTML/CSS/picture/JSON-LD/slider/sitemap, up to 4
                  14-lang subpages, polite Playwright SPA render, hotel-name guard,
                  pixel + OpenCLIP CPU pre-screen, embedded 384px JPEG thumbnails).
  b3-wiki-trial - Strict 200-hotel Wikidata/Wikimedia Commons trial (<=150m, lodging,
                  CC0/CC BY/CC BY-SA, Gemini Vision verified). Gate: >=20 correct.
  b4-verify     - Vectorized global cross-hotel sha256/dhash dedup, mandatory Gemini
                  Vision 3x3 grid check (FAILS LOUDLY if unavailable), TEST D1 SQL +
                  SQLite clone dry-run, CSVs, and 50-hotel mobile HTML review page.

Zero AI-generated images. Zero OTA scraping. Zero bot/CAPTCHA/403 bypass.
Never modifies hotel-iris-genoa in SQL.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import csv
import datetime
import difflib
import glob
import gzip
import hashlib
import html
import io
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps
from requests.adapters import HTTPAdapter

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from audit_aggregate import _gemini_json_call, _probe_gemini_models  # noqa: E402
from deep_audit import _domain_of, _haversine_km, _norm_txt, _reg_domain  # noqa: E402
from enrich import extract_jsonld_images, is_ota_host, origin_referer, parse_srcset  # noqa: E402
from hotel_photos_audit import (  # noqa: E402
    BAD_EXT_RE,
    CF_BLOCK_RE,
    EXTENDED_BAD_CAND_RE,
    GENERIC_LODGING_TOKENS,
    SOCIAL_EXPIRING_CDN_RE,
    WIKI_BAD_FILE_RE,
    WIKI_LIC_OK_RE,
    _sql_q,
    is_bad_candidate_url,
)
from photo_vision import VisionClassifier, compute_dhash64, hamming_dhash, inspect_pixels  # noqa: E402

BOT_UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"
IMG_ACCEPT = "image/webp,image/jpeg,image/png,image/*;q=0.8"
EXCLUDED_SQL_SLUGS = frozenset({"hotel-iris-genoa"})

CHAIN_DOMAINS = frozenset({
    "radissonhotels.com", "radissonblu.com", "radisson.com",
    "ihg.com", "holidayinn.com", "hiexpress.com", "crowneplaza.com", "intercontinental.com",
    "hotelindigo.com", "kimptonhotels.com", "staybridge.com", "candlewoodsuites.com", "voco.com",
    "nh-hotels.com", "nh-hotels.es", "nh-hotels.de", "nh-hotels.it", "nh-hotels.nl",
    "parador.es", "paradores.es",
    "hilton.com", "hiltonhotels.com", "doubletree.com", "hamptoninn.com", "waldorfastoria.com",
    "cataloniahotels.com",
    "melia.com", "meliahotelsinternational.com",
    "accor.com", "all.accor.com", "novotel.com", "mercure.com", "ibis.com", "sofitel.com", "pullmanhotels.com", "mgallery.com",
    "marriott.com", "sheraton.com", "westin.com", "courtyard.com", "fairfieldinn.com", "renaissancehotels.com",
    "hyatt.com", "andaz.com", "thompsonhotels.com",
    "bestwestern.com", "bestwestern.co.uk", "bestwestern.de", "bestwestern.fr", "bestwestern.it", "bwhotels.com",
    "wyndhamhotels.com", "choicehotels.com", "scandichotels.com", "scandichotels.se", "strawberryhotels.com",
    "barcelo.com", "iberostar.com", "riu.com", "h10hotels.com", "pestana.com",
    "minorhotels.com", "anantara.com", "avani.com", "tivolihotels.com", "nh-collection.com",
    "kempinski.com", "fourseasons.com", "relaischateaux.com", "slh.com", "preferredhotels.com",
    "loewshotels.com", "omnihotels.com", "premierinn.com", "travelodge.co.uk", "leonardo-hotels.com",
    "motel-one.com", "sokoshotels.fi", "thonhotels.com", "nordicchoicehotels.com", "eurostarshotels.com",
    "hotelbeds.com", "room-matehotels.com", "sirenuse.com", "belmond.com", "rosewoodhotels.com",
    "mandarinoriental.com", "shangri-la.com", "aman.com", "banyantree.com", "fairmont.com", "swissotel.com",
    "movenpick.com", "raffles.com", "mgmresorts.com", "caesars.com", "loews.com", "druryhotels.com",
})

# 14-language gallery / rooms / hotel / restaurant subpage terms
SUBPAGE_14_RE = re.compile(
    r"(?:"
    r"gallery|galeri|galleria|galerie|galeria|galery|galerija|bilder|foto|fotos|photo|photos|images|imagenes|immagini|afbeeldingen|zdjecia|foton|"
    r"room|rooms|oda|odalar|zimmer|chambre|chambres|camera|camere|habitacion|habitaciones|kamer|kamers|quarto|quartos|pokoj|pokoje|rum|suite|suites|accommodation|accommodations|alojamiento|alloggio|konaklama|hebergement|"
    r"hotel|otel|albergo|resort|property|about[-_]?the[-_]?hotel|facilities|amenities|ozellik|pool|piscina|piscine|havuz|spa|terrace|garden|"
    r"restaurant|restaurants|restoran|ristorante|restaurante|dining|breakfast|kahvalti|colazione|desayuno|fruehstueck|fruhstuck|petit[-_]?dejeuner|ontbijt|kitchen|gastronomia|cuisine|culinary|"
    r"ギャラリー|写真|客室|部屋|レストラン|朝食|图片|照片|相册|客房|房间|餐厅|早餐|صور|غرف|مطعم|معرض|галерея|фото|номера|ресторан"
    r")",
    re.I,
)
SUBPAGE_14_STRONG_RE = re.compile(
    r"(?:gallery|galeri|galleria|galerie|galeria|bilder|foto|fotos|photo|photos|room|rooms|oda|odalar|zimmer|chambre|camere|habitacion|kamers|quartos|pokoje|rum|suite|restaurant|restoran|ristorante|restaurante|breakfast|dining|pool|piscina)",
    re.I,
)
SUBPAGE_EXCLUDE_RE = re.compile(
    r"(?:blog|news|press|team|staff|chef|career|careers|job|jobs|event|events|wedding|weddings|"
    r"menu\.pdf|\.pdf|\.zip|\.doc|contact|kontakt|contacto|contatti|iletisim|privacy|cookie|legal|terms|imprint|impressum|"
    r"sitemap|login|signin|account|register|gluten|celiac|coeliac|allerg|gift|shop|store|voucher|faq|review|reviews|javascript:|mailto:|tel:|#|"
    r"booking\.com|expedia|tripadvisor|hotels\.com|agoda|facebook\.com|instagram\.com|twitter\.com|linkedin\.com|youtube\.com|tiktok\.com)",
    re.I,
)

# Unambiguous permanent or renovation hotel closure phrases (avoid pool/restaurant seasonal notes)
HOTEL_CLOSED_RE = re.compile(
    r"(?:"
    r"(?:hotel|property|resort|inn|albergo|otel)\s+(?:is\s+|has\s+been\s+|will\s+be\s+)?(?:permanently\s+closed|temporarily\s+closed|closed\s+for\s+renovation|closed\s+until\s+202\d)|"
    r"permanently\s+closed|closed\s+permanently|"
    r"closed\s+for\s+(?:major\s+)?renovation[s]?\s*(?:until|reopen|spring|summer|autumn|fall|winter|202\d)|"
    r"reopening\s+in\s+(?:spring|summer|autumn|fall|winter)\s+202[6-9]|"
    r"chiuso\s+definitivamente|chiuso\s+per\s+ristrutturazione|"
    r"cerrado\s+permanentemente|cerrado\s+por\s+reforma|"
    r"ferm[ée]\s+d[ée]finitivement|ferm[ée]\s+pour\s+(?:travaux|r[ée]novation)|"
    r"dauerhaft\s+geschlossen|vor[üu]bergehend\s+geschlossen\s+wegen\s+(?:renovierung|umbau)|"
    r"kal[ıi]c[ıi]\s+olarak\s+kapal[ıi]|tadilat\s+nedeniyle\s+kapal[ıi]|"
    r"permanent\s+gesloten|fechado\s+permanentemente|permanent\s+st[äa]ngd|na\s+sta[łl]e\s+zamkni[ęe]ty"
    r")",
    re.I,
)

GOOD_VISION_CATS = frozenset({
    "exterior", "pool_garden", "room", "lobby", "restaurant_dining", "food_closeup"
})
CAT_COVER_RANK = {
    "exterior": 0,
    "pool_garden": 1,
    "room": 2,
    "lobby": 3,
    "restaurant_dining": 4,
    "food_closeup": 5,
}
B4_VISION_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "cell": {"type": "INTEGER"},
            "verdict": {"type": "STRING", "enum": ["keep", "reject", "unsure"]},
            "category": {
                "type": "STRING",
                "enum": [
                    "exterior", "pool_garden", "room", "lobby", "restaurant_dining",
                    "food_closeup", "logo_text_graphic", "map_diagram",
                    "poster_menu_flyer", "person_portrait", "blank_corrupt", "irrelevant",
                ],
            },
            "reason": {"type": "STRING"},
        },
        "required": ["cell", "verdict", "category", "reason"],
    },
}
B4_SYS_PROMPT = (
    "You are a strict photo auditor for Gluten Free Hotel Index, a celiac travel hotel directory. "
    "Each image is a 3x3 numbered contact sheet (cells 1..9, left-to-right, top-to-bottom). "
    "Inspect EVERY numbered cell strictly and return one JSON object per cell. "
    "Accept ('keep') ONLY authentic, clean, crisp hotel photographs: "
    "exterior (hotel building/facade/grounds), pool_garden (pool/terrace/garden/balcony/resort view), "
    "room (guest bedroom/suite/bathroom), lobby (reception/lounge/bar), "
    "restaurant_dining (hotel dining room/breakfast area), or food_closeup (clean plated meal/buffet table). "
    "REJECT ('reject') ANY: logo/wordmark/emblem/crest/badge, promotional banner/overlay text/graphic/collage, "
    "menu/flyer/poster/certificate/brochure/QR code, map/floor plan/diagram/screenshot, "
    "portrait/headshot/staff/chef/couple/people posing as the main subject, "
    "blank/solid/dark/blurry/corrupt image, stock clipart, wedding/conference flyer, or unrelated non-hotel scene "
    "(random church/monument/city street/product photo). "
    "If you have ANY doubt whatsoever, return verdict='unsure'. Never guess 'keep'."
)

_tls = threading.local()
_host_locks_guard = threading.Lock()
_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_robots_lock = threading.Lock()
_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}


def _get_session() -> requests.Session:
    s = getattr(_tls, "sess", None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({
            "User-Agent": BOT_UA,
            "Accept-Language": "en-US,en;q=0.9",
        })
        setattr(_tls, "sess", s)
    return s


def _get_host_lock(host: str) -> threading.Lock:
    with _host_locks_guard:
        lk = _host_locks.get(host)
        if lk is None:
            lk = threading.Lock()
            _host_locks[host] = lk
        return lk


def _host_pacing_enter(host: str, min_gap: float = 0.25) -> threading.Lock:
    lk = _get_host_lock(host)
    lk.acquire()
    with _host_locks_guard:
        last = _host_last.get(host, 0.0)
    wait = min_gap - (time.monotonic() - last)
    if wait > 0:
        time.sleep(min(wait, 2.0))
    return lk


def _host_pacing_exit(host: str, lk: threading.Lock) -> None:
    with _host_locks_guard:
        _host_last[host] = time.monotonic()
    lk.release()


def _is_chain_domain(url_or_dom: str) -> bool:
    rdom = _reg_domain(url_or_dom) if "://" in (url_or_dom or "") else (url_or_dom or "").lower().removeprefix("www.")
    if not rdom:
        return False
    if rdom in CHAIN_DOMAINS:
        return True
    dom = _domain_of(url_or_dom) if "://" in (url_or_dom or "") else rdom
    return any(dom == cd or dom.endswith("." + cd) for cd in CHAIN_DOMAINS)


def _robots_ok(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(url or "")
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        origin = f"{p.scheme}://{p.netloc}"
        with _robots_lock:
            rp = _robots_cache.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            lk = _host_pacing_enter(p.netloc.lower(), 0.20)
            try:
                resp = _get_session().get(origin + "/robots.txt", timeout=(6, 8), allow_redirects=True)
                if resp.status_code == 200 and len(resp.text) < 500_000:
                    rp.parse(resp.text.splitlines())
                elif resp.status_code in (401, 403):
                    rp.disallow_all = True
                else:
                    rp.allow_all = True
            except Exception:
                rp.allow_all = True
            finally:
                _host_pacing_exit(p.netloc.lower(), lk)
            with _robots_lock:
                _robots_cache[origin] = rp
        return rp.can_fetch("GFHotelIndexBot", url) and rp.can_fetch("*", url)
    except Exception:
        return False


def _fetch_site_json(url: str, timeout: tuple[float, float] = (8.0, 20.0), retries: int = 3) -> Any:
    last_err: Exception | None = None
    for k in range(retries):
        try:
            r = _get_session().get(url, timeout=timeout, headers={"Accept": "application/json"})
            if r.status_code in (429, 500, 502, 503, 504) and k + 1 < retries:
                time.sleep(1.2 * (k + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as ex:
            last_err = ex
            if k + 1 < retries:
                time.sleep(1.0 * (k + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}")


def _fetch_site_text(url: str, timeout: tuple[float, float] = (8.0, 20.0), retries: int = 3) -> str:
    last_err: Exception | None = None
    for k in range(retries):
        try:
            r = _get_session().get(url, timeout=timeout, headers={"Accept": "text/html,application/xml;q=0.9,*/*;q=0.8"})
            if r.status_code in (429, 500, 502, 503, 504) and k + 1 < retries:
                time.sleep(1.2 * (k + 1))
                continue
            r.raise_for_status()
            return r.text
        except Exception as ex:
            last_err = ex
            if k + 1 < retries:
                time.sleep(1.0 * (k + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}")


def _download_img_polite(
    url: str,
    referer: str | None = None,
    timeout: tuple[float, float] = (6.0, 12.0),
    max_bytes: int = 8_000_000,
    min_gap: float = 0.22,
    is_self: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {"url": url, "status": 0, "mime": "", "bytes_len": 0, "raw": b"", "err": ""}
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        out["err"] = "bad_url"
        return out
    eff_max = min(max_bytes, 5_242_880) if parsed.scheme == "http" and not is_self else max_bytes
    hdrs: dict[str, str] = {"Accept": IMG_ACCEPT}
    if referer:
        hdrs["Referer"] = referer
    elif not is_self:
        ori = origin_referer(url)
        if ori:
            hdrs["Referer"] = ori

    lk = _host_pacing_enter(host, 0.04 if is_self else min_gap)
    try:
        r = _get_session().get(url, timeout=timeout, stream=True, headers=hdrs, allow_redirects=True)
        out["status"] = r.status_code
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        out["mime"] = ct
        if not r.ok:
            r.close()
            out["err"] = f"http_{r.status_code}"
            return out
        if ct and ("svg" in ct or "html" in ct or ct.startswith("text/") or "json" in ct or "xml" in ct or "avif" in ct):
            r.close()
            out["err"] = f"bad_mime_{ct}"
            return out
        cl = r.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > eff_max:
            r.close()
            out["err"] = "too_large"
            return out
        buf = bytearray()
        deadline = time.monotonic() + 20.0
        for ch in r.iter_content(chunk_size=65536):
            buf.extend(ch)
            if time.monotonic() > deadline:
                r.close()
                out["err"] = "slow_body"
                return out
            if len(buf) > eff_max:
                r.close()
                out["err"] = "too_large"
                return out
        r.close()
        raw = bytes(buf)
        out["bytes_len"] = len(raw)
        if not raw:
            out["err"] = "empty"
            return out
        out["raw"] = raw
        return out
    except requests.exceptions.SSLError:
        out["err"] = "tls_err"
    except requests.exceptions.Timeout:
        out["err"] = "timeout"
    except requests.exceptions.ConnectionError as ex:
        s = str(ex).lower()
        out["err"] = "dns_err" if ("nameresolution" in s or "name or service" in s) else "conn_err"
    except Exception as ex:
        out["err"] = f"err:{str(ex)[:50]}"
    finally:
        _host_pacing_exit(host, lk)
    return out


def _make_thumb_b64(raw: bytes, max_side: int = 384, quality: int = 76) -> str:
    with Image.open(io.BytesIO(raw)) as im0:
        im = ImageOps.exif_transpose(im0).convert("RGB")
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _extract_gal_from_hotel_html(page_html: str) -> list[dict[str, str]]:
    """Extract [{url, px}] from a /hotel/{slug} page's .gal data-imgs & data-pxs attributes."""
    m_im = re.search(r'class="gal\b[^"]*"[^>]*data-imgs="([^"]+)"', page_html)
    m_px = re.search(r'class="gal\b[^"]*"[^>]*data-pxs="([^"]+)"', page_html)
    if not m_im:
        return []
    try:
        imgs = json.loads(html.unescape(m_im.group(1)))
        pxs = json.loads(html.unescape(m_px.group(1))) if m_px else []
    except Exception:
        return []
    out: list[dict[str, str]] = []
    for i, u in enumerate(imgs or []):
        if isinstance(u, str) and u:
            out.append({"url": u, "px": pxs[i] if i < len(pxs) and isinstance(pxs[i], str) else ""})
    return out


def _fetch_hotel_api(base_url: str, slug: str) -> dict[str, Any]:
    try:
        d = _fetch_site_json(f"{base_url}/api/v1/hotel/{urllib.parse.quote(slug)}", timeout=(8.0, 15.0), retries=2)
        return {
            "slug": slug,
            "name": str(d.get("name") or ""),
            "city": str(d.get("city") or ""),
            "country": str(d.get("country") or ""),
            "country_code": str(d.get("country_code") or ""),
            "address": str(d.get("address") or ""),
            "lat": d.get("lat"),
            "lon": d.get("lon"),
            "official_website": str(d.get("official_website") or ""),
            "source_url": str(d.get("source_url") or ""),
            "badge": str(d.get("evidence") or ""),
        }
    except Exception as ex:
        return {"slug": slug, "api_err": str(ex)[:80]}


# ---------------- Subcommand 1: B0-SNAPSHOT ----------------

def cmd_b0_snapshot(args: argparse.Namespace) -> None:
    t0 = time.time()
    base = args.base_url.rstrip("/")
    os.makedirs(args.out_dir, exist_ok=True)
    print(f"[b0-snapshot] Fetching sitemap from {base}...", flush=True)
    idx_xml = _fetch_site_text(f"{base}/sitemap.xml", timeout=(10.0, 30.0))
    root = ET.fromstring(idx_xml)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    sm_locs = [
        loc.text.strip()
        for loc in root.findall(".//s:sitemap/s:loc", ns)
        if loc.text and "/sitemap-hotels-en-" in loc.text
    ]
    slugs: list[str] = []
    for sm in sm_locs:
        sm_xml = _fetch_site_text(sm, timeout=(10.0, 30.0))
        sroot = ET.fromstring(sm_xml)
        for loc in sroot.findall(".//s:url/s:loc", ns):
            if loc.text and "/hotel/" in loc.text:
                sl = urllib.parse.unquote(loc.text.split("/hotel/", 1)[1].split("?", 1)[0].strip("/"))
                if sl:
                    slugs.append(sl)
    slugs = list(dict.fromkeys(slugs))
    print(f"[b0-snapshot] Found {len(slugs)} unique hotel slugs across {len(sm_locs)} sitemaps.", flush=True)

    no_img_slugs: list[str] = []
    has_img_items: list[dict[str, str]] = []
    for i in range(0, len(slugs), 30):
        chunk = slugs[i : i + 30]
        qs = urllib.parse.urlencode({"s": ",".join(chunk)})
        data = _fetch_site_json(f"{base}/api/cards?{qs}", timeout=(8.0, 25.0))
        cards = data.get("cards") or []
        by_s = {str(c.get("slug") or ""): c for c in cards}
        for sl in chunk:
            c = by_s.get(sl)
            if not c:
                no_img_slugs.append(sl)
                continue
            img = str(c.get("img") or "").strip()
            px = str(c.get("px") or "").strip()
            if img:
                has_img_items.append({"slug": sl, "img": img, "px": px})
            else:
                no_img_slugs.append(sl)
        if (i // 30) % 50 == 0:
            print(f"[b0-snapshot] /api/cards {min(i + 30, len(slugs))}/{len(slugs)} no_img={len(no_img_slugs)} has_img={len(has_img_items)}", flush=True)
        time.sleep(0.03)

    print(f"[b0-snapshot] Fetching /api/v1/hotel metadata for {len(no_img_slugs)} no_img hotels...", flush=True)
    no_img_meta: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for k, meta in enumerate(ex.map(lambda sl: _fetch_hotel_api(base, sl), no_img_slugs), 1):
            no_img_meta.append(meta)
            if k % 250 == 0 or k == len(no_img_slugs):
                print(f"[b0-snapshot] metadata {k}/{len(no_img_slugs)}", flush=True)

    manifest = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "base_url": base,
        "total_slugs": len(slugs),
        "has_img_count": len(has_img_items),
        "no_img_count": len(no_img_meta),
        "has_img_items": has_img_items,
        "no_img_meta": no_img_meta,
    }
    out_path = os.path.join(args.out_dir, "b0_manifest.json.gz")
    with gzip.open(out_path, "wt", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False)
    print(f"[b0-snapshot] Done in {time.time() - t0:.1f}s -> {out_path}", flush=True)


# ---------------- Subcommand 2: B0-DEAD-SHARD ----------------

def cmd_b0_dead_shard(args: argparse.Namespace) -> None:
    t0 = time.time()
    base = args.base_url.rstrip("/")
    with gzip.open(args.manifest, "rt", encoding="utf-8") as f:
        manifest = json.load(f)
    items: list[dict[str, str]] = [
        it for i, it in enumerate(manifest["has_img_items"]) if i % args.num_shards == args.shard_idx
    ]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    print(f"[b0-dead-shard {args.shard_idx}] Checking {len(items)} photo-having hotels...", flush=True)

    def probe_one_url(raw_u: str, px_rel: str) -> tuple[bool, str, str, str, str]:
        """Return (alive, via, err, sha256, dhash)."""
        is_rel = raw_u.startswith("/")
        dl_u = (base + raw_u) if is_rel else raw_u
        dl = _download_img_polite(dl_u, timeout=(5.0, 10.0), max_bytes=6_000_000, min_gap=0.18, is_self=is_rel)
        if not dl["err"] and dl["raw"]:
            px_info = inspect_pixels(dl["raw"])
            if not px_info["hard_bad"] and px_info["width"] >= 200:
                return True, "direct", "", px_info["sha256"], px_info["dhash"]
            direct_err = px_info["reject_reason"] or "bad_img"
        else:
            direct_err = dl["err"]

        # Cross-check via Worker /img/ proxy per GORSEL-SORUNLARI §1.3
        if px_rel and not is_rel:
            px_url = base + px_rel
            dl2 = _download_img_polite(px_url, timeout=(6.0, 10.0), max_bytes=5_242_880, min_gap=0.04, is_self=True)
            if dl2["err"] in ("timeout", "http_500", "http_502", "http_503", "http_504"):
                time.sleep(2.0)
                dl2 = _download_img_polite(px_url, timeout=(6.0, 10.0), max_bytes=5_242_880, min_gap=0.04, is_self=True)
            if not dl2["err"] and dl2["raw"]:
                px_info2 = inspect_pixels(dl2["raw"])
                if not px_info2["hard_bad"] and px_info2["width"] >= 200:
                    return True, "worker_px", "", px_info2["sha256"], px_info2["dhash"]
                return False, "both_failed", f"{direct_err}|px:{px_info2['reject_reason'] or 'bad_img'}", "", ""
            return False, "both_failed", f"{direct_err}|px:{dl2['err']}", "", ""
        return False, "direct_failed", direct_err, "", ""

    def check_hotel(it: dict[str, str]) -> dict[str, Any]:
        slug = it["slug"]
        alive, via, err, sha, dh = probe_one_url(it["img"], it.get("px", ""))
        if alive:
            return {"slug": slug, "status": "alive" if via == "direct" else "alive_via_worker", "sha256": sha, "dhash": dh}
        # Cover failed both direct and Worker proxy -> check ALL gallery slots on /hotel/{slug}
        try:
            page_html = _fetch_site_text(f"{base}/hotel/{urllib.parse.quote(slug)}", timeout=(8.0, 15.0), retries=2)
            slots = _extract_gal_from_hotel_html(page_html)
        except Exception as ex:
            return {"slug": slug, "status": "hotel_page_err", "cover_err": err, "page_err": str(ex)[:60]}
        if not slots:
            meta = _fetch_hotel_api(base, slug)
            return {"slug": slug, "status": "all_dead", "cover_err": err, "slot_errs": [err], "meta": meta}

        slot_errs = [err]
        first_cov = it["img"]
        for sl in slots[:5]:
            if sl["url"] == first_cov:
                continue
            al2, via2, err2, sha2, dh2 = probe_one_url(sl["url"], sl.get("px", ""))
            if al2:
                return {"slug": slug, "status": "partial_dead", "alive_via": via2, "sha256": sha2, "dhash": dh2, "cover_err": err}
            slot_errs.append(err2)
        meta = _fetch_hotel_api(base, slug)
        return {"slug": slug, "status": "all_dead", "cover_err": err, "slot_errs": slot_errs, "slot_count": len(slots), "meta": meta}

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    counts: collections.Counter[str] = collections.Counter()
    with gzip.open(args.out, "wt", encoding="utf-8") as fout:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for k, rec in enumerate(ex.map(check_hotel, items), 1):
                counts[rec["status"]] += 1
                fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if k % 150 == 0 or k == len(items):
                    print(f"[b0-dead-shard {args.shard_idx}] {k}/{len(items)} ({time.time()-t0:.1f}s) {dict(counts)}", flush=True)


# ---------------- Subcommand 3: B0-AGGREGATE ----------------

def cmd_b0_aggregate(args: argparse.Namespace) -> None:
    os.makedirs(args.out_dir, exist_ok=True)
    with gzip.open(args.manifest, "rt", encoding="utf-8") as f:
        manifest = json.load(f)

    status_counts: collections.Counter[str] = collections.Counter()
    existing_sha: dict[str, str] = {}
    existing_dhash: dict[str, str] = {}
    all_dead_targets: list[dict[str, Any]] = []

    for sf in sorted(glob.glob(args.shards_glob)):
        with gzip.open(sf, "rt", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                st = rec["status"]
                status_counts[st] += 1
                if rec.get("sha256"):
                    existing_sha.setdefault(rec["sha256"], rec["slug"])
                if rec.get("dhash"):
                    existing_dhash.setdefault(rec["dhash"], rec["slug"])
                if st == "all_dead":
                    meta = rec.get("meta") or {"slug": rec["slug"]}
                    web = (meta.get("official_website") or "").strip()
                    has_web = bool(web and not is_ota_host(web))
                    all_dead_targets.append({
                        **meta,
                        "is_all_dead": True,
                        "initial_reason": "hepsi ölü" if has_web else "hepsi ölü",
                        "slot_errs": rec.get("slot_errs") or [],
                        "slot_count": rec.get("slot_count") or 1,
                    })

    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    chain_counts: collections.Counter[str] = collections.Counter()

    for meta in manifest["no_img_meta"]:
        sl = meta["slug"]
        if sl in seen:
            continue
        seen.add(sl)
        web = (meta.get("official_website") or "").strip()
        has_web = bool(web and not is_ota_host(web))
        if has_web and _is_chain_domain(web):
            chain_counts[_reg_domain(web)] += 1
        targets.append({
            **meta,
            "is_all_dead": False,
            "initial_reason": "hiç yok" if has_web else "site yok",
        })

    for meta in all_dead_targets:
        sl = meta["slug"]
        if sl in seen:
            continue
        seen.add(sl)
        web = (meta.get("official_website") or "").strip()
        if web and not is_ota_host(web) and _is_chain_domain(web):
            chain_counts[_reg_domain(web)] += 1
        targets.append(meta)

    with gzip.open(os.path.join(args.out_dir, "b0_targets.json.gz"), "wt", encoding="utf-8") as f:
        json.dump(targets, f, ensure_ascii=False)
    with gzip.open(os.path.join(args.out_dir, "b0_existing_hashes.json.gz"), "wt", encoding="utf-8") as f:
        json.dump({"sha256": existing_sha, "dhash": existing_dhash}, f)

    csv_path = os.path.join(args.out_dir, "fotografsiz_b0.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slug", "site", "sebep"])
        for t in sorted(targets, key=lambda x: x["slug"]):
            w.writerow([t["slug"], t.get("official_website") or "", t["initial_reason"]])

    summary = {
        "total_slugs": manifest["total_slugs"],
        "has_img_count": manifest["has_img_count"],
        "no_img_count": manifest["no_img_count"],
        "existing_probe_counts": dict(status_counts),
        "all_dead_count": len(all_dead_targets),
        "total_targets": len(targets),
        "targets_with_site": sum(1 for t in targets if (t.get("official_website") or "") and not is_ota_host(t.get("official_website") or "")),
        "targets_site_yok": sum(1 for t in targets if not ((t.get("official_website") or "") and not is_ota_host(t.get("official_website") or ""))),
        "existing_unique_sha256": len(existing_sha),
        "existing_unique_dhash": len(existing_dhash),
        "top_chain_domains": chain_counts.most_common(20),
    }
    with open(os.path.join(args.out_dir, "b0_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


# ---------------- Subcommand 4: B12-SHARD (Own Websites + Chains) ----------------

class ExtendedCandidateParser(HTMLParser):
    """Deep extractor: <img>/srcset/data-*, <picture>, data-bg*, JSON-LD, __NEXT_DATA__, __NUXT__, inline slider JSON, og:image, 14-lang subpages."""

    def __init__(self, base_url: str, reg_dom: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.reg_dom = reg_dom
        self.primary_urls: list[str] = []
        self.bg_attr_urls: list[str] = []
        self.jsonld_urls: list[str] = []
        self.script_urls: list[str] = []
        self.meta_urls: list[str] = []
        self.subpages: list[tuple[int, str]] = []
        self.sitemap_hints: list[str] = []
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.text_parts: list[str] = []
        self._in_title = False
        self._in_h1 = False
        self._in_skip_txt = 0
        self._in_jsonld = False
        self._in_script = False
        self._is_next_or_nuxt = False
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
        if (w and w <= 30) or (h and h <= 30):
            return True
        has_ss = allow_ss or bool(a.get("data-srcset") or a.get("srcset"))
        if not has_ss and ((w and w < 300) or (h and h < 180)):
            return True
        return False

    def _from_img_attrs(self, a: dict[str, str]) -> str:
        if self._bad_img_attrs(a):
            return ""
        alt, cls, eid = a.get("alt", ""), a.get("class", ""), a.get("id", "")
        for ssk in ("data-srcset", "srcset"):
            ss = a.get(ssk) or ""
            if ss:
                for u, _ in parse_srcset(ss):
                    if not is_bad_candidate_url(u, alt=alt, cls=cls, elem_id=eid):
                        return u
        for k in ("data-full", "data-hi-res-src", "data-original", "data-lazy-src", "data-lazy", "data-src", "data-bg", "src"):
            v = (a.get(k) or "").strip()
            if v and not is_bad_candidate_url(v, alt=alt, cls=cls, elem_id=eid):
                return v
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs if k}
        if t in ("script", "style", "noscript", "svg"):
            self._in_skip_txt += 1
        if t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
        # Check data-bg / data-background / style background-image on ANY element
        for bk in ("data-bg", "data-background", "data-background-image", "data-bg-src", "data-image", "data-hero"):
            bv = (a.get(bk) or "").strip()
            if bv and re.search(r"\.(?:jpe?g|webp|png)(?:$|[?#])", bv, re.I) and not is_bad_candidate_url(bv):
                self.bg_attr_urls.append(bv)
        st_attr = a.get("style") or ""
        if "url(" in st_attr.lower():
            for m in re.finditer(r'url\(["\']?([^"\')]+\.(?:jpe?g|webp|png)[^"\')]*)', st_attr, re.I):
                self.bg_attr_urls.append(m.group(1))
        if t == "a":
            href = (a.get("href") or "").strip()
            if href:
                self._cur_a_href = href
                self._cur_a_txt = []
                # Lightbox href pointing straight to full image
                if re.search(r"\.(?:jpe?g|webp|png)(?:$|[?#])", href, re.I) and not is_bad_candidate_url(href):
                    self.primary_urls.append(href)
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
            sid = a.get("id", "")
            self._in_script = True
            self._buf = []
            self._in_jsonld = "ld+json" in st
            self._is_next_or_nuxt = sid in ("__NEXT_DATA__", "__NUXT_DATA__") or "application/json" in st
        elif t == "picture":
            self._in_picture = True
            self._pic_sources = []
            self._pic_img = None
        elif t == "source" and self._in_picture:
            st = a.get("type", "").lower()
            if "svg" not in st and "gif" not in st and "avif" not in st:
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
        if self._in_script:
            if len(self._buf) < 400:
                self._buf.append(data)
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if not self._in_skip_txt and len(self.text_parts) < 1500:
            s = data.strip()
            if s:
                self.text_parts.append(s)
        if self._cur_a_href is not None:
            self._cur_a_txt.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg") and self._in_skip_txt > 0:
            self._in_skip_txt -= 1
        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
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
                    and (SUBPAGE_14_RE.search(path_low) or SUBPAGE_14_RE.search(txt))
                ):
                    sc = 2 if (SUBPAGE_14_STRONG_RE.search(path_low) or SUBPAGE_14_STRONG_RE.search(txt)) else 1
                    self.subpages.append((sc, joined.split("#", 1)[0]))
        elif t == "script" and self._in_script:
            raw = "".join(self._buf).strip()
            self._in_script = False
            self._buf = []
            if self._in_jsonld and raw:
                self.jsonld_urls.extend(extract_jsonld_images(raw))
            elif raw and len(raw) < 2_500_000 and (
                self._is_next_or_nuxt
                or "__NUXT__" in raw
                or re.search(r"(?:gallery|slides?|carousel|swiper|hero|images?)\s*[:=]", raw, re.I)
            ):
                for m in re.finditer(r'"((?:https?:)?\\?/\\?/[^"\\]{8,}\.(?:jpe?g|webp|png)(?:\?[^"\\]*)?)"', raw, re.I):
                    u = m.group(1).replace("\\/", "/")
                    if u.startswith("//"):
                        u = "https:" + u
                    self.script_urls.append(u)
                    if len(self.script_urls) >= 60:
                        break
            self._in_jsonld = False
            self._is_next_or_nuxt = False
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


def _hotel_name_tokens(name: str, city: str = "") -> tuple[list[str], list[str]]:
    """Return (distinctive_tokens, all_meaningful_tokens)."""
    city_toks = set(_norm_txt(city).split())
    all_toks = [t for t in _norm_txt(name).split() if len(t) >= 3 and t not in {"the", "and", "der", "die", "das", "les", "des", "del", "las", "los"}]
    dist = [t for t in all_toks if t not in GENERIC_LODGING_TOKENS and t not in city_toks]
    return dist, all_toks


def _page_matches_hotel(
    hotel_name: str,
    city: str,
    address: str,
    title: str,
    h1: str,
    body_txt: str,
    fin_url: str,
    domain_changed: bool,
    is_chain: bool,
) -> tuple[bool, str]:
    """Strict guard: never pull photos from a page that doesn't name THIS hotel."""
    dist, all_toks = _hotel_name_tokens(hotel_name, city)
    title_h1 = _norm_txt(" ".join([title, h1]))
    url_norm = _norm_txt(urllib.parse.unquote(urllib.parse.urlparse(fin_url).path))
    full_norm = _norm_txt(" ".join([title, h1, body_txt[:25000]]))
    city_norm = _norm_txt(city)
    addr_toks = [t for t in _norm_txt(address).split() if len(t) >= 4 and not t.isdigit()][:4]

    key_toks = dist if dist else all_toks
    if not key_toks:
        return True, "no_tokens"

    hits_full = sum(1 for t in key_toks if t in full_norm)
    hits_head = sum(1 for t in key_toks if (t in title_h1 or t in url_norm))
    need_full = 1 if len(key_toks) <= 2 else max(2, math.ceil(len(key_toks) * 0.5))

    city_hit = bool(city_norm and len(city_norm) >= 3 and (city_norm in full_norm or city_norm in url_norm))
    addr_hit = any(t in full_norm for t in addr_toks)

    if is_chain:
        # Chain property page must clearly name THIS hotel + city/location in title/h1/URL path
        if hits_head >= 1 and (city_hit or hits_full >= need_full):
            return True, "chain_property_match"
        return False, "chain_generic_page"

    if domain_changed:
        # Cross-domain redirect requires strong name AND (city or address) match
        if hits_full >= need_full and (city_hit or addr_hit):
            return True, "redirect_verified_same_hotel"
        return False, "redirect_different_domain"

    if hits_full >= need_full or hits_head >= 1:
        return True, "name_match"
    return False, "name_not_on_page"


def _extract_b_candidates(raw_html: str, final_url: str, reg_dom: str) -> dict[str, Any]:
    p = ExtendedCandidateParser(final_url, reg_dom)
    try:
        p.feed(raw_html or "")
        p.close()
    except Exception:
        pass
    css_bg = [
        m.group(1)
        for m in re.finditer(
            r"background(?:-image)?\s*:\s*url\([\"']?([^\"')]+\.(?:jpe?g|webp|png)[^\"')]*)",
            raw_html or "",
            re.I,
        )
    ]
    raw_list = p.primary_urls + p.bg_attr_urls + p.jsonld_urls + p.script_urls + css_bg + p.meta_urls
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
    sub_best: dict[str, int] = {}
    for sc, su in p.subpages:
        sub_best[su] = max(sub_best.get(su, 0), sc)
    top_subs = [u for u, _ in sorted(sub_best.items(), key=lambda x: (-x[1], len(x[0])))]
    return {
        "cands": clean,
        "subs": top_subs[:4],
        "sitemap_hints": p.sitemap_hints[:2],
        "title": " ".join(p.title_parts).strip(),
        "h1": " ".join(p.h1_parts).strip(),
        "body": " ".join(p.text_parts).strip(),
    }


def _fetch_html_polite_b(url: str, timeout: tuple[float, float] = (8.0, 14.0)) -> tuple[int, str, str, str]:
    """Single polite HTML fetch obeying robots.txt & per-host concurrency=1."""
    if not url or is_ota_host(url):
        return 403, url, "", "ota_host"
    if not _robots_ok(url):
        return 403, url, "", "robots_disallowed"
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return 0, url, "", "bad_url"
    lk = _host_pacing_enter(host, 0.25)
    try:
        r = _get_session().get(url, timeout=timeout, stream=True, allow_redirects=True, headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"})
        fin = str(r.url or url)
        st = r.status_code
        ct = (r.headers.get("content-type") or "").lower()
        if st in (401, 403, 429):
            r.close()
            return st, fin, "", "bot_blocked"
        if st != 200 or (ct and "html" not in ct and "xml" not in ct):
            r.close()
            return st, fin, "", f"http_{st}"
        buf = bytearray()
        deadline = time.monotonic() + 20.0
        for ch in r.iter_content(chunk_size=32768):
            buf.extend(ch)
            if time.monotonic() > deadline:
                r.close()
                return 0, url, "", "slow_body"
            if len(buf) >= 1_600_000:
                break
        r.close()
        txt = buf.decode(r.encoding or "utf-8", errors="replace")
        if CF_BLOCK_RE.search(txt):
            return 403, fin, "", "cf_challenge"
        return 200, fin, txt, "ok"
    except requests.exceptions.SSLError:
        return 0, url, "", "tls_err"
    except requests.exceptions.Timeout:
        return 0, url, "", "timeout"
    except requests.exceptions.ConnectionError as ex:
        s = str(ex).lower()
        return 0, url, "", "dns_err" if ("nameresolution" in s or "name or service" in s) else "conn_err"
    except Exception as ex:
        return 0, url, "", f"err:{str(ex)[:50]}"
    finally:
        _host_pacing_exit(host, lk)


def _fetch_sitemap_images_b(base_url: str, hints: list[str], hotel_name: str, is_chain: bool) -> list[str]:
    p = urllib.parse.urlparse(base_url)
    origin = f"{p.scheme}://{p.netloc}"
    targets = hints[:1] if hints else [origin + "/sitemap.xml"]
    dist, _ = _hotel_name_tokens(hotel_name)
    out: list[str] = []
    for sm in targets:
        if not _robots_ok(sm):
            continue
        parsed = urllib.parse.urlparse(sm)
        host = (parsed.hostname or "").lower()
        lk = _host_pacing_enter(host, 0.25)
        try:
            r = _get_session().get(sm, timeout=(6, 10), stream=True)
            if r.status_code != 200:
                r.close()
                continue
            buf = bytearray()
            deadline = time.monotonic() + 20.0
            for ch in r.iter_content(chunk_size=32768):
                buf.extend(ch)
                if time.monotonic() > deadline:
                    break
                if len(buf) >= 700_000:
                    break
            r.close()
            xml_txt = buf.decode(r.encoding or "utf-8", errors="replace")
            for m in re.finditer(r"<image:loc>\s*(https?://[^<\s]+)\s*</image:loc>", xml_txt, re.I):
                u = html.unescape(m.group(1)).strip()
                if is_bad_candidate_url(u):
                    continue
                if is_chain and dist and not any(t in _norm_txt(u) for t in dist):
                    continue
                out.append(u)
                if len(out) >= 15:
                    break
        except Exception:
            pass
        finally:
            _host_pacing_exit(host, lk)
    return out


class PolitePW:
    def __init__(self, enabled: bool = True, max_pages: int = 150) -> None:
        self.enabled = enabled
        self.max_pages = max_pages
        self.used = 0
        self._pw = None
        self._browser = None
        self._failed = False

    def _ensure(self) -> Any:
        if not self.enabled or self._failed:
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
                print(f"[pw] unavailable: {ex}", flush=True)
                self._failed = True
                return None
        return self._browser

    def render(self, url: str) -> tuple[list[str], str, str, str]:
        """Return (img_urls, title, h1, body_snippet)."""
        if not self.enabled or self._failed or self.used >= self.max_pages or not _robots_ok(url):
            return [], "", "", ""
        br = self._ensure()
        if not br:
            return [], "", "", ""
        self.used += 1
        ctx = None
        try:
            ctx = br.new_context(user_agent=BOT_UA, viewport={"width": 1280, "height": 800})
            pg = ctx.new_page()
            pg.set_default_timeout(9000)

            def on_route(route: Any) -> None:
                rt = route.request.resource_type
                ru = route.request.url.lower()
                if rt in ("font", "media") or any(k in ru for k in ("googletagmanager", "google-analytics", "doubleclick", "hotjar", "clarity")):
                    route.abort()
                else:
                    route.continue_()

            pg.route("**/*", on_route)
            pg.goto(url, wait_until="domcontentloaded", timeout=9000)
            pg.wait_for_timeout(1800)
            pg.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.5)")
            pg.wait_for_timeout(900)
            data = pg.evaluate("""() => {
                const res = [];
                for (const img of document.querySelectorAll('img')) {
                    const r = img.getBoundingClientRect();
                    if ((r.width && r.width < 220) || (r.height && r.height < 140)) continue;
                    const u = img.currentSrc || img.src || img.getAttribute('data-src') || '';
                    if (u) res.push(u);
                }
                for (const el of document.querySelectorAll('[style*="background"], [data-bg]')) {
                    const bg = getComputedStyle(el).backgroundImage || el.getAttribute('data-bg') || '';
                    const m = bg.match(/url\\(["']?(https?:[^"')]+)["']?\\)/i);
                    if (m) res.push(m[1]);
                }
                return {
                    urls: res,
                    title: document.title || '',
                    h1: (document.querySelector('h1') || {}).innerText || '',
                    body: ((document.body && document.body.innerText) || '').slice(0, 12000),
                };
            }""")
            if CF_BLOCK_RE.search(data.get("title", "") + " " + data.get("body", "")[:1000]):
                return [], "", "", ""
            seen: set[str] = set()
            clean: list[str] = []
            for u in data.get("urls") or []:
                us = str(u or "").strip()
                if us.startswith(("http://", "https://")) and not is_bad_candidate_url(us) and us not in seen:
                    seen.add(us)
                    clean.append(us)
            return clean[:24], data.get("title", ""), data.get("h1", ""), data.get("body", "")
        except Exception:
            return [], "", "", ""
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


def _url_variants(raw_web: str) -> list[str]:
    """Generate polite https / www fallback variants to try ONLY on DNS/TLS/conn failure."""
    w = (raw_web or "").strip()
    if not w:
        return []
    if not re.match(r"^https?://", w, re.I):
        w = "https://" + w
    p = urllib.parse.urlparse(w)
    host = p.netloc
    path_q = (p.path or "/") + (f"?{p.query}" if p.query else "")
    alt_host = host[4:] if host.lower().startswith("www.") else f"www.{host}"
    cands = [f"https://{host}{path_q}"]
    if p.scheme.lower() == "http":
        cands.append(f"http://{host}{path_q}")
    cands.append(f"https://{alt_host}{path_q}")
    if p.scheme.lower() == "http":
        cands.append(f"http://{alt_host}{path_q}")
    return list(dict.fromkeys(cands))


def cmd_b12_shard(args: argparse.Namespace) -> None:
    t0 = time.time()
    with gzip.open(args.targets, "rt", encoding="utf-8") as f:
        all_targets: list[dict[str, Any]] = json.load(f)
    shard_targets = [t for i, t in enumerate(all_targets) if i % args.num_shards == args.shard_idx]
    if args.limit and args.limit > 0:
        shard_targets = shard_targets[: args.limit]

    threads = min(4, max(1, os.cpu_count() or 2))
    print(f"[b12-shard {args.shard_idx}] Loading OpenCLIP (threads={threads}) for {len(shard_targets)} targets...", flush=True)
    vc = VisionClassifier(num_threads=threads)
    enable_pw = str(args.enable_playwright).lower() in ("1", "true", "yes")
    pw = PolitePW(enabled=enable_pw, max_pages=args.max_pw_pages)

    def score_cands(cands: list[str], referer: str, stage: str, used_pw: bool) -> list[dict[str, Any]]:
        dls = []
        for u in cands[:24]:
            dl = _download_img_polite(u, referer=referer, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.20)
            if not dl["err"] and dl["raw"]:
                dls.append(dl)
            if len(dls) >= 12:
                break
        if not dls:
            return []
        pils, dims, idxs = [], [], []
        for idx, dl in enumerate(dls):
            px = inspect_pixels(dl["raw"])
            dl["px"] = px
            if px["hard_bad"] or px["width"] < 600 or px["height"] < 360:
                continue
            if not (0.55 <= px["aspect"] <= 2.8) or px["gray_entropy"] < 3.2 or px["rgb_std"] < 12.0:
                continue
            try:
                with Image.open(io.BytesIO(dl["raw"])) as im0:
                    im = ImageOps.exif_transpose(im0).convert("RGB").copy()
                pils.append(im)
                dims.append((px["width"], px["height"]))
                idxs.append(idx)
            except Exception:
                continue
        if not pils:
            return []
        vlist = vc.classify_batch(pils, dims)
        kept: list[dict[str, Any]] = []
        seen_sha: set[str] = set()
        seen_dh: list[str] = []
        ranked = sorted(zip(idxs, vlist), key=lambda p: -float(p[1].get("hero_score") or 0.0))
        for idx, vis in ranked:
            if vis.get("verdict") == "reject":
                continue
            if float(vis.get("p_good") or 0.0) < 0.50 or float(vis.get("p_bad") or 0.0) > 0.35:
                continue
            if float(vis.get("p_person") or 0.0) > 0.30 or float(vis.get("p_logo") or 0.0) > 0.25:
                continue
            dl = dls[idx]
            px = dl["px"]
            sha = px["sha256"]
            dh = px["dhash"]
            if sha in seen_sha or any(hamming_dhash(dh, prev) <= 6 for prev in seen_dh):
                continue
            try:
                tb64 = _make_thumb_b64(dl["raw"], 384, 76)
            except Exception:
                continue
            seen_sha.add(sha)
            seen_dh.append(dh)
            kept.append({
                "url": dl["url"],
                "w": int(px["width"]),
                "h": int(px["height"]),
                "sha256": sha,
                "dhash": dh,
                "mime": dl["mime"],
                "kb": round(dl["bytes_len"] / 1024, 1),
                "stage": stage,
                "used_pw": used_pw,
                "clip_top": vis.get("top_group", ""),
                "clip_p_good": round(float(vis.get("p_good") or 0.0), 3),
                "clip_p_bad": round(float(vis.get("p_bad") or 0.0), 3),
                "hero_score": round(float(vis.get("hero_score") or 0.0), 3),
                "thumb_b64": tb64,
            })
            if len(kept) >= 6:
                break
        return kept

    def process_static(h: dict[str, Any]) -> dict[str, Any]:
        slug = h["slug"]
        web = (h.get("official_website") or "").strip()
        is_all_dead = bool(h.get("is_all_dead"))
        default_reason = "hepsi ölü" if is_all_dead else "hiç yok"
        rec: dict[str, Any] = {
            "slug": slug,
            "name": h.get("name", ""),
            "city": h.get("city", ""),
            "country_code": h.get("country_code", ""),
            "site": web,
            "is_all_dead": is_all_dead,
            "stage": "B2" if _is_chain_domain(web) else "B1",
            "status": "none",
            "reason": default_reason,
            "accepted": [],
        }
        if slug in EXCLUDED_SQL_SLUGS:
            rec["status"] = "excluded_iris"
            rec["reason"] = "hepsi ölü"
            return rec
        if not web or is_ota_host(web):
            rec["status"] = "no_site"
            rec["reason"] = "site yok" if not is_all_dead else "hepsi ölü"
            return rec

        variants = _url_variants(web)
        st, fin_url, home_html, h_status = 0, web, "", ""
        for vu in variants:
            st, fin_url, home_html, h_status = _fetch_html_polite_b(vu)
            if st == 200 and home_html:
                break
            # NEVER retry after 403/429/CF/robots block!
            if h_status in ("bot_blocked", "robots_disallowed", "cf_challenge", "ota_host"):
                break
            if h_status not in ("dns_err", "tls_err", "conn_err", "timeout"):
                break

        if h_status in ("bot_blocked", "robots_disallowed", "cf_challenge"):
            is_ch = _is_chain_domain(web) or _is_chain_domain(fin_url)
            rec["status"] = "blocked"
            rec["reason"] = "izinli yol gerek" if is_ch else "site engelli"
            rec["http_status"] = st
            return rec
        if st != 200 or not home_html:
            rec["status"] = f"fetch_fail:{h_status}"
            rec["reason"] = default_reason
            return rec

        is_chain = _is_chain_domain(web) or _is_chain_domain(fin_url)
        rec["stage"] = "B2" if is_chain else "B1"
        rdom_orig = _reg_domain(web)
        rdom_fin = _reg_domain(fin_url)
        dom_changed = bool(rdom_orig and rdom_fin and rdom_orig != rdom_fin)

        ext = _extract_b_candidates(home_html, fin_url, rdom_fin or rdom_orig)
        head_txt = " ".join([ext["title"], ext["h1"], ext["body"][:2500]])
        if HOTEL_CLOSED_RE.search(head_txt):
            rec["status"] = "closed"
            rec["reason"] = "kapalı yazıyor"
            return rec

        matched, m_why = _page_matches_hotel(
            h.get("name", ""), h.get("city", ""), h.get("address", ""),
            ext["title"], ext["h1"], ext["body"], fin_url, dom_changed, is_chain,
        )
        if not matched:
            rec["status"] = m_why
            rec["reason"] = "başka alana yönleniyor" if m_why in ("redirect_different_domain", "chain_generic_page") else default_reason
            return rec

        cands = list(ext["cands"])
        # Crawl up to 4 internal subpages (gallery, rooms, hotel, restaurant)
        for su in ext["subs"][:4]:
            if len(cands) >= 24:
                break
            sst, sfin, shtml, _ = _fetch_html_polite_b(su, timeout=(6.0, 10.0))
            if sst == 200 and shtml:
                sext = _extract_b_candidates(shtml, sfin, rdom_fin or rdom_orig)
                for cu in sext["cands"]:
                    if cu not in cands:
                        cands.append(cu)
        if len(cands) < 6:
            for cu in _fetch_sitemap_images_b(fin_url, ext["sitemap_hints"], h.get("name", ""), is_chain):
                if cu not in cands:
                    cands.append(cu)

        # Defer Playwright render cleanly to main thread if <3 static candidates
        if len(cands) < 3 and enable_pw:
            rec["_pw_url"] = fin_url
            rec["_static_cands"] = cands
            rec["_dom_changed"] = dom_changed
            rec["_is_chain"] = is_chain
            rec["_meta"] = h
            return rec

        if not cands:
            rec["status"] = "no_cands"
            return rec
        kept = score_cands(cands, fin_url, rec["stage"], used_pw=False)
        rec["accepted"] = kept
        rec["status"] = f"cand_{len(kept)}" if kept else "cands_rejected"
        return rec

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    counts: collections.Counter[str] = collections.Counter()
    try:
        with gzip.open(args.out, "wt", encoding="utf-8") as fout:
            chunk_sz = 32
            for start in range(0, len(shard_targets), chunk_sz):
                batch = shard_targets[start : start + chunk_sz]
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                    recs = list(ex.map(process_static, batch))
                for rec in recs:
                    pw_url = rec.pop("_pw_url", "")
                    if pw_url:
                        sc = rec.pop("_static_cands", [])
                        dm_chg = rec.pop("_dom_changed", False)
                        is_ch = rec.pop("_is_chain", False)
                        meta = rec.pop("_meta", {})
                        p_urls, p_title, p_h1, p_body = pw.render(pw_url)
                        if HOTEL_CLOSED_RE.search(" ".join([p_title, p_h1, p_body[:2500]])):
                            rec["status"] = "closed"
                            rec["reason"] = "kapalı yazıyor"
                        elif p_urls:
                            ok_p, _ = _page_matches_hotel(
                                meta.get("name", ""), meta.get("city", ""), meta.get("address", ""),
                                p_title, p_h1, p_body, pw_url, dm_chg, is_ch,
                            )
                            if ok_p:
                                merged = list(sc)
                                for u in p_urls:
                                    if u not in merged:
                                        merged.append(u)
                                kept = score_cands(merged, pw_url, rec["stage"], used_pw=True)
                                rec["accepted"] = kept
                                rec["status"] = f"cand_pw_{len(kept)}" if kept else "pw_rejected"
                            else:
                                rec["status"] = "pw_name_mismatch"
                        else:
                            rec["status"] = "no_cands_pw"
                    st_key = "found" if rec.get("accepted") else rec["reason"]
                    counts[st_key] += 1
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                print(f"[b12-shard {args.shard_idx}] {min(start+chunk_sz, len(shard_targets))}/{len(shard_targets)} ({time.time()-t0:.1f}s) pw={pw.used} {dict(counts)}", flush=True)
    finally:
        pw.close()


# ---------------- Subcommand 5: B3-WIKI-TRIAL (200 Hotels) ----------------

def _wikidata_lodging_match(h: dict[str, Any]) -> list[dict[str, Any]]:
    lat, lon = h.get("lat"), h.get("lon")
    name = (h.get("name") or "").strip()
    cc = (h.get("country_code") or "").upper()
    city = (h.get("city") or "").strip()
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or not name:
        return []
    is_chain = _is_chain_domain(h.get("official_website") or "")
    dist_toks, all_toks = _hotel_name_tokens(name, city)
    if is_chain and not dist_toks and not city:
        return []

    sparql = f"""
    SELECT ?item ?itemLabel ?coord ?img ?countryCode WHERE {{
      SERVICE wikibase:around {{
        ?item wdt:P625 ?coord .
        bd:serviceParam wikibase:center "Point({lon:.6f} {lat:.6f})"^^geo:wktLiteral .
        bd:serviceParam wikibase:radius "0.15" .
      }}
      ?item wdt:P31/wdt:P279* ?cls .
      VALUES ?cls {{ wd:Q27686 wd:Q63099748 wd:Q367914 wd:Q217107 wd:Q1302287 wd:Q12339784 }}
      ?item wdt:P18 ?img .
      OPTIONAL {{ ?item wdt:P17 ?country . ?country wdt:P297 ?countryCode . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,it,es,fr,de,pt,nl,pl,sv,tr,ru". }}
    }} LIMIT 10
    """
    lk = _host_pacing_enter("query.wikidata.org", 0.65)
    try:
        r = _get_session().get(
            "https://query.wikidata.org/sparql",
            params={"query": sparql, "format": "json"},
            timeout=(8, 20),
            headers={"Accept": "application/sparql-results+json"},
        )
        if r.status_code != 200:
            return []
        bindings = (r.json().get("results") or {}).get("bindings") or []
    except Exception:
        return []
    finally:
        _host_pacing_exit("query.wikidata.org", lk)

    matched_files: list[dict[str, Any]] = []
    name_norm = _norm_txt(name)
    for b in bindings:
        lbl = (b.get("itemLabel") or {}).get("value", "")
        coord = (b.get("coord") or {}).get("value", "")
        img_url = (b.get("img") or {}).get("value", "")
        icc = (b.get("countryCode") or {}).get("value", "").upper()
        if cc and icc and cc != icc:
            continue
        mc = re.search(r"Point\(([-\d.]+)\s+([-\d.]+)\)", coord)
        if not mc:
            continue
        wlon, wlat = float(mc.group(1)), float(mc.group(2))
        d_m = _haversine_km(lat, lon, wlat, wlon) * 1000.0
        if d_m > 150.0:
            continue
        lnorm = _norm_txt(lbl)
        sim = difflib.SequenceMatcher(None, name_norm, lnorm).ratio()
        toks_check = dist_toks if dist_toks else all_toks
        hits = sum(1 for t in toks_check if t in lnorm)
        if is_chain:
            city_ok = bool(city and _norm_txt(city) in lnorm)
            if not (hits >= 1 and city_ok) and sim < 0.85:
                continue
        else:
            if not ((hits >= 1 and hits / max(1, len(toks_check)) >= 0.6) or sim >= 0.78):
                continue
        # Extract Commons File: title from Special:FilePath URL
        fn = urllib.parse.unquote(img_url.rsplit("/", 1)[-1]).strip()
        if not fn or WIKI_BAD_FILE_RE.search(fn):
            continue
        matched_files.append({
            "file_title": "File:" + fn,
            "wd_item": (b.get("item") or {}).get("value", ""),
            "wd_label": lbl,
            "dist_m": round(d_m, 1),
            "sim": round(sim, 3),
        })

    if not matched_files:
        return []
    titles = list(dict.fromkeys(m["file_title"] for m in matched_files))[:5]
    lk2 = _host_pacing_enter("commons.wikimedia.org", 0.35)
    try:
        jr = _get_session().get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "titles": "|".join(titles),
                "prop": "imageinfo",
                "iiprop": "url|size|mime|extmetadata",
                "iiurlwidth": 1280,
            },
            timeout=(8, 15),
        )
        if jr.status_code != 200:
            return []
        pages = (jr.json().get("query") or {}).get("pages") or []
    except Exception:
        return []
    finally:
        _host_pacing_exit("commons.wikimedia.org", lk2)

    by_title = {m["file_title"]: m for m in matched_files}
    out: list[dict[str, Any]] = []
    for pg in pages:
        ii = (pg.get("imageinfo") or [None])[0]
        if not ii:
            continue
        mime = (ii.get("mime") or "").lower()
        if mime not in ("image/jpeg", "image/webp", "image/png"):
            continue
        w, h_px = int(ii.get("width") or 0), int(ii.get("height") or 0)
        if w < 600 or h_px < 360 or not (0.6 <= w / h_px <= 2.6):
            continue
        tu = ii.get("thumburl") or ii.get("url") or ""
        if "wikimedia.org" not in tu:
            continue
        md = ii.get("extmetadata") or {}
        lic = re.sub(r"<[^>]+>", "", (md.get("LicenseShortName") or {}).get("value", "")).strip()
        if not WIKI_LIC_OK_RE.match(lic):
            continue
        author = re.sub(r"<[^>]+>", "", (md.get("Artist") or {}).get("value", "")).strip()
        lic_url = (md.get("LicenseUrl") or {}).get("value", "")
        meta_m = by_title.get(pg.get("title", ""), {})
        out.append({
            "url": tu,
            "w": min(1280, w) if "/thumb/" in tu else w,
            "h": round(min(1280, w) * h_px / w) if "/thumb/" in tu else h_px,
            "source_page": ii.get("descriptionurl", ""),
            "license": lic,
            "license_url": lic_url,
            "author": author[:120],
            "wd_item": meta_m.get("wd_item", ""),
            "wd_label": meta_m.get("wd_label", ""),
            "dist_m": meta_m.get("dist_m", 999),
            "sim": meta_m.get("sim", 0),
        })
    return out[:2]


def _require_gemini_models() -> tuple[str, list[str]]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("FATAL: GEMINI_API_KEY is missing. B3/B4 Vision verification cannot be skipped!", file=sys.stderr, flush=True)
        sys.exit(1)
    models = _probe_gemini_models(api_key)
    pool = (models.get("lite") or []) + (models.get("flash") or [])
    if not pool:
        print(f"FATAL: No live Gemini Vision models available (probed={models}). Refusing to emit unverified photos!", file=sys.stderr, flush=True)
        sys.exit(1)
    print(f"[gemini] Available Vision model pool: {pool}", flush=True)
    return api_key, pool


def _build_grid_3x3(items: list[dict[str, Any]]) -> bytes:
    """Stitch up to 9 candidate thumbnails into a crisp 1152x1152 JPEG grid with bold 1..9 badges."""
    cell_sz = 384
    canvas = Image.new("RGB", (cell_sz * 3, cell_sz * 3), (245, 247, 250))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    except Exception:
        font = ImageFont.load_default()
    for idx, it in enumerate(items[:9]):
        r, c = divmod(idx, 3)
        x0, y0 = c * cell_sz, r * cell_sz
        raw = base64.b64decode(it["thumb_b64"])
        with Image.open(io.BytesIO(raw)) as im0:
            im = im0.convert("RGB")
            im.thumbnail((cell_sz - 12, cell_sz - 12), Image.Resampling.LANCZOS)
            px = x0 + (cell_sz - im.width) // 2
            py = y0 + (cell_sz - im.height) // 2
            canvas.paste(im, (px, py))
        draw.rectangle([x0 + 6, y0 + 6, x0 + 48, y0 + 48], fill=(12, 35, 64))
        draw.text((x0 + 18, y0 + 10), str(idx + 1), fill=(255, 255, 255), font=font)
        draw.rectangle([x0, y0, x0 + cell_sz - 1, y0 + cell_sz - 1], outline=(200, 210, 224), width=2)
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=86)
    return buf.getvalue()


def _verify_items_with_gemini_3x3(
    items: list[dict[str, Any]],
    api_key: str,
    model_pool: list[str],
    cache_path: str = "",
) -> dict[str, dict[str, Any]]:
    """Verify 100% of items (keyed by sha256) using Gemini Vision 3x3 sheets. FAILS LOUDLY on API failure."""
    cache: dict[str, dict[str, Any]] = {}
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}

    # Deduplicate by sha256 for Vision calls
    uniq: dict[str, dict[str, Any]] = {}
    for it in items:
        sha = it["sha256"]
        if sha not in cache and sha not in uniq:
            uniq[sha] = it
    todo = list(uniq.values())
    print(f"[gemini-3x3] Total={len(items)} cached={len(cache)} to_verify={len(todo)} grids={math.ceil(len(todo)/9)}", flush=True)

    m_idx = 0
    for start in range(0, len(todo), 9):
        chunk = todo[start : start + 9]
        grid_bytes = _build_grid_3x3(chunk)
        b64 = base64.b64encode(grid_bytes).decode("ascii")
        lines = [f"[{j+1}] hotel={it.get('hotel_name','')} ({it.get('city','')}, {it.get('country_code','')})" for j, it in enumerate(chunk)]
        prompt = "Audit cells 1 to " + str(len(chunk)) + " strictly:\n" + "\n".join(lines)
        parts = [
            {"text": prompt},
            {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
        ]
        res, st = None, ""
        while m_idx < len(model_pool):
            model = model_pool[m_idx]
            res, st = _gemini_json_call(model, api_key, B4_SYS_PROMPT, parts, B4_VISION_SCHEMA)
            if isinstance(res, list) and res:
                break
            if st == "DAILY_QUOTA" or (st and st.startswith(("HTTP_403", "HTTP_404"))):
                print(f"[gemini-3x3] Model {model} returned {st}; switching to next model...", flush=True)
                m_idx += 1
                continue
            print(f"[gemini-3x3] Model {model} failed with {st}; aborting loudly!", file=sys.stderr, flush=True)
            break

        if not isinstance(res, list) or not res:
            if cache_path:
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False)
            print(f"FATAL: Gemini Vision 3x3 failed at grid {start//9 + 1} (st={st}, verified={len(cache)}). Refusing to continue without Vision!", file=sys.stderr, flush=True)
            sys.exit(1)

        by_cell = {int(r.get("cell", 0)): r for r in res if isinstance(r, dict)}
        for j, it in enumerate(chunk):
            r = by_cell.get(j + 1)
            if not r:
                # Missing cell -> mark unsure (never accept unverified!)
                cache[it["sha256"]] = {"verdict": "unsure", "category": "irrelevant", "reason": "missing_in_vision_reply", "model": model_pool[m_idx]}
            else:
                cache[it["sha256"]] = {
                    "verdict": r.get("verdict", "unsure"),
                    "category": r.get("category", "irrelevant"),
                    "reason": str(r.get("reason", ""))[:120],
                    "model": model_pool[m_idx],
                }
        if cache_path and ((start // 9) % 10 == 0 or start + 9 >= len(todo)):
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
        print(f"[gemini-3x3] Grid {start//9 + 1}/{math.ceil(len(todo)/9)} ok (model={model_pool[m_idx]})", flush=True)
        time.sleep(4.2)
    return cache


def cmd_b3_wiki_trial(args: argparse.Namespace) -> None:
    os.makedirs(args.out_dir, exist_ok=True)
    with gzip.open(args.targets, "rt", encoding="utf-8") as f:
        targets: list[dict[str, Any]] = json.load(f)
    b12_found: set[str] = set()
    for sf in sorted(glob.glob(args.b12_glob)):
        with gzip.open(sf, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    if rec.get("accepted"):
                        b12_found.add(rec["slug"])

    pool = [
        t for t in targets
        if t["slug"] not in b12_found
        and t["slug"] not in EXCLUDED_SQL_SLUGS
        and isinstance(t.get("lat"), (int, float))
        and isinstance(t.get("lon"), (int, float))
    ]
    rng = random.Random(42)
    rng.shuffle(pool)
    sample = pool[: args.sample_size]
    print(f"[b3-trial] Pool={len(pool)}, testing {len(sample)} hotels against Wikidata (<=150m, lodging, CC0/BY/BY-SA)...", flush=True)

    cands: list[dict[str, Any]] = []
    for k, h in enumerate(sample, 1):
        hits = _wikidata_lodging_match(h)
        for m in hits:
            dl = _download_img_polite(m["url"], timeout=(8, 12), max_bytes=6_000_000, min_gap=0.35)
            if dl["err"] or not dl["raw"]:
                continue
            px = inspect_pixels(dl["raw"])
            if px["hard_bad"] or px["width"] < 600 or px["height"] < 360:
                continue
            try:
                tb64 = _make_thumb_b64(dl["raw"], 384, 76)
            except Exception:
                continue
            cands.append({
                "slug": h["slug"],
                "hotel_name": h.get("name", ""),
                "city": h.get("city", ""),
                "country_code": h.get("country_code", ""),
                "sha256": px["sha256"],
                "dhash": px["dhash"],
                "thumb_b64": tb64,
                **m,
            })
        if k % 25 == 0 or k == len(sample):
            print(f"[b3-trial] {k}/{len(sample)} candidates={len(cands)}", flush=True)

    verified_by_slug: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    if cands:
        api_key, model_pool = _require_gemini_models()
        vmap = _verify_items_with_gemini_3x3(cands, api_key, model_pool)
        for c in cands:
            vr = vmap.get(c["sha256"], {})
            if vr.get("verdict") == "keep" and vr.get("category") in {"exterior", "pool_garden", "lobby", "restaurant_dining"}:
                c["vision"] = vr
                verified_by_slug[c["slug"]].append(c)

    report = {
        "trial_size": len(sample),
        "remaining_pool_size": len(pool),
        "matched_hotels_before_vision": len({c["slug"] for c in cands}),
        "matched_photos_before_vision": len(cands),
        "verified_hotels": len(verified_by_slug),
        "gate_min": 20,
        "gate_passed": len(verified_by_slug) >= 20,
        "verified_samples": [
            {k: v for k, v in vs[0].items() if k != "thumb_b64"}
            for vs in list(verified_by_slug.values())[:50]
        ],
    }
    with open(os.path.join(args.out_dir, "b3_trial_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in report.items() if k != "verified_samples"}, ensure_ascii=False, indent=2), flush=True)


# ---------------- Subcommand 6: B4-VERIFY (Global Dedup + Vision + SQL + Review50) ----------------

_POPCOUNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


def _dhash_arr(hex_list: list[str]) -> np.ndarray:
    if not hex_list:
        return np.zeros((0, 8), dtype=np.uint8)
    rows = []
    for h in hex_list:
        try:
            rows.append(list(bytes.fromhex(h.zfill(16)[:16])))
        except Exception:
            rows.append([0] * 8)
    return np.array(rows, dtype=np.uint8)


def _matches_any_dhash(dh_hex: str, bank: np.ndarray, max_dist: int = 6) -> bool:
    if bank.shape[0] == 0 or not dh_hex:
        return False
    try:
        q = np.frombuffer(bytes.fromhex(dh_hex.zfill(16)[:16]), dtype=np.uint8)
    except Exception:
        return False
    x = np.bitwise_xor(bank, q)
    dists = _POPCOUNT_LUT[x].sum(axis=1)
    return bool(np.any(dists <= max_dist))


def _render_review_html(samples: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    cards_html = []
    for idx, s in enumerate(samples, 1):
        im_tags = []
        for pi, p in enumerate(s["photos"]):
            lbl = f"{'KAPAK' if pi == 0 else f'#{pi+1}'} · {p['category']} · {p['w']}×{p['h']}"
            im_tags.append(
                f'<figure class="ph"><img src="data:image/jpeg;base64,{p["thumb_b64"]}" alt="{html.escape(s["name"])}" loading="lazy">'
                f'<figcaption>{html.escape(lbl)}</figcaption></figure>'
            )
        site_a = f'<a href="{html.escape(s["site"])}" target="_blank" rel="noopener noreferrer">Otel sitesi ↗</a>' if s.get("site") else ""
        gf_a = f'<a href="https://glutenfreehotelindex.com/hotel/{urllib.parse.quote(s["slug"])}" target="_blank" rel="noopener noreferrer">GFHotelIndex ↗</a>'
        cards_html.append(
            f'<article class="card"><div class="hd"><span class="num">#{idx}</span>'
            f'<div><h2>{html.escape(s["name"])}</h2>'
            f'<p>{html.escape(s["city"])}, {html.escape(s["country_code"])} · <span class="bdg">{html.escape(s["stage"])}</span> · {len(s["photos"])} foto</p>'
            f'<div class="links">{gf_a} {site_a}</div></div></div>'
            f'<div class="strip">{"".join(im_tags)}</div></article>'
        )
    return f"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bölüm B Kontrol — Rastgele 50 Otel</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;background:#f4f6f9;color:#14213d;font:15px/1.4 system-ui,-apple-system,sans-serif;padding:12px}}
  .top{{background:#0c2340;color:#fff;padding:14px 16px;border-radius:14px;margin-bottom:14px}}
  .top h1{{margin:0 0 6px;font-size:19px}}
  .top p{{margin:0;font-size:13px;color:#dfe7f3}}
  .grid{{display:grid;grid-template-columns:1fr;gap:12px;max-width:980px;margin:0 auto}}
  .card{{min-width:0;background:#fff;border:1px solid #cfd7e3;border-radius:14px;padding:12px;box-shadow:0 2px 10px #0c23400f}}
  .hd{{display:flex;gap:10px;align-items:flex-start;margin-bottom:10px}}
  .num{{flex:none;background:#e7f6ef;color:#0b6b48;font-weight:800;font-size:13px;padding:4px 8px;border-radius:8px}}
  .hd h2{{margin:0;font-size:16px;line-height:1.25;color:#0c2340}}
  .hd p{{margin:3px 0 4px;font-size:12px;color:#5b6b82}}
  .bdg{{background:#1b6b45;color:#fff;padding:1px 6px;border-radius:6px;font-weight:700;font-size:11px}}
  .links{{display:flex;gap:12px;font-size:12px;font-weight:700}}
  .links a{{color:#0b8159;text-decoration:none}}
  .strip{{display:flex;gap:8px;overflow-x:auto;scroll-snap-type:x mandatory;padding-bottom:4px}}
  .ph{{margin:0;flex:0 0 210px;scroll-snap-align:start;background:#eef2f6;border-radius:10px;overflow:hidden;border:1px solid #dbe2ec}}
  .ph img{{display:block;width:210px;height:145px;object-fit:cover}}
  .ph figcaption{{padding:5px 7px;font-size:11px;color:#334155;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  @media(min-width:720px){{.grid{{grid-template-columns:1fr 1fr}}}}
</style>
</head>
<body>
<div class="top">
  <h1>Bölüm B — Rastgele 50 Yeni Fotoğraflı Otel Kontrolü</h1>
  <p>Toplam bulunan: <b>{summary["found_hotels"]}</b> otel (B1: {summary["b1_hotels"]}, B2: {summary["b2_hotels"]}) · Kalan fotoğrafsız: <b>{summary["remaining_photoless"]}</b> · Kabul eşiği: 50'de en fazla 2 yanlış.</p>
</div>
<div class="grid">{"".join(cards_html)}</div>
</body>
</html>
"""


def _dry_run_sqlite(sql_text: str, targets: list[dict[str, Any]]) -> dict[str, Any]:
    con = sqlite3.connect(":memory:")
    errors: list[str] = []
    try:
        con.execute("CREATE TABLE hotels (id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, img TEXT, has_img INTEGER);")
        for i, t in enumerate(targets):
            con.execute("INSERT INTO hotels VALUES (?,?,?,?,?)", (i + 1, t["slug"], t.get("name", ""), "[]", 0))
        con.executescript(sql_text)
        updated = 0
        for slug, im_s, hi in con.execute("SELECT slug, img, has_img FROM hotels WHERE has_img=1"):
            updated += 1
            if slug in EXCLUDED_SQL_SLUGS:
                errors.append(f"excluded_slug_modified:{slug}")
            arr = json.loads(im_s or "[]")
            if not arr or int(hi) != 1:
                errors.append(f"bad_row:{slug}")
                continue
            for el in arr:
                u, w, h_px, rk = el[0], el[1], el[2], el[3]
                if not str(u).startswith(("http://", "https://")) or str(u).startswith("/img/"):
                    errors.append(f"bad_url:{slug}:{u}")
                if is_ota_host(str(u)):
                    errors.append(f"ota_url:{slug}:{u}")
                if int(w) < 600:
                    errors.append(f"narrow_img:{slug}:{w}")
                if not isinstance(rk, int):
                    errors.append(f"bad_rank:{slug}:{rk}")
        return {"errors": errors, "updated_rows": updated}
    except Exception as ex:
        errors.append(f"sqlite_err:{ex}")
        return {"errors": errors, "updated_rows": 0}
    finally:
        con.close()


def cmd_b4_verify(args: argparse.Namespace) -> None:
    os.makedirs(args.out_dir, exist_ok=True)
    with gzip.open(args.targets, "rt", encoding="utf-8") as f:
        targets: list[dict[str, Any]] = json.load(f)
    targets_by_slug = {t["slug"]: t for t in targets}

    with gzip.open(args.existing_hashes, "rt", encoding="utf-8") as f:
        ex_h = json.load(f)
    ex_shas = set(ex_h.get("sha256", {}).keys())
    ex_dhash_bank = _dhash_arr(list(ex_h.get("dhash", {}).keys()))
    print(f"[b4] Loaded {len(targets)} targets, {len(ex_shas)} existing sha256s, {ex_dhash_bank.shape[0]} existing dhashes.", flush=True)

    b12_recs: dict[str, dict[str, Any]] = {}
    for sf in sorted(glob.glob(args.b12_glob)):
        with gzip.open(sf, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    b12_recs[r["slug"]] = r

    # 1) Global cross-hotel sha256 & dhash clustering among NEW candidates + against existing covers
    new_sha_hotels: dict[str, set[str]] = collections.defaultdict(set)
    new_dh_entries: list[tuple[str, str]] = []  # (slug, dhash)
    for sl, r in b12_recs.items():
        if sl in EXCLUDED_SQL_SLUGS:
            continue
        for c in r.get("accepted") or []:
            new_sha_hotels[c["sha256"]].add(sl)
            new_dh_entries.append((sl, c["dhash"]))

    new_dh_bank = _dhash_arr([dh for _, dh in new_dh_entries])
    new_dh_slugs = [sl for sl, _ in new_dh_entries]
    shared_new_shas = {sha for sha, sls in new_sha_hotels.items() if len(sls) >= 2}

    dedup_stats: collections.Counter[str] = collections.Counter()
    pre_vision_items: list[dict[str, Any]] = []
    for sl, r in b12_recs.items():
        if sl in EXCLUDED_SQL_SLUGS:
            continue
        for c in r.get("accepted") or []:
            sha, dh = c["sha256"], c["dhash"]
            if sha in ex_shas:
                dedup_stats["dup_existing_sha"] += 1
                continue
            if sha in shared_new_shas:
                dedup_stats["dup_cross_new_sha"] += 1
                continue
            if _matches_any_dhash(dh, ex_dhash_bank, max_dist=6):
                dedup_stats["dup_existing_dhash"] += 1
                continue
            # Check cross-hotel dhash similarity among new candidates
            cross_dup = False
            if new_dh_bank.shape[0] > 0:
                q = np.frombuffer(bytes.fromhex(dh.zfill(16)[:16]), dtype=np.uint8)
                dists = _POPCOUNT_LUT[np.bitwise_xor(new_dh_bank, q)].sum(axis=1)
                for idx_m in np.where(dists <= 6)[0]:
                    if new_dh_slugs[int(idx_m)] != sl:
                        cross_dup = True
                        break
            if cross_dup:
                dedup_stats["dup_cross_new_dhash"] += 1
                continue
            pre_vision_items.append({
                "slug": sl,
                "hotel_name": r.get("name", ""),
                "city": r.get("city", ""),
                "country_code": r.get("country_code", ""),
                "site": r.get("site", ""),
                "stage": r.get("stage", "B1"),
                **c,
            })

    def _cap_per_hotel(items: list[dict[str, Any]], max_k: int) -> list[dict[str, Any]]:
        by_h: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for it in items:
            by_h[it["slug"]].append(it)
        capped: list[dict[str, Any]] = []
        for sl in sorted(by_h.keys()):
            arr = sorted(by_h[sl], key=lambda x: -float(x.get("hero_score") or 0.0))
            capped.extend(arr[:max_k])
        return capped

    raw_dedup_n = len(pre_vision_items)
    pre_vision_items = _cap_per_hotel(pre_vision_items, 5)
    if len(pre_vision_items) > 3200:
        pre_vision_items = _cap_per_hotel(pre_vision_items, 4)
    if len(pre_vision_items) > 3600:
        pre_vision_items = _cap_per_hotel(pre_vision_items, 3)
    print(f"[b4] After global dedup={raw_dedup_n}, quota-capped={len(pre_vision_items)} candidates; dropped={dict(dedup_stats)}", flush=True)

    # 2) Mandatory Gemini Vision 3x3 Verification (FAILS LOUDLY if unavailable!)
    api_key, model_pool = _require_gemini_models()
    cache_path = os.path.join(args.out_dir, "vision_cache.json")
    vmap = _verify_items_with_gemini_3x3(pre_vision_items, api_key, model_pool, cache_path=cache_path)

    accepted_by_slug: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    vision_counts: collections.Counter[str] = collections.Counter()
    for it in pre_vision_items:
        vr = vmap.get(it["sha256"])
        if not vr:
            vision_counts["missing_refused"] += 1
            continue
        verdict = vr.get("verdict", "unsure")
        cat = vr.get("category", "irrelevant")
        vision_counts[f"{verdict}:{cat}"] += 1
        if verdict == "keep" and cat in GOOD_VISION_CATS:
            accepted_by_slug[it["slug"]].append({**it, "category": cat, "vision_reason": vr.get("reason", "")})

    # Rank each hotel's accepted photos (max 5) & ensure cover >= 600px
    final_hotels: list[dict[str, Any]] = []
    for sl, plist in sorted(accepted_by_slug.items()):
        if sl in EXCLUDED_SQL_SLUGS:
            continue
        plist.sort(key=lambda p: (
            CAT_COVER_RANK.get(p["category"], 9),
            0 if 1.2 <= (p["w"] / max(1, p["h"])) <= 2.1 else 1,
            -(p["w"] * p["h"]),
        ))
        top = plist[:5]
        # Guarantee unique within hotel
        dedup_top: list[dict[str, Any]] = []
        used_u: set[str] = set()
        for p in top:
            if p["url"] not in used_u and p["w"] >= 600:
                used_u.add(p["url"])
                dedup_top.append(p)
        if not dedup_top:
            continue
        t = targets_by_slug.get(sl, {})
        final_hotels.append({
            "slug": sl,
            "name": t.get("name") or dedup_top[0]["hotel_name"],
            "city": t.get("city") or dedup_top[0]["city"],
            "country_code": t.get("country_code") or dedup_top[0]["country_code"],
            "site": t.get("official_website") or dedup_top[0]["site"],
            "stage": dedup_top[0]["stage"],
            "photos": dedup_top,
        })

    # 3) Write TEST D1 SQL (NEVER modifies hotel-iris-genoa!)
    sql_lines = [
        "-- Section B Real Hotel Photos for TEST D1 ONLY (NEVER run on live without approval)",
        f"-- Generated: {datetime.datetime.now(datetime.timezone.utc).isoformat()}",
        f"-- Hotels updated: {len(final_hotels)} (hotel-iris-genoa strictly excluded)",
    ]
    for h in final_hotels:
        arr = [[p["url"], int(p["w"]), int(p["h"]), rk] for rk, p in enumerate(h["photos"])]
        sql_lines.append(
            f"UPDATE hotels SET img={_sql_q(json.dumps(arr, ensure_ascii=False))}, has_img=1 "
            f"WHERE slug={_sql_q(h['slug'])} AND slug<>'hotel-iris-genoa';"
        )
    sql_text = "\n".join(sql_lines) + "\n"
    sql_path = os.path.join(args.out_dir, "gemini_2026-12-19_b_photos.sql")
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write(sql_text)

    dry = _dry_run_sqlite(sql_text, targets)
    print(f"[b4] SQLite dry-run: {dry}", flush=True)
    if dry["errors"]:
        print(f"FATAL: SQLite dry-run errors: {dry['errors'][:10]}", file=sys.stderr, flush=True)
        sys.exit(1)

    # 4) Write bulunan.csv & fotografsiz.csv
    found_slugs = {h["slug"] for h in final_hotels}
    with open(os.path.join(args.out_dir, "gemini_2026-12-19_b_bulunan.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slug", "name", "city", "country_code", "stage", "photo_count", "cover_category", "cover_w", "cover_h", "urls_json"])
        for h in final_hotels:
            p0 = h["photos"][0]
            w.writerow([
                h["slug"], h["name"], h["city"], h["country_code"], h["stage"],
                len(h["photos"]), p0["category"], p0["w"], p0["h"],
                json.dumps([p["url"] for p in h["photos"]], ensure_ascii=False),
            ])

    rem_reasons: collections.Counter[str] = collections.Counter()
    with open(os.path.join(args.out_dir, "gemini_2026-12-19_b_fotografsiz.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slug", "site", "sebep"])
        for t in sorted(targets, key=lambda x: x["slug"]):
            if t["slug"] in found_slugs:
                continue
            rrec = b12_recs.get(t["slug"], {})
            sebep = rrec.get("reason") or t.get("initial_reason") or "hiç yok"
            rem_reasons[sebep] += 1
            w.writerow([t["slug"], t.get("official_website") or "", sebep])

    b1_n = sum(1 for h in final_hotels if h["stage"] == "B1")
    b2_n = sum(1 for h in final_hotels if h["stage"] == "B2")
    summary = {
        "total_targets": len(targets),
        "found_hotels": len(final_hotels),
        "found_photos": sum(len(h["photos"]) for h in final_hotels),
        "b1_hotels": b1_n,
        "b2_hotels": b2_n,
        "remaining_photoless": len(targets) - len(final_hotels),
        "remaining_reasons": dict(rem_reasons.most_common()),
        "dedup_dropped": dict(dedup_stats),
        "vision_counts": dict(vision_counts.most_common()),
        "sqlite_dry_run": dry,
    }
    with open(os.path.join(args.out_dir, "b4_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # 5) Render 50 random hotels mobile-friendly self-contained HTML review page
    rng = random.Random(20261219)
    sample50 = list(final_hotels)
    rng.shuffle(sample50)
    sample50 = sample50[:50]
    review_html = _render_review_html(sample50, summary)
    with open(os.path.join(args.out_dir, "gemini_2026-12-19_b_kontrol50.html"), "w", encoding="utf-8") as f:
        f.write(review_html)
    print(json.dumps({k: v for k, v in summary.items() if k != "vision_counts"}, ensure_ascii=False, indent=2), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)

    p0 = sp.add_parser("b0-snapshot")
    p0.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    p0.add_argument("--out-dir", required=True)

    p1 = sp.add_parser("b0-dead-shard")
    p1.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    p1.add_argument("--manifest", required=True)
    p1.add_argument("--shard-idx", type=int, required=True)
    p1.add_argument("--num-shards", type=int, default=8)
    p1.add_argument("--limit", type=int, default=0)
    p1.add_argument("--out", required=True)

    p2 = sp.add_parser("b0-aggregate")
    p2.add_argument("--manifest", required=True)
    p2.add_argument("--shards-glob", required=True)
    p2.add_argument("--out-dir", required=True)

    p3 = sp.add_parser("b12-shard")
    p3.add_argument("--targets", required=True)
    p3.add_argument("--shard-idx", type=int, required=True)
    p3.add_argument("--num-shards", type=int, default=8)
    p3.add_argument("--limit", type=int, default=0)
    p3.add_argument("--enable-playwright", default="true")
    p3.add_argument("--max-pw-pages", type=int, default=150)
    p3.add_argument("--out", required=True)

    p4 = sp.add_parser("b3-wiki-trial")
    p4.add_argument("--targets", required=True)
    p4.add_argument("--b12-glob", required=True)
    p4.add_argument("--sample-size", type=int, default=200)
    p4.add_argument("--out-dir", required=True)

    p5 = sp.add_parser("b4-verify")
    p5.add_argument("--targets", required=True)
    p5.add_argument("--existing-hashes", required=True)
    p5.add_argument("--b12-glob", required=True)
    p5.add_argument("--out-dir", required=True)

    args = ap.parse_args()
    {
        "b0-snapshot": cmd_b0_snapshot,
        "b0-dead-shard": cmd_b0_dead_shard,
        "b0-aggregate": cmd_b0_aggregate,
        "b12-shard": cmd_b12_shard,
        "b3-wiki-trial": cmd_b3_wiki_trial,
        "b4-verify": cmd_b4_verify,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
