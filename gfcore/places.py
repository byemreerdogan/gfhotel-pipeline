"""Stage 5 location & near-duplicate checks (C1-C8)."""
from __future__ import annotations

import argparse
import collections
import json
import math
import sqlite3
from typing import Any

from gfcore.master import _now_iso, connect_master
from gfcore.rules import _fold_ascii

ISLAND_OR_MICRO_COUNTRIES = frozenset({
    "MV", "SC", "MU", "MT", "CY", "IS", "SG", "MC", "LU", "BM", "KY", "VG", "BS",
    "BB", "LC", "AG", "GD", "KN", "VC", "AW", "CW", "SX", "PF", "FJ", "WS", "TO",
    "VU", "NC", "GU", "VI", "PR", "GI", "AD", "SM", "LI", "FO", "IM", "JE", "GG",
})


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _name_sim(a: str, b: str) -> float:
    ta = set(_fold_ascii(a).split())
    tb = set(_fold_ascii(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def run_places_checks(master_path: str, *, run_id: str = "") -> dict[str, int]:
    """Check coordinate validity, >40km city-center drift (coastal/island tolerance), and <100m near-duplicates."""
    conn = connect_master(master_path)
    started = _now_iso()
    now = started
    counts: collections.Counter[str] = collections.Counter()
    try:
        city_centers: dict[str, tuple[float, float]] = {}
        for r in conn.execute(
            "SELECT slug, lat, lon FROM places WHERE place_type IN ('city','city_hold') AND lat IS NOT NULL AND lon IS NOT NULL"
        ):
            city_centers[str(r["slug"])] = (float(r["lat"]), float(r["lon"]))

        hotels = conn.execute(
            "SELECT id, name, city_slug, country_code, lat, lon, state FROM hotels ORDER BY id"
        ).fetchall()

        # Bucket by coarse ~1km grid for fast O(N) <100m near-duplicate detection (C6)
        grid: dict[tuple[str, int, int], list[tuple[str, str, float, float, str]]] = collections.defaultdict(list)
        dup_ids: set[str] = set()
        for h in hotels:
            lat, lon = h["lat"], h["lon"]
            cc = str(h["country_code"] or "").upper()
            if lat is None or lon is None:
                continue
            flat, flon = float(lat), float(lon)
            if not (-90.0 <= flat <= 90.0 and -180.0 <= flon <= 180.0) or (flat == 0.0 and flon == 0.0):
                continue
            key = (cc, int(flat * 100), int(flon * 100))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for oid, oname, olat, olon, ostate in grid.get((cc, key[1] + dx, key[2] + dy), ()):
                        if h["state"] == "published" and ostate == "published":
                            if haversine_km(flat, flon, olat, olon) <= 0.10 and _name_sim(str(h["name"] or ""), oname) >= 0.75:
                                dup_ids.add(str(h["id"]))
                                dup_ids.add(oid)
            grid[key].append((str(h["id"]), str(h["name"] or ""), flat, flon, str(h["state"])))

        for h in hotels:
            hid = str(h["id"])
            cc = str(h["country_code"] or "").upper()
            lat, lon = h["lat"], h["lon"]
            status = "ok"
            rule_no = "c1_ok"
            detail = ""

            if lat is None or lon is None:
                status, rule_no, detail = "review", "c1_missing_coord", "missing_lat_lon"
            else:
                flat, flon = float(lat), float(lon)
                if not (-90.0 <= flat <= 90.0 and -180.0 <= flon <= 180.0) or (flat == 0.0 and flon == 0.0):
                    status, rule_no, detail = "review", "c1_invalid_coord", "out_of_bounds_or_zero"
                else:
                    center = city_centers.get(str(h["city_slug"] or ""))
                    if center:
                        dist = haversine_km(flat, flon, center[0], center[1])
                        limit_km = 80.0 if cc in ISLAND_OR_MICRO_COUNTRIES else 40.0
                        if dist > limit_km:
                            status, rule_no, detail = "review", "c1_city_dist_far", f"{dist:.1f}km>{limit_km:.0f}km"
            if status == "ok" and hid in dup_ids:
                status, rule_no, detail = "review", "c6_near_dup", "under_100m_similar_name"

            conn.execute(
                """INSERT OR REPLACE INTO checks(hotel_id, field, status, rule_no, detail, checked_at)
                   VALUES(?, 'location', ?, ?, ?, ?)""",
                (hid, status, rule_no, detail, now),
            )
            counts[status] += 1

        if run_id:
            conn.execute(
                """INSERT OR REPLACE INTO runs(run_id, job, started_at, finished_at, expected, processed, status, summary_json)
                   VALUES(?, 'enrich_places', ?, ?, ?, ?, 'done', ?)""",
                (run_id, started, _now_iso(), len(hotels), len(hotels), json.dumps(dict(counts))),
            )
        conn.commit()
        return {"total": len(hotels), **dict(counts)}
    finally:
        conn.close()


def _cli() -> None:
    ap = argparse.ArgumentParser(prog="gfcore.places")
    ap.add_argument("--master", required=True)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    print(json.dumps(run_places_checks(args.master, run_id=args.run_id)), flush=True)


if __name__ == "__main__":
    _cli()
