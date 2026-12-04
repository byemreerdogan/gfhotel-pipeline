"""Zincir otelin kendi sayfasını tanıyan anahtar: web adresi yolundaki, o zincir sitesinde yalnızca bu otele ait son benzersiz parça."""
import re, collections
from urllib.parse import urlparse, unquote
GENERIC = {"hotels", "hotel", "overview", "index.html", "default.aspx", "reservation", "booking", "home", "en-us", "en-gb", "hoteldetail"}
def segments(website):
    w = str(website or "").strip()
    path = unquote(urlparse(w if w.startswith("http") else "http://" + w).path).lower()
    out = []
    for x in reversed(path.split("/")):           # son parçadan başla (otel kodu/adı genelde sondadır)
        if len(x) >= 4 and x not in GENERIC and x not in out: out.append(x)
    return out
def chain_keys(pairs):
    """pairs: [(host, hotel_id, website)] -> {hotel_id: key or None}"""
    segs = {hid: (h, segments(w)) for h, hid, w in pairs}
    cnt = collections.Counter((h, s) for h, ss in segs.values() for s in ss)
    return {hid: next((s for s in ss if cnt[(h, s)] == 1), None) for hid, (h, ss) in segs.items()}
