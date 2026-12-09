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

_CA = os.environ.get("CONTACTS_CA")
TRUST_ENV = bool(_CA)
def _ssl():
    if _CA:
        import ssl; return ssl.create_default_context(cafile=_CA)
    return False
SSL_OPT = None  # ilk kullanımda kurulur
def ssl_opt():
    global SSL_OPT
    if SSL_OPT is None: SSL_OPT = _ssl()
    return SSL_OPT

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
NOREPLY = re.compile(r"(no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounce|unsubscribe|newsletter|"
                     r"opt-?out|abmelden|disiscri|desuscri|baja@|remove@)", re.I)
HASHY = re.compile(r"^[0-9a-f]{16,}$", re.I)

ROLE_RANK = [  # (desen, puan)  yüksek = daha iyi alıcı
    (r"^(reserv|reser|booking|bookings|prenot|reserva|buchung|rezerv|book)", 9),
    (r"^(info|information|informa|hello|hallo|hola|ciao|bonjour|contact|kontakt|contatt|contacto|mail|email|office)", 8),
    (r"^(reception|recepcion|ricevim|rezeption|frontdesk|front\.?office|front|desk|hotel|stay|guest|concierge|welcome)", 8),
    (r"^(fb|food|restaurant|ristorante|kitchen|chef|cucina|dining|breakfast)", 7),
    (r"^(manager|gm|director|direzione|direccion|owner)([._-]|$)", 6),
    (r"^(sales|vendite|ventas|verkauf|events?|eventi|mice|groups?|wedding|meeting)", 4),
    (r"^(marketing|press|presse|stampa|media|social|pr([._-]|$))", 2),
    (r"^(job|jobs|career|careers|hr|lavora|empleo|bewerbung|recruit|cv|placement|stage|intern|personal|rrhh|risorse)", 1),
    (r"^(privacy|gdpr|dpo|datenschutz|rgpd|legal|abuse|webmaster|web|admin|support|billing|invoice|"
     r"fattur|factur|rechnung|accounting|amministrazione|contabilidad|pec([._-]|$))", 0),
]
ROLE_RE = [(re.compile(p, re.I), s) for p, s in ROLE_RANK]
def role_score(local):
    for r, s in ROLE_RE:
        if r.search(local): return s
    return 5  # kişisel/isimli adres

# ---------------------------------------------------------------- e-posta çıkarma
EMAIL_RE = re.compile(r"(?<![\w.%+\-])([A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@(?:[^\W_][\w\-]{0,62}\.){1,6}[A-Za-z]{2,24})(?![\w\-])")
DEOBF_AT = re.compile(r" ?[\[\(\{<] ?(?:at|@|arroba|chiocciola|klammeraffe|ät) ?[\]\)\}>] ?", re.I)
DEOBF_DOT = re.compile(r" ?[\[\(\{<] ?(?:dot|punto|point|punkt|ponto|nokta) ?[\]\)\}>] ?", re.I)
WS = re.compile(r"\s+")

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
    if not dom.isascii():                       # uluslararası alan adı -> punycode
        try: dom = dom.encode("idna").decode("ascii")
        except Exception: return None
    if not local.isascii(): return None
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
    text = WS.sub(" ", text)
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
    r"privacy|privacidad|privacidade|datenschutz|informativa|confidentialit|gdpr|rgpd|kvkk|"
    r"about|chi-siamo|quienes-somos|ueber-uns|uber-uns|über-uns|a-propos|qui-sommes|location|how-to-get|dove-siamo)", re.I)
CONTACT_PRI = re.compile(r"(contact|kontakt|contatt|contacto|contato|contactez|iletisim|kontakty|контакт|reach|enquir|inquir)", re.I)
LEGAL_PRI = re.compile(r"(impressum|imprint|legal|mentions|aviso|note-legali|colophon|privacy|privacidad|privacidade|"
                       r"datenschutz|informativa|confidentialit|gdpr|rgpd|kvkk)", re.I)
