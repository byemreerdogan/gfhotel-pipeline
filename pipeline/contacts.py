"""Otel iletişim bilgisi çıkarıcı (e-posta), otelin KENDİ resmi sitesinden.

Kullanım:
  python pipeline/contacts.py crawl  GIRDI CIKTI.jsonl [--shard i --shards n] [--max-pages 6] [--no-mx]
  python pipeline/contacts.py merge  CIKTI_KLASORU   SONUC_KLASORU

GIRDI: JSON dizi, {"hotels": [...]} ya da JSONL. Her kayıtta en az: id, name, website.
       İsteğe bağlı: city, country_code, country, evidence_url, badge.

Kurallar (proje kuralları):
  - robots.txt'ye uyulur (ana sayfa dahil). Bot engeli (403/429/503, captcha) AŞILMAZ, sadece kaydedilir.
  - Tarayıcı kendini açıkça tanıtır. Aynı hosta en fazla 2 eşzamanlı istek.
  - Rezervasyon platformu / sosyal medya adresleri taranmaz.
  - E-posta sadece görünür metin, mailto:, JSON-LD "email" ve Cloudflare e-posta korumasından alınır
    (script içindeki rastgele adresler alınmaz -> sentry/wix vb. çöp yok).
  - Her alan adı için MX (yoksa A) kaydı kontrol edilir; geçmeyen adres "gönderilebilir" sayılmaz.
"""
import argparse, asyncio, csv, glob, hashlib, html as htmlmod, json, os, re, sys, time
from collections import Counter, defaultdict
from urllib.parse import urljoin, urlparse, unquote
from urllib.robotparser import RobotFileParser

UA = "GFHotelIndexBot/1.0 (+https://glutenfreehotelindex.com; hotel contact lookup for coeliac guest survey)"
SITE_DEADLINE = 75          # sn, bir otel için toplam süre
REQ_TIMEOUT = 20
MAX_BYTES = 2_500_000

# ---------------------------------------------------------------- alan adı yardımcıları
_tld = None
def regdom(host_or_url):
    """Kayıtlı alan adı (ör. www.hotel-roma.co.uk -> hotel-roma.co.uk). Ağ kullanmaz."""
    global _tld
    if _tld is None:
        import tldextract
        _tld = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)
    h = host_or_url
    if "://" in h: h = urlparse(h).hostname or ""
    h = h.lower().strip(".")
    e = _tld(h)
    return f"{e.domain}.{e.suffix}" if e.suffix else e.domain

PLATFORM = {
    "booking.com", "expedia.com", "hotels.com", "agoda.com", "airbnb.com", "tripadvisor.com", "trivago.com",
    "kayak.com", "trip.com", "hostelworld.com", "vrbo.com", "facebook.com", "instagram.com", "twitter.com",
    "x.com", "linkedin.com", "youtube.com", "tiktok.com", "google.com", "goo.gl", "g.page", "wa.me",
    "whatsapp.com", "linktr.ee", "yelp.com", "foursquare.com", "wikipedia.org", "halalbooking.com",
    "hrs.com", "ostrovok.ru", "despegar.com", "makemytrip.com", "goibibo.com", "traveloka.com",
    "ctrip.com", "booking.cn", "lastminute.com", "edreams.com", "orbitz.com", "priceline.com",
    "travelocity.com", "hotelscombined.com", "momondo.com", "skyscanner.net", "holidaycheck.de",
    "weekendesk.com", "secretescapes.com", "mrandmrssmith.com", "tablethotels.com", "splendia.com",
    "fewo-direkt.de", "homeaway.com", "abritel.fr", "casamundo.de", "e-domizil.de", "atraveo.de",
}
FREEMAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "yahoo.it", "yahoo.es", "yahoo.de",
    "ymail.com", "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.it", "hotmail.es", "hotmail.de",
    "outlook.com", "outlook.fr", "outlook.it", "outlook.es", "outlook.de", "live.com", "live.co.uk", "live.fr",
    "live.it", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "gmx.de", "gmx.net", "gmx.at",
    "gmx.ch", "web.de", "t-online.de", "freenet.de", "libero.it", "virgilio.it", "alice.it", "tiscali.it",
    "tin.it", "pec.it", "legalmail.it", "orange.fr", "wanadoo.fr", "free.fr", "laposte.net", "sfr.fr",
    "yandex.ru", "yandex.com", "mail.ru", "bk.ru", "list.ru", "inbox.ru", "rambler.ru", "seznam.cz",
    "wp.pl", "o2.pl", "onet.pl", "interia.pl", "telenet.be", "skynet.be", "bluewin.ch", "sapo.pt",
    "terra.com.br", "uol.com.br", "bol.com.br", "qq.com", "163.com", "126.com", "naver.com", "hanmail.net",
    "proton.me", "protonmail.com", "zoho.com", "btinternet.com", "sky.com", "virginmedia.com", "talktalk.net",
    "bigpond.com", "optusnet.com.au", "shaw.ca", "rogers.com", "sympatico.ca", "comcast.net", "att.net",
    "verizon.net", "cox.net", "earthlink.net", "otenet.gr", "forthnet.gr", "abv.bg", "ukr.net", "rediffmail.com",
}
BAD_DOMAIN = re.compile(
    r"(^|\.)(example\.(com|org|net)|domain\.(com|tld)|yourdomain|mydomain|yoursite|mysite|website\.com|"
    r"company\.com|email\.com|test\.com|sample\.|sentry\.|sentry-next|wixpress\.com|wix\.com|"
    r"godaddy\.com|w3\.org|schema\.org|placeholder|localhost|invalid|change\.me|xxx\.|"
    r"sentry\.io|ingest\.|cloudflare\.com|amazonaws\.com|googleusercontent\.com|squarespace\.com|"
    r"wordpress\.(com|org)|jimdo\.com|webflow\.io|shopify\.com|duda\.co)$", re.I)
