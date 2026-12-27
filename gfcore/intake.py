"""Add a hotel that applied by itself (contact form). Same proof rules as every other hotel, no shortcuts.

Input JSONL (encrypted asset), one line per hotel:
{"name","city","city_slug","city_lat","city_lon","country_code","address","website","lat","lon","pages":[urls],"quote_re"}
The runner reads the given pages of the hotel's own website, picks a complete sentence that matches `quote_re`, contains
a gluten keyword and is verbatim on the page, and publishes the hotel with it. No sentence found = nothing is added.
Photos and translations then come from the normal daily steps. Prints numbers only.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import unicodedata
import uuid
from typing import Any

from gfcore.master import _now_iso, connect_master, merge_judge_results
from gfcore.photo_find import _pipe_mod
from gfcore.rules import KW, NOT_SUITABLE_CELIAC_RE, _domain_of, _norm_ws, _reg_domain, is_complete_quote


def slugify(*parts: str) -> str:
    s = unicodedata.normalize("NFKD", " ".join(parts)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _site(url: str) -> str:
    return _reg_domain(_domain_of(url))


def page_sentences(html: str) -> list[str]:
    from selectolax.lexbor import LexborHTMLParser

    tree = LexborHTMLParser(html)
    for sel in ("script", "style", "noscript", "nav", "footer", "form"):
        for n in tree.css(sel):
            n.decompose()
    out: list[str] = []
    for n in tree.css("p, li, h1, h2, h3, h4, blockquote"):
        txt = _norm_ws(n.text(separator=" "))
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+", txt) if s.strip()]
    return list(dict.fromkeys(out))


def pick_quote(html: str, quote_re: str) -> str:
    sents = page_sentences(html)
    if any(NOT_SUITABLE_CELIAC_RE.search(s) for s in sents):
        return ""
    good = [s for s in sents if 25 <= len(s) <= 320 and KW.search(s) and re.search(quote_re, s, re.I) and is_complete_quote(s)]
    return max(good, key=len, default="")


def add_hotel(master_path: str, spec: dict[str, Any], fetch: Any, *, run_id: str = "") -> str:
    conn = connect_master(master_path)
    try:
        dom = _site(spec["website"])
        if any(_site(str(r[0] or "")) == dom for r in conn.execute("SELECT website FROM hotels WHERE country_code=?", (spec["country_code"],))):
            return "already_known"
        quote = page = ""
        for url in spec["pages"]:
            if _site(url) != dom:
                continue
            st, fin, html, _ = fetch(url)
            if st == 200 and html:
                quote, page = pick_quote(html, spec["quote_re"]), fin
                if quote:
                    break
        if not quote:
            return "no_quote"
        now = _now_iso()
        hid = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://" + dom))
        slug = slugify(spec["name"], spec["city"])
        if conn.execute("SELECT 1 FROM hotels WHERE slug=? OR id=?", (slug, hid)).fetchone():
            return "slug_taken"
        conn.execute(
            """INSERT INTO hotels(id, slug, name, lat, lon, address, city, city_slug, admin1, country_code, website, state, baseline_state,
                                  badge, scope, cc, certification, quote, quote_sha256, evidence_url, checked, has_img, score, rnd, ctx,
                                  src_url, etype, dirty_mask, imported_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,'',?,?, 'candidate','new','official','','not_mentioned','','','','',?,0,2,?, '','','official_statement',1,?,?)""",
            (hid, slug, spec["name"], spec["lat"], spec["lon"], spec["address"], spec["city"], spec["city_slug"], spec["country_code"],
             spec["website"], now[:10], int(uuid.UUID(hid)) % 1_000_000, now, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO places(place_type, key_id, slug, name, admin1, country_code, hotel_count, lat, lon, img, page) "
            "VALUES('city', ?, ?, ?, '', ?, 1, ?, ?, '', '')",
            (spec["city_slug"], spec["city_slug"], spec["city"], spec["country_code"], spec["city_lat"], spec["city_lon"]),
        )
        for field in ("lodging", "identity", "location", "website"):
            conn.execute(
                "INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at) VALUES(?,?, 'ok', 'intake', 'owner_message', ?)",
                (hid, field, now),
            )
        conn.commit()
    finally:
        conn.close()
    merge_judge_results(master_path, [{
        "id": hid, "decision": "published", "by": "intake", "reject_codes": [], "flags": [], "reason": "owner message + own website",
        "quote": quote, "cc": "not_mentioned", "warning_quote": "", "scope": spec.get("scope") or [], "evidence_url": page,
        "page_kind": "hotel_dining", "provider": "this_hotel", "commitment": "offers", "location_match": "yes",
        "checked": datetime.date.today().isoformat(),
    }], run_id=run_id)
    return "added"


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.intake")
    ap.add_argument("--master", required=True)
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--run-id", default="")
    a = ap.parse_args()
    fetch = _pipe_mod("b_photos")._fetch_html_polite_b
    with open(a.inp, encoding="utf-8") as f:
        res = [add_hotel(a.master, json.loads(line), fetch, run_id=a.run_id) for line in f if line.strip()]
    print(json.dumps({"intake": res}), flush=True)


if __name__ == "__main__":
    _cli()
