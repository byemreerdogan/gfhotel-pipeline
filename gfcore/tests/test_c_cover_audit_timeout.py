"""Unit tests for c_cover_audit.py Gemini timeout / transient error handling (Stage 1.1)."""
from __future__ import annotations

import argparse
import base64
import gzip
import io
import json
from pathlib import Path
from typing import Any

import pytest
import requests
from PIL import Image

from pipeline import c_cover_audit as cca


def _minimal_jpeg_b64() -> str:
    img = Image.new("RGB", (64, 64), (120, 140, 160))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeResp:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _models_resp(names: list[str]) -> _FakeResp:
    return _FakeResp(
        200,
        {
            "models": [
                {"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]}
                for n in names
            ]
        },
    )


def _write_manifest(path: Path) -> None:
    items = [
        {
            "slug": "test-hotel-1",
            "name": "Test Hotel One",
            "city": "Rome",
            "country": "IT",
            "img": "https://example.com/1.jpg",
            "px": "",
            "oi": 0,
        },
        {
            "slug": "test-hotel-2",
            "name": "Test Hotel Two",
            "city": "Milan",
            "country": "IT",
            "img": "https://example.com/2.jpg",
            "px": "",
            "oi": 0,
        },
    ]
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump({"items": items}, f)


def test_run2_daily_quota_then_read_timeout_exits_quota_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduce run 50620649655: 2 lite models hit daily quota, 3rd model times out -> rc=0, quota_wait."""
    manifest = tmp_path / "manifest.json.gz"
    progress = tmp_path / "progress.jsonl"
    out_dir = tmp_path / "out"
    _write_manifest(manifest)

    sleeps: list[float] = []
    monkeypatch.setattr(cca.time, "sleep", lambda s: sleeps.append(float(s)))
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-key")

    models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.7-flash"]
    monkeypatch.setattr(cca.requests, "get", lambda *a, **kw: _models_resp(models))

    flash_attempts = 0
    lite_audit_hits: list[str] = []

    def fake_post(url: str, *a: Any, **kw: Any) -> _FakeResp:
        nonlocal flash_attempts
        body = kw.get("json") or {}
        is_probe = body.get("generationConfig", {}).get("maxOutputTokens") == 4
        if is_probe:
            return _FakeResp(
                200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
            )
        if "gemini-3.5-flash-lite" in url or "gemini-3.1-flash-lite" in url:
            lite_audit_hits.append(url)
            return _FakeResp(
                429,
                text='{"error":{"code":429,"message":"Quota exceeded: GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}',
            )
        if "gemini-3.7-flash" in url:
            flash_attempts += 1
            raise requests.exceptions.ReadTimeout(
                "HTTPSConnectionPool(host='generativelanguage.googleapis.com', port=443): Read timed out."
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(cca.requests, "post", fake_post)

    img_b64 = _minimal_jpeg_b64()
    monkeypatch.setattr(
        cca,
        "_download_slot_with_proxy",
        lambda url, px, base: {"raw": base64.b64decode(img_b64), "err": "", "via": "direct"},
    )
    monkeypatch.setattr(
        cca,
        "inspect_pixels",
        lambda raw: {"width": 800, "height": 600, "sha256": "abc", "hard_bad": False},
    )

    args = argparse.Namespace(
        manifest=str(manifest),
        progress=str(progress),
        base_url="https://glutenfreehotelindex.com",
        out_dir=str(out_dir),
        b_ek_dir="",
        max_minutes=5.0,
        trial_size=0,
    )
    # Must return cleanly (rc=0), NOT raise SystemExit(1)
    cca.cmd_run(args)

    assert len(lite_audit_hits) == 2
    assert flash_attempts == 5
    # Verify exponential backoff sleeps occurred for the 4 retries between 5 attempts: 2, 4, 8, 16
    assert [s for s in sleeps if s >= 2.0] == [2.0, 4.0, 8.0, 16.0]

    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
    assert status["status"] == "quota_wait"


def test_probe_quota_plus_timeout_returns_quota_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "manifest.json.gz"
    progress = tmp_path / "progress.jsonl"
    out_dir = tmp_path / "out"
    _write_manifest(manifest)

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-key")
    models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.7-flash"]
    monkeypatch.setattr(cca.requests, "get", lambda *a, **kw: _models_resp(models))

    def fake_post(url: str, *a: Any, **kw: Any) -> _FakeResp:
        if "lite" in url:
            return _FakeResp(
                429,
                text="RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            )
        raise requests.exceptions.ReadTimeout("Read timed out during probe")

    monkeypatch.setattr(cca.requests, "post", fake_post)

    args = argparse.Namespace(
        manifest=str(manifest),
        progress=str(progress),
        base_url="https://glutenfreehotelindex.com",
        out_dir=str(out_dir),
        b_ek_dir="",
        max_minutes=5.0,
        trial_size=0,
    )
    cca.cmd_run(args)
    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
    assert status["status"] == "quota_wait"


def test_http_503_transient_drops_model_and_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(cca.time, "sleep", lambda s: sleeps.append(float(s)))

    attempts = 0

    def fake_post(*a: Any, **kw: Any) -> _FakeResp:
        nonlocal attempts
        attempts += 1
        return _FakeResp(503, text="Service unavailable")

    monkeypatch.setattr(cca.requests, "post", fake_post)

    client = cca.GeminiPoolClient("dummy", ["gemini-3.5-flash-lite"], call_gap=0.0)
    with pytest.raises(cca.DailyQuotaError):
        client.call_json("sys", [{"text": "hi"}], {"type": "ARRAY"})

    assert attempts == 5
    assert sleeps == [2.0, 4.0, 8.0, 16.0]
    assert len(client.drop_reasons) == 1
    assert "TRANSIENT:HTTP_503" in client.drop_reasons[0]


def test_fatal_errors_still_fail_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Missing API key
    with pytest.raises(cca.ApiFatalError):
        cca._probe_gemini_models_strict("")

    # 2. Model list HTTP 401
    monkeypatch.setattr(
        cca.requests, "get", lambda *a, **kw: _FakeResp(401, text="API key invalid")
    )
    with pytest.raises(cca.ApiFatalError):
        cca._probe_gemini_models_strict("bad-key")

    # 3. Probe HTTP 403
    monkeypatch.setattr(
        cca.requests, "get", lambda *a, **kw: _models_resp(["gemini-3.5-flash-lite"])
    )
    monkeypatch.setattr(
        cca.requests, "post", lambda *a, **kw: _FakeResp(403, text="Permission denied")
    )
    with pytest.raises(cca.ApiFatalError):
        cca._probe_gemini_models_strict("bad-key")

    # 4. Mid-run HTTP 401 exits rc=1 with api_error status
    manifest = tmp_path / "manifest.json.gz"
    progress = tmp_path / "progress.jsonl"
    out_dir = tmp_path / "out"
    _write_manifest(manifest)
    monkeypatch.setenv("GEMINI_API_KEY", "bad-key")
    monkeypatch.setattr(
        cca.requests, "get", lambda *a, **kw: _models_resp(["gemini-3.5-flash-lite"])
    )

    def fake_post_401(url: str, *a: Any, **kw: Any) -> _FakeResp:
        body = kw.get("json") or {}
        if body.get("generationConfig", {}).get("maxOutputTokens") == 4:
            return _FakeResp(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})
        return _FakeResp(401, text="Invalid API key")

    monkeypatch.setattr(cca.requests, "post", fake_post_401)
    img_b64 = _minimal_jpeg_b64()
    monkeypatch.setattr(
        cca,
        "_download_slot_with_proxy",
        lambda url, px, base: {"raw": base64.b64decode(img_b64), "err": "", "via": "direct"},
    )
    monkeypatch.setattr(
        cca,
        "inspect_pixels",
        lambda raw: {"width": 800, "height": 600, "sha256": "abc", "hard_bad": False},
    )

    args = argparse.Namespace(
        manifest=str(manifest),
        progress=str(progress),
        base_url="https://glutenfreehotelindex.com",
        out_dir=str(out_dir),
        b_ek_dir="",
        max_minutes=5.0,
        trial_size=0,
    )
    with pytest.raises(SystemExit) as exc:
        cca.cmd_run(args)
    assert exc.value.code == 1
    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
    assert status["status"] == "api_error"
