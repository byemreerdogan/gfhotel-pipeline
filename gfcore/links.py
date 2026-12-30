"""Stage 5 website & booking link hygiene checks (D1-D10, G10 dirty bit).

- D9: Real country-code verification for Booking URLs (with D5 exceptions: GG/JE/IM->GB, SJ->NO)
      and cross-hotel duplicate canonical ID detection across b/bid/e/h/a -> BOTH hotels `review`.
      Unverified format-only passes are labeled `format_ok` (NEVER falsely `ok`).
- D10: Numeric Booking ID `bid` (digits only) is a valid booking link unless `bmis=1`.
       Flag keys `hv`, `av`, `ev`, `bmis`, `bok` are metadata stored in `hotels.links_flags_json`,
       NEVER counted as rows in `links`. `no_links` is used ONLY for genuinely empty link dicts.
- G10: Sets `DIRTY_LINKS` bit on `hotels.dirty_mask` whenever a hotel has any hidden link.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import re
import unicodedata
import urllib.parse
from typing import Any

from gfcore.master import (
    DIRTY_LINKS,
    LINK_FLAG_KEYS,
    _now_iso,
    _safe_json_loads,
    connect_master,
)
from gfcore.rules import OTA_SOCIAL_SHORTENER_DOMAINS, _domain_of, _reg_domain

SEARCH_LINK_RE = re.compile(
    r"(?:/search(?:results?)?(?:[/?#]|$)|[?&](?:ss|q|query|destination|dest_id|city)=)",
    re.I,
)
AFFILIATE_PARAM_RE = re.compile(
    r"[?&](?:aid|affiliate|tag|partner|label|clickid|awc)=\w+",
    re.I,
)
VALID_BOOKING_HOSTS: dict[str, re.Pattern[str]] = {
    "b": re.compile(r"booking\.com$", re.I),
    "booking": re.compile(r"booking\.com$", re.I),
    "e": re.compile(r"expedia\.", re.I),
    "expedia": re.compile(r"expedia\.", re.I),
    "h": re.compile(r"hotels\.com$", re.I),
    "hotels": re.compile(r"hotels\.com$", re.I),
    "a": re.compile(r"agoda\.com$", re.I),
    "agoda": re.compile(r"agoda\.com$", re.I),
}
BOOKING_HOTEL_PATH_RE = re.compile(r"booking\.com/hotel/([a-z]{2})/([^/?#]+)", re.I)
BOOKING_HTML_EXT_RE = re.compile(r"\.(?:[a-z]{2}(?:-[a-z]{2})?\.)?html?$", re.I)
D5_COUNTRY_EXCEPTIONS: frozenset[tuple[str, str]] = frozenset({
    ("GG", "GB"),
    ("JE", "GB"),
    ("IM", "GB"),
    ("SJ", "NO"),
})
EXPEDIA_HID_RE = re.compile(r"\.?(h\d+)\.Hotel-Information", re.I)
HOTELS_HOID_RE = re.compile(r"/(ho\d+)(?:/|$|\?)", re.I)
AGODA_HID_RE = re.compile(r"[?&]hid=(\d+)", re.I)


def split_links_and_flags(raw_links_json: str | None) -> tuple[list[tuple[str, str, int]], dict[str, Any]]:
    """Split live D1 links JSON into pure booking links (prov, value, raw_is_int) and metadata flags."""
    obj = _safe_json_loads(raw_links_json, {})
    links_list: list[tuple[str, str, int]] = []
    flags: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if ks in LINK_FLAG_KEYS:
                flags[ks] = v
                continue
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, int):
                links_list.append((ks, str(v), 1))
            elif isinstance(v, str) and v.strip():
                links_list.append((ks, v.strip(), 0))
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict) and item.get("url"):
                prov = str(item.get("provider") or item.get("p") or "link")
                if prov in LINK_FLAG_KEYS:
                    continue
                links_list.append((prov, str(item["url"]).strip(), 0))
    return links_list, flags


def backfill_links_from_raw(conn: Any) -> dict[str, int]:
    """D10 migration helper: remove stray flag rows from `links` and backfill `bid` + `links_flags_json`."""
    placeholders = ",".join("?" for _ in LINK_FLAG_KEYS)
    del_cur = conn.execute(
        f"DELETE FROM links WHERE provider IN ({placeholders})",
        tuple(sorted(LINK_FLAG_KEYS)),
    )
    removed_flags = del_cur.rowcount
    inserted_links = 0
    updated_flags = 0

    rows = conn.execute("SELECT id, raw_links_json, links_flags_json FROM hotels").fetchall()
    for r in rows:
        hid = str(r["id"])
        raw = r["raw_links_json"]
        if not raw:
            continue
        links_list, flags = split_links_and_flags(raw)
        if flags:
            flags_str = json.dumps(flags, ensure_ascii=False, separators=(",", ":"))
            if r["links_flags_json"] != flags_str:
                conn.execute("UPDATE hotels SET links_flags_json=? WHERE id=?", (flags_str, hid))
                updated_flags += 1
        for prov, val, is_int in links_list:
            cur = conn.execute(
                """INSERT INTO links(hotel_id, provider, url, raw_is_int, status, checked_at)
                   VALUES(?,?,?,?, 'pending', NULL)
                   ON CONFLICT(hotel_id, provider) DO UPDATE SET
                     raw_is_int = excluded.raw_is_int""",
                (hid, prov, val, is_int),
            )
            # rowcount is 1 on insert or update; only count genuinely new links via quick check isn't needed for correctness
            if cur.rowcount:
                inserted_links += 1
    return {
        "removed_flag_rows": removed_flags,
        "upserted_link_rows": inserted_links,
        "flags_updated_hotels": updated_flags,
    }


def _flag_is_on(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes")
    return False


def canonical_link_id(provider: str, url: str | None) -> tuple[str, str] | None:
    """Return normalized (provider_key, canonical_id) for cross-hotel duplicate detection (D6/D9)."""
    s = str(url or "").strip()
    if not s:
        return None
    p = provider.lower()
    if p in ("b", "booking"):
        m = BOOKING_HOTEL_PATH_RE.search(s)
        if m:
            cc = m.group(1).lower()
            slug = BOOKING_HTML_EXT_RE.sub("", m.group(2)).strip().lower()
            if slug:
                return ("b", f"{cc}/{slug}")
        try:
            pu = urllib.parse.urlparse(s)
            path = (pu.path or "").strip("/").lower()
            if path:
                return ("b", path)
        except Exception:
            pass
        return ("b", s.lower())
    if p == "bid":
        if re.fullmatch(r"\d+", s):
            return ("bid", s)
        return None
    if p in ("e", "expedia"):
        if re.fullmatch(r"h\d+", s, re.I):
            return ("e", s.lower())
        m = EXPEDIA_HID_RE.search(urllib.parse.unquote(s))
        if m:
            return ("e", m.group(1).lower())
        return ("e", s.lower())
    if p in ("h", "hotels"):
        if re.fullmatch(r"ho\d+", s, re.I):
            return ("h", s.lower())
        m = HOTELS_HOID_RE.search(urllib.parse.unquote(s))
        if m:
            return ("h", m.group(1).lower())
        return ("h", s.lower())
    if p in ("a", "agoda"):
        if re.fullmatch(r"\d+", s):
            return ("a", s)
        m = AGODA_HID_RE.search(urllib.parse.unquote(s))
        if m:
            return ("a", m.group(1))
        return ("a", s.lower())
    return (p, s.lower())


def check_website_url(website: str | None) -> tuple[str, str, str]:
    s = str(website or "").strip()
    if not s:
        return "hide", "d1_missing_website", "empty"
    if not re.match(r"^https?://", s, re.I):
        s = "http://" + s
    dom = _domain_of(s)
    rdom = _reg_domain(dom)
    if not dom or "." not in dom:
        return "hide", "d1_bad_website", "invalid_host"
    if dom in OTA_SOCIAL_SHORTENER_DOMAINS or rdom in OTA_SOCIAL_SHORTENER_DOMAINS:
        return "hide", "d3_ota_or_social", rdom
    return "ok", "d1_ok", ""


def check_booking_link(
    provider: str,
    url: str | None,
    *,
    hotel_country_code: str = "",
    bmis: bool = False,
) -> tuple[str, str, int | None]:
    """Validate booking link format, `bid`/`bmis` rules (D10), and Booking country code (D5/D9).

    Returns (status, reason, country_ok) where status is 'format_ok' | 'review' | 'hide'.
    """
    s = str(url or "").strip()
    if not s:
        return "hide", "empty", None
    p = provider.lower()

    # D10: When bmis=1, do NOT open the Booking button.
    if bmis and p in ("b", "bid", "booking"):
        return "hide", "bmis_disabled", None

    # D10: Booking numeric ID `bid` (digits only) is a valid booking link.
    if p == "bid":
        if re.fullmatch(r"\d+", s):
            return "format_ok", "bid_id", None
        return "hide", "invalid_bid", None

    # Compact provider IDs stored in live D1 (Expedia h12345, Hotels.com ho12345, Agoda numeric)
    if p in ("e", "expedia") and re.fullmatch(r"h\d+", s, re.I):
        return "format_ok", "compact_id", None
    if p in ("h", "hotels") and re.fullmatch(r"ho\d+", s, re.I):
        return "format_ok", "compact_id", None
    if p in ("a", "agoda") and re.fullmatch(r"\d+", s):
        return "format_ok", "compact_id", None

    if not re.match(r"^https?://", s, re.I):
        return "hide", "invalid_scheme", None
    if SEARCH_LINK_RE.search(s):
        return "hide", "search_page", None
    if AFFILIATE_PARAM_RE.search(s):
        return "hide", "affiliate_leak", None
    try:
        pu = urllib.parse.urlparse(s)
        path = (pu.path or "").strip("/")
        host = (pu.hostname or "").lower()
    except Exception:
        return "hide", "parse_error", None
    if not path:
        return "hide", "homepage_only", None
    pat = VALID_BOOKING_HOSTS.get(p)
    if pat and not pat.search(host):
        return "hide", "host_mismatch", None

    # D5/D9: Booking URL country code vs hotel country code (with D5 exceptions)
    if p in ("b", "booking"):
        m = BOOKING_HOTEL_PATH_RE.search(s)
        hcc = str(hotel_country_code or "").strip().upper()
        if m and hcc:
            bcc = m.group(1).upper()
            if bcc == hcc or (hcc, bcc) in D5_COUNTRY_EXCEPTIONS:
                return "format_ok", "country_ok_format_ok", 1
            return "review", f"d5_country_mismatch:{bcc.lower()}!={hcc.lower()}", 0
    return "format_ok", "format_ok", None


_GENERIC_NAME_TOKENS = frozenset(
    "hotel hotels the and albergo resort spa inn house guest guesthouse bed breakfast hostel pension b&b "
    "restaurant ristorante residence apartments suites boutique hostal casa villa gasthof garni bnb".split()
)


def _name_tokens(name: str | None) -> list[str]:
    s = (name or "").lower().replace("ß", "ss").replace("ø", "o").replace("ł", "l")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return [t for t in re.split(r"[^a-z0-9]+", s) if len(t) >= 2]


def _same_property(a: Any, b: Any) -> bool:
    """Two records of one hotel: next door to each other AND (nearly the same name or the same own website)."""
    if None in (a["lat"], a["lon"], b["lat"], b["lon"]):
        return False
    dy = (a["lat"] - b["lat"]) * 111_000
    dx = (a["lon"] - b["lon"]) * 111_000 * math.cos(math.radians(a["lat"]))
    if math.hypot(dx, dy) > 200:
        return False
    # the town is not a name: "Hotel Europa - Riva del Garda" and "Hotel Sole - Riva del Garda" are neighbours
    drop = _GENERIC_NAME_TOKENS | set(_name_tokens(a["city"])) | set(_name_tokens(b["city"]))
    ta, tb = set(_name_tokens(a["name"])) - drop, set(_name_tokens(b["name"])) - drop
    if ta and tb and len(ta & tb) / len(ta | tb) >= 0.6:
        return True
    da, db = _domain_of(str(a["website"] or "")), _domain_of(str(b["website"] or ""))
    return bool(da and da == db and str(a["website"]).rstrip("/") == str(b["website"]).rstrip("/"))


def resolve_shared_link(canon: tuple[str, str], hotels: list[Any]) -> set[str]:
    """D11: hotels that may keep a booking link found on several hotels. One link opens one hotel only.

    - Records of the same property keep it together.
    - A Booking address carries the hotel's name: the single best name match keeps it.
    - Numeric ids say nothing about the owner: nobody keeps them (a missing button beats a wrong one).
    """
    if all(_same_property(hotels[0], h) for h in hotels[1:]):
        return {str(h["id"]) for h in hotels}
    if canon[0] != "b":
        return set()
    slug = canon[1].split("/")[-1]
    slug_toks = _name_tokens(slug.replace("-", " "))
    joined = "".join(slug_toks)
    scores: list[tuple[float, str]] = []
    for h in hotels:
        toks = _name_tokens(h["name"])
        key = [t for t in toks if t not in _GENERIC_NAME_TOKENS] or toks
        city = set(_name_tokens(h["city"]))
        hit = sum((0.5 if t in city else 1.0) for t in key if t in joined)
        cover = hit / max(1.0, sum((0.5 if t in city else 1.0) for t in key))
        extra = [t for t in slug_toks if t not in set(toks) | city | _GENERIC_NAME_TOKENS and not t.isdigit()]
        scores.append((cover - 0.34 * len(extra), str(h["id"])))
    scores.sort(reverse=True)
    if scores[0][0] < 0.6 or scores[0][0] - scores[1][0] < 0.3:
        return set()
    best = next(h for h in hotels if str(h["id"]) == scores[0][1])
    return {str(h["id"]) for h in hotels if h is best or _same_property(best, h)}


LINK_REVIEWS_SQL = """CREATE TABLE IF NOT EXISTS link_reviews (
    hotel_id TEXT NOT NULL, provider TEXT NOT NULL, url TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('ok','wrong_hotel')),
    source TEXT, reviewed_at TEXT,
    PRIMARY KEY(hotel_id, provider, url))"""


def apply_link_reviews(master_path: str, rows: list[dict[str, Any]], *, source: str = "") -> dict[str, int]:
    """D12: write link findings {"id", "set": {provider: url}, "hide": {provider: url}}.

    `set` stores the hotel's own page (verdict ok); `hide` marks the stored link as another hotel's page.
    The verdict belongs to that exact url, so the daily check keeps it and a later, different link is judged afresh.
    A `hide` whose url is no longer the stored one is skipped.
    """
    conn = connect_master(master_path)
    n: collections.Counter[str] = collections.Counter()
    now = _now_iso()
    try:
        conn.execute(LINK_REVIEWS_SQL)
        for r in rows:
            hid = str(r["id"])
            h = conn.execute("SELECT country_code FROM hotels WHERE id=?", (hid,)).fetchone()
            if not h:
                n["unknown_hotel"] += 1
                continue
            for verdict, field in (("wrong_hotel", "hide"), ("ok", "set")):
                for prov, url in (r.get(field) or {}).items():
                    cur = conn.execute("SELECT url FROM links WHERE hotel_id=? AND provider=?", (hid, prov)).fetchone()
                    if field == "hide" and (not cur or str(cur["url"]) != str(url)):
                        n["hide_stale"] += 1
                        continue
                    if field == "set":
                        if check_booking_link(prov, url, hotel_country_code=h["country_code"])[0] != "format_ok":
                            n["set_bad_format"] += 1
                            continue
                        conn.execute(
                            """INSERT INTO links(hotel_id, provider, url, raw_is_int, status) VALUES(?,?,?,0,'pending')
                               ON CONFLICT(hotel_id, provider) DO UPDATE SET url=excluded.url, status='pending'""",
                            (hid, prov, str(url)),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO link_reviews VALUES(?,?,?,?,?,?)", (hid, prov, str(url), verdict, source, now)
                    )
                    n[f"{field}_{prov}"] += 1
                    conn.execute("UPDATE hotels SET dirty_mask=dirty_mask|? WHERE id=?", (DIRTY_LINKS, hid))
        conn.commit()
        return dict(n)
    finally:
        conn.close()


def run_links_checks(master_path: str, *, run_id: str = "") -> dict[str, Any]:
    """Deterministic D1-D10 check on `website` and `links` for all hotels in master.sqlite."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    web_counts: collections.Counter[str] = collections.Counter()
    lnk_counts: collections.Counter[str] = collections.Counter()
    stats: collections.Counter[str] = collections.Counter()
    try:
        bf = backfill_links_from_raw(conn)
        hotels = conn.execute(
            "SELECT id, name, city, lat, lon, website, country_code, links_flags_json FROM hotels ORDER BY id"
        ).fetchall()
        links_by_h: dict[str, list[tuple[int, str, str]]] = collections.defaultdict(list)
        for lr in conn.execute("SELECT id, hotel_id, provider, url FROM links ORDER BY id"):
            links_by_h[str(lr["hotel_id"])].append((int(lr["id"]), str(lr["provider"]), str(lr["url"] or "")))

        conn.execute(LINK_REVIEWS_SQL)
        reviews = {(str(r[0]), str(r[1]), str(r[2])): str(r[3]) for r in conn.execute("SELECT hotel_id, provider, url, verdict FROM link_reviews")}

        # Pass 1: Evaluate each link individually and track canonical IDs across hotels (D6/D9)
        link_evals: dict[int, list[Any]] = {}  # lid -> [hid, prov, status, reason, country_ok, canon_id]
        canon_to_hotels: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
        bmis_by_hotel: dict[str, bool] = {}
        reviewed_ok: set[int] = set()

        for h in hotels:
            hid = str(h["id"])
            hcc = str(h["country_code"] or "")
            flags = _safe_json_loads(h["links_flags_json"], {})
            is_bmis = _flag_is_on(flags.get("bmis")) if isinstance(flags, dict) else False
            bmis_by_hotel[hid] = is_bmis

            cur_w = conn.execute(
                "SELECT status, rule_no FROM checks WHERE hotel_id=? AND field='website'", (hid,)
            ).fetchone()
            if cur_w and cur_w["rule_no"] in ("b7_d3", "scan") and cur_w["status"] in ("hide", "blocked"):
                web_counts[str(cur_w["status"])] += 1
            else:
                wst, wrul, wdet = check_website_url(h["website"])
                conn.execute(
                    """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                       VALUES(?, 'website', ?, ?, ?, ?)""",
                    (hid, wst, wrul, wdet, now),
                )
                web_counts[wst] += 1

            for lid, prov, url in links_by_h.get(hid, []):
                rv = reviews.get((hid, prov, url))
                # D12: `bmis` was raised for the old numeric id; it does not speak about a page that was checked by name
                lst, lrsn, cok = check_booking_link(prov, url, hotel_country_code=hcc, bmis=is_bmis and rv != "ok")
                if rv == "ok":
                    reviewed_ok.add(lid)
                if rv == "wrong_hotel":
                    lst, lrsn = "hide", "d12_wrong_hotel"
                    stats["reviewed_wrong_links"] += 1
                if lrsn == "bmis_disabled":
                    stats["bmis_disabled_links"] += 1
                elif lrsn.startswith("d5_country_mismatch"):
                    stats["country_mismatch_links"] += 1
                cid = canonical_link_id(prov, url) if lst != "hide" else None
                if cid is not None:
                    canon_to_hotels[cid].add(hid)
                link_evals[lid] = [hid, prov, lst, lrsn, cok, cid]

        # Pass 2 (D6/D11): a link id found on several hotels stays only on its proven owner, hidden elsewhere
        dup_canon = {cid for cid, hs in canon_to_hotels.items() if len(hs) >= 2}
        stats["dup_id_groups"] = len(dup_canon)
        by_id = {str(h["id"]): h for h in hotels}
        owners = {cid: resolve_shared_link(cid, [by_id[i] for i in sorted(canon_to_hotels[cid])]) for cid in dup_canon}
        # D12: a page checked for this very hotel stays, even when a rejected or older record carries the same link
        for lid, ev in link_evals.items():
            if ev[2] != "hide" and ev[5] in dup_canon:
                stats["dup_id_links"] += 1
                if ev[0] in owners[ev[5]] or lid in reviewed_ok:
                    ev[3] = "d11_shared_link_owner"
                    stats["dup_id_kept"] += 1
                else:
                    ev[2], ev[3] = "hide", "d11_shared_link_wrong_hotel"
                    stats["dup_id_hidden"] += 1
            conn.execute(
                "UPDATE links SET status=?, country_ok=?, checked_at=? WHERE id=?",
                (ev[2], ev[4], now[:10], lid),
            )

        # Pass 3: Hotel-level checks + G10 DIRTY_LINKS bit on any hotel with hidden links
        for h in hotels:
            hid = str(h["id"])
            hlinks = links_by_h.get(hid, [])
            is_bmis = bmis_by_hotel.get(hid, False)
            fmt_ok_n = 0
            rev_n = 0
            hide_n = 0
            has_country_mis = False
            has_dup = False
            has_bid_ok = False
            other_ok = False
            for lid, prov, _url in hlinks:
                ev = link_evals[lid]
                lst = ev[2]
                lrsn = str(ev[3])
                if lst == "format_ok":
                    fmt_ok_n += 1
                    if prov.lower() == "bid":
                        has_bid_ok = True
                    else:
                        other_ok = True
                elif lst == "review":
                    rev_n += 1
                    if "d5_country_mismatch" in lrsn:
                        has_country_mis = True
                    if "d6_dup_link_id" in lrsn:
                        has_dup = True
                else:
                    hide_n += 1

            if has_bid_ok and not other_ok and rev_n == 0:
                stats["bid_only_format_ok_hotels"] += 1

            if hide_n > 0:
                conn.execute(
                    "UPDATE hotels SET dirty_mask = dirty_mask | ? WHERE id=?",
                    (DIRTY_LINKS, hid),
                )

            if rev_n > 0:
                if has_country_mis and has_dup:
                    l_rul = "d5_d6_review"
                elif has_country_mis:
                    l_rul = "d5_country_mismatch"
                else:
                    l_rul = "d6_dup_link_id"
                l_chk, l_det = "review", f"review={rev_n};format_ok={fmt_ok_n};hide={hide_n}"
            elif fmt_ok_n > 0:
                l_chk, l_rul, l_det = "format_ok", "d9_format_ok", f"format_ok={fmt_ok_n};hide={hide_n}"
            elif hlinks:
                l_chk = "hide"
                l_rul = "d10_bmis_only" if (is_bmis and any(p.lower() in ("b", "bid", "booking") for _, p, _ in hlinks)) else "d5_all_bad"
                l_det = f"hide={hide_n}"
            else:
                l_chk, l_rul, l_det = "hide", "d5_missing", "no_links"
                stats["truly_empty_no_links"] += 1

            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'links', ?, ?, ?, ?)""",
                (hid, l_chk, l_rul, l_det, now),
            )
            lnk_counts[l_chk] += 1

        summary = {
            "total": len(hotels),
            "backfill": bf,
            "website": dict(web_counts),
            "links": dict(lnk_counts),
            **dict(stats),
        }
        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'enrich_links', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(hotels), len(hotels), json.dumps(summary)),
            )
        conn.commit()
        return summary
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.links")
    ap.add_argument("--master", required=True)
    ap.add_argument("--apply-reviews", default="", help="jsonl of link findings to write before the check (D12)")
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    if args.apply_reviews:
        with open(args.apply_reviews, encoding="utf-8") as f:
            found = [json.loads(line) for line in f if line.strip()]
        print(json.dumps({"reviews": apply_link_reviews(args.master, found, source=args.run_id)}), flush=True)
    print(json.dumps(run_links_checks(args.master, run_id=args.run_id)), flush=True)


if __name__ == "__main__":
    _cli()
