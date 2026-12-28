"""Canonical multilingual gluten-free / celiac keywords and language priority maps.

Consolidated from legacy `pipeline/crawl.py` and `pipeline/fetch_shard.py`.
Single source of truth for `gfcore`.
"""
from __future__ import annotations

import re

# Multilingual gluten-free / celiac matching regex (40+ languages).
KW = re.compile(
    # pairs share one ending ("gluten- und laktosefrei", "gluten & lactose free", "glutén- és laktózmentes")
    r"(gl[uü]t[eé]n\s?[\-‐‑‒–]?\s?(?:und|oder|bzw\.?|and|or|en|of|och|eller|og|és|vagy|&|/|,|\+)\s?(?:[^\W\d_]+[\-‐‑‒–]?\s?(?:[&/,+]|und|and|en|och|og|és)?\s?){1,3}?(?:frei|free|vrij|fri|mentes)|"
    r"gluten\s?[\-‐‑‒–]\s?free|libres\s+de\s+gluten|bez\s+glutenu|(?:uden|uten|utan|zonder)\s+gluten|priv[oiae]\s+di\s+glutine|glütensiz|"
    r"gluten[\s\-‐‑‒–]?free|glutenfree|glutenfrei|senza\s+glutine|sin\s+gluten|sense\s+gluten|sans\s+gluten|"
    r"sem\s+gl[uú]ten|glutensiz|glutenvrij|glutenfri|gluten-?(?:allerg|intol|unvertr)|gluten[-\s]friendly|senza\s+gluten\b|gluteeniton|bez\s+lepku|bezglutenow|без\s+глютена|"
    r"c[o]?eliac|celiac[io]|celiach|cel[ií]ac[oa]s?|z[öo]liak|coeliaki|keliak|çölyak|\bAIC\b|spiga\s+barrata|"
    r"libre\s+de\s+gluten|sin\s+t\.?a\.?c\.?c|ohne\s+gluten|isento\s+de\s+gl[uú]ten|sen\s+glute|glutenik\s+gabe|"
    r"c(?:œ|oe)liaqu|c[ée]liaqu|c[øo]liaki|celiaki|celiakij|celijakij|cöliák|coeliak|"
    r"glut[ée]n\s?mentes|bez\s+glutena|brez\s+glutena|f[aă]r[aă]\s+gluten|bezlepkov|gluteenivaba|bez\s+glut[eē]na|"
    r"be\s+glitimo|gl[uú]tenlaus|glutenvry|bebas\s+gluten|tanpa\s+gluten|kh[oô]ng\s+(?:ch[ứu]a\s+)?gluten|"
    r"χωρίς\s+γλουτένη|γλουτένη|κοιλιοκ|безглютен|без\s+глютену|без\s+глутен|безглутен|целиак|целіак|"
    r"ללא\s*גלוטן|צליאק|خال[يٍ]?\s+من\s+(?:ال)?[غج]لوتين|بدون\s+(?:ال)?[غج]لوتين|بدون\s+گلوتن|"
    r"グルテンフリー|グルテン不使用|グルテンを含まない|セリアック|无麸质|無麩質|不含麸质|不含麩質|免麩質|去麩質|无谷蛋白|乳糜泻|乳糜瀉|"
    r"글루텐\s?프리|무글루텐|글루텐이\s?없는|셀리악|ปราศจากกลูเตน|ไม่มีกลูเตน|กลูเตนฟรี|ग्लूटेन[\s\-]?(?:मुक्त|फ्री))",
    re.I,
)

# Negative/warning phrasing helper (used for triage/flagging, never hard-rejecting positive-with-warning text).
NEG = re.compile(
    r"(non\s+(?:offriamo|disponiamo|garantiamo|possiamo\s+garantire)|"
    r"we\s+(?:do\s+not|don['’]t|cannot|can['’]t)\s+(?:offer|guarantee|cater)|"
    r"no\s+(?:podemos|ofrecemos)|not\s+gluten[\s\-]?free|no\s+gluten[\s\-]?free|"
    r"dieet\s+nee\s+glutenvrij|kein(?:e|en)?\s+glutenfrei)",
    re.I,
)

