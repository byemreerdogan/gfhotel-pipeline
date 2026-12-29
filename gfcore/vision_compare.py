"""Does another vision model see our photos the way Gemini did? Reads the master only; writes a report and sheets of the differences."""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import importlib
import json
import os
import random
import sqlite3
import sys
import time

from gfcore.deepseek import DeepSeekVisionClient
from gfcore.photos import _download_cover_thumb, deepseek_key_from_env, shows_hotel


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--master", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=108, help="photos of each kind (kept, refused)")
    ap.add_argument("--budget-usd", type=float, default=0.15)
    a = ap.parse_args()
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline"))
    cc, pv, bp = (importlib.import_module(m) for m in ("c_cover_audit", "photo_vision", "b_photos"))
    c = sqlite3.connect(a.master)
    base = "SELECT p.id, p.url, p.photo_class, h.name, h.city, h.country_code FROM photos p JOIN hotels h ON h.id=p.hotel_id WHERE h.state='published' AND p.checked_at IS NOT NULL AND "
    good = c.execute(base + "p.status='ok' ORDER BY p.id").fetchall()
    bad = c.execute(base + "p.status='hide' AND p.photo_class IN ('irrelevant','person_portrait','logo_text_graphic','poster_menu_flyer','map_diagram','blank_corrupt') ORDER BY p.id").fetchall()
    rnd = random.Random(29)
    rows = [(1, *r) for r in rnd.sample(good, a.n)] + [(0, *r) for r in rnd.sample(bad, a.n)]
    rnd.shuffle(rows)
    with concurrent.futures.ThreadPoolExecutor(48) as ex:
        dls = list(ex.map(lambda r: _download_cover_thumb(r[2], pv, bp), rows))
    items = [
        {"gem": r[0], "id": r[1], "gcat": r[3], "name": r[4] or "", "city": r[5] or "", "country_code": r[6] or "", **d}
        for r, d in zip(rows, dls) if d["ok"]
    ]
    cl = DeepSeekVisionClient(deepseek_key_from_env(), cc, budget_usd=a.budget_usd)
    b0, t0 = cl.balance(), time.monotonic()

    def sheet(chunk: list[dict]) -> None:
        img = base64.b64encode(bp._build_grid_3x3(chunk)).decode()
        lines = [f"[{j+1}] hotel={it['name']} ({it['city']}, {it['country_code']})" for j, it in enumerate(chunk)]
        res, _ = cl.call_json(bp.B4_SYS_PROMPT, [{"text": f"Audit cells 1 to {len(chunk)} strictly:\n" + "\n".join(lines)}, {"inlineData": {"mimeType": "image/jpeg", "data": img}}], bp.B4_VISION_SCHEMA)
        by = {int(x.get("cell", 0)): x for x in res if isinstance(x, dict)}
        for j, it in enumerate(chunk):
            v = by.get(j + 1) or {}
            it["s"], it["scat"] = v.get("verdict"), v.get("category")
            it["ds"] = int(it["s"] == "keep" and it["scat"] in bp.GOOD_VISION_CATS)
            it["by"] = "sheet"
            if it["ds"] and not shows_hotel(cl, it, it["scat"], it["full_b64"]):
                it["ds"], it["by"] = 0, "scene"
            elif not it["ds"]:
                v2, _ = cl.call_json(cc.C_SINGLE_SYS_PROMPT, [{"text": f"Audit this single cover photo for hotel={it['name']} ({it['city']}, {it['country_code']})."}, {"inlineData": {"mimeType": "image/jpeg", "data": it["full_b64"]}}], cc.C_SINGLE_SCHEMA)
                it["p"], it["pcat"] = v2.get("verdict"), v2.get("category")
                it["ds"] = int(it["p"] == "keep" and it["pcat"] in bp.GOOD_VISION_CATS)
                it["by"] = "single"
                if it["ds"] and not shows_hotel(cl, it, it["pcat"], it["full_b64"]):
                    it["ds"], it["by"] = 0, "scene"

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        list(ex.map(sheet, [items[i : i + 9] for i in range(0, len(items), 9)]))
    tab = collections.Counter(f"gemini={'keep' if i['gem'] else 'refuse'} deepseek={'keep' if i['ds'] else 'refuse'}" for i in items)
    diff = [i for i in items if i["gem"] != i["ds"]]
    diff.sort(key=lambda i: i["gem"])
    rep = {"photos": len(items), "table": dict(tab), "seconds": round(time.monotonic() - t0, 1), **cl.report(), "balance_before": b0, "balance_after": cl.balance()}
    print(json.dumps(rep), flush=True)
    os.makedirs(a.out, exist_ok=True)
    with open(f"{a.out}/diff.json", "w") as f:
        json.dump({"report": rep, "diff": [{k: v for k, v in i.items() if not k.endswith("b64")} for i in diff]}, f)
    for n in range(0, len(diff), 9):
        with open(f"{a.out}/diff_{n//9:02d}.jpg", "wb") as f:
            f.write(bp._build_grid_3x3(diff[n : n + 9]))


if __name__ == "__main__":
    main()
