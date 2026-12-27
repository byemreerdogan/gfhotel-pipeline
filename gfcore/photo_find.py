"""E5: find photos for published hotels that have no usable photo (part of the daily `enrich` run).

Sources, in this order:
1. The hotel's own website: home page, gallery/room pages it links to and pages the scanner already knows.
2. Wikidata/Wikimedia Commons: a lodging item within 150 m with the same name and a free licence.

Rules: robots.txt first, no retry after 403/429/CAPTCHA, never OTA images, the page must be about THIS hotel,
a picture found for two hotels is used for neither, and every picture is accepted by the vision model before use.
Each search is remembered in `photo_search`, so a hotel is searched again only after `RETRY_DAYS`.
Prints numbers only.
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import datetime
import importlib
import json
import os
import sys
import threading
import time
from typing import Any

from gfcore.master import DIRTY_IMG, _now_iso, connect_master
from gfcore.photos import BAD_PHOTO_URL_RE, VisionPoolClient
from gfcore.rules import _domain_of

RETRY_DAYS = 30
MAX_DOWNLOADS = 18
MAX_CANDS = 9
MAX_KEEP = 5

TARGET_SQL = """
SELECT h.id, h.name, h.city, h.country_code, h.address, h.lat, h.lon, h.website, h.evidence_url
FROM hotels h LEFT JOIN photo_search s ON s.hotel_id = h.id
WHERE h.state='published'
  AND NOT EXISTS (SELECT 1 FROM photos p WHERE p.hotel_id=h.id AND COALESCE(p.status,'')!='hide')
  AND (s.hotel_id IS NULL OR s.searched_at < ?)
