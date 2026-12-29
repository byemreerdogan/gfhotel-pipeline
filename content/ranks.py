"""Popularity of whole sites from open lists: CrUX (Chrome), Tranco, Common Crawl web graph. usage: ranks.py in.json out.jsonl"""
import csv, gzip, io, json, subprocess, sys, zipfile, requests, tldextract
from common import *
inp = json.load(open(sys.argv[1]))
hosts = sorted(set(inp['domains']) | {host(s['URL']) for s in inp['sources']})
reg = {h: tldextract.extract(h).top_domain_under_public_suffix or h for h in hosts}
R = {h: {'dom': h, 'reg': reg[h]} for h in hosts}
def put(url, rank, key):
    h = host(url)
    if h in R: R[h][key] = min(int(rank), R[h].get(key, 10**9))
def step(n, f):
    try: f(); print(n, 'ok', sum(any(k.startswith(n) for k in v) for v in R.values()), flush=True)
    except Exception as x: print(n, 'ERR', repr(x)[:300], flush=True)
def crux():
    b = gzip.decompress(requests.get('https://raw.githubusercontent.com/zakird/crux-top-lists/main/data/global/current.csv.gz', headers=H, timeout=300).content).decode()
    for l in b.splitlines()[1:]:
        o, r = l.rsplit(',', 1); put(o, r, 'crux')
def crux_country():
    t = requests.get('https://api.github.com/repos/zakird/crux-top-lists/git/trees/main?recursive=1', headers=H, timeout=60).json()['tree']
    last = {}
    for x in t:
        p = x['path'].split('/')
        if x['path'].startswith('data/country/') and x['path'].endswith('.csv.gz') and len(p) == 4: last[p[2]] = max(last.get(p[2], ''), x['path'])
    print('country lists', len(last), list(last.items())[:3])
    for cc, p in last.items():
        if cc.lower() not in {'us','gb','de','fr','it','es','ca','au','nl','pl','pt','se','tr','ie','ch','at','be','br','ar','jp','nz','no','fi','dk'}: continue
        r = requests.get('https://raw.githubusercontent.com/zakird/crux-top-lists/main/' + p, headers=H, timeout=300)
        for l in gzip.decompress(r.content).decode().splitlines()[1:]:
            c = l.rsplit(',', 1); h = host(c[0])
            if h in R and c[-1].isdigit(): R[h].setdefault('cruxcc', {})[cc] = int(c[-1])
def crux17():
    open('/tmp/a.7z', 'wb').write(requests.get('https://raw.githubusercontent.com/lkarlslund/topdomains/main/crux-2023-12-top17m.7z', headers=H, timeout=600).content)
    p = subprocess.Popen(['7z', 'x', '-so', '/tmp/a.7z'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    for l in p.stdout:
        o, _, r = l.strip().rpartition(',')
        if r.isdigit(): put(o, r, 'old_crux17')
def tranco():
    j = requests.get('https://tranco-list.eu/api/lists/date/latest', headers=H, timeout=60).json()
    for size in ('full', '1000000'):
        r = requests.get(f"https://tranco-list.eu/download/{j['list_id']}/{size}", headers=H, timeout=600)
        if r.status_code == 200 and len(r.content) > 5e6: break
    by = {}
    for h, d in reg.items(): by.setdefault(d, []).append(h)
    for l in r.text.splitlines():
        a, _, d = l.partition(',')
        for h in by.get(d.strip(), ()): R[h]['tranco'] = int(a)
    print('tranco', size, len(r.content))
def cc():
    g = requests.get('https://index.commoncrawl.org/graphinfo.json', headers=H, timeout=60).json()[0]['id']
    u = f'https://data.commoncrawl.org/projects/hyperlinkgraph/{g}/domain/{g}-domain-ranks.txt.gz'
    rev = {}
    for h, d in reg.items(): rev.setdefault('.'.join(reversed(d.split('.'))), []).append(h)
    p = subprocess.Popen(f"curl -sfL -A '{UA}' {u} | gzip -dc", shell=True, stdout=subprocess.PIPE, text=True)
    for l in p.stdout:
        c = l.rstrip('\n').split('\t')
        for h in rev.get(c[4] if len(c) > 4 else '', ()): R[h]['cc_hc'] = int(c[0]); R[h]['cc_pr'] = int(c[2])
for n, f in (('crux', crux), ('cruxcc', crux_country), ('old_crux17', crux17), ('tranco', tranco), ('cc_hc', cc)): step(n, f)
dump(R.values(), sys.argv[2])