# Highest-priority food/dietary/allergen page URL or anchor patterns.
PRI0 = re.compile(
    r"(colazion|breakfast|desayun|esmorzar|petit[\-_]?d|fruhst|frühst|ontbijt|pequeno[\-_]?almo|"
    r"cafe[\-_]?da[\-_]?manha|kahvalt|ristorant|restaurant|dining|gastronom|food|cucina|menu|men[uù]|"
    r"allerg|celiac|coeliac|zoeliak|zöliak|gluten|glutine|meal|diet|cuisine|kulinar|speise|buffet|"
    r"kitchen|sniadan|śniadan|reggeli|doru[cč]ak|sn[ií]dan|mic[\-_]?dejun|zavtrak|restoran|"
    r"%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%ec%a1%b0%ec%8b%9d|朝食|早餐|餐厅|餐廳|조식|"
    r"завтрак|ресторан|πρωιν|εστιατ)",
    re.I,
)

# Secondary priority pages (FAQ, services, amenities, info, about).
PRI = re.compile(
    r"(colazion|breakfast|desayun|esmorzar|petit[\-_]?d|fruhst|frühst|ontbijt|pequeno[\-_]?almo|"
    r"cafe[\-_]?da[\-_]?manha|kahvalt|ristorant|restaurant|dining|gastronom|servizi|services|serveis|"
    r"servicios|leistung|faq|domande|preguntas|food|cucina|menu|men[uù]|allerg|celiac|coeliac|"
    r"zoeliak|zöliak|gluten|glutine|amenit|facilit|ausstattung|about|info|meal|board|pension|diet|"
    r"eat|bar|cafe|cuisine|kulinar|essen|speise|polic|service|pranzo|cena|dinner|lunch|brunch|buffet|"
    r"kitchen|kuchni|sniadan|śniadan|reggeli|doru[cč]ak|sn[ií]dan|mic[\-_]?dejun|zavtrak|restoran|"
    r"prinogo|%e6%9c%9d%e9%a3%9f|%e6%97%a9%e9%a4%90|%e9%a4%90|%ec%a1%b0%ec%8b%9d|"
    r"%d0%b7%d0%b0%d0%b2%d1%82%d1%80%d0%b0%d0%ba|朝食|早餐|餐厅|餐廳|조식|завтрак|ресторан|πρωιν|εστιατ)",
    re.I,
)

# PDF menus / breakfast / allergen sheets eligible for polite reading (A3).
PDF_PRI = re.compile(
    r"(menu|men[uù]|carte|carta|speise|allerg|gluten|celiac|coeliac|zoeliak|zöliak|glutine|"
    r"breakfast|colazion|desayun|petit[\-_]?d|fruhst|frühst|ontbijt|kahvalt|dining|food|ristorant|"
    r"restaurant|brunch|dinner|lunch|cena|pranzo|buffet|diet|cucina|kuchni|speisekarte|carta[\-_]alerg)",
    re.I,
)

# Non-content static assets / API / cart / booking endpoints (PDF is handled separately!).
SKIP_URL = re.compile(
    r"\.(?:jpg|jpeg|png|gif|webp|avif|svg|ico|zip|rar|7z|mp4|webm|mp3|wav|mov|css|js|mjs|woff2?|ttf|eot|xml|json)(\?|$)"
    r"|/(?:wp-json|wp-admin|wp-login|feed|rss|tag|author|cart|checkout|my-account|login|signin|sign-in)(/|$|\?)",
    re.I,
)

# Countries where CJK script pages are native/expected (A6).
CJK_COUNTRIES: frozenset[str] = frozenset({"JP", "CN", "TW", "HK", "MO", "KR"})

