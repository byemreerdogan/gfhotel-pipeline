#!/usr/bin/env python3
"""Generate small WebP cover thumbnails for Gluten Free Hotel Index.

Produces:
  - kapak-N.tar  (uncompressed tar, flat members: {slug}-{hash}.webp, max --tar-batch per archive)
  - kapak.csv    (slug,hash,width,height,kb,color)
  - optional SQL (ALTER TABLE hotels ADD COLUMN kapak TEXT DEFAULT '' + UPDATE statements)

Polite crawling rules:
  - User-Agent: GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)
  - At most 1 concurrent request per host, with >= 0.2s spacing per host.
  - On 403/404/410/429/5xx/timeout/SSL/corrupt/non-image: skip immediately; never bypass.
  - No AI images, no OTA scraping, no secrets.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import csv
import io
import json
import os
import random
import re
import sys
import tarfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import requests
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter

BOT_UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"
IMG_ACCEPT = "image/webp,image/jpeg,image/png,image/*;q=0.8"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
SLUG_RE = re.compile(r'data-slug="([^"]+)"')
SAFE_SLUG_RE = re.compile(r"^[a-z0-9-]+$")
HASH_RE = re.compile(r"^[0-9a-f]{6}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")

_tls = threading.local()
_host_locks_guard = threading.Lock()
_host_locks: dict[str, threading.Lock] = {}
_host_last_done: dict[str, float] = {}


def img_hash(u: str) -> str:
    """Exact JS-compatible FNV-1a 6-char hex hash matching web/worker.js imgHash()."""
    h = 2166136261
    for ch in str(u or ""):
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return f"{h:08x}"[:6]


def _get_session() -> requests.Session:
    s = getattr(_tls, "sess", None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({"User-Agent": BOT_UA})
        setattr(_tls, "sess", s)
    return s


def _get_host_lock(host: str) -> threading.Lock:
    with _host_locks_guard:
        lk = _host_locks.get(host)
        if lk is None:
            lk = threading.Lock()
            _host_locks[host] = lk
        return lk


def _fetch_text(url: str, timeout: tuple[float, float] = (8.0, 20.0)) -> str:
    r = _get_session().get(url, timeout=timeout, headers={"Accept": "text/html,application/json,application/xml;q=0.9,*/*;q=0.8"})
    r.raise_for_status()
    return r.text


def _fetch_json(url: str, timeout: tuple[float, float] = (8.0, 20.0)) -> Any:
    r = _get_session().get(url, timeout=timeout, headers={"Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def _dedupe_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def collect_trial300_slugs(base_url: str) -> tuple[list[str], list[str], dict[str, set[str]]]:
    """Return (priority_slugs, random_pool_slugs, group_sets)."""
    base = base_url.rstrip("/")

    home_html = _fetch_text(f"{base}/")
    home_slugs = _dedupe_keep_order(SLUG_RE.findall(home_html))

    rome_slugs: list[str] = []
    offset = 0
    while True:
        data = _fetch_json(f"{base}/api/v1/hotels?city=rome-it&limit=100&offset={offset}")
        hotels = data.get("hotels") or []
        for h in hotels:
            sl = str(h.get("slug") or "").strip()
            if sl:
                rome_slugs.append(sl)
        total = int(data.get("total") or 0)
        offset += len(hotels)
        if not hotels or offset >= total:
            break
    rome_slugs = _dedupe_keep_order(rome_slugs)

    cert_slugs: list[str] = []
    for p in range(1, 6):
        qs = f"?p={p}" if p > 1 else ""
        html_txt = _fetch_text(f"{base}/certified-gluten-free-hotels{qs}")
        cert_slugs.extend(SLUG_RE.findall(html_txt))
    cert_slugs = _dedupe_keep_order(cert_slugs)

    priority = _dedupe_keep_order(home_slugs + rome_slugs + cert_slugs)
    prio_set = set(priority)

    random_pool: list[str] = []
    for p in range(2, 31):
        try:
            html_txt = _fetch_text(f"{base}/countries?p={p}")
            for sl in SLUG_RE.findall(html_txt):
                if sl not in prio_set:
                    random_pool.append(sl)
        except Exception as ex:
            print(f"[warn] /countries?p={p} failed: {ex}", file=sys.stderr)
    random_pool = _dedupe_keep_order(random_pool)
    rng = random.Random(42)
    rng.shuffle(random_pool)

    groups = {
        "home": set(home_slugs),
        "rome": set(rome_slugs),
        "certified": set(cert_slugs),
    }
    return priority, random_pool, groups


def collect_full_slugs(base_url: str) -> list[str]:
    base = base_url.rstrip("/")
    idx_xml = _fetch_text(f"{base}/sitemap.xml")
    root = ET.fromstring(idx_xml)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    hotel_maps = [
        loc.text.strip()
        for loc in root.findall(".//s:sitemap/s:loc", ns)
        if loc.text and "/sitemap-hotels-en-" in loc.text
    ]
    slugs: list[str] = []
    for sm in hotel_maps:
        sm_xml = _fetch_text(sm, timeout=(10.0, 30.0))
        sroot = ET.fromstring(sm_xml)
        for loc in sroot.findall(".//s:url/s:loc", ns):
            if loc.text and "/hotel/" in loc.text:
                sl = urllib.parse.unquote(loc.text.split("/hotel/", 1)[1].split("?", 1)[0].strip("/"))
                if sl:
                    slugs.append(sl)
    return _dedupe_keep_order(slugs)


def fetch_card_covers(base_url: str, slugs: list[str], batch_size: int = 30) -> dict[str, dict[str, str]]:
    base = base_url.rstrip("/")
    out: dict[str, dict[str, str]] = {}
    for i in range(0, len(slugs), batch_size):
        chunk = slugs[i : i + batch_size]
        qs = urllib.parse.urlencode({"s": ",".join(chunk)})
        url = f"{base}/api/cards?{qs}"
        data = _fetch_json(url, timeout=(8.0, 25.0))
        for card in (data.get("cards") or []):
            sl = str(card.get("slug") or "").strip()
            img = str(card.get("img") or "").strip()
            px = str(card.get("px") or "").strip()
            if sl and img:
                out[sl] = {"img": img, "px": px}
        time.sleep(0.05)
    return out


def download_image_bytes(raw_img: str, base_url: str, min_gap: float = 0.2) -> tuple[bytes | None, str]:
    base = base_url.rstrip("/")
    if raw_img.startswith("/"):
        dl_url = base + raw_img
        is_self = True
    else:
        dl_url = raw_img
        is_self = False

    parsed = urllib.parse.urlparse(dl_url)
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in ("http", "https"):
        return None, "bad_url"

    lock = _get_host_lock(host)
    with lock:
        with _host_locks_guard:
            last = _host_last_done.get(host, 0.0)
        wait = min_gap - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        headers = {"User-Agent": BOT_UA, "Accept": IMG_ACCEPT}
        if not is_self:
            headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
        try:
            sess = _get_session()
            with sess.get(dl_url, headers=headers, stream=True, timeout=(8.0, 15.0), allow_redirects=True) as resp:
                status = resp.status_code
                if status in (403, 404, 410, 429):
                    return None, f"http_{status}"
                if status >= 400:
                    return None, f"http_{status}"
                ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if ct and not (ct.startswith("image/") or ct == "application/octet-stream"):
                    return None, f"ct_{ct}"
                cl_raw = resp.headers.get("content-length")
                if cl_raw and cl_raw.isdigit() and int(cl_raw) > MAX_DOWNLOAD_BYTES:
                    return None, "too_large"
                buf = io.BytesIO()
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        return None, "too_large"
                    buf.write(chunk)
                return buf.getvalue(), "ok"
        except requests.exceptions.SSLError:
            return None, "ssl_err"
        except requests.exceptions.Timeout:
            return None, "timeout"
        except requests.exceptions.RequestException as ex:
            return None, f"req_err:{type(ex).__name__}"
        finally:
            with _host_locks_guard:
                _host_last_done[host] = time.monotonic()


def convert_to_webp(
    raw_bytes: bytes,
    max_width: int = 640,
    quality: int = 68,
    min_quality: int = 38,
    target_kb: int = 45,
) -> tuple[bytes | None, int, int, str, int, str]:
    """Convert raw image bytes to stripped WebP <= target_kb if possible.

    Returns (webp_bytes, width, height, avg_hex_color, used_quality, status).
    """
    try:
        im = Image.open(io.BytesIO(raw_bytes))
        im.load()
    except Exception:
        return None, 0, 0, "", 0, "decode_err"

    if im.width < 100 or im.height < 60:
        return None, 0, 0, "", 0, "too_small"

    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass

    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        im = bg
    elif im.mode != "RGB":
        im = im.convert("RGB")

    if im.width > max_width:
        new_h = max(1, round(im.height * max_width / im.width))
        im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)

    r, g, b = im.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    avg_color = f"#{r:02x}{g:02x}{b:02x}"

    # Rebuild pixel buffer from raw bytes to strip EXIF, XMP, and ICC profiles completely.
    clean = Image.frombytes("RGB", im.size, im.tobytes())

    qualities = [quality]
    for q in (62, 56, 50, 44, 38):
        if q < quality and q >= min_quality:
            qualities.append(q)
    if min_quality not in qualities:
        qualities.append(min_quality)

    target_bytes = target_kb * 1024
    best_bytes = b""
    used_q = quality
    for q in qualities:
        out = io.BytesIO()
        clean.save(out, format="WEBP", quality=q, method=6)
        data = out.getvalue()
        best_bytes = data
        used_q = q
        if len(data) <= target_bytes:
            break

    try:
        check = Image.open(io.BytesIO(best_bytes))
        check.load()
        if check.width > max_width or check.height <= 0 or len(check.getexif()) != 0:
            return None, 0, 0, "", 0, "verify_err"
    except Exception:
        return None, 0, 0, "", 0, "verify_err"

    return best_bytes, clean.width, clean.height, avg_color, used_q, "ok"


def _sql_escape(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def write_sql_from_csv(csv_path: str, sql_path: str) -> int:
    rows: list[dict[str, str]] = []
    with open(csv_path, "r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            sl = row["slug"].strip()
            h = row["hash"].strip().lower()
            col = row["color"].strip().lower()
            if not SAFE_SLUG_RE.match(sl) or not HASH_RE.match(h) or not HEX_COLOR_RE.match(col):
                print(f"[warn] skipping invalid CSV row: {row}", file=sys.stderr)
                continue
            rows.append({"slug": sl, "hash": h, "color": col})

    os.makedirs(os.path.dirname(os.path.abspath(sql_path)), exist_ok=True)
    with open(sql_path, "w", encoding="utf-8") as fh:
        fh.write("-- Gemini 19 Ara 2026: A1 300-otel kucuk kapak denemesi (YALNIZ TEST D1)\n")
        fh.write("-- ONEMLI: v21c test Worker'i yuklenmeden ONCE calistirilmalidir.\n")
        fh.write("ALTER TABLE hotels ADD COLUMN kapak TEXT DEFAULT '';\n")
        for r in rows:
            val = f"{r['hash']}|{r['color']}"
            fh.write(f"UPDATE hotels SET kapak={_sql_escape(val)} WHERE slug={_sql_escape(r['slug'])};\n")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build 640px WebP hotel cover thumbnails.")
    ap.add_argument("--mode", choices=["trial300", "full"], default="trial300")
    ap.add_argument("--base-url", default="https://glutenfreehotelindex.com")
    ap.add_argument("--out-dir", default="cover_out")
    ap.add_argument("--sql-out", default="")
    ap.add_argument("--sql-from-csv", default="")
    ap.add_argument("--max-width", type=int, default=640)
    ap.add_argument("--quality", type=int, default=68)
    ap.add_argument("--min-quality", type=int, default=38)
    ap.add_argument("--target-kb", type=int, default=45)
    ap.add_argument("--tar-batch", type=int, default=5000)
    ap.add_argument("--target-count", type=int, default=300)
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    if args.sql_from_csv:
        if not args.sql_out:
            ap.error("--sql-out is required with --sql-from-csv")
        n = write_sql_from_csv(args.sql_from_csv, args.sql_out)
        print(f"Wrote {n} SQL updates to {args.sql_out}")
        return 0

    os.makedirs(args.out_dir, exist_ok=True)
    groups: dict[str, set[str]] = {}
    selected: dict[str, dict[str, str]] = {}

    if args.mode == "trial300":
        priority_slugs, random_pool, groups = collect_trial300_slugs(args.base_url)
        print(
            f"Priority slugs: {len(priority_slugs)} "
            f"(home={len(groups['home'])}, rome={len(groups['rome'])}, cert={len(groups['certified'])}), "
            f"random pool={len(random_pool)}"
        )
        prio_covers = fetch_card_covers(args.base_url, priority_slugs)
        for sl in priority_slugs:
            if sl in prio_covers:
                selected[sl] = prio_covers[sl]
        print(f"Priority hotels with cover URLs: {len(selected)}")

        need = max(0, args.target_count - len(selected))
        idx = 0
        while need > 0 and idx < len(random_pool):
            batch_size = min(max(need * 2, 30), 90)
            batch = random_pool[idx : idx + batch_size]
            idx += len(batch)
            rcovers = fetch_card_covers(args.base_url, batch)
            for sl in batch:
                if sl in rcovers and sl not in selected:
                    selected[sl] = rcovers[sl]
                    need -= 1
                    if need <= 0:
                        break
        print(f"Total selected hotels with cover URLs: {len(selected)}")
    else:
        all_slugs = collect_full_slugs(args.base_url)
        print(f"Full sitemap slugs: {len(all_slugs)}")
        selected = fetch_card_covers(args.base_url, all_slugs)
        print(f"Full hotels with cover URLs: {len(selected)}")

    def process_one(item: tuple[str, dict[str, str]]) -> dict[str, Any]:
        slug, meta = item
        if not SAFE_SLUG_RE.match(slug):
            return {"slug": slug, "status": "bad_slug"}
        raw_img = meta["img"]
        h = img_hash(raw_img)
        if not HASH_RE.match(h):
            return {"slug": slug, "status": "bad_hash"}
        raw_bytes, dl_status = download_image_bytes(raw_img, args.base_url)
        if raw_bytes is None:
            return {"slug": slug, "status": dl_status, "img": raw_img}
        webp_bytes, w, ht, color, used_q, cv_status = convert_to_webp(
            raw_bytes,
            max_width=args.max_width,
            quality=args.quality,
            min_quality=args.min_quality,
            target_kb=args.target_kb,
        )
        if webp_bytes is None:
            return {"slug": slug, "status": cv_status, "img": raw_img}
        return {
            "slug": slug,
            "hash": h,
            "filename": f"{slug}-{h}.webp",
            "width": w,
            "height": ht,
            "bytes": webp_bytes,
            "kb": len(webp_bytes) / 1024.0,
            "color": color,
            "quality": used_q,
            "status": "ok",
        }

    ok_items: list[dict[str, Any]] = []
    skip_counts: collections.Counter[str] = collections.Counter()
    items = sorted(selected.items(), key=lambda kv: kv[0])

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(process_one, it) for it in items]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if res["status"] == "ok":
                ok_items.append(res)
            else:
                skip_counts[res["status"]] += 1

    ok_items.sort(key=lambda r: r["slug"])

    # Clean any stale kapak-*.tar in out_dir before writing new archives.
    for nm in os.listdir(args.out_dir):
        if re.match(r"^kapak-\d+\.tar$", nm):
            os.remove(os.path.join(args.out_dir, nm))

    tar_paths: list[str] = []
    batch = max(1, args.tar_batch)
    for bi in range(0, len(ok_items), batch):
        part = bi // batch + 1
        tpath = os.path.join(args.out_dir, f"kapak-{part}.tar")
        with tarfile.open(tpath, "w") as tf:
            for r in ok_items[bi : bi + batch]:
                data = r["bytes"]
                ti = tarfile.TarInfo(name=r["filename"])
                ti.size = len(data)
                ti.mode = 0o644
                ti.mtime = 0
                tf.addfile(ti, io.BytesIO(data))
        tar_paths.append(tpath)

    csv_path = os.path.join(args.out_dir, "kapak.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["slug", "hash", "width", "height", "kb", "color"])
        for r in ok_items:
            w.writerow([r["slug"], r["hash"], r["width"], r["height"], f"{r['kb']:.1f}", r["color"]])

    if args.sql_out:
        sql_n = write_sql_from_csv(csv_path, args.sql_out)
        print(f"Wrote {sql_n} SQL updates to {args.sql_out}")

    kbs = [r["kb"] for r in ok_items]
    over_target = sum(1 for x in kbs if x > args.target_kb)
    summary = {
        "mode": args.mode,
        "selected": len(selected),
        "generated": len(ok_items),
        "skipped": sum(skip_counts.values()),
        "skip_reasons": dict(skip_counts.most_common()),
        "avg_kb": round(sum(kbs) / len(kbs), 1) if kbs else 0.0,
        "max_kb": round(max(kbs), 1) if kbs else 0.0,
        "min_kb": round(min(kbs), 1) if kbs else 0.0,
        "over_target_kb": over_target,
        "tars": [os.path.basename(p) for p in tar_paths],
    }
    if groups:
        ok_slugs = {r["slug"] for r in ok_items}
        summary["coverage"] = {k: f"{len(v & ok_slugs)}/{len(v)}" for k, v in groups.items()}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
