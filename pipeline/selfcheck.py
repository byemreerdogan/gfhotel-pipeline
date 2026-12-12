#!/usr/bin/env python3
"""Öz-beyan kontrolü: otelin KENDİ sitesi glutensiz yemek sunduğunu açıkça söylüyor mu?

Kullanım:
  python pipeline/selfcheck.py crawl girdi.jsonl cikti_ham.jsonl SHARD NSHARDS   # robots.txt'ye uyan tarama
  python pipeline/selfcheck.py judge cikti_ham.jsonl cikti_karar.jsonl            # Gemini ile katı karar

Girdi satırı: {"id","name","city","country","website","badge","group","hold"}
Karar satırı: {"id","verdict":"yes|no|unreachable|no_text|no_site","quote","url","evidence_type","cross_contamination",
               "scope","confidence","model"}

Kurallar (kullanıcı kararı, 12 Ara 2026):
- Yalnızca otelin kendi sözü sayılır: resmi açıklama, menüde glutensiz yemek, sertifika beyanı.
- Misafir yorumu / referans / "guest says" sayılmaz. Başka işletme, rehber, SEO metni sayılmaz.
- Alıntı, taranan metinde birebir geçmek zorunda (uydurma alıntı reddedilir).
- İki model sırayla denenir; kota biterse kalanlar sonraki koşuda devam eder.
"""
import asyncio
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

UA = "GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)"
REVIEW_URL = re.compile(r"(review|recensio|opinion|testimon|guestbook|gaestebuch|gästebuch|bewertung|avis|valoraci|feedback|tripadvisor|dicono|ospiti-dicono|what-guests|guests-say|ils-disent|opiniones|referenz)", re.I)


