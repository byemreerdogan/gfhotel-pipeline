"""links3: rezervasyon sitesinde otelin KENDI sayfasini bulma (ikinci tur, daha dikkatli).

Girdi: id, name, city, country, address, website satirlari (jsonl.gz).
Stay22 allez yonlendirmesini cozer; yalnizca otelin kendi sayfasina giden ve ADI DOGRULANAN
saglayicilari tutar:
  - Booking: /hotel/<cc>/<slug>.html, slug otel adiyla eslesmeli (same_hotel)
  - Expedia: ...-<ad>.h123.Hotel-Information, URL'deki ad eslesmeli
  - Hotels.com: /ho123/<ad>/, URL'deki ad eslesmeli
  - Agoda: hid yalnizca baska bir saglayicida ayni otel dogrulandiysa tutulur (Agoda URL'sinde ad yok)
Arama sayfasi hicbir zaman tutulmaz. 429'da resolve() bekleyip tekrar dener; es zamanlilik dusuk.
"""
import json, re, sys, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from enrich import resolve, same_hotel, rows  # noqa: E402


def clean_name(n):
    n2 = re.split(r'\s+[-–|]\s+|\s*\(|,', n)[0].strip()
    return n2 if len(n2) >= 4 and n2 != n else ''


def variants(r):
    name, city, country = r['name'], r.get('city') or '', r.get('country') or ''
    full = ', '.join(x for x in [r.get('address'), city, country] if x)
    cc = ', '.join(x for x in [city, country] if x)
    q = urllib.parse.quote
    v = [(name, full), (name, cc), (name, country)]
    cn = clean_name(name)
    if cn: v += [(cn, cc)]
    seen, out = set(), []
    for a, b in v:
        k = f"hotelname={q(a)}&address={q(b)}"
        if b and k not in seen: seen.add(k); out.append(k)
    return out


def slug_ok(r, slug):
    return same_hotel(r['name'], slug.replace('-', ' '), r.get('city') or '', r.get('country') or '', r.get('website'))


def links3_for(r):
    try:
        out = {'id': r['id']}
        V = variants(r)
        for v in V:
            b = resolve('https://www.stay22.com/allez/booking?' + v + '&aid=demo_affiliate_id')
            m = re.search(r'booking\.com/hotel/([a-z]{2})/([^./?]+)\.', b)
            if m and slug_ok(r, re.sub(r'\d+$', '', m.group(2))):
                out['b'] = f'https://www.booking.com/hotel/{m.group(1)}/{m.group(2)}.html'; break
        for v in V[:3]:
            u = urllib.parse.unquote(resolve('https://www.stay22.com/allez/expedia?' + v + '&aid=demo_affiliate_id'))
            m = re.search(r'expedia\.[a-z.]+/(?:[^?]*/)?([^/?]*?)\.?(h\d+)\.Hotel-Information', u)
            if m and m.group(1) and slug_ok(r, re.sub(r'^[A-Za-z-]*?Hotels-', '', m.group(1))):
                out['e'] = m.group(2); break
        for v in V[:3]:
            u = urllib.parse.unquote(resolve('https://www.stay22.com/allez/hotelscom?' + v + '&aid=demo_affiliate_id'))
            m = re.search(r'hotels\.com/(ho\d+)/([^/?]+)', u)
            if m and slug_ok(r, m.group(2)):
                out['h'] = m.group(1); break
        if out.get('b') or out.get('e') or out.get('h'):
            u = resolve('https://www.stay22.com/allez/agoda?' + V[0] + '&aid=demo_affiliate_id')
            m = re.search(r'[?&]hid=(\d+)', urllib.parse.unquote(u))
            if m: out['a'] = m.group(1)
        return out
    except Exception as ex:
        return {'id': r['id'], 'err': str(ex)[:80]}


def main(inp, outp, shard, nshards):
    todo = [r for i, r in enumerate(rows(inp)) if i % nshards == shard]
    t0 = time.time()
    with open(outp, 'w') as f, ThreadPoolExecutor(3) as ex:
        for i, res in enumerate(ex.map(links3_for, todo)):
            f.write(json.dumps(res) + '\n')
            if i % 50 == 0: print(i, len(todo), round(time.time() - t0), flush=True)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
