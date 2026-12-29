"""A second reader (DeepSeek) for hotels that are about to be taken down. Reads stored page texts only; decides nothing in the master.

Input JSONL: {"id","name","city","cc","website","old_quote","texts":[{"url","title","heading","text"}]}; output adds "ds".
Prints numbers only (public log)."""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import importlib
import json
import os
import sys

from gfcore.deepseek import DeepSeekVisionClient
from gfcore.photos import deepseek_key_from_env

SYS = """You check hotels for a directory for people with coeliac disease. You get texts saved from web pages about one hotel.
Question: does THIS hotel (its own kitchen, breakfast or restaurant) offer its guests something gluten-free to eat?
Count as yes: gluten-free meals, dishes, bread, breakfast or products, also on request or with notice; "we cater for coeliacs"; a menu of the hotel's own restaurant with several gluten-free dishes; a warning such as "our kitchen is not gluten-free" next to an offer is still yes.
Count as no: the text is about another business, another hotel or another town; it is only a guest review; only one drink such as beer; only a list of allergens; a recipe or blog article; a single past event; a shop; the place has no rooms for overnight guests; the hotel says it cannot serve coeliacs.
Use only the given texts, never your own knowledge. If the texts do not settle it, answer unclear.
Answer with json only, in this shape: {"offers":"yes|no|unclear","whose":"this_hotel|other|unclear","n":1,"quote":"the exact words from text n that settle it","why":"at most 15 words"}"""


def ask(cl: DeepSeekVisionClient, h: dict) -> dict:
    t = "\n\n".join(f"[{n}] page: {x['url']}\ntitle: {x['title']}\nheading: {x['heading']}\ntext: {x['text']}" for n, x in enumerate(h["texts"], 1))
    return cl.ask_text(SYS, f"Hotel: {h['name']}, {h['city']}, {h['cc']}\nIts website: {h['website']}\nSentence shown so far: {h['old_quote']}\n\n{t}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--budget-usd", type=float, default=0.3)
    a = ap.parse_args()
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline"))
    cc = importlib.import_module("c_cover_audit")
    cl = DeepSeekVisionClient(deepseek_key_from_env(), cc, budget_usd=a.budget_usd)
    with open(a.inp, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    cnt: collections.Counter[str] = collections.Counter()

    def one(h: dict) -> dict:
        try:
            r = ask(cl, h)
        except (cc.DailyQuotaError, TimeoutError):
            r = {}
        return {"id": h["id"], "ds": r}

    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        out = list(ex.map(one, rows))
    for r in out:
        cnt[str(r["ds"].get("offers") or "no_answer")[:10]] += 1
    with open(a.out, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in out)
    print(json.dumps({"hotels": len(rows), "answers": dict(cnt), **cl.report(), "balance": cl.balance()}), flush=True)


if __name__ == "__main__":
    main()