FILE_TLD = re.compile(r"\.(png|jpe?g|gif|webp|svg|bmp|ico|css|js|php|html?|pdf|mp4|woff2?)$", re.I)
NOREPLY = re.compile(r"(no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounce)", re.I)
HASHY = re.compile(r"^[0-9a-f]{16,}$", re.I)

ROLE_RANK = [  # (desen, puan)  yüksek = daha iyi alıcı
    (r"^(reserv|reser|booking|bookings|prenot|reserva|buchung|rezerv|book)", 9),
    (r"^(info|information|informa|hello|hallo|hola|ciao|bonjour|contact|kontakt|contatt|contacto|mail|email|office)", 8),
    (r"^(reception|recepcion|ricevim|rezeption|frontdesk|front\.?office|front|desk|hotel|stay|guest|concierge|welcome)", 8),
    (r"^(fb|food|restaurant|ristorante|kitchen|chef|cucina|dining|breakfast)", 7),
    (r"^(manager|gm|director|direzione|direccion|owner)([._-]|$)", 6),
    (r"^(sales|vendite|ventas|verkauf|events?|eventi|mice|groups?|wedding|meeting)", 4),
    (r"^(marketing|press|presse|stampa|media|social|pr([._-]|$))", 2),
    (r"^(job|jobs|career|careers|hr|lavora|empleo|bewerbung|recruit|cv)", 1),
    (r"^(privacy|gdpr|dpo|datenschutz|rgpd|legal|abuse|webmaster|web|admin|support|billing|invoice|"
     r"fattur|factur|rechnung|accounting|amministrazione|contabilidad|pec([._-]|$))", 0),
]
ROLE_RE = [(re.compile(p, re.I), s) for p, s in ROLE_RANK]
def role_score(local):
    for r, s in ROLE_RE:
        if r.search(local): return s
    return 5  # kişisel/isimli adres

# ---------------------------------------------------------------- e-posta çıkarma
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])([A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,24})(?![A-Za-z0-9\-])")
DEOBF_AT = re.compile(r"\s*[\[\(\{<]\s*(?:at|@|arroba|chiocciola|klammeraffe|ät)\s*[\]\)\}>]\s*", re.I)
DEOBF_DOT = re.compile(r"\s*[\[\(\{<]\s*(?:dot|punto|point|punkt|ponto|nokta)\s*[\]\)\}>]\s*", re.I)

def cf_decode(hexstr):
    """Cloudflare 'email protection' (data-cfemail) çözümü."""
    try:
        k = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ k) for i in range(2, len(hexstr), 2))
    except Exception:
        return ""

