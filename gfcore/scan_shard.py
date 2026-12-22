"""Stage 5 parallel shard scanner wrapping gfcore.fetch.fetch_site (A1-A11, §4.2).

- Polite crawling: max_pages=12, max_pdfs=3, limit_per_host=2, single User-Agent, robots-first.
- Uses fresh RobotsCache per pass and runs a single retry pass for `temporary`/`partial` sites.
- Emits compact `.jsonl.zst` evidence packets (`packets`, `site_addresses`, `site_identity`,
  `pages_meta`) suitable for `master.sqlite` merge and `gfcore.judge` (ZERO plaintext logs!).
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import io
import json
import os
import sys
import time
from typing import Any

import aiohttp
import zstandard

from gfcore.extract import build_evidence_packets, extract_site_addresses, extract_site_identity
from gfcore.fetch import USER_AGENT, RobotsCache, SiteRecord, fetch_site


def _compact_record(hotel: dict[str, Any], sr: SiteRecord) -> dict[str, Any]:
    pkts = build_evidence_packets(sr, hotel)
    addrs = extract_site_addresses(sr)
    ident = extract_site_identity(sr)
    pages_meta = [
        {
            "url": pg.url,
            "final_url": pg.final_url,
            "lang": pg.lang,
            "heading_chain": " > ".join(pg.headings[:5]),
            "text_sha256": pg.text_sha256,
            "truncated": pg.truncated,
            "http_status": pg.http_status,
            "outcome": pg.outcome,
        }
        for pg in sr.pages
    ]
    return {
        "id": str(hotel["id"]),
        "site_key": sr.site_key,
        "slug": str(hotel.get("slug") or ""),
        "name": str(hotel.get("name") or ""),
        "city": str(hotel.get("city") or ""),
        "country_code": str(hotel.get("country_code") or ""),
        "website": str(hotel.get("website") or ""),
        "final_url": sr.final_url,
        "badge": str(hotel.get("badge") or ""),
        "assoc": hotel.get("assoc") or [],
        "evidence_url": str(hotel.get("evidence_url") or ""),
        "prior_quote": str(hotel.get("prior_quote") or ""),
        "prior_checked": str(hotel.get("prior_checked") or ""),
        "is_live_hotel": bool(hotel.get("is_live_hotel", False)),
        "fetch_status": sr.status,
        "status": sr.status,
        "pages_read": sr.pages_read,
        "pdfs_read": sr.pdfs_read,
        "packets": [p.to_dict() for p in pkts],
        "site_addresses": addrs,
        "site_identity": ident,
        "pages_meta": pages_meta,
    }


async def _scan_pass(
    items: list[dict[str, Any]],
    *,
    concurrency: int = 12,
    max_pages: int = 12,
    max_pdfs: int = 3,
) -> dict[str, SiteRecord]:
    rb = RobotsCache()
    conn = aiohttp.TCPConnector(limit=concurrency * 2, limit_per_host=2, ssl=False, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=25, connect=10, sock_read=15)
    sem = asyncio.Semaphore(concurrency)
    out: dict[str, SiteRecord] = {}
    async with aiohttp.ClientSession(connector=conn, timeout=timeout, headers={"User-Agent": USER_AGENT}) as sess:
        async def _one(h: dict[str, Any]) -> None:
            hid = str(h["id"])
            web = str(h.get("website") or "").strip()
            if not web:
                out[hid] = SiteRecord(site_key=hid, website="", country_code=str(h.get("country_code") or ""), status="no_website")
                return
            async with sem:
                try:
                    sr = await fetch_site(
                        sess,
                        hid,
                        web,
                        country_code=str(h.get("country_code") or ""),
                        evidence_url=str(h.get("evidence_url") or ""),
                        max_pages=max_pages,
                        max_pdfs=max_pdfs,
                        robots=rb,
                        allow_spa=False,
                    )
                except Exception as ex:
                    sr = SiteRecord(
                        site_key=hid, website=web,
                        country_code=str(h.get("country_code") or ""),
                        status="temporary", error=str(ex)[:120],
                    )
                out[hid] = sr

        await asyncio.gather(*(_one(h) for h in items))
    return out


async def scan_items(
    items: list[dict[str, Any]],
    *,
    concurrency: int = 12,
    max_pages: int = 12,
    max_pdfs: int = 3,
    retry_temp: bool = True,
) -> list[dict[str, Any]]:
    records = await _scan_pass(items, concurrency=concurrency, max_pages=max_pages, max_pdfs=max_pdfs)
    if retry_temp:
        retry_list = [h for h in items if records.get(str(h["id"])) and records[str(h["id"])].status in ("temporary", "partial")]
        if retry_list:
            await asyncio.sleep(2.0)
            retried = await _scan_pass(retry_list, concurrency=max(4, concurrency // 2), max_pages=max_pages, max_pdfs=max_pdfs)
            for hid, sr2 in retried.items():
                if sr2.status not in ("temporary",) or records[hid].status == "temporary":
                    if sr2.pages_read >= records[hid].pages_read:
                        records[hid] = sr2
    return [_compact_record(h, records[str(h["id"])]) for h in items]


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.scan_shard")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary", default="")
    ap.add_argument("--concurrency", type=int, default=12)
    ap.add_argument("--max-pages", type=int, default=12)
    ap.add_argument("--max-pdfs", type=int, default=3)
    ap.add_argument("--no-retry", action="store_true")
    args = ap.parse_args()

    t0 = time.monotonic()
    items = [json.loads(l) for l in open(args.inp, encoding="utf-8") if l.strip()]
    results = asyncio.run(scan_items(
        items,
        concurrency=args.concurrency,
        max_pages=args.max_pages,
        max_pdfs=args.max_pdfs,
        retry_temp=not args.no_retry,
    ))
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    cctx = zstandard.ZstdCompressor(level=6)
    with open(args.out, "wb") as fout, cctx.stream_writer(fout) as zw:
        tw = io.TextIOWrapper(zw, encoding="utf-8")
        for rec in results:
            tw.write(json.dumps(rec, ensure_ascii=False) + "\n")
        tw.flush()
        tw.detach()

    st_counts = collections.Counter(r["fetch_status"] for r in results)
    pkt_hotels = sum(1 for r in results if r["packets"])
    summary = {
        "total": len(results),
        "with_packets": pkt_hotels,
        "statuses": dict(st_counts),
        "elapsed_sec": round(time.monotonic() - t0, 1),
    }
    if args.summary:
        os.makedirs(os.path.dirname(os.path.abspath(args.summary)), exist_ok=True)
        with open(args.summary, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
            f.write("\n")
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    _cli()
