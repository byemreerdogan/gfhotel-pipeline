"""Arşivde olmayan bağımsız otel sitelerini robots.txt'ye uyarak canlı tara (bir parça).
Kullanım: python pipeline/live_shard.py SHARD NSHARDS MAXPAGES BUDGET_MIN CONCURRENCY
Girdi: out/live_todo.txt   Çıktı: out/livehits_SHARD.jsonl (her site bitince yazılır, süre dolunca durur)"""
import sys, json, time, asyncio, aiohttp
sys.path.insert(0, "pipeline")
import crawl_deep

shard, n, maxp, budget, conc = (int(x) for x in sys.argv[1:6])
t0 = time.time()
hosts = [h for h in open("out/live_todo.txt").read().split() if h][shard::n]
print(f"shard {shard}: {len(hosts)} sites", flush=True)

async def main():
    sem = asyncio.Semaphore(conc)
    async with aiohttp.ClientSession(headers={"User-Agent": crawl_deep.UA, "Accept-Language": "en;q=0.9,*;q=0.5"},
                                     connector=aiohttp.TCPConnector(limit=conc + 20, limit_per_host=3)) as s:
        async def safe(h):
            r = None
            # önce http://alan, açılmazsa https://www.alan ve http://www.alan dene (yasak 401/403'te tekrar denenmez)
            for u in ("http://" + h, "https://www." + h, "http://www." + h):
                try: r = await asyncio.wait_for(crawl_deep.site(s, u, maxp, sem), timeout=300)
                except Exception as e: r = dict(website=u, final_url=u, status=type(e).__name__, pages=0, hits=[])
                if r["pages"] > 0 or str(r["status"]) in ("401", "403"): break
            r["host"] = h
            return r
        done = ok = hit = 0
        with open(f"out/livehits_{shard}.jsonl", "a") as f:
            for i in range(0, len(hosts), 500):
                if time.time() - t0 > budget * 60:
                    print(f"time budget reached at {i}/{len(hosts)}", flush=True); break
                for c in asyncio.as_completed([safe(h) for h in hosts[i:i + 500]]):
                    r = await c; done += 1; ok += r["pages"] > 0
                    hit += any(not x["negated"] for x in r["hits"])
                    f.write(json.dumps(r, ensure_ascii=False) + "\n"); f.flush()
                el = time.time() - t0
                print(f"{done}/{len(hosts)} reachable={ok} with_kw={hit} {el:.0f}s ({done/max(el,1):.1f} sites/s)", flush=True)
    print(f"DONE sites={done} reachable={ok} {time.time()-t0:.0f}s", flush=True)

asyncio.run(main())
