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
import re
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
            "SELECT id, website, country_code, links_flags_json FROM hotels ORDER BY id"
        ).fetchall()
        links_by_h: dict[str, list[tuple[int, str, str]]] = collections.defaultdict(list)
        for lr in conn.execute("SELECT id, hotel_id, provider, url FROM links ORDER BY id"):
            links_by_h[str(lr["hotel_id"])].append((int(lr["id"]), str(lr["provider"]), str(lr["url"] or "")))

        # Pass 1: Evaluate each link individually and track canonical IDs across hotels (D6/D9)
        link_evals: dict[int, list[Any]] = {}  # lid -> [hid, prov, status, reason, country_ok, canon_id]
        canon_to_hotels: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
        bmis_by_hotel: dict[str, bool] = {}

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
                lst, lrsn, cok = check_booking_link(prov, url, hotel_country_code=hcc, bmis=is_bmis)
                if lrsn == "bmis_disabled":
                    stats["bmis_disabled_links"] += 1
                elif lrsn.startswith("d5_country_mismatch"):
                    stats["country_mismatch_links"] += 1
                cid = canonical_link_id(prov, url) if lst != "hide" else None
                if cid is not None:
                    canon_to_hotels[cid].add(hid)
                link_evals[lid] = [hid, prov, lst, lrsn, cok, cid]

        # Pass 2: Mark BOTH/ALL hotels sharing the same canonical link ID as `review` (D6/D9)
        dup_canon = {cid for cid, hs in canon_to_hotels.items() if len(hs) >= 2}
        stats["dup_id_groups"] = len(dup_canon)
        for lid, ev in link_evals.items():
            if ev[2] != "hide" and ev[5] in dup_canon:
                ev[2] = "review"
                ev[3] = f"{ev[3]};d6_dup_link_id" if ev[3] else "d6_dup_link_id"
                stats["dup_id_links"] += 1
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
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    print(json.dumps(run_links_checks(args.master, run_id=args.run_id)), flush=True)


if __name__ == "__main__":
    _cli()
