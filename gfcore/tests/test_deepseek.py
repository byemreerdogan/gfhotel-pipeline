import datetime as dt
import types

import pytest

from gfcore.deepseek import DeepSeekVisionClient, is_peak


class Quota(RuntimeError):
    pass


class Fatal(RuntimeError):
    pass


CC = types.SimpleNamespace(DailyQuotaError=Quota, ApiFatalError=Fatal)
P = {"verdict": {}, "category": {"enum": ["room", "irrelevant"]}}
MANY = {"type": "ARRAY", "items": {"properties": P}}
ONE = {"type": "OBJECT", "properties": P}
PARTS = [{"text": "t"}, {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}}]


def _r(code, content="", **usage):
    return types.SimpleNamespace(status_code=code, text="x", json=lambda: {"usage": usage, "choices": [{"message": {"content": content}}]})


def _client(answers, budget=1.0):
    seen = []

    def post(url, headers, json, timeout):
        seen.append(json)
        return answers.pop(0)

    return DeepSeekVisionClient("sk-x", CC, budget_usd=budget, post=post, sleep_fn=lambda s: None), seen


def test_answers_retries_and_request_shape():
    c, seen = _client([_r(429), _r(200, "   "), _r(200, '{"cells":[{"cell":1,"verdict":"keep","category":"room"}]}'), _r(200, '{"verdict":"reject","category":"irrelevant"}')])
    assert c.call_json("s", PARTS, MANY)[0] == [{"cell": 1, "verdict": "keep", "category": "room"}]
    assert c.call_json("s", PARTS, ONE)[0]["verdict"] == "reject"
    b = seen[0]
    assert b["thinking"] == {"type": "disabled"} and "json" in b["messages"][0]["content"]
    assert b["messages"][1]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"


def test_money_stops_the_run():
    c, _ = _client([_r(200, '{"verdict":"keep","category":"room"}', prompt_tokens=1_000_000, completion_tokens=0)], budget=0.1)
    c.call_json("s", PARTS, ONE)
    assert c.spent >= 0.15
    with pytest.raises(Quota):
        c.call_json("s", PARTS, ONE)
    c, _ = _client([_r(402)])
    with pytest.raises(Quota):
        c.call_json("s", PARTS, ONE)
    assert c.report()["stop"] == "balance_empty"
    c, _ = _client([_r(401)])
    with pytest.raises(Fatal):
        c.call_json("s", PARTS, ONE)


def test_peak_hours():
    assert is_peak(dt.datetime(2026, 12, 29, 7)) and not is_peak(dt.datetime(2026, 12, 29, 16))
    assert not is_peak(dt.datetime(2027, 1, 2, 7))


def test_outdoor_photos_get_a_scene_question():
    from gfcore.photos import shows_hotel

    it = {"name": "H", "city": "C", "country_code": "FR"}
    c, seen = _client([_r(200, '{"verdict":"reject","category":"scenery"}'), _r(200, '{"verdict":"keep","category":"hotel_property"}')])
    assert not shows_hotel(c, it, "exterior", "QUJD")
    assert shows_hotel(c, it, "pool_garden", "QUJD")
    assert shows_hotel(c, it, "room", "QUJD") and len(seen) == 2
    assert shows_hotel(object(), it, "exterior", "QUJD")


def test_text_question():
    from gfcore.second_look import ask

    c, seen = _client([_r(200, '{"offers":"yes","whose":"this_hotel","n":1,"quote":"q","why":"w"}')])
    h = {"name": "H", "city": "C", "cc": "IT", "website": "w", "old_quote": "o", "texts": [{"url": "u", "title": "t", "heading": "", "text": "pane senza glutine"}]}
    assert ask(c, h)["offers"] == "yes"
    assert "json" in seen[0]["messages"][0]["content"] and "[1] page: u" in seen[0]["messages"][1]["content"]
