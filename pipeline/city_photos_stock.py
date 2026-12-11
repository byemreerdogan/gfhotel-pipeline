#!/usr/bin/env python3
"""Pixabay Commercial-Safe City Photos Pipeline.

Queries Pixabay API (commercial-safe, no attribution badge required) for city
travel/architecture/landmark photos, scores candidates to avoid portraits and
text overlays, converts matches to 800px WebP + 400px WebP thumbnail, and writes
`city_photos_manifest.json` leaving Wikimedia `ⓘ` fallback ONLY for cities with
zero Pixabay matches.

Usage:
  python3 pipeline/city_photos_stock.py --input site/cities.json --out-dir ./city_photos --api-key-env PIXABAY_API_KEY
  python3 pipeline/city_photos_stock.py --input site/cities.json --out-dir ./city_photos --dry-run
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
from typing import Any

try:
    import requests
except Exception:
    requests = None

try:
    from PIL import Image, ImageOps
    HAS_PILLOW = True
except Exception:
    Image = None
    ImageOps = None
    HAS_PILLOW = False

PIXABAY_API_URL = "https://pixabay.com/api/"
UA = "GFHotelIndexBot/1.0 (+https://glutenfreehotelindex.com)"

POSITIVE_TAG_WEIGHTS = {
    "skyline": 18,
    "cityscape": 18,
    "architecture": 16,
    "landmark": 16,
    "panorama": 14,
    "aerial": 14,
    "old town": 14,
    "historic": 12,
    "cathedral": 12,
    "castle": 12,
    "palace": 12,
    "harbor": 11,
    "harbour": 11,
    "bridge": 10,
    "city": 10,
    "town": 10,
    "street": 9,
    "square": 9,
    "plaza": 9,
    "travel": 8,
    "tourism": 8,
    "urban": 8,
    "building": 8,
    "buildings": 8,
    "river": 7,
    "coast": 7,
    "beach": 7,
    "lake": 7,
    "mountain": 7,
    "view": 6,
    "landscape": 6,
    "sunset": 4,
}

NEGATIVE_TAG_PENALTIES = {
    "portrait": -60,
    "face": -55,
    "selfie": -80,
    "woman": -45,
    "man": -45,
    "girl": -45,
    "boy": -45,
    "model": -45,
    "fashion": -45,
    "couple": -40,
    "child": -45,
    "baby": -50,
    "person": -35,
    "people": -25,
    "typography": -80,
    "text": -70,
    "quote": -70,
    "banner": -65,
    "poster": -65,
    "infographic": -80,
    "logo": -80,
    "flag": -50,
    "map": -60,
    "illustration": -80,
    "vector": -80,
    "drawing": -80,
    "cartoon": -80,
    "3d render": -70,
    "ai generated": -60,
    "background": -25,
    "texture": -40,
    "wallpaper": -20,
    "food": -35,
    "pizza": -45,
    "pasta": -45,
    "coffee": -35,
    "indoor": -25,
    "wedding": -40,
}


def load_cities(path: str, min_hotels: int = 0, limit: int = 0) -> list[dict[str, Any]]:
    op = gzip.open if path.endswith(".gz") else open
    cities: list[dict[str, Any]] = []
    with op(path, "rt", encoding="utf-8") as f:
        head = f.read(2048)
        f.seek(0)
        if head.lstrip().startswith("["):
            raw_list = json.load(f)
        else:
            raw_list = [json.loads(line) for line in f if line.strip()]

    for row in raw_list:
        if not isinstance(row, dict):
            continue
        hc = int(row.get("hotel_count") or 0)
        if min_hotels and hc < min_hotels:
            continue
        slug = str(row.get("slug") or "").strip()
        city = str(row.get("city") or row.get("name") or "").strip()
        country = str(row.get("country") or row.get("country_code") or row.get("cc") or "").strip()
        cc = str(row.get("country_code") or row.get("cc") or "").strip()
        if not slug or not city:
            continue
        cities.append({
            "slug": slug,
            "city": city,
            "country": country,
            "country_code": cc,
            "admin1": str(row.get("admin1") or "").strip(),
            "hotel_count": hc,
            "existing_img": str(row.get("img") or "").strip(),
            "existing_page": str(row.get("page") or "").strip(),
        })
    if limit and limit > 0:
        cities = cities[:limit]
    return cities


def build_queries(city_row: dict[str, Any]) -> list[str]:
    city = re.sub(r"\s*\([^)]*\)", "", city_row["city"]).strip()
    country = re.sub(r",.*$", "", city_row.get("country") or "").strip()
    queries = []
    if country:
        queries.append(f"{city} {country} architecture")
        queries.append(f"{city} {country}")
    queries.append(f"{city} skyline")
    queries.append(city)
    seen, out = set(), []
    for q in queries:
        qn = re.sub(r"\s+", " ", q).strip()
        if qn and qn.lower() not in seen:
            seen.add(qn.lower())
            out.append(qn[:100])
    return out


def score_pixabay_hit(hit: dict[str, Any], city: str, country: str = "") -> float:
    """Score a Pixabay hit for travel/architecture/landmark quality. Negative score -> reject."""
    try:
        w = int(hit.get("imageWidth") or hit.get("webformatWidth") or 0)
        h = int(hit.get("imageHeight") or hit.get("webformatHeight") or 0)
    except (TypeError, ValueError):
        return -1000.0
    if w < 1000 or h <= 0 or w <= h:
        return -1000.0
    ratio = w / h
    if ratio < 1.15 or ratio > 2.8:
        return -500.0
    if hit.get("type") and str(hit.get("type")).lower() != "photo":
        return -500.0

    tags_raw = str(hit.get("tags") or "").lower()
    tags_list = [t.strip() for t in tags_raw.split(",") if t.strip()]
    tags_joined = " " + " ".join(tags_list) + " "

    score = 0.0
    # Aspect ratio preference (~16:10 / 3:2)
    score += max(0.0, 12.0 - abs(ratio - 1.55) * 15.0)
    if w >= 1600:
        score += 8.0

    for kw, wt in POSITIVE_TAG_WEIGHTS.items():
        if f" {kw} " in tags_joined or kw in tags_list:
            score += wt

    for kw, pen in NEGATIVE_TAG_PENALTIES.items():
        if f" {kw} " in tags_joined or kw in tags_list:
            score += pen

    # Boost if city or country name matches tags
    c_toks = [t for t in re.findall(r"[a-z0-9]{3,}", city.lower())]
    for ct in c_toks:
        if ct in tags_joined:
            score += 22.0
    if country:
        k_toks = [t for t in re.findall(r"[a-z0-9]{3,}", country.lower())]
        for kt in k_toks:
            if kt in tags_joined:
                score += 8.0

    likes = int(hit.get("likes") or 0)
    downloads = int(hit.get("downloads") or 0)
    score += min(12.0, math.log1p(max(0, likes)) * 2.2 + math.log1p(max(0, downloads)) * 0.8)
    return round(score, 2)


def pick_best_pixabay_hit(hits: list[dict[str, Any]], city: str, country: str = "") -> tuple[dict[str, Any] | None, float]:
    best_hit = None
    best_score = -1.0
    for h in hits or []:
        sc = score_pixabay_hit(h, city, country)
        if sc > best_score and sc >= 5.0:
            best_score = sc
            best_hit = h
    return best_hit, best_score


def query_pixabay(api_key: str, query: str, session: Any) -> list[dict[str, Any]]:
    params = {
        "key": api_key,
        "q": query,
        "image_type": "photo",
        "orientation": "horizontal",
        "safesearch": "true",
        "min_width": 1000,
        "per_page": 15,
    }
    resp = session.get(PIXABAY_API_URL, params=params, timeout=15)
    if resp.status_code == 429:
        time.sleep(5)
        resp = session.get(PIXABAY_API_URL, params=params, timeout=15)
    if resp.status_code != 200:
        return []
    data = resp.json()
    return data.get("hits") or []


def save_webp_variants(image_bytes: bytes, out_dir: str, slug: str) -> dict[str, Any]:
    """Convert raw image bytes into 800px WebP + 400px WebP thumb.
    Falls back gracefully if Pillow is unavailable on the system.
    """
    cities_dir = os.path.join(out_dir, "cities")
    os.makedirs(cities_dir, exist_ok=True)
    main_rel = f"cities/{slug}.webp"
    thumb_rel = f"cities/{slug}_400.webp"

    if not HAS_PILLOW:
        print(f"[city_photos_stock] Pillow not installed; skipping WebP resize/conversion for {slug}.", file=sys.stderr)
        raw_rel = f"cities/{slug}.jpg"
        with open(os.path.join(out_dir, raw_rel), "wb") as f:
            f.write(image_bytes)
        return {
            "r2_key": raw_rel,
            "thumb_r2_key": "",
            "width": 0,
            "height": 0,
            "thumb_width": 0,
            "thumb_height": 0,
            "pillow_fallback": True,
        }

    im = Image.open(io.BytesIO(image_bytes))
    im = ImageOps.exif_transpose(im)
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGB")
    elif im.mode == "RGBA":
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        im = bg

    orig_w, orig_h = im.size
    resampling = getattr(Image, "Resampling", Image).LANCZOS

    def _resized(target_w: int) -> tuple[Any, int, int]:
        if orig_w <= target_w:
            return im.copy(), orig_w, orig_h
        th = max(1, round(orig_h * (target_w / orig_w)))
        return im.resize((target_w, th), resampling), target_w, th

    im_800, w800, h800 = _resized(800)
    im_800.save(os.path.join(out_dir, main_rel), format="WEBP", quality=82, method=6)

    im_400, w400, h400 = _resized(400)
    im_400.save(os.path.join(out_dir, thumb_rel), format="WEBP", quality=80, method=6)

    return {
        "r2_key": main_rel,
        "thumb_r2_key": thumb_rel,
        "width": w800,
        "height": h800,
        "thumb_width": w400,
        "thumb_height": h400,
        "pillow_fallback": False,
    }


def make_manifest_entry(
    city_row: dict[str, Any],
    *,
    source: str,
    r2_key: str = "",
    thumb_r2_key: str = "",
    width: int = 0,
    height: int = 0,
    thumb_width: int = 0,
    thumb_height: int = 0,
    pixabay_id: int | None = None,
    score: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "slug": city_row["slug"],
        "city": city_row["city"],
        "country": city_row["country"],
        "country_code": city_row.get("country_code", ""),
        "r2_key": r2_key,
        "thumb_r2_key": thumb_r2_key,
        "source": source,
        "width": width,
        "height": height,
        "thumb_width": thumb_width,
        "thumb_height": thumb_height,
        "wikimedia_fallback": source != "pixabay",
    }
    if pixabay_id is not None:
        entry["pixabay_id"] = pixabay_id
    if score is not None:
        entry["score"] = score
    if source != "pixabay":
        entry["wikimedia_notice"] = "ⓘ Wikimedia Commons fallback required"
        if city_row.get("existing_img"):
            entry["wikimedia_img"] = city_row["existing_img"]
        if city_row.get("existing_page"):
            entry["wikimedia_page"] = city_row["existing_page"]
    if dry_run:
        entry["dry_run"] = True
    return entry


def process_cities(
    cities: list[dict[str, Any]],
    out_dir: str,
    api_key: str,
    *,
    dry_run: bool = False,
    delay: float = 0.65,
    existing_manifest: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    os.makedirs(out_dir, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    existing = existing_manifest or {}

    if not HAS_PILLOW and not dry_run:
        print("[city_photos_stock] WARNING: Pillow (PIL) is not installed; WebP conversion will fall back cleanly.", file=sys.stderr)

    session = requests.Session() if (requests is not None and not dry_run) else None
    if session is not None:
        session.headers.update({"User-Agent": UA})

    for idx, c in enumerate(cities):
        slug = c["slug"]
        if slug in existing and existing[slug].get("source") == "pixabay" and os.path.exists(os.path.join(out_dir, existing[slug].get("r2_key", ""))):
            manifest.append(existing[slug])
            continue

        if dry_run:
            queries = build_queries(c)
            manifest.append(make_manifest_entry(
                c,
                source="pixabay",
                r2_key=f"cities/{slug}.webp",
                thumb_r2_key=f"cities/{slug}_400.webp",
                width=800,
                height=533,
                thumb_width=400,
                thumb_height=267,
                dry_run=True,
            ))
            if idx < 5:
                print(f"[dry-run] {slug}: queries={queries}", flush=True)
            continue

        assert session is not None
        best_hit = None
        best_score = -1.0
        for q in build_queries(c):
            try:
                hits = query_pixabay(api_key, q, session)
                hit, sc = pick_best_pixabay_hit(hits, c["city"], c.get("country") or "")
                if hit is not None and sc > best_score:
                    best_hit = hit
                    best_score = sc
                    if best_score >= 30.0:
                        break
            except Exception as ex:
                print(f"[city_photos_stock] query error for {slug} ({q}): {ex}", file=sys.stderr)
            if delay > 0:
                time.sleep(delay)

        if best_hit is None:
            manifest.append(make_manifest_entry(c, source="wikimedia_fallback"))
            continue

        img_url = best_hit.get("largeImageURL") or best_hit.get("webformatURL") or ""
        if not img_url:
            manifest.append(make_manifest_entry(c, source="wikimedia_fallback"))
            continue

        try:
            r_img = session.get(img_url, timeout=20)
            if r_img.status_code != 200 or not r_img.content:
                manifest.append(make_manifest_entry(c, source="wikimedia_fallback"))
                continue
            saved = save_webp_variants(r_img.content, out_dir, slug)
            manifest.append(make_manifest_entry(
                c,
                source="pixabay",
                r2_key=saved["r2_key"],
                thumb_r2_key=saved["thumb_r2_key"],
                width=saved["width"],
                height=saved["height"],
                thumb_width=saved["thumb_width"],
                thumb_height=saved["thumb_height"],
                pixabay_id=best_hit.get("id"),
                score=best_score,
            ))
        except Exception as ex:
            print(f"[city_photos_stock] download/save failed for {slug}: {ex}", file=sys.stderr)
            manifest.append(make_manifest_entry(c, source="wikimedia_fallback"))

    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pixabay commercial-safe city photo fetcher + WebP optimizer")
    parser.add_argument("--input", required=True, help="Input cities.json or cities.jsonl(.gz)")
    parser.add_argument("--out-dir", required=True, help="Output directory for WebP files and manifest")
    parser.add_argument("--api-key-env", default="PIXABAY_API_KEY", help="Env var holding Pixabay API key (default: PIXABAY_API_KEY)")
    parser.add_argument("--dry-run", action="store_true", help="Plan queries & manifest without hitting Pixabay API")
    parser.add_argument("--limit", type=int, default=0, help="Optional limit on number of cities")
    parser.add_argument("--min-hotels", type=int, default=0, help="Only process cities with >= N hotels")
    parser.add_argument("--delay", type=float, default=0.65, help="Delay between Pixabay API requests in seconds")
    parser.add_argument("--manifest-name", default="city_photos_manifest.json", help="Output manifest filename")
    args = parser.parse_args(argv)

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not args.dry_run:
        if requests is None:
            print("ERROR: 'requests' package is required for live Pixabay downloads.", file=sys.stderr)
            return 1
        if not api_key:
            print(f"ERROR: Environment variable {args.api_key_env} is not set. Pass --dry-run to preview without API key.", file=sys.stderr)
            return 1

    cities = load_cities(args.input, min_hotels=args.min_hotels, limit=args.limit)
    manifest_path = os.path.join(args.out_dir, args.manifest_name)
    existing_map: dict[str, dict[str, Any]] = {}
    if os.path.isfile(manifest_path) and not args.dry_run:
        try:
            with open(manifest_path, encoding="utf-8") as mf:
                for item in json.load(mf):
                    if isinstance(item, dict) and item.get("slug"):
                        existing_map[item["slug"]] = item
        except Exception:
            pass

    manifest = process_cities(
        cities,
        args.out_dir,
        api_key,
        dry_run=args.dry_run,
        delay=args.delay,
        existing_manifest=existing_map,
    )

    os.makedirs(args.out_dir, exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    pix_count = sum(1 for m in manifest if m.get("source") == "pixabay")
    wiki_count = sum(1 for m in manifest if m.get("source") != "pixabay")
    print(f"city_photos_stock: total={len(manifest)} pixabay={pix_count} wikimedia_fallback={wiki_count} dry_run={args.dry_run}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
