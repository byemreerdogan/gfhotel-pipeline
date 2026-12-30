"""Small WebP cover for every hotel. Input: jsonl {"s":slug,"u":first photo,"i":index}; output: tar of {slug}-{hash}.webp + status jsonl.

Polite rules of build_covers.py apply (own bot name, one request per host at a time, a refusal is final).
Only network trouble (timeout, TLS, http-only photo) is tried once more through the site's own /img proxy.
"""
import io, json, sys, tarfile, time, urllib.parse as U, zlib
from concurrent.futures import ThreadPoolExecutor
import build_covers as b

SITE = 'https://glutenfreehotelindex.com'


def one(r):
    h = b.img_hash(r['u'])
    raw, st = b.download_image_bytes(r['u'], SITE)
    if raw is None and (st in ('timeout', 'ssl_err', 'http_406') or st.startswith('req_err') or st.startswith('http_5')):
        raw, st2 = b.download_image_bytes(f"/img/{U.quote(r['s'])}/{r['i']}?v={h}", SITE, 0.05)
        st = st2 if raw else st
    if raw is None:
        return r['s'], h, st, None, ''
    try:
        data, w, ht, col, _, st = b.convert_to_webp(raw)
    except Exception as ex:
        return r['s'], h, 'conv_' + type(ex).__name__, None, ''
    return r['s'], h, st, data, col


def main(inp, out, shard, n):
    rows = [json.loads(x) for x in open(inp)]
    rows = [r for r in rows if zlib.crc32((U.urlparse(r['u']).hostname or '').encode()) % n == shard]
    t0, c = time.time(), {}
    with tarfile.open(out + '.tar', 'w') as tf, open(out + '.jsonl', 'w') as f, ThreadPoolExecutor(24) as ex:
        for i, (s, h, st, data, col) in enumerate(ex.map(one, rows)):
            if data:
                ti = tarfile.TarInfo(f'{s}-{h}.webp'); ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            c[st] = c.get(st, 0) + 1
            f.write(json.dumps({'s': s, 'h': h, 'st': st, 'c': col, 'b': len(data or b'')}) + '\n')
            if i % 200 == 0: print(i, len(rows), round(time.time() - t0), flush=True)
    print(json.dumps({'n': len(rows), 'status': c, 'sec': round(time.time() - t0)}))


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
