"""Unit tests for A15 (full reader guard, chunked >60KB assoc page, colliding brands, reason buckets) and A16 (daily due-only retry)."""
from __future__ import annotations

import asyncio
import io
import json
import tokenize
from pathlib import Path

from aiohttp import web

from gfcore.assoc import run_assoc_checks, verify_assoc_page_text
from gfcore.master import connect_master, export_scan_shards


def test_a15_forbid_content_read_and_direct_sess_get_outside_fetch() -> None:
    gfcore_dir = Path(__file__).resolve().parents[1]
    violations: list[str] = []

    for py_path in sorted(gfcore_dir.glob("*.py")):
        src = py_path.read_text(encoding="utf-8")
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
        # Filter out comments and standalone string literals (docstrings)
        code_parts: list[tuple[int, str]] = []
        for tok in tokens:
            if tok.type in (tokenize.COMMENT, tokenize.STRING, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            code_parts.append((tok.start[0], tok.string))

        for i in range(len(code_parts) - 2):
            line_no, t0 = code_parts[i]
            _, t1 = code_parts[i + 1]
            _, t2 = code_parts[i + 2]
            if t0 == "content" and t1 == "." and t2 == "read":
                violations.append(f"{py_path.name}:{line_no}: forbidden content.read(")
            if py_path.name != "fetch.py" and t0 in ("sess", "session") and t1 == "." and t2 == "get":
                violations.append(f"{py_path.name}:{line_no}: forbidden direct {t0}.get outside fetch.py")

    assert not violations, "A15 violations:\n" + "\n".join(violations)


def test_a15_chunked_60kb_assoc_page_and_spec_examples(tmp_path: Path) -> None:
    # 1. Spec positive & negative matching rules (incl. Figueres/Figueras and Exe vs Catalonia)
    pos_cases = [
        ("Hospes Palau de la Mar", "Valencia", "<html><title>Hospes Palau de la Mar</title><body><p>" + ("Hospes Palau de la Mar located in Valencia certified gluten-free hotel dining. " * 3) + "</p></body></html>"),
        ("Las Brujas de Bécquer", "Tarazona", "<html><title>Las Brujas de Bécquer</title><body><p>" + ("Hotel Las Brujas de Becquer in Tarazona accredited celiac-friendly restaurant. " * 3) + "</p></body></html>"),
        ("Hotel Ronda", "Figueres", "<html><title>Hotel Ronda</title><body><p>" + ("Hotel Ronda in Figueras offers safe gluten-free breakfast for celiac guests. " * 3) + "</p></body></html>"),
    ]
    for name, city, html_txt in pos_cases:
        assert verify_assoc_page_text(name, city, html_txt) == (True, "ok"), f"Should pass: {name}"

    neg_exe = (
        "<html><title>Hotel Catalonia Plaça Catalunya</title><body><p>"
        + ("Hotel Catalonia Placa Catalunya at Plaza Catalunya, Barcelona. Official association partner. " * 3)
        + "</p></body></html>"
    )
    assert verify_assoc_page_text("Exe Plaza Catalunya", "Barcelona", neg_exe) == (False, "name_missing")

    # Failure bucket unit checks
    assert verify_assoc_page_text("Hotel Ronda", "Figueres", "<html><title>R</title><body>" + ("Hotel Ronda unrelated city text " * 6) + "</body></html>") == (False, "city_missing")
    assert verify_assoc_page_text("Parador de Toledo", "Toledo", "<html><title>P</title><body>" + ("Parador de Ronda in Toledo info page " * 5) + "</body></html>") == (False, "brand_only")
    assert verify_assoc_page_text("Hotel Ronda", "Figueres", "<html><title>R</title><body>" + ("Hotel Ronda Figueres. Recomendado por socio. " * 4) + "</body></html>") == (False, "member")

    # 2. Loopback chunked >65KB response where name + city only appear AFTER 60KB of padding!
    async def _run() -> None:
        pad_chunk = ("<p>" + ("General regional association directory description text. " * 18) + "</p>\n").encode("utf-8")
        tail_chunk = (
            "<h2>Hospes Palau de la Mar</h2><p>Official celiac-safe hotel in Valencia with certified breakfast and dining options.</p></body></html>"
        ).encode("utf-8")

        app = web.Application()

        async def _robots(_r):
            return web.Response(text="User-agent: *\nDisallow: /blocked\nAllow: /\n")

        async def _chunked(req):
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/html; charset=utf-8"})
            await resp.prepare(req)
            await resp.write(b"<html><head><title>Directory Listing</title></head><body>\n")
            sent = 0
            while sent < 65_000:
                await resp.write(pad_chunk)
                sent += len(pad_chunk)
            await resp.write(tail_chunk)
            await resp.write_eof()
            return resp

        async def _404(_r):
            return web.Response(status=404, text="not found")

        async def _city_miss(_r):
            return web.Response(text="<html><title>Hotel Ronda</title><body><p>" + ("Hotel Ronda accredited hotel listing without town field shown here. " * 3) + "</p></body></html>", content_type="text/html")

        async def _member(_r):
            return web.Response(text="<html><title>Hotel Ronda</title><body><p>" + ("Hotel Ronda Figueres. Recomendado por dos socios. " * 4) + "</p></body></html>", content_type="text/html")

        app.router.add_get("/robots.txt", _robots)
        app.router.add_get("/big-hospes", _chunked)
        app.router.add_get("/blocked/h", _chunked)
        app.router.add_get("/missing-http", _404)
        app.router.add_get("/city-miss", _city_miss)
        app.router.add_get("/member-only", _member)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            master = tmp_path / "master.sqlite"
            conn = connect_master(str(master))
            rows = [
                ("ok_big", "Hospes Palau de la Mar", "Valencia", f"{base}/big-hospes"),
                ("f_rob", "Hotel Rob", "Madrid", f"{base}/blocked/h"),
                ("f_http", "Hotel Http", "Madrid", f"{base}/missing-http"),
                ("f_city", "Hotel Ronda", "Figueres", f"{base}/city-miss"),
                ("f_mem", "Hotel Ronda", "Figueres", f"{base}/member-only"),
                ("f_nourl", "Hotel NoUrl", "Madrid", ""),
            ]
            for hid, nm, city, u in rows:
                assoc_j = json.dumps([{"source": "face", "url": u}]) if u else "[]"
                conn.execute(
                    """INSERT INTO hotels(id, slug, name, city, country_code, website, badge, raw_assoc_json,
                                          state, baseline_state, imported_at, updated_at)
                       VALUES(?,?,?,?,'ES',?, 'association', ?, 'review', 'published',
                              '2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')""",
                    (hid, hid, nm, city, f"https://{hid}.example/", assoc_j),
                )
                conn.execute("INSERT INTO evidence(hotel_id, decision, decision_by, reject_codes_json, is_current) VALUES(?,'review','assoc_unverified','[\"assoc_unverified\"]',1)", (hid,))
                conn.execute("INSERT INTO checks(hotel_id, field, status, rule_no, detail) VALUES(?,'evidence','review','assoc_unverified','assoc_unverified')", (hid,))
            conn.commit()
            conn.close()

            empty_list = tmp_path / "assoc.jsonl"
            empty_list.write_text("", encoding="utf-8")
            res = await asyncio.to_thread(
                run_assoc_checks, str(master), assoc_list_path=str(empty_list), fetch_missing=True, run_id="a15-t"
            )
            assert res["matched_page"] == 1
            assert res["recovered_live_review"] == 1
            assert res["live_review_unverified_reasons"] == {
                "city_missing": 1,
                "http": 1,
                "member": 1,
                "no_url": 1,
                "robots": 1,
            }
            conn = connect_master(str(master))
            st_big = conn.execute("SELECT state, assoc_verified FROM hotels WHERE id='ok_big'").fetchone()
            conn.close()
            assert st_big["state"] == "published" and int(st_big["assoc_verified"]) == 1
        finally:
            await runner.cleanup()

    asyncio.run(_run())


def test_a16_due_only_retry_selection_and_workflow_schedule(tmp_path: Path) -> None:
    master = tmp_path / "master.sqlite"
    conn = connect_master(str(master))
    hotels = [
        ("due", "due.example", "temporary", 2, "2026-12-24", "retry"),
        ("att3", "att3.example", "temporary", 3, None, "retry"),
        ("blk", "blk.example", "blocked", 1, None, "pending"),
        ("locked", "locked.example", "temporary", 1, "2026-12-24", "retry"),
    ]
    for hid, dom, sst, att, nxt, chk in hotels:
        conn.execute(
            """INSERT INTO hotels(id, slug, name, website, state, baseline_state, imported_at, updated_at)
               VALUES(?,?,?,?,'published','published','2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')""",
            (hid, hid, hid, f"https://{dom}/"),
        )
        conn.execute(
            "INSERT INTO sites(domain, status, attempts, next_try_at, last_read) VALUES(?,?,?,?,'2026-12-23')",
            (dom, sst, att, nxt),
        )
        conn.execute("INSERT INTO checks(hotel_id, field, status) VALUES(?,'evidence',?)", (hid, chk))
    conn.execute("INSERT INTO decisions(hotel_id, field, decision, reason, actor, decided_at, liftable) VALUES('locked','state','hold','manual','emre','2026-12-22',0)")
    conn.commit()
    conn.close()

    def _exported_ids(out_sub: str, today: str) -> list[str]:
        od = tmp_path / out_sub
        meta = export_scan_shards(str(master), str(od), shards=2, mode="retry", due_only=True, today_override=today)
        ids: list[str] = []
        for p in sorted(od.glob("shard_*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    ids.append(json.loads(line)["id"])
        assert meta["total"] == len(ids)
        return sorted(ids)

    assert _exported_ids("d23", "2026-12-23") == []
    assert _exported_ids("d24", "2026-12-24") == ["due"]

    # After 3rd attempt clears next_try_at / bumps attempts=3 -> no longer exported
    conn = connect_master(str(master))
    conn.execute("UPDATE sites SET attempts=3, next_try_at=NULL WHERE domain='due.example'")
    conn.commit()
    conn.close()
    assert _exported_ids("d25", "2026-12-25") == []

    # Verify scan.yml schedule and defaults for unattended runs
    wf_text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "scan.yml").read_text(encoding="utf-8")
    assert 'cron: "5 6 * * *"' in wf_text
    assert "--due-only" in wf_text
    assert "inputs.max_pages || '12'" in wf_text
    assert "inputs.max_pdfs || '3'" in wf_text
    assert "inputs.concurrency || '12'" in wf_text
