"""Second look at single evidence pages with a real (polite) browser. Read only, no quota, no verdicts.

The normal scan reads the HTML the server sends and renders only near-empty pages, so texts that a script adds later
(FAQ accordions, menus, tabs) are missed. Here every given page is rendered and the sentences around a gluten word are
kept from the full DOM, hidden panels included. robots.txt and blocks are respected exactly as in gfcore.fetch.
Input JSONL: {"id", "urls": [...], "want_text": bool}. Output: one zstd JSONL record per hotel.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import re
from typing import Any

import aiohttp

from gfcore.fetch import BLOCK_BODY_RE, CHALLENGE_TITLE_RE, PlaywrightSpaPool, RobotsCache, USER_AGENT, fetch_page, parse_html_page
from gfcore.rules import KW, _norm_ws

MAX_SNIPPETS = 8
WIDE_KW = re.compile(r"glut|celi[aá]|coeli|zöli|sin tacc|céliaq|bezlep|глют|ללא גלוטן", re.I)


def snippets_from(title: str, blocks: list[dict[str, str]], clean_text: str, raw_html: str) -> list[dict[str, str]]:
    """Whole blocks with a gluten word first, then windows of the full text, then text that exists only in the source."""
    out: list[dict[str, str]] = []
    seen: list[str] = []

    def add(kind: str, text: str, h: str = "", before: str = "", after: str = "") -> None:
        t = _norm_ws(text)
        if not t or len(out) >= MAX_SNIPPETS or any(t in s or s in t for s in seen):
            return
        seen.append(t)
        out.append({"kind": kind, "text": t[:1200], "h": _norm_ws(h)[:200], "before": _norm_ws(before)[-200:], "after": _norm_ws(after)[:200]})

    for i, b in enumerate(blocks):
        t = b.get("text") or ""
        if (KW.search(t) or WIDE_KW.search(t)) and len(t) <= 1200:
            add("block", t, b.get("h") or "", blocks[i - 1].get("text", "") if i else "", blocks[i + 1].get("text", "") if i + 1 < len(blocks) else "")
    for m in WIDE_KW.finditer(clean_text or ""):
        add("window", clean_text[max(0, m.start() - 250): m.end() + 250])
    if not out:
        src = re.sub(r"<(style)\b.*?</\1>", " ", raw_html or "", flags=re.S | re.I)
        for m in WIDE_KW.finditer(src):
            add("source", re.sub(r"<[^>]+>|\\u003c.*?\\u003e", " ", src[max(0, m.start() - 300): m.end() + 300]))
    return out


async def read_one(sess: aiohttp.ClientSession, rb: RobotsCache, pool: PlaywrightSpaPool, url: str, want_text: bool) -> dict[str, Any]:
    pr, _links = await fetch_page(sess, url, rb, timeout=25.0)
    rec: dict[str, Any] = {"url": url, "final_url": pr.final_url, "outcome": pr.outcome, "error": pr.error, "title": pr.title, "via": pr.via}
    if pr.outcome != "ok":
        return rec
    title, blocks, text, html = pr.title, pr.blocks, pr.clean_text, ""
    if not pr.is_pdf and (pr.final_url == url or await rb.can_fetch(sess, pr.final_url) == "allow"):
        rendered = await pool.render(pr.final_url, USER_AGENT)
        if rendered and not BLOCK_BODY_RE.search(rendered[:25000]):
            r_title, _lang, _heads, _ld, r_blocks, r_text, _l = parse_html_page(rendered, pr.final_url)
            if not (r_title and CHALLENGE_TITLE_RE.search(r_title)):
                html = rendered
                rec["via"] = "render"
                if len(r_text) >= len(text) * 0.8:
                    title, blocks, text = r_title or title, r_blocks, r_text
    rec["title"] = title
    rec["text_len"] = len(text)
    rec["snippets"] = snippets_from(title, blocks, text, html)
    if want_text:
        rec["text"] = _norm_ws(text)[:2500]
    return rec


async def run(rows: list[dict[str, Any]], concurrency: int = 6) -> list[dict[str, Any]]:
    rb = RobotsCache()
    pool = PlaywrightSpaPool(max_concurrency=3, timeout_ms=30000)
    sem = asyncio.Semaphore(concurrency)
    host_locks: dict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)
    out: list[dict[str, Any]] = []
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=12, limit_per_host=2, ssl=False), headers={"User-Agent": USER_AGENT}) as sess:
        async def _hotel(r: dict[str, Any]) -> None:
            pages = []
            for u in (r.get("urls") or [])[:5]:
                host = re.sub(r"^https?://(www\.)?", "", u).split("/")[0].lower()
                async with sem, host_locks[host]:
                    try:
                        pages.append(await asyncio.wait_for(read_one(sess, rb, pool, u, bool(r.get("want_text"))), 90))
                    except Exception as ex:  # one bad page must not stop the rest
                        pages.append({"url": u, "outcome": "temporary", "error": type(ex).__name__})
                    await asyncio.sleep(0.7)
            out.append({"id": r["id"], "pages": pages})

        try:
            await asyncio.gather(*(_hotel(r) for r in rows))
        finally:
            await pool.aclose()
    return out


def _cli() -> None:
    import zstandard

    ap = argparse.ArgumentParser(prog="gfcore.evidence_render")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    with open(a.inp, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    recs = asyncio.run(run(rows))
    with open(a.out, "wb") as fo:
        fo.write(zstandard.ZstdCompressor(level=9).compress("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs).encode()))
    pages = [p for r in recs for p in r["pages"]]
    print(json.dumps({"hotels": len(recs), "pages": len(pages), "outcomes": dict(collections.Counter(p["outcome"] for p in pages)),
                      "with_gluten": sum(1 for r in recs if any(p.get("snippets") for p in r["pages"]))}))


if __name__ == "__main__":
    _cli()