GUESS = ["/contact", "/impressum", "/privacy-policy", "/contact-us", "/kontakt", "/contatti", "/contacto"]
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
                                          ssl=ssl_opt(), allow_redirects=True, max_redirects=6) as r:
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
        if enabled and not os.environ.get("CONTACTS_DOH"):
            import dns.asyncresolver
            self.r = dns.asyncresolver.Resolver()
            self.r.lifetime = 8; self.r.timeout = 4

    async def _doh(self, dom):
        import aiohttp
        if not hasattr(self, "http"):
            self.http = aiohttp.ClientSession(trust_env=TRUST_ENV)
            self.doh_sem = asyncio.Semaphore(20)
        async def q(t):
            async with self.doh_sem:
                for attempt in range(4):
                    url = ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query")[attempt % 2]
                    try:
                        async with self.http.get(url, params={"name": dom, "type": t}, headers={"accept": "application/dns-json"},
                                                 ssl=ssl_opt(), timeout=aiohttp.ClientTimeout(total=8)) as r:
                            return await r.json(content_type=None)
                    except Exception:
                        await asyncio.sleep(0.5 + attempt)
                return None
        j = await q("MX")
        if j is None: return "dns_error"
        if j.get("Status") == 3: return "nxdomain"
        if j.get("Status") != 0: return "dns_error"
        mx = [a for a in j.get("Answer", []) if a.get("type") == 15]
        if mx: return "null_mx" if all(a.get("data", "").split()[-1] in (".", "") for a in mx) else "mx"
        a = await q("A")
        return "a_only" if a and any(x.get("type") == 1 for x in a.get("Answer", [])) else "no_mx"

    async def check(self, dom):
        if not self.enabled: return "skipped"
        if dom in self.cache: return self.cache[dom]
        async with self.lock[dom]:
            if dom in self.cache: return self.cache[dom]
            if os.environ.get("CONTACTS_DOH"):
                self.cache[dom] = await self._doh(dom); return self.cache[dom]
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

# ---------------------------------------------------------------- puanlama (canlı, arşiv, Overture ortak)
CONF_PTS = {"high": 300, "medium": 200, "low": 100}
def confidence_for(email, site_regs):
    dom = email.split("@")[1]; dreg = regdom(dom)
    if dreg in site_regs: return "high"
    if dom in FREEMAIL or dreg in FREEMAIL: return "medium"
    return "low"   # başka alan adı: web ajansı / işletme şirketi / rezervasyon motoru olabilir

async def rank(found, site_regs, mx):
    """found: {email: {"methods": set, "pages": set, "contact_page": bool}}"""
    cands = []
    site_regs = {r for r in site_regs if r}
    for e, f in found.items():
        local, dom = e.split("@")
        conf = confidence_for(e, site_regs)
        m = await mx.check(dom)
        mx_ok = m in ("mx", "a_only", "skipped")
        score = (CONF_PTS[conf] + role_score(local) * 10 + (5 if f["contact_page"] else 0)
                 + (3 if {"mailto", "cfemail"} & set(f["methods"]) else 0) + min(len(f["pages"]), 3))
        cands.append(dict(email=e, confidence=conf, mx=m, mx_ok=mx_ok, role=role_score(local),
                          methods=sorted(f["methods"]), source=sorted(f["pages"])[0], score=score))
    cands.sort(key=lambda c: (-c["mx_ok"], -c["score"], c["email"]))
    return cands

# ---------------------------------------------------------------- otel başına iş
def norm_url(u):
    u = (u or "").strip()
    if not u: return ""
    if not re.match(r"^https?://", u, re.I): u = "http://" + u
    p = urlparse(u)
    if not p.hostname or "." not in p.hostname: return ""
    return u

def alt_urls(u):
    p = urlparse(u); h = p.netloc
    hosts = [h[4:]] if h.startswith("www.") else ["www." + h]
    out = []
    for sch in ("https", "http"):
        for hh in [h] + hosts:
            v = f"{sch}://{hh}{p.path or '/'}"
            if v.rstrip("/") != u.rstrip("/"): out.append(v)
    return out[:3]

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
    if not html and not isinstance(st, int):          # bağlantı hatası: https / www varyantını bir kez dene
        for alt in alt_urls(web):
            ap = urlparse(alt)
            arp, _ = await robots_for(net, f"{ap.scheme}://{ap.netloc}", robots_cache)
            if not arp.can_fetch(UA, alt): continue
            html, final, st = await net.get(alt)
            if html: break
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
            queue += [(froot + g, True) for g in GUESS[:4]]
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

    cands = await rank(found, {freg, sreg}, mx)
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
    async with aiohttp.ClientSession(headers=headers, connector=conn, trust_env=TRUST_ENV) as s:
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