def clean_email(e):
    e = unquote(e).strip().strip(".,;:!?)('\"<>[]{}").lower()
    e = e.replace("mailto:", "")
    if e.count("@") != 1: return None
    local, dom = e.split("@")
    dom = dom.strip(".")
    if not local or not dom or len(local) > 64 or len(e) > 254: return None
    if ".." in e or local.startswith(".") or local.endswith("."): return None
    if FILE_TLD.search(dom) or BAD_DOMAIN.search(dom) or NOREPLY.search(local) or HASHY.match(local): return None
    if re.search(r"\d+x\d*$|^\d+$", local) and FILE_TLD.search(e): return None
    if not re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,24}", dom): return None
    return f"{local}@{dom}"

def extract_emails(html_text):
    """Döndürür: [(email, yontem)]. Script/style içindeki adresler alınmaz."""
    from selectolax.lexbor import LexborHTMLParser as HP
    out = []
    t = HP(html_text)
    # 1) Cloudflare korumalı
    for n in t.css("[data-cfemail]"):
        d = cf_decode(n.attributes.get("data-cfemail") or "")
        if d: out.append((d, "cfemail"))
    for n in t.css("a[href*='email-protection#']"):
        h = n.attributes.get("href") or ""
        d = cf_decode(h.split("#", 1)[-1])
        if d: out.append((d, "cfemail"))
    # 2) mailto
    for n in t.css("a[href]"):
        h = (n.attributes.get("href") or "").strip()
        if h.lower().startswith("mailto:"):
            addr = unquote(h[7:].split("?")[0])
            for a in re.split(r"[,;]", addr):
                out.append((htmlmod.unescape(a), "mailto"))
    # 3) JSON-LD
    for n in t.css('script[type="application/ld+json"]'):
        raw = n.text() or ""
        for m in re.finditer(r'"email"\s*:\s*"([^"]+)"', raw):
            out.append((m.group(1).replace("mailto:", ""), "jsonld"))
    # 4) görünür metin (+ basit karartma çözümü)
    for n in t.css("script,style,noscript,template,svg"): n.decompose()
    body = t.body or t.root
    text = body.text(separator=" ") if body else ""
    text = DEOBF_DOT.sub(".", DEOBF_AT.sub("@", text))
    for m in EMAIL_RE.finditer(text):
        out.append((m.group(1), "text"))
    res, seen = [], set()
    for e, how in out:
        c = clean_email(e)
        if c and c not in seen:
            seen.add(c); res.append((c, how))
    return res

# ---------------------------------------------------------------- sayfa seçimi
CONTACT = re.compile(
    r"(contact|kontakt|contatt|contacto|contato|contactez|nous-joindre|reach-us|find-us|get-in-touch|"
    r"enquir|inquir|iletisim|iletişim|kontakty|контакт|επικοινων|联系|お問い合わせ|yhteys|kontakta|contactar|"
    r"impressum|imprint|legal-notice|legal|mentions-legales|aviso-legal|note-legali|colophon|"
    r"about|chi-siamo|quienes-somos|ueber-uns|uber-uns|über-uns|a-propos|qui-sommes|location|how-to-get|dove-siamo)", re.I)
CONTACT_PRI = re.compile(r"(contact|kontakt|contatt|contacto|contato|contactez|iletisim|kontakty|контакт|reach|enquir|inquir)", re.I)
LEGAL_PRI = re.compile(r"(impressum|imprint|legal|mentions|aviso|note-legali|colophon)", re.I)
GUESS = ["/contact", "/contact-us", "/kontakt", "/contatti", "/contacto", "/impressum"]
SKIP = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|zip|mp4|css|js|ico|xml)(\?|$)", re.I)

def page_rank(url, text):
    s = f"{url} {text}"
    if CONTACT_PRI.search(s): return 0
    if LEGAL_PRI.search(s): return 1
    return 2

def candidate_links(html_text, base, site_reg):
    from selectolax.lexbor import LexborHTMLParser as HP
    t = HP(html_text)
    found = {}
    for a in t.css("a[href]"):
        h = (a.attributes.get("href") or "").strip()
        if not h or h.startswith(("mailto:", "tel:", "javascript:", "#")): continue
        u = urljoin(base, h).split("#")[0]
        p = urlparse(u)
        if p.scheme not in ("http", "https") or SKIP.search(u): continue
        if regdom(p.hostname or "") != site_reg: continue
        label = (a.text() or "")[:80]
        if CONTACT.search(unquote(u)) or CONTACT.search(label):
            r = page_rank(unquote(u), label)
            found[u] = min(found.get(u, 9), r)
    return sorted(found, key=lambda u: found[u])