# ISO 3166-1 alpha-2 -> primary language codes (A6).
COUNTRY_LANGS: dict[str, tuple[str, ...]] = {
    "AD": ("ca", "es", "fr"),
    "AE": ("ar", "en"),
    "AR": ("es",),
    "AT": ("de",),
    "AU": ("en",),
    "BE": ("nl", "fr", "de"),
    "BG": ("bg",),
    "BR": ("pt",),
    "BZ": ("en", "es"),
    "CA": ("en", "fr"),
    "CH": ("de", "fr", "it"),
    "CL": ("es",),
    "CN": ("zh",),
    "CO": ("es",),
    "CR": ("es",),
    "CY": ("el", "tr", "en"),
    "CZ": ("cs",),
    "DE": ("de",),
    "DK": ("da",),
    "DO": ("es",),
    "EC": ("es",),
    "EE": ("et",),
    "EG": ("ar",),
    "ES": ("es", "ca"),
    "FI": ("fi", "sv"),
    "FR": ("fr",),
    "GB": ("en",),
    "GR": ("el",),
    "HK": ("zh", "en"),
    "HR": ("hr",),
    "HU": ("hu",),
    "ID": ("id",),
    "IE": ("en", "ga"),
    "IL": ("he", "ar", "en"),
    "IN": ("en", "hi"),
    "IS": ("is",),
    "IT": ("it",),
    "JM": ("en",),
    "JO": ("ar",),
    "JP": ("ja",),
    "KE": ("en", "sw"),
    "KR": ("ko",),
    "LK": ("si", "ta", "en"),
    "LT": ("lt",),
    "LU": ("fr", "de", "lb"),
    "LV": ("lv",),
    "MA": ("ar", "fr"),
    "MC": ("fr",),
    "ME": ("sr", "cnr"),
    "MO": ("zh", "pt"),
    "MT": ("en", "mt"),
    "MU": ("en", "fr"),
    "MV": ("dv", "en"),
    "MX": ("es",),
    "MY": ("ms", "en", "zh"),
    "NL": ("nl",),
    "NO": ("no", "nb", "nn"),
    "NZ": ("en",),
    "PA": ("es",),
    "PE": ("es",),
    "PH": ("en", "tl"),
    "PL": ("pl",),
    "PT": ("pt",),
    "QA": ("ar", "en"),
    "RO": ("ro",),
    "RS": ("sr",),
    "RU": ("ru",),
    "SA": ("ar",),
    "SC": ("en", "fr"),
    "SE": ("sv",),
    "SG": ("en", "zh", "ms"),
    "SI": ("sl",),
    "SK": ("sk",),
    "TH": ("th",),
    "TN": ("ar", "fr"),
    "TR": ("tr",),
    "TW": ("zh",),
    "TZ": ("sw", "en"),
    "UA": ("uk", "ru"),
    "US": ("en",),
    "UY": ("es",),
    "VN": ("vi",),
    "WS": ("en", "sm"),
    "ZA": ("en", "af"),
}

CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
LANG_PATH_RE = re.compile(
    r"^/(en|it|es|fr|de|pt|nl|pl|sv|ru|ar|ja|jp|zh|cn|tw|ko|kr|tr|el|cs|da|fi|no|hu|ro|hr|sl|sk|bg|ca|he|th|vi|id)(?:/|$|-)",
    re.I,
)
LANG_NORM = {"jp": "ja", "cn": "zh", "tw": "zh", "kr": "ko", "nb": "no", "nn": "no"}


def preferred_langs(country_code: str | None) -> tuple[str, ...]:
    """Return ordered preferred ISO language codes for a hotel's country (always including 'en')."""
    cc = (country_code or "").upper().strip()
    langs = list(COUNTRY_LANGS.get(cc, ()))
    if "en" not in langs:
        langs.append("en")
    return tuple(langs)


def accept_language_header(country_code: str | None) -> str:
    """Build polite Accept-Language header prioritizing country language + English (A6)."""
    langs = preferred_langs(country_code)
    parts: list[str] = []
    for idx, lg in enumerate(langs[:4]):
        q = max(0.5, round(1.0 - idx * 0.1, 1))
        parts.append(lg if idx == 0 else f"{lg};q={q:.1f}")
    return ",".join(parts)


def is_cjk_text(text: str) -> bool:
    """True when text contains a meaningful share of CJK characters."""
    if not text:
        return False
    hits = len(CJK_CHAR_RE.findall(text))
    return hits >= 6 and (hits / max(len(text), 1)) >= 0.08


def normalize_lang(raw: str | None) -> str:
    if not raw:
        return ""
    base = re.split(r"[\-_\s,;]", raw.strip().lower())[0]
    return LANG_NORM.get(base, base)


def url_lang_hint(url: str) -> str:
    """Extract optional leading path language hint from a URL."""
    m = re.match(r"https?://[^/]+(/[^?#]*)", url or "", re.I)
    if not m:
        return ""
    lm = LANG_PATH_RE.match(m.group(1))
    return normalize_lang(lm.group(1)) if lm else ""


def lang_priority_score(url: str, country_code: str | None, page_lang: str = "") -> int:
    """Higher score = better language match for the hotel's country (A6)."""
    cc = (country_code or "").upper().strip()
    pref = preferred_langs(cc)
    lang = normalize_lang(page_lang) or url_lang_hint(url)
    is_cjk_country = cc in CJK_COUNTRIES
    if not lang:
        return 2
    if lang in pref:
        return 5 if lang == pref[0] else 4
    if lang in ("ja", "zh", "ko") and not is_cjk_country:
        return -5
    return 1
