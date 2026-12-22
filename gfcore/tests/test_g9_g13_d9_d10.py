"""Unit tests for Stage 5 fixes: G9, G14, D9, D10, G10, G11, G12, G13."""
from __future__ import annotations

from typing import Any

import pytest

import gfcore.judge as jmod
from gfcore.judge import JudgePool, _call_model_json, judge_items


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.t += sec


def _make_item(iid: str, *, flagged: bool = False) -> dict[str, Any]:
    url = "https://partner-dining.example/dining" if flagged else "https://examplehotel.com/restaurant"
    return {
        "id": iid,
        "slug": f"slug-{iid}",
        "cohort": "stage5_existing",
        "name": f"Hotel {iid}",
        "city": "Rome",
        "country_code": "IT",
        "website": "https://examplehotel.com/",
        "final_url": "https://examplehotel.com/",
        "fetch_status": "read_ok",
        "packets": [
            {
                "page_url": url,
                "page_title": f"Hotel {iid} Rome",
                "zone": "main",
                "lang": "en",
                "heading_path": "Breakfast",
                "paragraph": "We offer gluten-free bread and pasta daily for celiac guests at Hotel " + iid + " in Rome.",
                "quote": "We offer gluten-free bread and pasta daily for celiac guests at Hotel " + iid + " in Rome.",
                "prev_paragraph": "",
                "next_paragraph": "",
                "faq_question": "",
                "faq_answer": "",
                "menu_section": "",
                "quote_sha256": f"sha-{iid}",
                "strength": "strong",
            }
        ],
    }


def _ok_verdict(iid: str) -> dict[str, Any]:
    return {
        "id": iid,
        "is_lodging": "yes",
        "is_this_hotel": "yes",
        "offers_gf": "yes",
        "page_kind": "hotel_dining",
        "provider": "this_hotel",
        "commitment": "offers",
        "location_match": "yes",
        "evidence_type": "official_statement",
        "quote": f"We offer gluten-free bread and pasta daily for celiac guests at Hotel {iid} in Rome.",
        "warning_quote": "",
        "cross_contamination": "not_mentioned",
        "scope": ["breakfast"],
        "reason": "Explicit official offer.",
    }


def test_g9_transient_503_cooldown_and_recovery_in_same_run(monkeypatch: pytest.MonkeyPatch) -> None:
    clk = _FakeClock()
    m1_calls = 0
    m2_calls = 0
    call_log: list[tuple[str, float, bool]] = []

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        nonlocal m1_calls, m2_calls
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        call_log.append((model, clk.now(), len(ids) <= 5))
        if model == "gemini-3.5-flash-lite":
            m1_calls += 1
            # First call hits transient HTTP 503 -> cools down for 120s (NOT permanently dead!)
            if m1_calls == 1:
                return None, "TRANSIENT:HTTP_503"
            return [_ok_verdict(i) for i in ids], "ok"
        m2_calls += 1
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool(
        "dummy",
        ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        call_gap=0.0,
        cooldown_schedule=(120.0, 300.0, 600.0),
        clock=clk.now,
        sleep_fn=clk.sleep,
    )
    items = [_make_item(f"h{i}", flagged=(i == 0)) for i in range(12)]
    recs, st = judge_items(items, pool, max_seconds=1800.0)

    assert st == "done"
    assert len(recs) == 12
    assert "gemini-3.5-flash-lite" not in pool.dead
    # Strike reset to 0 after recovery!
    assert pool.transient_strikes["gemini-3.5-flash-lite"] == 0
    # Model 2 handled primary while Model 1 cooled down, then Model 1 recovered and gave distinct second opinion!
    r0 = next(r for r in recs if r["id"] == "h0")
    assert r0["by"] == "primary+second"
    assert r0["primary_model"] == "gemini-3.1-flash-lite"
    assert r0["second_model"] == "gemini-3.5-flash-lite"
    assert m1_calls >= 2 and m2_calls >= 1


def test_g9_rpm_429_is_transient_not_daily_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text

        def json(self) -> dict[str, Any]:
            return {}

    calls = 0

    def _fake_post(*args: Any, **kwargs: Any) -> _Resp:
        nonlocal calls
        calls += 1
        if calls <= 5:
            return _Resp(429, '{"error":{"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded for RequestsPerMinute"}}')
        return _Resp(429, '{"error":{"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded for GenerateRequestsPerDay"}}')

    monkeypatch.setattr(jmod.requests, "post", _fake_post)
    monkeypatch.setattr(jmod.time, "sleep", lambda _s: None)

    _, st_rpm = _call_model_json("gemini-3.5-flash-lite", "dummy", "hello", backoff_base=0.0)
    assert st_rpm == "TRANSIENT:HTTP_429_RPM"

    _, st_day = _call_model_json("gemini-3.5-flash-lite", "dummy", "hello", backoff_base=0.0)
    assert st_day == "DAILY_QUOTA"

    clk = _FakeClock()
    pool = JudgePool("dummy", ["m1", "m2"], call_gap=0.0, cooldown_schedule=(120.0, 300.0, 600.0), clock=clk.now, sleep_fn=clk.sleep)
    assert pool.record_transient("m1", "TRANSIENT:HTTP_429_RPM") == 120.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 300.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 600.0
    assert pool.record_transient("m1", "TRANSIENT:HTTP_503") == 600.0
    assert "m1" not in pool.dead
    pool.record_success("m1")
    assert pool.transient_strikes["m1"] == 0
    pool.record_daily_dead("m1", "DAILY_QUOTA")
    assert "m1" in pool.dead