# ---------------------------------------------------------------- ağ
class Net:
    def __init__(self, session):
        self.s = session
        self.host_sem = defaultdict(lambda: asyncio.Semaphore(2))

    async def get(self, url, want_html=True):
        """(metin|None, son_url, durum)  durum: 200 / http kodu / hata adı"""
        import aiohttp
        host = urlparse(url).hostname or ""
        async with self.host_sem[host]:
            for attempt in range(2):
                try:
                    async with self.s.get(url, timeout=aiohttp.ClientTimeout(total=REQ_TIMEOUT),
                                          ssl=False, allow_redirects=True, max_redirects=6) as r:
                        st = r.status
                        if st != 200:
                            if st in (500, 502, 504) and attempt == 0:
                                await asyncio.sleep(2); continue
                            return None, str(r.url), st
                        ct = r.headers.get("content-type", "")
                        if want_html and ct and "html" not in ct and "xml" not in ct and "text" not in ct:
                            return None, str(r.url), "not_html"
                        b = await r.content.read(MAX_BYTES)
                        enc = r.charset or "utf-8"
                        try: txt = b.decode(enc, "replace")
                        except LookupError: txt = b.decode("utf-8", "replace")
                        return txt, str(r.url), 200
                except asyncio.TimeoutError:
                    if attempt == 0: continue
                    return None, url, "timeout"
                except Exception as e:
                    if attempt == 0 and type(e).__name__ in ("ServerDisconnectedError", "ClientOSError"):
                        await asyncio.sleep(1); continue
                    return None, url, type(e).__name__
        return None, url, "failed"

BLOCK_MARK = re.compile(r"(cf-challenge|challenge-platform|captcha|access denied|attention required|"
                        r"just a moment\.\.\.|are you a robot|px-captcha|incapsula|datadome)", re.I)

# ---------------------------------------------------------------- MX kontrolü
class MX:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.cache = {}
        self.lock = defaultdict(asyncio.Lock)
        if enabled:
            import dns.asyncresolver
            self.r = dns.asyncresolver.Resolver()
            self.r.lifetime = 8; self.r.timeout = 4

    async def check(self, dom):
        if not self.enabled: return "skipped"
        if dom in self.cache: return self.cache[dom]
        async with self.lock[dom]:
            if dom in self.cache: return self.cache[dom]
            import dns.resolver, dns.exception
            res = "error"
            for _ in range(2):
                try:
                    ans = await self.r.resolve(dom, "MX")
                    hosts = [str(a.exchange).rstrip(".") for a in ans]
                    res = "mx" if any(h and h != "." for h in hosts) else "null_mx"
                    break
                except dns.resolver.NXDOMAIN:
                    res = "nxdomain"; break
                except dns.resolver.NoAnswer:
                    try:
                        await self.r.resolve(dom, "A"); res = "a_only"
                    except Exception:
                        res = "no_mx"
                    break
                except (dns.exception.Timeout, dns.resolver.NoNameservers):
                    res = "dns_error"
                except Exception:
                    res = "dns_error"
            self.cache[dom] = res
            return res

# ---------------------------------------------------------------- otel başına iş
def norm_url(u):
    u = (u or "").strip()
    if not u: return ""
    if not re.match(r"^https?://", u, re.I): u = "http://" + u
    p = urlparse(u)
    if not p.hostname or "." not in p.hostname: return ""
    return u

async def robots_for(net, root, cache):
    if root in cache: return cache[root]
    txt, _, st = await net.get(root + "/robots.txt", want_html=False)
    rp = RobotFileParser()
    if st == 200 and txt:
        rp.parse(txt.splitlines())
        mode = "ok"
    elif st in (401, 403):
        rp.parse(["User-agent: *", "Disallow: /"])   # RFC 9309: erişim yoksa tamamı yasak say
        mode = "forbidden"
    else:
        rp.parse([])  # 404 vb.: kısıt yok
        mode = "none"
    cache[root] = (rp, mode)
    return cache[root]

