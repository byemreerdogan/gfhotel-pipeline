"""Pictures of menu PDFs, so that a reader can see icon marks that plain text loses. Read only; robots.txt respected."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess

import aiohttp

from gfcore.fetch import MAX_PDF_BYTES, RobotsCache, USER_AGENT, _read_body_chunked


async def run(rows: list[dict[str, str]], out_dir: str, pages: int = 4) -> dict[str, int]:
    rb = RobotsCache()
    n = {"ok": 0, "not_read": 0}
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=aiohttp.ClientTimeout(total=60)) as sess:
        for r in rows:
            try:
                if await rb.can_fetch(sess, r["url"]) != "allow":
                    raise ValueError("robots")
                async with sess.get(r["url"], ssl=False) as resp:
                    raw, _t = await _read_body_chunked(resp, MAX_PDF_BYTES)
                    if resp.status != 200 or raw[:5] != b"%PDF-":
                        raise ValueError("not a pdf")
                pdf = os.path.join(out_dir, r["id"][:8] + ".pdf")
                with open(pdf, "wb") as f:
                    f.write(raw)
                subprocess.run(["pdftoppm", "-r", "75", "-l", str(pages), "-jpeg", pdf, pdf[:-4]], check=True, timeout=120)
                os.remove(pdf)
                n["ok"] += 1
            except Exception:
                n["not_read"] += 1
    return n


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="gfcore.evidence_pdf")
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out-dir", required=True)
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    with open(a.inp, encoding="utf-8") as fh:
        print(json.dumps(asyncio.run(run([json.loads(x) for x in fh if x.strip()], a.out_dir))))