def rows(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


# ---------------------------------------------------------------- crawl
async def known_pages(s, r):
    """Otelin bizde kayıtlı kanıt sayfası (evidence_url) varsa önce ona bakılır (robots.txt'ye uyarak)."""
    import crawl_deep
    from urllib.parse import urlparse
    from urllib.robotparser import RobotFileParser
    from crawl import snippets, NEG
    out = []
    for u in dict.fromkeys([r.get("evidence_url") or ""]):
        if not u.startswith("http") or REVIEW_URL.search(u):
            continue
        try:
            root = f"{urlparse(u).scheme}://{urlparse(u).netloc}"
            rt, _, _ = await crawl_deep.get(s, root + "/robots.txt")
            rp = RobotFileParser(); rp.parse((rt or "").splitlines())
            if rt and not rp.can_fetch(UA, u):
                continue
            h, f, ct = await crawl_deep.get(s, u)
            if h:
                t, _ = crawl_deep.links_text(h, f)
                out += [{"url": f, "snippet": x, "negated": bool(NEG.search(x))} for x in snippets(t)[:3]]
        except Exception:  # noqa: BLE001
            pass
    return out


async def crawl(inp, out, shard, nshards, maxp=18):
    import aiohttp
    import crawl_deep  # robots.txt + sitemap + öncelikli iç linkler
    crawl_deep.UA = UA  # robots.txt kontrolü de bu adla yapılır
    items = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    sem = asyncio.Semaphore(16)
    async with aiohttp.ClientSession(headers={"User-Agent": UA, "Accept-Language": "en;q=0.8,*;q=0.6"},
                                     connector=aiohttp.TCPConnector(limit=40, limit_per_host=2)) as s:
        async def one(r):
            w = (r.get("website") or "").strip()
            if not w.startswith("http"):
                return {**r, "status": "no_site", "hits": []}
            try:
                res = await asyncio.wait_for(crawl_deep.site(s, w, maxp, sem), timeout=240)
            except Exception as e:  # noqa: BLE001
                res = {"status": type(e).__name__, "pages": 0, "hits": []}
            hits = await known_pages(s, r) + [h for h in res.get("hits", [])]
            # misafir yorumu sayfaları en sona; olumsuz cümleler işaretli kalır (model görür)
            hits.sort(key=lambda h: bool(REVIEW_URL.search(h["url"])))
            return {**r, "status": res.get("status"), "pages": res.get("pages", 0),
                    "robots_blocked": res.get("robots_blocked", 0), "final_url": res.get("final_url"), "hits": hits[:6]}
        n = 0
        with open(out, "w", encoding="utf-8") as f:
            for c in asyncio.as_completed([one(r) for r in items]):
                x = await c
                n += 1
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
                if n % 50 == 0:
                    print(f"{n}/{len(items)}", flush=True)
    print("crawl done", n)


# ---------------------------------------------------------------- judge
API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
MODELS = [os.environ.get("M1", "gemini-3.1-flash-lite"), os.environ.get("M2", "gemini-3.5-flash-lite"), "gemini-3.1-flash-lite-preview"]
PROMPT = """You check hotels for travellers with coeliac disease. A wrong "yes" can make someone ill, so be strict.
For each item you get the hotel (name, town) and up to 6 text snippets found on pages of the HOTEL'S OWN WEBSITE (page URL given).
Answer "yes" ONLY if a snippet is the hotel itself saying that THIS property offers gluten-free / coeliac food or products
(official statement, FAQ answer, services list, breakfast/restaurant description, a menu listing gluten-free dishes,
or the hotel stating a coeliac-association certification). "On request" / "please tell us in advance" counts as yes.
Answer "no" when: the text is a GUEST REVIEW or testimonial (first-person guest voice such as "we stayed", "my daughter",
"essendo celiaca", "I am coeliac", opinions like "breakfast was small but good", star ratings, "thank you to the staff"),
or a chain-wide blog/article/marketing page not specific to THIS property, or a page about a DIFFERENT hotel of the same group
(another hotel name or town in the page URL or text than the hotel given), or about another place (nearby restaurant, sister hotel in another town, tourism/ski area page),
or an allergen legend only ("contains gluten"), or SEO/template text, or a negative ("we cannot offer / cannot guarantee
gluten-free" with no offer), or a question with no answer.
quote: copy the single best supporting sentence EXACTLY as it appears in the snippet (max 30 words, original language).
evidence_type: official_statement | menu_items | certification | guest_review | other_place | allergen_only | seo_template | negative | unclear
cross_contamination: precautions_stated | warning_stated | not_mentioned
scope: list from breakfast, restaurant, room_service, packaged_products, dedicated_gf_kitchen, on_request, other
confidence 1-5 (5 = the hotel clearly states its own gluten-free offer). Return a JSON array, one object per item, same ids."""
SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "id": {"type": "STRING"}, "answer": {"type": "STRING", "enum": ["yes", "no"]},
    "evidence_type": {"type": "STRING"}, "quote": {"type": "STRING"}, "url": {"type": "STRING"},
    "cross_contamination": {"type": "STRING"}, "scope": {"type": "ARRAY", "items": {"type": "STRING"}},
    "confidence": {"type": "INTEGER"}},
    "required": ["id", "answer", "evidence_type", "quote", "url", "cross_contamination", "scope", "confidence"]}}
OK_TYPES = {"official_statement", "menu_items", "certification"}


def norm(s):
    return re.sub(r"\s+", " ", (s or "").replace(" ", " ")).strip().lower()