async def do_hotel(net, mx, h, chains, max_pages, robots_cache):
    rec = {k: h.get(k) for k in ("id", "name", "city", "country_code", "country", "badge")}
    web = norm_url(h.get("website"))
    rec.update(website=h.get("website") or "", evidence_url=h.get("evidence_url") or "", final_url="",
               status="", http="", pages_read=0, emails=[], email="", email_confidence="", email_source="",
               email_method="", mx="", chain_domain=False, checked_at=time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
    if not web:
        rec["status"] = "no_website"; return rec
    sreg = regdom(web)
    if sreg in PLATFORM:
        rec["status"] = "platform_url"; return rec
    is_chain = sreg in chains
    rec["chain_domain"] = is_chain

    p = urlparse(web)
    root = f"{p.scheme}://{p.netloc}"
    rp, rmode = await robots_for(net, root, robots_cache)
    if not rp.can_fetch(UA, web):
        rec["status"] = "blocked" if rmode == "forbidden" else "robots_disallow"; return rec

    html, final, st = await net.get(web)
    rec["http"] = st; rec["final_url"] = final
    if not html:
        rec["status"] = "blocked" if st in (401, 403, 429, 503) else "unreachable"
        return rec
    if BLOCK_MARK.search(html[:20000]) and len(html) < 60000:
        rec["status"] = "blocked"; return rec
    # yönlendirme başka alan adına gittiyse: o alan adının robots'u
    fp = urlparse(final)
    froot = f"{fp.scheme}://{fp.netloc}"
    freg = regdom(final)
    if freg in PLATFORM:
        rec["status"] = "platform_url"; return rec
    if froot != root:
        rp, rmode = await robots_for(net, froot, robots_cache)
        if not rp.can_fetch(UA, final):
            rec["status"] = "robots_disallow"; return rec

    found = defaultdict(lambda: {"methods": set(), "pages": set(), "contact_page": False})
    def add(emails, url, is_contact):
        for e, how in emails:
            f = found[e]; f["methods"].add(how); f["pages"].add(url)
            f["contact_page"] |= is_contact
    pages = 1
    add(extract_emails(html), final, False)

    queue = []
    ev = norm_url(h.get("evidence_url"))
    if is_chain:
        # Zincir alan adı: sadece otelin kendi sayfası + kanıt sayfası (genel merkez iletişim sayfası alınmaz)
        if ev and regdom(ev) == freg and ev != final: queue.append((ev, False))
    else:
        links = candidate_links(html, final, freg)
        queue += [(u, page_rank(unquote(u), "") <= 1) for u in links[:6]]
        if not any(c for _, c in queue):
            queue += [(froot + g, True) for g in GUESS[:3]]
        if ev and regdom(ev) == freg: queue.append((ev, False))

    seen = {final, web}
    for u, is_contact in queue:
        if pages >= max_pages: break
        if u in seen: continue
        seen.add(u)
        # erken bitiş: iletişim sayfasında site alan adlı adres bulunduysa yeterli
        if any(e.split("@")[1].endswith(freg) and f["contact_page"] for e, f in found.items()): break
        if not rp.can_fetch(UA, u): continue
        h2, f2, st2 = await net.get(u)
        if not h2: continue
        if regdom(f2) != freg: continue
        pages += 1
        add(extract_emails(h2), f2, is_contact or bool(CONTACT_PRI.search(unquote(f2))))
    rec["pages_read"] = pages

    # puanlama
    cands = []
    for e, f in found.items():
        local, dom = e.split("@")
        dreg = regdom(dom)
        if dreg == freg or dreg == sreg: conf = "high"
        elif dom in FREEMAIL or dreg in FREEMAIL: conf = "medium"
        else: conf = "low"   # başka alan adı: web ajansı / işletme şirketi / rezervasyon motoru olabilir
        m = await mx.check(dom)
        mx_ok = m in ("mx", "a_only", "skipped")
        score = ({"high": 300, "medium": 200, "low": 100}[conf] + role_score(local) * 10
                 + (5 if f["contact_page"] else 0) + (3 if "mailto" in f["methods"] or "cfemail" in f["methods"] else 0)
                 + min(len(f["pages"]), 3))
        cands.append(dict(email=e, confidence=conf, mx=m, mx_ok=mx_ok, role=role_score(local),
                          methods=sorted(f["methods"]), source=sorted(f["pages"])[0], score=score))
    cands.sort(key=lambda c: (-c["mx_ok"], -c["score"], c["email"]))
    rec["emails"] = [{k: c[k] for k in ("email", "confidence", "mx", "role", "methods", "source")} for c in cands[:8]]
    best = next((c for c in cands if c["mx_ok"] and c["role"] > 0 and c["confidence"] in ("high", "medium")), None)
    if best:
        rec.update(email=best["email"], email_confidence=best["confidence"], email_source=best["source"],
                   email_method="+".join(best["methods"]), mx=best["mx"], status="ok")
    elif not cands:
        rec["status"] = "no_email"
    elif any(c["confidence"] == "low" for c in cands):
        rec["status"] = "only_other_domain_email"   # elle bakılacak (ajans/işletme şirketi olabilir)
    else:
        rec["status"] = "no_valid_email"
    return rec

# ---------------------------------------------------------------- giriş/çıkış
def load_hotels(path):
    raw = open(path, encoding="utf-8").read().lstrip("﻿")
    s = raw.lstrip()
    if s.startswith("["): data = json.loads(s)
    elif s.startswith("{") and "\n{" not in s.strip():
        obj = json.loads(s)
        data = next((v for v in obj.values() if isinstance(v, list)), [])
    else:
        data = [json.loads(l) for l in raw.splitlines() if l.strip()]
    out = []
    for i, h in enumerate(data):
        if not isinstance(h, dict): continue
        h = dict(h)
        h["id"] = str(h.get("id") or h.get("uid") or h.get("slug") or i)
        out.append(h)
    ids = Counter(h["id"] for h in out)
    dup = [k for k, v in ids.items() if v > 1]
    if dup: sys.exit(f"HATA: girdide tekrar eden id var ({len(dup)} adet, ör. {dup[:3]}) — durduruldu.")
    return out

def shard_of(hid, n):
    return int(hashlib.sha1(hid.encode()).hexdigest(), 16) % n

def chain_domains(hotels, threshold=4):
    c = Counter()
    for h in hotels:
        u = norm_url(h.get("website"))
        if u: c[regdom(u)] += 1
    return {d for d, n in c.items() if n >= threshold and d not in PLATFORM}

async def crawl(args):
    import aiohttp
    hotels = load_hotels(args.input)
    chains = chain_domains(hotels)              # zincir tespiti TÜM girdi üzerinden (parçadan bağımsız)
    todo = [h for h in hotels if shard_of(h["id"], args.shards) == args.shard]
    done = set()
    if os.path.exists(args.output):             # kaldığı yerden devam
        for l in open(args.output, encoding="utf-8"):
            try: done.add(json.loads(l)["id"])
            except Exception: pass
    todo = [h for h in todo if h["id"] not in done]
    print(f"girdi={len(hotels)} parça={args.shard}/{args.shards} yapılacak={len(todo)} (önceden biten {len(done)}) "
          f"zincir_alan_adı={len(chains)}", flush=True)
    mx = MX(enabled=not args.no_mx)
    robots_cache = {}
    conn = aiohttp.TCPConnector(limit=120, limit_per_host=2, ttl_dns_cache=600)
    headers = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
               "Accept-Language": "en;q=0.9,*;q=0.5"}
    sem = asyncio.Semaphore(args.concurrency)
    stats = Counter()
    async with aiohttp.ClientSession(headers=headers, connector=conn) as s:
        net = Net(s)
        async def one(h):
            async with sem:
                try:
                    return await asyncio.wait_for(do_hotel(net, mx, h, chains, args.max_pages, robots_cache),
                                                  SITE_DEADLINE)
                except asyncio.TimeoutError:
                    r = {k: h.get(k) for k in ("id", "name", "city", "country_code", "country", "badge")}
                    r.update(website=h.get("website") or "", status="site_timeout", emails=[], email="")
                    return r
                except Exception as e:
                    r = {k: h.get(k) for k in ("id", "name", "city", "country_code", "country", "badge")}
                    r.update(website=h.get("website") or "", status=f"error:{type(e).__name__}", emails=[], email="")
                    return r
        t0 = time.time()
        with open(args.output, "a", encoding="utf-8") as f:
            for i, c in enumerate(asyncio.as_completed([one(h) for h in todo]), 1):
                r = await c
                stats[r["status"]] += 1
                f.write(json.dumps(r, ensure_ascii=False) + "\n"); f.flush()
                if i % 100 == 0 or i == len(todo):
                    print(f"{i}/{len(todo)} {int(time.time()-t0)}sn " + " ".join(f"{k}={v}" for k, v in stats.most_common()), flush=True)
    print("BİTTİ " + json.dumps(stats, ensure_ascii=False))