def test_g9_daily_quota_on_one_model_keeps_other_running_and_defers_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    clk = _FakeClock()

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        if model == "gemini-3.5-flash-lite":
            return None, "DAILY_QUOTA"
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool("dummy", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], call_gap=0.0, clock=clk.now, sleep_fn=clk.sleep)
    items = [_make_item("flag1", flagged=True), _make_item("clean1", flagged=False), _make_item("clean2", flagged=False)]
    recs, st = judge_items(items, pool, max_seconds=600.0)

    # Surviving model processed unflagged items; flagged item was safely deferred (never emitted with 1 model!)
    assert st == "quota_wait"
    assert pool.dead == {"gemini-3.5-flash-lite"}
    emitted_ids = {r["id"] for r in recs}
    assert emitted_ids == {"clean1", "clean2"}
    assert "flag1" not in emitted_ids


def test_g14_gemma4_discovery_plain_fallback_and_path_a_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    import gfcore.g14_probe as gp

    class _Resp:
        def __init__(self, status_code: int, text: str, data: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self.text = text
            self._data = data or {}

        def json(self) -> dict[str, Any]:
            return self._data

    def _fake_get(url: str, timeout: int = 30) -> _Resp:
        return _Resp(
            200,
            "",
            {
                "models": [
                    {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-12b-it", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-31b-it", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-4-31b-pt", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemma-3-27b-it", "supportedGenerationMethods": ["generateContent"]},
                ]
            },
        )

    monkeypatch.setattr(gp.requests, "get", _fake_get)
    found = gp.discover_gemma4_models("dummy")
    assert found == ["gemma-4-31b-it", "gemma-4-31b-pt", "gemma-4-12b-it"]

    # Gemma HTTP 400 rejecting systemInstruction -> caches plain-text mode, strips thought block, parses JSON array!
    jmod._GEMMA_PLAIN_MODELS.clear()
    seen_bodies: list[dict[str, Any]] = []

    def _fake_post(url: str, params: Any = None, json: dict[str, Any] | None = None, timeout: int = 120) -> _Resp:
        seen_bodies.append(json or {})
        if len(seen_bodies) == 1:
            return _Resp(400, "Developer instruction is not enabled for models/gemma-4-31b-it")
        txt = '<|thought|>checking<|/thought|>[{"id":"h1","is_lodging":"yes"}]'
        return _Resp(200, "", {"candidates": [{"content": {"parts": [{"text": txt}]}}]})

    monkeypatch.setattr(jmod.requests, "post", _fake_post)
    parsed, st = _call_model_json("gemma-4-31b-it", "dummy", "### id=h1", backoff_base=0.0)
    assert st == "ok" and parsed == [{"id": "h1", "is_lodging": "yes"}]
    assert "systemInstruction" in seen_bodies[0]
    assert "systemInstruction" not in seen_bodies[1]
    assert "gemma-4-31b-it" in jmod._GEMMA_PLAIN_MODELS

    # Path A routing: primary=gemma-4-31b-it (batch <= 5), flagged second opinion=gemini-3.5-flash-lite
    clk = _FakeClock()
    seen_calls: list[tuple[str, int]] = []

    def _fake_call(model: str, api_key: str, prompt: str, backoff_base: float = 2.0) -> tuple[Any, str]:
        import re

        ids = re.findall(r"### id=([^\n]+)", prompt)
        seen_calls.append((model, len(ids)))
        return [_ok_verdict(i) for i in ids], "ok"

    monkeypatch.setattr(jmod, "_call_model_json", _fake_call)
    pool = JudgePool(
        "dummy",
        ["gemma-4-31b-it", "gemini-3.5-flash-lite"],
        call_gap=0.0,
        preferred_primary="gemma-4-31b-it",
        clock=clk.now,
        sleep_fn=clk.sleep,
    )
    items = [_make_item(f"p{i}", flagged=(i == 0)) for i in range(7)]
    recs, st2 = judge_items(items, pool, primary_batch_size=5, max_seconds=600.0)
    assert st2 == "done" and len(recs) == 7
    assert seen_calls[0] == ("gemma-4-31b-it", 5)
    assert seen_calls[1] == ("gemma-4-31b-it", 2)
    assert seen_calls[2] == ("gemini-3.5-flash-lite", 1)
    r0 = next(r for r in recs if r["id"] == "p0")
    assert r0["primary_model"] == "gemma-4-31b-it"
    assert r0["second_model"] == "gemini-3.5-flash-lite"
    jmod._GEMMA_PLAIN_MODELS.clear()