# ---------------------------------------------------------------- Overture (açık veri: emails/phones/socials)
def overture(args):
    import duckdb
    hotels = load_hotels(args.input)
    con = duckdb.connect()
    con.sql("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    con.execute("CREATE TABLE ids(id VARCHAR)")
    con.executemany("INSERT INTO ids VALUES (?)", [(h["id"],) for h in hotels])
    rows = con.execute(f"""
      SELECT p.id, p.emails, p.phones, p.socials, p.websites
      FROM read_parquet('s3://overturemaps-us-west-2/release/{args.release}/theme=places/type=place/*', hive_partitioning=1) p
      WHERE p.id IN (SELECT id FROM ids)""").fetchall()
    with open(args.output, "w", encoding="utf-8") as f:
        for hid, em, ph, so, we in rows:
            f.write(json.dumps(dict(id=hid, emails=em or [], phones=ph or [], socials=so or [], websites=we or []),
                               ensure_ascii=False) + "\n")
    print(f"Overture eşleşen otel: {len(rows)}/{len(hotels)}, e-postalı: {sum(bool(r[1]) for r in rows)}")

# ---------------------------------------------------------------- Common Crawl dizini (otel alan adlarının iletişim sayfaları)
CC_PAT = (r"(contact|kontakt|contatt|contacto|contato|contactez|iletisim|kontakty|enquir|inquir|reach-us|find-us|"
          r"impressum|imprint|legal|mentions|aviso|note-legali|colophon|privacy|privacidad|privacidade|datenschutz|"
          r"informativa|confidentialit|gdpr|rgpd|kvkk|about|chi-siamo|quienes-somos|ueber-uns|uber-uns|a-propos|location)")

def site_domains(hotels):
    chains = chain_domains(hotels)
    d = set()
    for h in hotels:
        u = norm_url(h.get("website"))
        if u:
            r = regdom(u)
            if r and r not in PLATFORM and r not in chains: d.add(r)
    return d

def ccindex(args):
    import duckdb, gzip, subprocess
    def get(url, dest=None):
        cmd = ["curl", "-sS", "-f", "-A", UA, "--retry", "50", "--retry-all-errors", "--retry-delay", "3",
               "--retry-max-time", "1500", "-o", dest or "-", url]
        r = subprocess.run(cmd, capture_output=dest is None, timeout=2400)
        if r.returncode != 0: raise RuntimeError(f"curl {r.returncode} {url}")
        return r.stdout
    doms = sorted(site_domains(load_hotels(args.input)))
    con = duckdb.connect()
    con.execute("CREATE TABLE doms(reg VARCHAR)")
    con.executemany("INSERT INTO doms VALUES (?)", [(d,) for d in doms])
    con.execute("CREATE TABLE res (crawl VARCHAR, reg VARCHAR, url VARCHAR, fetch_time TIMESTAMP, warc VARCHAR, off BIGINT, len BIGINT)")
    BASE = "https://data.commoncrawl.org/"
    t = time.time(); failed = 0
    for c in args.crawls.split(","):
        paths = sorted(p for p in gzip.decompress(get(f"{BASE}crawl-data/{c}/cc-index-table.paths.gz")).decode().split()
                       if "/subset=warc/" in p)
        mine = [p for i, p in enumerate(paths) if i % args.shards == args.shard]
        for k, p in enumerate(mine):
            local = "/tmp/ccidx.parquet"
            for attempt in range(3):
                try:
                    get(BASE + p, local)
                    con.execute(f"""INSERT INTO res SELECT '{c}', d.reg, i.url, i.fetch_time, i.warc_filename,
                        i.warc_record_offset, i.warc_record_length
                      FROM read_parquet('{local}') i JOIN doms d ON i.url_host_registered_domain = d.reg
                      WHERE i.fetch_status = 200 AND i.content_mime_detected LIKE '%html%'
                        AND (regexp_matches(lower(i.url), '{CC_PAT}') OR regexp_matches(i.url, '^https?://[^/]+/?([a-z]{{2}}/?)?$'))""")
                    break
                except Exception as e:
                    print("tekrar", p[-50:], str(e)[:120], flush=True); time.sleep(20 * (attempt + 1))
            else:
                failed += 1; print("BAŞARISIZ", p, flush=True)
            if os.path.exists(local): os.remove(local)
            print(f"{c} {k+1}/{len(mine)} satır={con.execute('SELECT count(*) FROM res').fetchall()[0][0]} {time.time()-t:.0f}sn", flush=True)
    con.execute(f"COPY res TO '{args.output}' (FORMAT parquet)")
    print("BİTTİ", con.execute("SELECT count(*), count(DISTINCT reg) FROM res").fetchall()[0], "başarısız dosya:", failed)

# ---------------------------------------------------------------- arşivden okuma (canlıda adres bulunamayanlar)
def warc_html(raw):
    import gzip
    try: b = gzip.decompress(raw)
    except Exception: return None
    parts = b.split(b"\r\n\r\n", 2)
    if len(parts) < 3: return None
    http_head, body = parts[1], parts[2]
    m = re.search(rb"charset=([\w\-]+)", http_head, re.I) or re.search(rb'<meta[^>]+charset=["\']?([\w\-]+)', body[:3000], re.I)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try: return body.decode(enc, "replace")
    except LookupError: return body.decode("utf-8", "replace")

def cc_rank(url):
    u = unquote(url).lower()
    if CONTACT_PRI.search(u): return 0
    if LEGAL_PRI.search(u): return 1
    if re.match(r"^https?://[^/]+/?([a-z]{2}/?)?$", u): return 3
    return 2

async def archive(args):
    import aiohttp, duckdb
    hotels = load_hotels(args.input)
    live = {}
    for p in glob.glob(os.path.join(args.livedir, "**", "contacts_*.jsonl"), recursive=True):
        for l in open(p, encoding="utf-8"):
            if l.strip():
                r = json.loads(l); live[r["id"]] = r
    chains = chain_domains(hotels)
    need = defaultdict(list)          # alan adı -> otel id'leri (canlıda yüksek güvenli adres bulunamayanlar)
    for h in hotels:
        if shard_of(h["id"], args.shards) != args.shard: continue
        u = norm_url(h.get("website"))
        if not u: continue
        r = regdom(u)
        if r in PLATFORM or r in chains: continue
        lr = live.get(h["id"], {})
        if lr.get("status") == "ok" and lr.get("email_confidence") == "high": continue
        need[r].append(h["id"])
    files = glob.glob(os.path.join(args.idxdir, "**", "ccidx_*.parquet"), recursive=True)
    recs = defaultdict(list)
    if files and need:
        con = duckdb.connect()
        con.execute("CREATE TABLE need(reg VARCHAR)")
        con.executemany("INSERT INTO need VALUES (?)", [(d,) for d in need])
        lst = ",".join("'" + f.replace("'", "''") + "'" for f in files)
        q = con.execute(f"""SELECT reg, url, warc, off, len FROM (
              SELECT *, row_number() OVER (PARTITION BY url ORDER BY fetch_time DESC) rn
              FROM read_parquet([{lst}]) WHERE reg IN (SELECT reg FROM need)) WHERE rn = 1""").fetchall()
        for reg, url, warc, off, ln in q: recs[reg].append((cc_rank(url), len(url), url, warc, off, ln))
    mx = MX(enabled=not args.no_mx)
    sem = asyncio.Semaphore(16)
    print(f"arşiv parçası {args.shard}/{args.shards}: adres aranan alan adı={len(need)}, arşivde kaydı olan={sum(1 for d in need if recs.get(d))}", flush=True)
    async with aiohttp.ClientSession(headers={"User-Agent": UA}, trust_env=TRUST_ENV) as s:
        async def fetch(warc, off, ln):
            async with sem:
                for attempt in range(6):
                    try:
                        async with s.get("https://data.commoncrawl.org/" + warc, timeout=aiohttp.ClientTimeout(total=60), ssl=ssl_opt(),
                                         headers={"Range": f"bytes={off}-{off + ln - 1}"}) as r:
                            if r.status in (200, 206): return await r.read()
                            if r.status in (429, 500, 502, 503, 504): await asyncio.sleep(2 ** attempt); continue
                            return None
                    except Exception:
                        await asyncio.sleep(2 ** attempt)
                return None
        async def one(reg):
            found = defaultdict(lambda: {"methods": set(), "pages": set(), "contact_page": False})
            for rk, _, url, warc, off, ln in sorted(recs.get(reg, []))[:args.per_site]:
                raw = await fetch(warc, off, ln)
                html = warc_html(raw) if raw else None
                if not html: continue
                for e, how in extract_emails(html):
                    f = found[e]; f["methods"].add(how); f["pages"].add(url); f["contact_page"] |= rk <= 1
            cands = await rank(found, {reg}, mx)
            return reg, cands
        out = open(args.output, "w", encoding="utf-8")
        for c in asyncio.as_completed([one(d) for d in need]):
            reg, cands = await c
            for hid in need[reg]:
                out.write(json.dumps(dict(id=hid, archive_emails=[{k: x[k] for k in ("email", "confidence", "mx", "role", "methods", "source")}
                                                                   for x in cands[:8]]), ensure_ascii=False) + "\n")
        out.close()
    print("arşiv BİTTİ")

# ---------------------------------------------------------------- birleştirme
SRC_PTS = {"site": 3, "archive": 2, "overture": 2}
def read_jsonl_glob(pattern):
    for p in sorted(glob.glob(pattern, recursive=True)):
        for l in open(p, encoding="utf-8"):
            if l.strip(): yield json.loads(l)

async def merge_async(args):
    hotels = load_hotels(args.expected)
    hmap = {h["id"]: h for h in hotels}
    live = {r["id"]: r for r in read_jsonl_glob(os.path.join(args.indir, "**", "contacts_*.jsonl"))}
    arch = {r["id"]: r for r in read_jsonl_glob(os.path.join(args.indir, "**", "archive_*.jsonl"))}
    ovt = {r["id"]: r for r in read_jsonl_glob(os.path.join(args.indir, "**", "overture.jsonl"))}
    mx = MX(enabled=True)
    missing_live = [i for i in hmap if i not in live]
    rows = []
    for hid, h in hmap.items():
        lr = live.get(hid) or {"status": "not_crawled", "emails": []}
        site_regs = {regdom(norm_url(x)) for x in (h.get("website"), lr.get("final_url")) if norm_url(x)}
        site_regs -= PLATFORM
        pool = {}
        def put(c, src):
            e = c["email"]
            cur = pool.get(e)
            if cur is None: pool[e] = dict(c, sources={src})
            else: cur["sources"].add(src)
        for c in lr.get("emails", []): put(c, "site")
        for c in (arch.get(hid) or {}).get("archive_emails", []): put(c, "archive")
        o = ovt.get(hid) or {}
        for raw in o.get("emails", []):
            e = clean_email(raw or "")
            if not e: continue
            put(dict(email=e, confidence=confidence_for(e, site_regs) if site_regs else "medium", mx="",
                     role=role_score(e.split("@")[0]), methods=["overture"], source="overture"), "overture")
        cands = []
        for e, c in pool.items():
            if not c.get("mx") or c["mx"] == "skipped": c["mx"] = await mx.check(e.split("@")[1])
            c["mx_ok"] = c["mx"] in ("mx", "a_only")
            # aynı adres birden fazla bağımsız kaynakta görüldüyse güven bir kademe artar
            if len(c["sources"]) >= 2 and c["confidence"] == "low": c["confidence"] = "medium"
            c["score"] = (CONF_PTS[c["confidence"]] + max(SRC_PTS[s] for s in c["sources"]) * 5
                          + len(c["sources"]) * 8 + c["role"] * 10)
            cands.append(c)
        cands.sort(key=lambda c: (-c["mx_ok"], -c["score"], c["email"]))
        good = [c for c in cands if c["mx_ok"] and c["role"] > 0 and c["confidence"] in ("high", "medium")]
        best = good[0] if good else None
        unverified = next((c for c in cands if c["mx_ok"] and not (best and c["email"] == best["email"])), None)
        socials = o.get("socials") or []
        rows.append(dict(
            id=hid, name=h.get("name"), city=h.get("city"), country_code=h.get("country_code"), country=h.get("country"),
            badge=h.get("badge"), website=h.get("website") or "", final_url=lr.get("final_url", ""),
            evidence_url=h.get("evidence_url") or "",
            email=best["email"] if best else "", email_confidence=best["confidence"] if best else "",
            email_sources="+".join(sorted(best["sources"])) if best else "", email_source_url=best.get("source", "") if best else "",
            mx=best["mx"] if best else "",
            email_to_check=unverified["email"] if unverified and not best else "",
            other_emails="; ".join(c["email"] for c in cands if c["mx_ok"] and (not best or c["email"] != best["email"]))[:500],
            phone=(o.get("phones") or [""])[0], phones_all="; ".join(o.get("phones") or []),
            facebook=next((x for x in socials if "facebook.com" in x), ""), socials_all="; ".join(socials),
            overture_websites="; ".join(o.get("websites") or []), overture_matched=bool(o),
            site_status=lr.get("status", ""), http=lr.get("http", ""), chain_domain=lr.get("chain_domain", False),
            checked_at=time.strftime("%Y-%m-%d", time.gmtime())))
    by_email = defaultdict(list)
    for r in rows:
        if r["email"]: by_email[r["email"]].append(r)
    for e, rs in by_email.items():
        regs = {regdom(norm_url(x["final_url"] or x["website"]) or "x.invalid") for x in rs}
        for x in rs:
            x["shared_email_count"] = len(rs)
            x["shared_email_conflict"] = len(rs) > 1 and len(regs) > 1 and x["email_confidence"] != "high"
    for r in rows:
        r.setdefault("shared_email_count", 0); r.setdefault("shared_email_conflict", False)
        r["sendable"] = bool(r["email"] and not r["shared_email_conflict"])
        r["contact_status"] = ("email" if r["sendable"] else "email_to_check" if (r["email"] or r["email_to_check"])
                               else "phone_or_social_only" if (r["phone"] or r["socials_all"]) else "none")
    rows.sort(key=lambda r: (r["country_code"] or "", r["city"] or "", r["name"] or ""))
    os.makedirs(args.outdir, exist_ok=True)
    with open(os.path.join(args.outdir, "hotel_contacts.jsonl"), "w", encoding="utf-8") as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False) + "\n")
    cols = list(rows[0].keys()) if rows else []
    with open(os.path.join(args.outdir, "hotel_contacts.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(rows)
    summ = dict(hotels=len(rows), crawled_live=len(live), missing_from_live=len(missing_live),
                overture_matched=sum(r["overture_matched"] for r in rows),
                contact_status=dict(Counter(r["contact_status"] for r in rows).most_common()),
                sendable=sum(r["sendable"] for r in rows),
                unique_sendable_emails=len({r["email"] for r in rows if r["sendable"]}),
                confidence=dict(Counter(r["email_confidence"] or "-" for r in rows)),
                best_email_source=dict(Counter(r["email_sources"] or "-" for r in rows).most_common()),
                site_status=dict(Counter(r["site_status"] for r in rows).most_common()),
                with_phone=sum(bool(r["phone"]) for r in rows))
    json.dump(summ, open(os.path.join(args.outdir, "summary.json"), "w"), ensure_ascii=False, indent=1)
    if missing_live:
        open(os.path.join(args.outdir, "missing_ids.txt"), "w").write("\n".join(sorted(missing_live)))
    print(json.dumps(summ, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crawl")
    c.add_argument("input"); c.add_argument("output")
    c.add_argument("--shard", type=int, default=0); c.add_argument("--shards", type=int, default=1)
    c.add_argument("--max-pages", type=int, default=8); c.add_argument("--concurrency", type=int, default=60)
    c.add_argument("--no-mx", action="store_true")
    o = sub.add_parser("overture"); o.add_argument("input"); o.add_argument("output"); o.add_argument("--release", default="2026-11-18.0")
    x = sub.add_parser("ccindex"); x.add_argument("input"); x.add_argument("output")
    x.add_argument("--shard", type=int, default=0); x.add_argument("--shards", type=int, default=1)
    x.add_argument("--crawls", default="CC-MAIN-2026-47,CC-MAIN-2026-43")
    a = sub.add_parser("archive"); a.add_argument("input"); a.add_argument("livedir"); a.add_argument("idxdir"); a.add_argument("output")
    a.add_argument("--shard", type=int, default=0); a.add_argument("--shards", type=int, default=1)
    a.add_argument("--per-site", type=int, default=6); a.add_argument("--no-mx", action="store_true")
    m = sub.add_parser("merge"); m.add_argument("indir"); m.add_argument("outdir"); m.add_argument("--expected", required=True)
    args = ap.parse_args()
    if args.cmd == "crawl": asyncio.run(crawl(args))
    elif args.cmd == "overture": overture(args)
    elif args.cmd == "ccindex": ccindex(args)
    elif args.cmd == "archive": asyncio.run(archive(args))
    else: asyncio.run(merge_async(args))
