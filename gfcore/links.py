"""Stage 5 website & booking link hygiene checks (D1-D8)."""
from __future__ import annotations

import argparse
import collections
import json
import re
import urllib.parse
from typing import Any

from gfcore.master import _now_iso, connect_master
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


def check_booking_link(provider: str, url: str | None) -> tuple[str, str]:
    s = str(url or "").strip()
    if not s:
        return "hide", "empty"
    # Compact provider IDs stored in live D1 (e.g. "h12345" for Expedia, "ho12345" for Hotels.com, numeric for Agoda)
    p = provider.lower()
    if p in ("e", "expedia") and re.fullmatch(r"h\d+", s):
        return "ok", "compact_id"
    if p in ("h", "hotels") and re.fullmatch(r"ho\d+", s):
        return "ok", "compact_id"
    if p in ("a", "agoda") and re.fullmatch(r"\d+", s):
        return "ok", "compact_id"
    if not re.match(r"^https?://", s, re.I):
        return "hide", "invalid_scheme"
    if SEARCH_LINK_RE.search(s):
        return "hide", "search_page"
    if AFFILIATE_PARAM_RE.search(s):
        return "hide", "affiliate_leak"
    try:
        pu = urllib.parse.urlparse(s)
        path = (pu.path or "").strip("/")
        host = (pu.hostname or "").lower()
    except Exception:
        return "hide", "parse_error"
    if not path:
        return "hide", "homepage_only"
    pat = VALID_BOOKING_HOSTS.get(p)
    if pat and not pat.search(host):
        return "hide", "host_mismatch"
    return "ok", "ok"


def run_links_checks(master_path: str, *, run_id: str = "") -> dict[str, Any]:
    """Deterministic D1-D8 check on `website` and `links` for all hotels in master.sqlite."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    web_counts: collections.Counter[str] = collections.Counter()
    lnk_counts: collections.Counter[str] = collections.Counter()
    try:
        hotels = conn.execute("SELECT id, website FROM hotels ORDER BY id").fetchall()
        links_by_h: dict[str, list[tuple[int, str, str]]] = collections.defaultdict(list)
        for lr in conn.execute("SELECT id, hotel_id, provider, url FROM links"):
            links_by_h[str(lr["hotel_id"])].append((int(lr["id"]), str(lr["provider"]), str(lr["url"] or "")))

        for h in hotels:
            hid = str(h["id"])
            # Preserve existing scan-blocked or b7_d3 website check if already marked hide/blocked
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

            hlinks = links_by_h.get(hid, [])
            ok_n = 0
            hide_n = 0
            for lid, prov, url in hlinks:
                lst, lrsn = check_booking_link(prov, url)
                conn.execute(
                    "UPDATE links SET status=?, checked_at=? WHERE id=?",
                    (lst, now[:10], lid),
                )
                if lst == "ok":
                    ok_n += 1
                else:
                    hide_n += 1
            if ok_n > 0:
                l_chk, l_rul, l_det = "ok", "d5_ok", f"ok={ok_n};hide={hide_n}"
            elif hlinks:
                l_chk, l_rul, l_det = "hide", "d5_all_bad", f"hide={hide_n}"
            else:
                l_chk, l_rul, l_det = "hide", "d5_missing", "no_links"
            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'links', ?, ?, ?, ?)""",
                (hid, l_chk, l_rul, l_det, now),
            )
            lnk_counts[l_chk] += 1

        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'enrich_links', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(hotels), len(hotels), json.dumps({"website": dict(web_counts), "links": dict(lnk_counts)})),
            )
        conn.commit()
        return {"total": len(hotels), "website": dict(web_counts), "links": dict(lnk_counts)}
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
