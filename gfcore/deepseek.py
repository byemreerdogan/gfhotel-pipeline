"""DeepSeek vision client with a hard spending limit; same `call_json` contract as photos.VisionPoolClient."""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
from typing import Any

import requests

API = "https://api.deepseek.com"
MODEL = "deepseek-flash"
# USD per 1M tokens off-peak (api-docs.deepseek.com/quick_start/pricing); peak hours cost twice as much
PRICE = {"hit": 0.003, "miss": 0.15, "out": 0.60}


def is_peak(now: dt.datetime) -> bool:
    """Mon-Fri 01:00-04:00 and 06:00-10:00 UTC."""
    return now.weekday() < 5 and (1 <= now.hour < 4 or 6 <= now.hour < 10)


class DeepSeekVisionClient:
    """Stops with cc_mod.DailyQuotaError (the caller saves its work) when the budget is spent or the balance is empty."""

    scene_check = True

    def __init__(self, api_key: str, cc_mod: Any, *, budget_usd: float, post: Any = None, sleep_fn: Any = time.sleep) -> None:
        self.api_key = api_key
        self.cc_mod = cc_mod
        self.budget = budget_usd
        self.spent = 0.0
        self.calls = 0
        self.tokens = {"hit": 0, "miss": 0, "out": 0}
        self.stop = ""
        self._bad = 0
        self._post = post or requests.post
        self._sleep = sleep_fn
        self._lock = threading.Lock()

    def balance(self) -> float | None:
        try:
            r = requests.get(f"{API}/user/balance", headers={"Authorization": f"Bearer {self.api_key}"}, timeout=30)
            return sum(float(b["total_balance"]) for b in r.json()["balance_infos"] if b.get("currency") == "USD")
        except Exception:
            return None

    def _account(self, usage: dict[str, Any]) -> None:
        hit = int(usage.get("prompt_cache_hit_tokens") or 0)
        miss = max(0, int(usage.get("prompt_tokens") or 0) - hit)
        out = int(usage.get("completion_tokens") or 0)
        mult = 2.0 if is_peak(dt.datetime.now(dt.timezone.utc)) else 1.0
        with self._lock:
            self.calls += 1
            for k, v in (("hit", hit), ("miss", miss), ("out", out)):
                self.tokens[k] += v
                self.spent += v * PRICE[k] * mult / 1e6

    @staticmethod
    def _body(sys_txt: str, user_parts: list[dict[str, Any]], schema: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        many = schema.get("type") == "ARRAY"
        props = (schema["items"] if many else schema)["properties"]
        cats = "|".join(props["category"]["enum"])
        one = '{"verdict":"keep|reject|unsure","category":"' + cats + '"}'
        shape = '{"cells":[{"cell":1,' + one[1:] + ",...]}" if many else one
        sys_full = (
            f"{sys_txt}\nAnswer with json only, no explanation, exactly in this shape "
            f"(one verdict value and one category value{', one object for every numbered cell' if many else ''}): {shape}"
        )
        content: list[dict[str, Any]] = []
        for p in user_parts:
            if "text" in p:
                content.append({"type": "text", "text": p["text"]})
            else:
                d = p["inlineData"]
                content.append({"type": "image_url", "image_url": {"url": f"data:{d['mimeType']};base64,{d['data']}"}})
        return {
            "model": MODEL,
            "messages": [{"role": "system", "content": sys_full}, {"role": "user", "content": content}],
            "thinking": {"type": "disabled"},
            "temperature": 0,
            "max_tokens": 700 if many else 120,
            "response_format": {"type": "json_object"},
        }, many

    def call_json(
        self, sys_txt: str, user_parts: list[dict[str, Any]], schema: dict[str, Any], *, deadline: float | None = None
    ) -> tuple[Any, str]:
        body, many = self._body(sys_txt, user_parts, schema)
        return self._send(body, many, deadline)

    def ask_text(self, sys_txt: str, user_txt: str, *, max_tokens: int = 3000, deadline: float | None = None) -> dict[str, Any]:
        """One question about a text, with thinking; the prompt itself must name json and show the shape."""
        body = {
            "model": MODEL,
            "messages": [{"role": "system", "content": sys_txt}, {"role": "user", "content": user_txt}],
            "thinking": {"type": "enabled"},
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        return self._send(body, False, deadline)[0]

    def _send(self, body: dict[str, Any], many: bool, deadline: float | None) -> tuple[Any, str]:
        bad = 0
        for attempt in range(8):
            if self.stop or self.spent >= self.budget:
                self.stop = self.stop or "budget"
                raise self.cc_mod.DailyQuotaError(f"DeepSeek stop: {self.stop}")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Vision deadline")
            try:
                r = self._post(f"{API}/chat/completions", headers={"Authorization": f"Bearer {self.api_key}"}, json=body, timeout=120)
            except requests.exceptions.RequestException:
                self._sleep(min(60.0, 2.0 * 2**attempt))
                continue
            if r.status_code == 200:
                try:
                    j = r.json()
                    self._account(j.get("usage") or {})
                    txt = str(j["choices"][0]["message"].get("content") or "")
                    m = re.search(r"\{.*\}", txt, re.S)
                    res = json.loads(m.group(0) if m else txt)
                    res = res.get("cells") if many else res
                    if res and isinstance(res, list if many else dict):
                        return res, MODEL
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    pass
                bad += 1
                with self._lock:
                    self._bad += 1
                    if self._bad > 60:
                        raise self.cc_mod.ApiFatalError("DeepSeek keeps answering garbage")
                if bad >= 3:
                    return ([] if many else {}), MODEL
                continue
            if r.status_code == 402:
                self.stop = "balance_empty"
                continue
            if r.status_code == 429 or r.status_code >= 500:
                self._sleep(min(60.0, 2.0 * 2**attempt))
                continue
            raise self.cc_mod.ApiFatalError(f"DeepSeek HTTP {r.status_code}: {r.text[:140]}")
        raise TimeoutError("DeepSeek does not answer")

    def report(self) -> dict[str, Any]:
        return {"calls": self.calls, "spent_usd": round(self.spent, 4), "tokens": dict(self.tokens), "stop": self.stop}