def ask(model, key, batch):
    import requests
    parts = []
    for r in batch:
        lines = [f"### id={r['id']}", f"hotel: {r['name']} | {r.get('city', '')}, {r.get('country', '')}"]
        for i, h in enumerate(r["hits"]):
            snip = re.sub(r"\s+", " ", h["snippet"])[:700]
            lines.append(f"[snippet {i + 1}] page: {h['url'][:200]}\n{snip}")
        parts.append("\n".join(lines))
    body = "\n\n".join(parts)
    payload = {"contents": [{"role": "user", "parts": [{"text": PROMPT + "\n\n" + body}]}],
               "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "responseSchema": SCHEMA}}
    for wait in (0, 20, 60, 120):
        time.sleep(wait)
        resp = requests.post(API.format(m=model), params={"key": key}, json=payload, timeout=120)
        if resp.status_code not in (500, 502, 503, 504):
            break
    if resp.status_code == 429:
        raise RuntimeError("quota")
    resp.raise_for_status()
    txt = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(txt)


def judge(inp, out):
    key = os.environ["GEMINI_API_KEY"]
    data = rows(inp)
    done = {}
    if os.path.exists(out):
        done = {r["id"]: r for r in rows(out)}
        # v3: rows marked unreachable although the known evidence page gave text are judged again
        hits_ids = {r["id"] for r in data if r.get("hits")}
        done = {k: v for k, v in done.items() if not (v.get("verdict") == "unreachable" and k in hits_ids)}
    todo = []
    with open(out, "a", encoding="utf-8") as f:
        for r in data:
            if r["id"] in done:
                continue
            if r.get("status") == "no_site":
                f.write(json.dumps({"id": r["id"], "verdict": "no_site"}) + "\n"); continue
            if not r.get("pages") and not r.get("hits"):
                f.write(json.dumps({"id": r["id"], "verdict": "unreachable", "status": r.get("status")}) + "\n"); continue
            if not r.get("hits"):
                f.write(json.dumps({"id": r["id"], "verdict": "no_text", "pages": r.get("pages")}) + "\n"); continue
            todo.append(r)
        dead = set()
        t0 = time.time()
        for i in range(0, len(todo), 15):
            if time.time() - t0 > 100 * 60:
                print("time budget reached; rest continues next run", flush=True); break
            batch = todo[i:i + 15]
            res, used, res2 = None, None, None
            for m in MODELS:
                if m in dead:
                    continue
                try:
                    r1 = ask(m, key, batch)
                except RuntimeError:
                    dead.add(m); continue
                except Exception as e:  # noqa: BLE001
                    print("err", m, str(e)[:200], flush=True); continue
                if res is None:
                    res, used = r1, m
                else:
                    res2, used = r1, used + "+" + m
                    break
            if res is None or res2 is None:
                if len(dead) >= len(MODELS) - 1:
                    print("models out of quota; rest continues next run", flush=True); break
                continue
            second = {x.get("id"): x for x in res2}
            by = {x.get("id"): x for x in res}
            for r in batch:
                x = by.get(r["id"]) or {}
                q = x.get("quote") or ""
                texts = [norm(h["snippet"]) for h in r["hits"]]
                exact = bool(q) and any(norm(q) in t for t in texts)
                url = x.get("url") or ""
                if url not in [h["url"] for h in r["hits"]]:
                    url = next((h["url"] for h in r["hits"] if norm(q) and norm(q) in norm(h["snippet"])), r["hits"][0]["url"])
                y2 = second.get(r["id"]) or {}
                yes = (x.get("answer") == "yes" and x.get("evidence_type") in OK_TYPES and int(x.get("confidence") or 0) >= 4
                       and y2.get("answer") == "yes" and y2.get("evidence_type") in OK_TYPES and int(y2.get("confidence") or 0) >= 4
                       and exact and not REVIEW_URL.search(url))
                f.write(json.dumps({"id": r["id"], "verdict": "yes" if yes else "no", "quote": q if exact else "",
                                    "url": url, "evidence_type": x.get("evidence_type"), "confidence": x.get("confidence"),
                                    "cross_contamination": x.get("cross_contamination"), "scope": x.get("scope"),
                                    "model": used, "quote_exact": exact,
                                    "second": {k: y2.get(k) for k in ("answer", "evidence_type", "confidence")}}, ensure_ascii=False) + "\n")
            f.flush()
            print(f"judged {min(i+15, len(todo))}/{len(todo)} with {used}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "crawl":
        asyncio.run(crawl(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])))
    elif sys.argv[1] == "judge":
        judge(sys.argv[2], sys.argv[3])
