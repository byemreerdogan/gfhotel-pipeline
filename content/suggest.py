"""Google autocomplete: which gluten-free travel searches does Google itself complete, per language? One request a second, stops when refused.
usage: suggest.py in.json out.jsonl shard n"""
import json, sys, time, requests
from common import *
inp = json.load(open(sys.argv[1])); SH, N = int(sys.argv[3]), int(sys.argv[4])
Q = [q for i, q in enumerate(inp['queries']) if i % N == SH]; rows = []; bad = 0; T0 = time.time()
for q in Q:
    if bad >= 6 or time.time() - T0 > 100 * 60: print('stopped', bad, len(rows)); break
    try:
        r = requests.get('https://suggestqueries.google.com/complete/search', params={'client': 'chrome', 'hl': q['hl'], 'gl': q['gl'], 'q': q['q']}, headers=H, timeout=20)
        if r.status_code != 200: bad += 1; time.sleep(20 * bad); continue
        bad = 0; j = json.loads(r.content.decode(r.encoding or 'utf-8', 'replace'))
        ty = j[4].get('google:suggesttype', []); rel = j[4].get('google:suggestrelevance', [])
        rows.append({**q, 's': [[s, rel[i] if i < len(rel) else None] for i, s in enumerate(j[1]) if (ty[i] if i < len(ty) else 'QUERY') == 'QUERY'], 'vr': j[4].get('google:verbatimrelevance')})
    except Exception as x: bad += 1; print(repr(x)[:150], flush=True); time.sleep(10)
    time.sleep(1.0)
dump(rows, sys.argv[2])
