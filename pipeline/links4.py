"""links4: her rezervasyon sitesine iki sorgu + bir kontrol sorgusu; karar burada verilmez, ham bulgu yazilir.

q1 = otel adi + tam adres, q2 = otel adi + sehir/ulke. Kontrol = yalnizca tur sozcugu ("Hotel", "B&B") + ayni adresler.
Kontrol da ayni kimligi donuyorsa servis oteli adindan degil yerinden secmistir: o kimlik kanit sayilmaz.
Cikti: {"id", "b":[q1,q2], "e":[q1,q2,k1,k2], "h":[...], "a":[...]}
  b: "gb/slug" veya "id:123"; e: Expedia no; h: "ho123" (Hotels.com no) veya "x123" (Expedia no); a: Agoda no.
"""
import json, re, sys, time, urllib.parse as U
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from enrich import S, rows  # noqa: E402

KIND = set('hotel guest house b&b apartments inn resort lodge hostel villa pension agriturismo camping hostal suites ristorante restaurant gasthof farm'.split())


def control_name(name):
    return ' '.join(w for w in name.split() if w.lower().strip('.,&') in KIND) or 'Hotel'


def location(prov, name, addr):
    url = f"https://www.stay22.com/allez/{prov}?hotelname={U.quote(name)}&address={U.quote(addr)}&aid=demo_affiliate_id"
    for i in range(6):
        try:
            r = S.get(url, allow_redirects=False, timeout=20)
        except Exception:
            time.sleep(2); continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(5 * (i + 1)); continue
        return U.unquote(U.unquote(r.headers.get('location') or ''))
    raise RuntimeError('no answer')


def parse(prov, u):
    if prov == 'booking':
        m = re.search(r'booking\.com/hotel/([a-z]{2}/[^.?/]+)', u)
        if m: return m.group(1)
        m = re.search(r'dest_id=(-?\d+)&dest_type=hotel', u)
        return 'id:' + m.group(1) if m else None
    if prov == 'agoda':
        m = re.search(r'[?&]hid=(\d+)', u)
        return m.group(1) if m else None
    if prov == 'expedia':
        m = re.search(r'selected=(\d+)', u) or re.search(r'\bh(\d+)\.Hotel-Information', u)
        return m.group(1) if m else None
    m = re.search(r'hotels\.com/ho(\d+)', u)
    if m: return 'ho' + m.group(1)
    m = re.search(r'selected=(\d+)', u)
    return 'x' + m.group(1) if m else None


def one(r):
    try:
        ct = ', '.join(x for x in [r.get('city'), r.get('country')] if x)
        full = ', '.join(x for x in [r.get('address'), ct] if x)
        out, kn = {'id': r['id']}, control_name(r['name'])
        for key, prov in (('b', 'booking'), ('e', 'expedia'), ('h', 'hotelscom'), ('a', 'agoda')):
            v = [parse(prov, location(prov, r['name'], full)), parse(prov, location(prov, r['name'], ct))]
            if key != 'b' and any(v):
                v += [parse(prov, location(prov, kn, full)), parse(prov, location(prov, kn, ct))]
            if any(v): out[key] = v
        return out
    except Exception as ex:
        return {'id': r['id'], 'err': str(ex)[:80]}


def main(inp, outp, shard, nshards):
    todo = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    t0 = time.time()
    with open(outp, 'w') as f, ThreadPoolExecutor(3) as ex:
        for i, res in enumerate(ex.map(one, todo)):
            f.write(json.dumps(res) + '\n')
            if i % 50 == 0: print(i, len(todo), round(time.time() - t0), flush=True)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