ORDER BY h.id LIMIT ?
"""


def _pipe_mod(name: str) -> Any:
    pipe_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline")
    if pipe_dir not in sys.path:
        sys.path.insert(0, pipe_dir)
    return importlib.import_module(name)


def ensure_table(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS photo_search(hotel_id TEXT PRIMARY KEY, searched_at TEXT NOT NULL, result TEXT NOT NULL)"
    )


def pixels_fit(px: dict[str, Any]) -> bool:
    return not (
        px.get("hard_bad")
        or px["width"] < 600
        or px["height"] < 360
        or not (0.55 <= px["aspect"] <= 2.8)
        or px.get("gray_entropy", 0) < 3.2
        or px.get("rgb_std", 0) < 12.0
    )


def site_candidates(h: dict[str, Any], known_pages: list[str], own_domain: bool, bp: Any) -> tuple[list[tuple[str, str]], str]:
    """Return ([(image_url, page_url)], reason). Reads at most the home page + 6 inner pages."""
    web = str(h.get("website") or "").strip()
    if not web or bp.is_ota_host(web):
        return [], "no_site"
    st, fin, html, why = 0, web, "", ""
    for vu in bp._url_variants(web):
        st, fin, html, why = bp._fetch_html_polite_b(vu)
        if (st == 200 and html) or why not in ("dns_err", "tls_err", "conn_err", "timeout"):
            break
    if why in ("bot_blocked", "robots_disallowed", "cf_challenge", "ota_host"):
        return [], "blocked"
    if st != 200 or not html:
        return [], "unreachable"
    rd0, rd1 = bp._reg_domain(web), bp._reg_domain(fin)
    changed = bool(rd0 and rd1 and rd0 != rd1)
    chain = bp._is_chain_domain(web) or bp._is_chain_domain(fin)
    ext = bp._extract_b_candidates(html, fin, rd1 or rd0)
    if bp.HOTEL_CLOSED_RE.search(" ".join([ext["title"], ext["h1"], ext["body"][:2500]])):
        return [], "closed"
    ok, _ = bp._page_matches_hotel(
        h.get("name") or "", h.get("city") or "", h.get("address") or "", ext["title"], ext["h1"], ext["body"], fin, changed, chain
    )
    # A site that belongs to this one hotel only needs no name on its home page (often a bare picture).
    if not ok and not (own_domain and not changed and not chain):
        return [], "page_of_other_hotel"
    cands: list[tuple[str, str]] = [(u, fin) for u in ext["cands"]]
    subs = list(ext["subs"][:4])
    if not chain:
        subs += [u for u in known_pages if bp.SUBPAGE_14_STRONG_RE.search(u) and not bp.SUBPAGE_EXCLUDE_RE.search(u)][:4]
    seen_pages, seen = {fin}, {u for u, _ in cands}
    for su in subs:
        if len(cands) >= 30 or len(seen_pages) >= 7:
            break
        if su in seen_pages:
            continue
        seen_pages.add(su)
        sst, sfin, shtml, _ = bp._fetch_html_polite_b(su, timeout=(6.0, 10.0))
        if sst == 200 and shtml and bp._reg_domain(sfin) in (rd0, rd1):
            for u in bp._extract_b_candidates(shtml, sfin, rd1 or rd0)["cands"]:
                if u not in seen:
                    seen.add(u)
                    cands.append((u, sfin))
    if len(cands) < 6:
        for u in bp._fetch_sitemap_images_b(fin, ext["sitemap_hints"], h.get("name") or "", chain):
            if u not in seen:
                seen.add(u)
                cands.append((u, fin))
    return cands, "ok" if cands else "no_images"


def fetch_images(cands: list[tuple[str, str]], banned: set[str], bp: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    dhs: list[str] = []
    tried = 0
    for url, page in cands:
        if tried >= MAX_DOWNLOADS or len(out) >= MAX_CANDS:
            break
        if url in banned or BAD_PHOTO_URL_RE.search(url):
            continue
        tried += 1
        dl = bp._download_img_polite(url, referer=page, timeout=(6.0, 12.0), max_bytes=8_000_000, min_gap=0.2)
        if dl["err"] or not dl["raw"]:
            continue
        try:
            px = bp.inspect_pixels(dl["raw"])
            if not pixels_fit(px) or any(bp.hamming_dhash(px["dhash"], d) <= 6 for d in dhs):
                continue
            thumb = bp._make_thumb_b64(dl["raw"], 384, 76)
        except Exception:
            continue
        dhs.append(px["dhash"])
        out.append({
            "url": url, "page": page, "w": int(px["width"]), "h": int(px["height"]),
            "sha256": px["sha256"], "dhash": px["dhash"], "thumb_b64": thumb, "license": "",
        })
    return out


def drop_shared(found: dict[str, list[dict[str, Any]]], bp: Any) -> int:
    """A picture (same bytes or nearly the same look) offered for two hotels proves nothing: drop it everywhere."""
    by_sha: dict[str, set[str]] = collections.defaultdict(set)
    items: list[tuple[str, dict[str, Any]]] = [(hid, it) for hid, its in found.items() for it in its]
    for hid, it in items:
        by_sha[it["sha256"]].add(hid)
    bank = [(int(it["dhash"], 16), hid) for hid, it in items]
    dropped = 0
    for hid, its in found.items():
        keep = []
        for it in its:
            v = int(it["dhash"], 16)
            if len(by_sha[it["sha256"]]) > 1 or any(o != hid and (v ^ b).bit_count() <= 6 for b, o in bank):
                dropped += 1
            else:
                keep.append(it)
        found[hid] = keep
    return dropped


def judge_sheet(h: dict[str, Any], items: list[dict[str, Any]], client: Any, bp: Any, deadline: float) -> list[dict[str, Any]]:
    grid = base64.b64encode(bp._build_grid_3x3(items)).decode("ascii")
    label = f"hotel={h['name']} ({h['city']}, {h['country_code']})"
    parts = [
        {"text": f"Audit cells 1 to {len(items)} strictly:\n" + "\n".join(f"[{n}] {label}" for n in range(1, len(items) + 1))},
        {"inlineData": {"mimeType": "image/jpeg", "data": grid}},
    ]
    res, _ = client.call_json(bp.B4_SYS_PROMPT, parts, bp.B4_VISION_SCHEMA, deadline=deadline)
    good = []
    for r in res if isinstance(res, list) else []:
        n = int(r.get("cell") or 0) if isinstance(r, dict) else 0
        if 1 <= n <= len(items) and r.get("verdict") == "keep" and r.get("category") in bp.GOOD_VISION_CATS:
            good.append({**items[n - 1], "cat": r["category"]})
    uniq = {g["url"]: g for g in good}
    return sorted(
        uniq.values(),
        key=lambda p: (bp.CAT_COVER_RANK.get(p["cat"], 9), 0 if 1.2 <= p["w"] / max(1, p["h"]) <= 2.1 else 1, -p["w"] * p["h"]),
    )[:MAX_KEEP]


def save_photos(conn: Any, hid: str, photos: list[dict[str, Any]], rule: str) -> None:
    now = _now_iso()
    for rank, p in enumerate(photos):
        conn.execute(
            """INSERT INTO photos(hotel_id, url, source_page, width, height, sha256, dhash, photo_class, status, cover_rank,
                                  license, checked_at, raw_fmt, orig_idx)
               VALUES(?,?,?,?,?,?,?,?, 'ok', ?,?,?, 'list4', ?)
               ON CONFLICT(hotel_id, url) DO NOTHING""",
            (hid, p["url"], p["page"], p["w"], p["h"], p["sha256"], p["dhash"], p["cat"], rank, p["license"], now, rank),
        )
    conn.execute("UPDATE hotels SET has_img=1, dirty_mask=dirty_mask|?, updated_at=? WHERE id=?", (DIRTY_IMG, now, hid))
    conn.execute(
        "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?, 'photos', 'ok', ?, ?, ?)",
        (hid, rule, f"found={len(photos)}", now),
    )


def run_photo_find(
    master_path: str, *, api_key: str = "", max_minutes: float = 40.0, max_hotels: int = 2000, workers: int = 24, run_id: str = ""
) -> dict[str, Any]:
    t0 = time.monotonic()
    deadline = t0 + max_minutes * 60.0
    crawl_deadline = t0 + max_minutes * 60.0 * 0.6
    conn = connect_master(master_path)
    started = _now_iso()
    counts: collections.Counter[str] = collections.Counter()
    try:
        ensure_table(conn)
        since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=RETRY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        targets = [dict(r) for r in conn.execute(TARGET_SQL, (since, max_hotels))]
        if not targets:
            return {"status": "done", "targets": 0}
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY missing")
        bp, cc = _pipe_mod("b_photos"), _pipe_mod("c_cover_audit")
        models, pst = cc._probe_gemini_models_strict(api_key)
        if pst == "daily_quota":  # nothing may be used without the vision check, so do not bother the hotel sites either
            return {"status": "quota_wait", "targets": len(targets), "found": 0}
        client = VisionPoolClient(api_key, models, cc)

        dom_count: collections.Counter[str] = collections.Counter(
            _domain_of(str(r[0] or "")) for r in conn.execute("SELECT website FROM hotels WHERE website IS NOT NULL")
        )
        pages: dict[str, list[str]] = collections.defaultdict(list)
        want = {_domain_of(str(t["website"] or "")) for t in targets}
        for r in conn.execute("SELECT site_domain, COALESCE(final_url, url) u FROM pages WHERE http_status=200"):
            if str(r["site_domain"]) in want:
                pages[str(r["site_domain"])].append(str(r["u"]))
        banned: dict[str, set[str]] = collections.defaultdict(set)
        for r in conn.execute("SELECT hotel_id, url FROM photos WHERE status='hide'"):
            banned[str(r["hotel_id"])].add(str(r["url"]))
        used_urls = {str(r[0]) for r in conn.execute("SELECT url FROM photos")}

        def crawl(t: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
            if time.monotonic() >= crawl_deadline:
                return str(t["id"]), [], "not_reached"
            try:
                dom = _domain_of(str(t["website"] or ""))
                cands, why = site_candidates(t, pages.get(dom, []), dom_count[dom] == 1, bp)
                cands = [c for c in cands if c[0] not in used_urls]
                imgs = fetch_images(cands, banned[str(t["id"])], bp)
                return str(t["id"]), imgs, why if imgs or why != "ok" else "images_unfit"
            except Exception as ex:
                return str(t["id"]), [], f"error_{type(ex).__name__}"

        found: dict[str, list[dict[str, Any]]] = {}
        reason: dict[str, str] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for hid, imgs, why in ex.map(crawl, targets):
                found[hid], reason[hid] = imgs, why
        counts["shared_dropped"] = drop_shared(found, bp)

        status = "done"
        by_id = {str(t["id"]): t for t in targets}

        def settle(hid: str, result: str) -> None:
            conn.execute("INSERT OR REPLACE INTO photo_search VALUES(?,?,?)", (hid, _now_iso(), result))
            counts[result] += 1
            conn.commit()

        wiki_lock = threading.Lock()

        def decide(hid: str) -> tuple[str, list[dict[str, Any]], str, str]:
            """Runs in a worker thread: (hotel, accepted photos, rule, result). Stops by raising."""
            t = by_id[hid]
            good = judge_sheet(t, found[hid], client, bp, deadline) if found[hid] else []
            if good:
                return hid, good, "e5_own_site", "found_own_site"
            if time.monotonic() >= deadline:
                raise TimeoutError
            wiki: list[dict[str, Any]] = []
            for w in bp._wikidata_lodging_match({**t, "official_website": t["website"]}):
                with wiki_lock:  # one Commons file for one hotel
                    if w["url"] in used_urls:
                        continue
                    used_urls.add(w["url"])
                for im in fetch_images([(w["url"], w["source_page"])], banned[hid], bp):
                    wiki.append({**im, "license": f"{w['license']} | {w['author']}"[:200]})
            good = judge_sheet(t, wiki, client, bp, deadline) if wiki else []
            if good:
                return hid, good, "e5_wikimedia", "found_wikimedia"
            return hid, [], "", f"none_{'rejected' if found[hid] else reason[hid]}"

        todo = [h for h in found if found[h]] + [h for h in found if not found[h] and reason[h] != "not_reached"]
        counts["not_reached"] = sum(1 for h in found if reason[h] == "not_reached" and not found[h])
        print(json.dumps({"crawl_minutes": round((time.monotonic() - t0) / 60, 1), "with_candidates": sum(1 for v in found.values() if v),
                          "crawl": dict(collections.Counter(reason.values()))}), flush=True)
        # A small window of running hotels (never `as_completed` over cancelled futures: it waits for them for ever).
        ex2 = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        window: collections.deque[concurrent.futures.Future[Any]] = collections.deque()
        queue = collections.deque(todo)
        while queue or window:
            while queue and len(window) < 16 and status == "done":
                window.append(ex2.submit(decide, queue.popleft()))
            if not window:
                break
            try:
                hid, good, rule, result = window.popleft().result()
            except (TimeoutError, cc.DailyQuotaError) as ex:
                if status == "done":
                    status = "time_budget" if isinstance(ex, TimeoutError) else "quota_wait"
                continue
            if good:
                save_photos(conn, hid, good, rule)
            settle(hid, result)
            done_n = sum(v for k, v in counts.items() if k.startswith(("found_", "none_")))
            if done_n % 100 == 0:
                print(json.dumps({"settled": done_n, "minutes": round((time.monotonic() - t0) / 60, 1)}), flush=True)
        ex2.shutdown(wait=True)
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'photo_find', ?, ?, ?, ?, ?, ?)""",
                (run_id, started, _now_iso(), len(targets), sum(v for k, v in counts.items() if k.startswith(("found_", "none_"))),
                 status, json.dumps(dict(counts))),
            )
        conn.commit()
        return {"status": status, "targets": len(targets), "minutes": round((time.monotonic() - t0) / 60, 1), "counts": dict(counts)}
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.photo_find")
    ap.add_argument("--master", required=True)
    ap.add_argument("--max-minutes", type=float, default=40.0)
    ap.add_argument("--max-hotels", type=int, default=2000)
    ap.add_argument("--run-id", default="")
    a = ap.parse_args()
    res = run_photo_find(
        a.master, api_key=os.environ.get("GEMINI_API_KEY", "").strip(), max_minutes=a.max_minutes, max_hotels=a.max_hotels,
        run_id=f"{a.run_id}-find" if a.run_id else "",
    )
    print(json.dumps({"photo_find": res}), flush=True)


if __name__ == "__main__":
    _cli()