def merge(args):
    rows = {}
    for p in sorted(glob.glob(os.path.join(args.indir, "**", "*.jsonl"), recursive=True)):
        for l in open(p, encoding="utf-8"):
            l = l.strip()
            if not l: continue
            r = json.loads(l)
            prev = rows.get(r["id"])
            # aynı otel iki kez geldiyse (yeniden deneme) e-postası olanı tut
            if prev is None or (not prev.get("email") and r.get("email")): rows[r["id"]] = r
    if args.expected:
        exp = {h["id"] for h in load_hotels(args.expected)}
        missing = exp - set(rows)
        extra = set(rows) - exp
        print(f"beklenen={len(exp)} gelen={len(rows)} eksik={len(missing)} fazla={len(extra)}")
        if missing:
            with open(os.path.join(args.outdir, "missing_ids.txt"), "w") as f: f.write("\n".join(sorted(missing)))
    # aynı e-posta birden fazla otelde: farklı alan adlarındaysa (ör. web ajansı) gönderilemez
    by_email = defaultdict(list)
    for r in rows.values():
        if r.get("email"): by_email[r["email"]].append(r)
    for e, rs in by_email.items():
        if len(rs) > 1:
            doms = {regdom(norm_url(x.get("final_url") or x.get("website")) or "x.invalid") for x in rs}
            for x in rs:
                x["shared_email_count"] = len(rs)
                x["shared_email_conflict"] = len(doms) > 1
    for r in rows.values():
        r.setdefault("shared_email_count", 1 if r.get("email") else 0)
        r.setdefault("shared_email_conflict", False)
        r["sendable"] = bool(r.get("email") and r.get("email_confidence") in ("high", "medium")
                             and r.get("mx") in ("mx", "a_only") and not r["shared_email_conflict"])
    os.makedirs(args.outdir, exist_ok=True)
    ordered = sorted(rows.values(), key=lambda r: (r.get("country_code") or "", r.get("city") or "", r.get("name") or ""))
    with open(os.path.join(args.outdir, "hotel_contacts.jsonl"), "w", encoding="utf-8") as f:
        for r in ordered: f.write(json.dumps(r, ensure_ascii=False) + "\n")
    cols = ["id", "name", "city", "country_code", "country", "badge", "website", "final_url", "evidence_url",
            "email", "email_confidence", "mx", "email_method", "email_source", "other_emails",
            "shared_email_count", "shared_email_conflict", "sendable", "status", "http", "pages_read",
            "chain_domain", "checked_at"]
    with open(os.path.join(args.outdir, "hotel_contacts.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in ordered:
            r2 = dict(r)
            r2["other_emails"] = "; ".join(e["email"] for e in r.get("emails", []) if e["email"] != r.get("email"))
            w.writerow(r2)
    st = Counter(r["status"] for r in rows.values())
    summ = dict(hotels=len(rows), status=dict(st.most_common()),
                with_email=sum(bool(r.get("email")) for r in rows.values()),
                sendable=sum(r["sendable"] for r in rows.values()),
                unique_sendable_emails=len({r["email"] for r in rows.values() if r["sendable"]}),
                confidence=dict(Counter(r.get("email_confidence") or "-" for r in rows.values())),
                shared_conflict=sum(r["shared_email_conflict"] for r in rows.values()))
    json.dump(summ, open(os.path.join(args.outdir, "summary.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crawl")
    c.add_argument("input"); c.add_argument("output")
    c.add_argument("--shard", type=int, default=0); c.add_argument("--shards", type=int, default=1)
    c.add_argument("--max-pages", type=int, default=6); c.add_argument("--concurrency", type=int, default=60)
    c.add_argument("--no-mx", action="store_true")
    m = sub.add_parser("merge")
    m.add_argument("indir"); m.add_argument("outdir"); m.add_argument("--expected")
    a = ap.parse_args()
    if a.cmd == "crawl": asyncio.run(crawl(a))
    else: merge(a)
