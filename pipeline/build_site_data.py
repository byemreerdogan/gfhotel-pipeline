"""Siteye hazır veri: site/hotels.json, site/cities.json, site/countries.json
Girdi: val_*.jsonl (kanıt metinleri), out/candidates.parquet + out/hotels.parquet (konum/adres),
       combined.jsonl (combine.py çıktısı: status, scope, quote ...), assoc/assoc_matches.jsonl (dernek kanıtı),
       review.json (Claude'un elle kararları: {uid: "keep"|"drop"})
Sadece status in (listed, guest_review) ve elle "drop" edilmemiş oteller yayınlanır.

Kullanım:
  python pipeline/build_site_data.py [--geonames-dir DIR] [combined.jsonl ...]
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import math
import os
import re
import statistics
import sys
import unicodedata
from urllib.parse import quote

try:
    import pycountry as _pycountry
except Exception:
    _pycountry = None

try:
    from slugify import slugify as _ext_slugify
except Exception:
    _ext_slugify = None

try:
    from unidecode import unidecode as _ext_unidecode
except Exception:
    _ext_unidecode = None

try:
    import reverse_geocoder as _rg
except Exception:
    _rg = None

try:
    import pykakasi as _pykakasi
except Exception:
    _pykakasi = None


_LATIN_TRANS = str.maketrans({
    "ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
    "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D",
    "ð": "d", "Ð": "D", "þ": "th", "Þ": "TH", "ı": "i", "İ": "I",
    "ğ": "g", "Ğ": "G", "ş": "s", "Ş": "S", "ə": "e", "Ə": "E",
})

_CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g", "ў": "u", "ј": "j",
    "љ": "lj", "њ": "nj", "ћ": "c", "ђ": "dj", "џ": "dz",
}


def _fallback_unidecode(text: str) -> str:
    if not text:
        return ""
    s = text.translate(_LATIN_TRANS)
    out = []
    for ch in s:
        lo = ch.lower()
        if lo in _CYRILLIC_MAP:
            rep = _CYRILLIC_MAP[lo]
            out.append(rep.capitalize() if ch.isupper() and rep else rep)
        else:
            out.append(ch)
    s = "".join(out)
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def safe_unidecode(text: str) -> str:
    """Latin/Cyrillic transliteration (NEVER used on CJK/Kana/Hangul!)."""
    if _ext_unidecode is not None:
        return _ext_unidecode(text)
    return _fallback_unidecode(text)


def slugify(text: str, separator: str = "-") -> str:
    if _ext_slugify is not None:
        return _ext_slugify(text or "", separator=separator)
    s = _fallback_unidecode(text or "").lower()
    s = re.sub(r"[^a-z0-9]+", separator, s)
    return s.strip(separator)


# ---------------- Script detection helpers ----------------
_RE_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_RE_KANA = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff65-\uff9f]")
_RE_HANGUL = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_RE_EAST_ASIAN = re.compile(
    r"[\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u31f0-\u31ff"
    r"\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff65-\uff9f]"
)
_RE_GREEK = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]")


def has_east_asian_script(text: str) -> bool:
    return bool(text and _RE_EAST_ASIAN.search(text))


def is_pure_kana(text: str) -> bool:
    s = re.sub(r"[\s\-・·・,]+", "", text or "")
    return bool(s) and all(_RE_KANA.fullmatch(ch) or ch == "ー" for ch in s)


def is_pure_hangul(text: str) -> bool:
    s = re.sub(r"[\s\-,]+", "", text or "")
    return bool(s) and all(_RE_HANGUL.fullmatch(ch) for ch in s)


# ---------------- Country normalization ----------------
CC_ALIASES = {
    "UK": "GB",
    "EL": "GR",
    "FX": "FR",
    "TP": "TL",
    "ZR": "CD",
    "JA": "JP",
    "JPN": "JP",
    "KOR": "KR",
    "TWN": "TW",
    "CHN": "CN",
    "USA": "US",
    "GBR": "GB",
    "DEU": "DE",
    "FRA": "FR",
    "ITA": "IT",
    "ESP": "ES",
    "TUR": "TR",
    "NLD": "NL",
    "CHE": "CH",
    "AUT": "AT",
    "AUS": "AU",
    "CAN": "CA",
    "BRA": "BR",
    "MEX": "MX",
    "PRT": "PT",
    "POL": "PL",
    "SWE": "SE",
    "NOR": "NO",
    "DNK": "DK",
    "FIN": "FI",
    "IRL": "IE",
    "GRC": "GR",
    "BEL": "BE",
    "CZE": "CZ",
    "HUN": "HU",
    "HRV": "HR",
    "ROU": "RO",
    "NZL": "NZ",
    "ZAF": "ZA",
    "IND": "IN",
    "THA": "TH",
    "VNM": "VN",
    "IDN": "ID",
    "MYS": "MY",
    "SGP": "SG",
    "PHL": "PH",
    "ARG": "AR",
    "CHL": "CL",
    "COL": "CO",
    "PER": "PE",
    "ARE": "AE",
    "ISR": "IL",
    "EGY": "EG",
    "MAR": "MA",
    "RUS": "RU",
    "UKR": "UA",
}

FALLBACK_COUNTRIES = {
    "AD": "Andorra", "AE": "United Arab Emirates", "AF": "Afghanistan", "AG": "Antigua and Barbuda",
    "AL": "Albania", "AM": "Armenia", "AO": "Angola", "AR": "Argentina", "AT": "Austria",
    "AU": "Australia", "AW": "Aruba", "AZ": "Azerbaijan", "BA": "Bosnia and Herzegovina",
    "BB": "Barbados", "BD": "Bangladesh", "BE": "Belgium", "BG": "Bulgaria", "BH": "Bahrain",
    "BM": "Bermuda", "BO": "Bolivia", "BR": "Brazil", "BS": "Bahamas", "BT": "Bhutan",
    "BW": "Botswana", "BY": "Belarus", "BZ": "Belize", "CA": "Canada", "CH": "Switzerland",
    "CK": "Cook Islands", "CL": "Chile", "CM": "Cameroon", "CN": "China", "CO": "Colombia",
    "CR": "Costa Rica", "CU": "Cuba", "CV": "Cabo Verde", "CW": "Curaçao", "CY": "Cyprus",
    "CZ": "Czechia", "DE": "Germany", "DK": "Denmark", "DO": "Dominican Republic", "DZ": "Algeria",
    "EC": "Ecuador", "EE": "Estonia", "EG": "Egypt", "ES": "Spain", "ET": "Ethiopia",
    "FI": "Finland", "FJ": "Fiji", "FO": "Faroe Islands", "FR": "France", "GB": "United Kingdom",
    "GE": "Georgia", "GH": "Ghana", "GI": "Gibraltar", "GL": "Greenland", "GR": "Greece",
    "GT": "Guatemala", "HK": "Hong Kong", "HN": "Honduras", "HR": "Croatia", "HU": "Hungary",
    "ID": "Indonesia", "IE": "Ireland", "IL": "Israel", "IN": "India", "IS": "Iceland",
    "IT": "Italy", "JM": "Jamaica", "JO": "Jordan", "JP": "Japan", "KE": "Kenya",
    "KH": "Cambodia", "KN": "Saint Kitts and Nevis", "KR": "South Korea", "KW": "Kuwait",
    "KY": "Cayman Islands", "KZ": "Kazakhstan", "LA": "Laos", "LB": "Lebanon", "LC": "Saint Lucia",
    "LI": "Liechtenstein", "LK": "Sri Lanka", "LT": "Lithuania", "LU": "Luxembourg", "LV": "Latvia",
    "MA": "Morocco", "MC": "Monaco", "MD": "Moldova", "ME": "Montenegro", "MG": "Madagascar",
    "MK": "North Macedonia", "MO": "Macao", "MT": "Malta", "MU": "Mauritius", "MV": "Maldives",
    "MX": "Mexico", "MY": "Malaysia", "MZ": "Mozambique", "NA": "Namibia", "NC": "New Caledonia",
    "NG": "Nigeria", "NI": "Nicaragua", "NL": "Netherlands", "NO": "Norway", "NP": "Nepal",
    "NZ": "New Zealand", "OM": "Oman", "PA": "Panama", "PE": "Peru", "PF": "French Polynesia",
    "PH": "Philippines", "PK": "Pakistan", "PL": "Poland", "PR": "Puerto Rico", "PT": "Portugal",
    "PY": "Paraguay", "QA": "Qatar", "RE": "Réunion", "RO": "Romania", "RS": "Serbia",
    "RU": "Russia", "RW": "Rwanda", "SA": "Saudi Arabia", "SC": "Seychelles", "SE": "Sweden",
    "SG": "Singapore", "SI": "Slovenia", "SK": "Slovakia", "SM": "San Marino", "SN": "Senegal",
    "SV": "El Salvador", "SX": "Sint Maarten", "TC": "Turks and Caicos Islands", "TH": "Thailand",
    "TN": "Tunisia", "TR": "Türkiye", "TT": "Trinidad and Tobago", "TW": "Taiwan", "TZ": "Tanzania",
    "UA": "Ukraine", "UG": "Uganda", "US": "United States", "UY": "Uruguay", "UZ": "Uzbekistan",
    "VC": "Saint Vincent and the Grenadines", "VE": "Venezuela", "VG": "British Virgin Islands",
    "VI": "U.S. Virgin Islands", "VN": "Viet Nam", "WS": "Samoa", "ZA": "South Africa",
    "ZM": "Zambia", "ZW": "Zimbabwe",
}


def normalize_country_code(cc: str | None) -> str:
    raw = (cc or "").strip().upper()
    if not raw:
        return ""
    if raw in CC_ALIASES:
        return CC_ALIASES[raw]
    if len(raw) == 2 and raw.isalpha():
        return raw
    if _pycountry is not None:
        if len(raw) == 3 and raw.isalpha():
            c = _pycountry.countries.get(alpha_3=raw)
            if c:
                return c.alpha_2
        try:
            c = _pycountry.countries.lookup(raw)
            if c:
                return c.alpha_2
        except Exception:
            pass
    for code, name in FALLBACK_COUNTRIES.items():
        if raw == name.upper():
            return code
    return raw if len(raw) == 2 and raw.isalpha() else ""


def cname(cc: str) -> str:
    norm = normalize_country_code(cc)
    if not norm:
        return (cc or "").strip()
    if _pycountry is not None:
        try:
            c = _pycountry.countries.get(alpha_2=norm)
            if c:
                return c.name
        except Exception:
            pass
    return FALLBACK_COUNTRIES.get(norm, norm)


# ---------------- European exonyms & Greek ----------------
EXONYM = {
    "roma": "Rome", "firenze": "Florence", "milano": "Milan", "venezia": "Venice",
    "napoli": "Naples", "torino": "Turin", "genova": "Genoa", "praha": "Prague",
    "wien": "Vienna", "munchen": "Munich", "koln": "Cologne", "lisboa": "Lisbon",
    "warszawa": "Warsaw", "krakow": "Krakow", "athina": "Athens", "bruxelles": "Brussels",
    "brussel": "Brussels", "kobenhavn": "Copenhagen", "geneve": "Geneva", "zurich": "Zurich",
    "sevilla": "Seville", "mallorca": "Mallorca", "nurnberg": "Nuremberg", "padova": "Padua",
    "siracusa": "Syracuse", "mantova": "Mantua", "beograd": "Belgrade", "bucuresti": "Bucharest",
    "sankt peterburg": "Saint Petersburg", "moskva": "Moscow", "istanbul": "Istanbul",
    "den haag": "The Hague", "s-gravenhage": "The Hague", "antwerpen": "Antwerp",
    "luzern": "Lucerne", "porto": "Porto", "kiyiv": "Kyiv", "kyiv": "Kyiv",
}

GR = [
    ("ου", "ou"), ("ού", "ou"), ("αι", "ai"), ("ει", "ei"), ("οι", "oi"),
    ("θ", "th"), ("χ", "ch"), ("ψ", "ps"), ("ξ", "x"), ("φ", "f"), ("β", "v"),
    ("γ", "g"), ("δ", "d"), ("ζ", "z"), ("η", "i"), ("ή", "i"), ("ι", "i"),
    ("ί", "i"), ("ϊ", "i"), ("ΐ", "i"), ("κ", "k"), ("λ", "l"), ("μ", "m"),
    ("ν", "n"), ("ο", "o"), ("ό", "o"), ("π", "p"), ("ρ", "r"), ("σ", "s"),
    ("ς", "s"), ("τ", "t"), ("υ", "y"), ("ύ", "y"), ("ϋ", "y"), ("ω", "o"),
    ("ώ", "o"), ("α", "a"), ("ά", "a"), ("ε", "e"), ("έ", "e"),
]
GR_EX = {
    "athina": "Athens", "irakleio": "Heraklion", "rodos": "Rhodes", "kerkyra": "Corfu",
    "thira": "Santorini", "dimos ko": "Kos", "notia rodos": "South Rhodes", "kos": "Kos",
    "thessaloniki": "Thessaloniki", "chania": "Chania", "peiraias": "Piraeus",
}


def greek(c: str) -> str:
    t = c.lower()
    for a, b in GR:
        t = t.replace(a, b)
    t = t.strip()
    return GR_EX.get(t, t.title())


# ---------------- Curated CJK / JP / KR / TW / CN romanization tables ----------------
# Hokkaido subprefectures & districts + major JP cities, wards, resorts, and 47 prefectures
JP_CITY_MAP = {
    # Hokkaido subprefectures & districts (gun) — explicit fix for "Kong Zhi Jun" etc.
    "空知": "Sorachi", "空知郡": "Sorachi", "空知総合振興局": "Sorachi",
    "上川": "Kamikawa", "上川郡": "Kamikawa", "上川総合振興局": "Kamikawa",
    "石狩": "Ishikari", "石狩郡": "Ishikari", "石狩市": "Ishikari", "石狩振興局": "Ishikari",
    "渡島": "Oshima", "渡島郡": "Oshima", "渡島総合振興局": "Oshima",
    "檜山": "Hiyama", "檜山郡": "Hiyama", "檜山振興局": "Hiyama",
    "後志": "Shiribeshi", "後志郡": "Shiribeshi", "後志総合振興局": "Shiribeshi",
    "胆振": "Iburi", "胆振郡": "Iburi", "胆振総合振興局": "Iburi",
    "日高": "Hidaka", "日高郡": "Hidaka", "日高町": "Hidaka", "日高振興局": "Hidaka",
    "留萌": "Rumoi", "留萌郡": "Rumoi", "留萌市": "Rumoi", "留萌振興局": "Rumoi",
    "宗谷": "Soya", "宗谷郡": "Soya", "宗谷総合振興局": "Soya",
    "十勝": "Tokachi", "十勝郡": "Tokachi", "十勝総合振興局": "Tokachi",
    "釧路": "Kushiro", "釧路郡": "Kushiro", "釧路市": "Kushiro", "釧路町": "Kushiro", "釧路総合振興局": "Kushiro",
    "根室": "Nemuro", "根室市": "Nemuro", "根室振興局": "Nemuro",
    "オホーツク": "Okhotsk", "オホーツク総合振興局": "Okhotsk",
    "網走": "Abashiri", "網走郡": "Abashiri", "網走市": "Abashiri",
    "虻田": "Abuta", "虻田郡": "Abuta",
    "勇払": "Yufutsu", "勇払郡": "Yufutsu",
    "中川": "Nakagawa", "中川郡": "Nakagawa",
    "河東": "Kato", "河東郡": "Kato",
    "河西": "Kasai", "河西郡": "Kasai",
    "雨竜": "Uryu", "雨竜郡": "Uryu",
    "夕張": "Yubari", "夕張郡": "Yubari", "夕張市": "Yubari",
    "樺戸": "Kabato", "樺戸郡": "Kabato",
    "余市": "Yoichi", "余市郡": "Yoichi", "余市町": "Yoichi",
    "磯谷": "Isoya", "磯谷郡": "Isoya",
    "岩内": "Iwanai", "岩内郡": "Iwanai", "岩内町": "Iwanai",
    "古宇": "Furuu", "古宇郡": "Furuu",
    "積丹": "Shakotan", "積丹郡": "Shakotan", "積丹町": "Shakotan",
    "古平": "Furubira", "古平郡": "Furubira", "古平町": "Furubira",
    "亀田": "Kameda", "亀田郡": "Kameda",
    "茅部": "Kayabe", "茅部郡": "Kayabe",
    "二海": "Futami", "二海郡": "Futami",
    "山越": "Yamakoshi", "山越郡": "Yamakoshi",
    "爾志": "Nishi", "爾志郡": "Nishi",
    "久遠": "Kudo", "久遠郡": "Kudo",
    "奥尻": "Okushiri", "奥尻郡": "Okushiri", "奥尻町": "Okushiri",
    "瀬棚": "Setana", "瀬棚郡": "Setana", "せたな町": "Setana",
    "島牧": "Shimamaki", "島牧郡": "Shimamaki",
    "寿都": "Suttsu", "寿都郡": "Suttsu", "寿都町": "Suttsu",
    "白老": "Shiraoi", "白老郡": "Shiraoi", "白老町": "Shiraoi",
    "有珠": "Usu", "有珠郡": "Usu",
    "沙流": "Saru", "沙流郡": "Saru",
    "新冠": "Niikappu", "新冠郡": "Niikappu",
    "浦河": "Urakawa", "浦河郡": "Urakawa",
    "様似": "Samani", "様似郡": "Samani",
    "幌泉": "Horoizumi", "幌泉郡": "Horoizumi",
    "広尾": "Hiroo", "広尾郡": "Hiroo",
    "足寄": "Ashoro", "足寄郡": "Ashoro", "足寄町": "Ashoro",
    "厚岸": "Akkeshi", "厚岸郡": "Akkeshi", "厚岸町": "Akkeshi",
    "川上": "Kawakami", "川上郡": "Kawakami",
    "阿寒": "Akan", "阿寒郡": "Akan",
    "白糠": "Shiranuka", "白糠郡": "Shiranuka", "白糠町": "Shiranuka",
    "野付": "Notsuke", "野付郡": "Notsuke",
    "標津": "Shibetsu", "標津郡": "Shibetsu", "標津町": "Shibetsu", "士別市": "Shibetsu",
    "目梨": "Menashi", "目梨郡": "Menashi",
    "斜里": "Shari", "斜里郡": "Shari", "斜里町": "Shari",
    "常呂": "Tokoro", "常呂郡": "Tokoro",
    "紋別": "Monbetsu", "紋別郡": "Monbetsu", "紋別市": "Monbetsu",
    "枝幸": "Esashi", "枝幸郡": "Esashi", "江差町": "Esashi",
    "天塩": "Teshio", "天塩郡": "Teshio",
    "増毛": "Mashike", "増毛郡": "Mashike",
    "苫前": "Tomamae", "苫前郡": "Tomamae",
    "利尻": "Rishiri", "利尻郡": "Rishiri", "利尻町": "Rishiri", "利尻富士町": "Rishirifuji",
    "礼文": "Rebun", "礼文郡": "Rebun", "礼文町": "Rebun",
    "松前": "Matsumae", "松前郡": "Matsumae",
    "上磯": "Kamiiso", "上磯郡": "Kamiiso",
    # Hokkaido municipalities & resort hubs
    "札幌": "Sapporo", "札幌市": "Sapporo",
    "函館": "Hakodate", "函館市": "Hakodate",
    "旭川": "Asahikawa", "旭川市": "Asahikawa",
    "小樽": "Otaru", "小樽市": "Otaru",
    "帯広": "Obihiro", "帯広市": "Obihiro",
    "北見": "Kitami", "北見市": "Kitami",
    "千歳": "Chitose", "千歳市": "Chitose",
    "苫小牧": "Tomakomai", "苫小牧市": "Tomakomai",
    "室蘭": "Muroran", "室蘭市": "Muroran",
    "登別": "Noboribetsu", "登別市": "Noboribetsu",
    "富良野": "Furano", "富良野市": "Furano",
    "中富良野": "Nakafurano", "中富良野町": "Nakafurano",
    "上富良野": "Kamifurano", "上富良野町": "Kamifurano",
    "南富良野": "Minamifurano", "南富良野町": "Minamifurano",
    "美瑛": "Biei", "美瑛町": "Biei",
    "占冠": "Shimukappu", "占冠村": "Shimukappu",
    "ニセコ": "Niseko", "ニセコ町": "Niseko",
    "倶知安": "Kutchan", "倶知安町": "Kutchan",
    "洞爺湖": "Toyako", "洞爺湖町": "Toyako",
    "稚内": "Wakkanai", "稚内市": "Wakkanai",
    "知床": "Shiretoko",
    "江別": "Ebetsu", "江別市": "Ebetsu",
    "恵庭": "Eniwa", "恵庭市": "Eniwa",
    "北広島": "Kitahiroshima", "北広島市": "Kitahiroshima",
    "岩見沢": "Iwamizawa", "岩見沢市": "Iwamizawa",
    "滝川": "Takikawa", "滝川市": "Takikawa",
    "名寄": "Nayoro", "名寄市": "Nayoro",
    "北斗": "Hokuto", "北斗市": "Hokuto", "北杜市": "Hokuto",
    # Tokyo & 23 Special Wards + Tama cities
    "東京": "Tokyo", "東京都": "Tokyo",
    "千代田": "Chiyoda", "千代田区": "Chiyoda",
    "中央": "Chuo", "中央区": "Chuo",
    "港": "Minato", "港区": "Minato",
    "新宿": "Shinjuku", "新宿区": "Shinjuku",
    "文京": "Bunkyo", "文京区": "Bunkyo",
    "台東": "Taito", "台東区": "Taito",
    "墨田": "Sumida", "墨田区": "Sumida",
    "江東": "Koto", "江東区": "Koto",
    "品川": "Shinagawa", "品川区": "Shinagawa",
    "目黒": "Meguro", "目黒区": "Meguro",
    "大田": "Ota", "大田区": "Ota",
    "世田谷": "Setagaya", "世田谷区": "Setagaya",
    "渋谷": "Shibuya", "渋谷区": "Shibuya",
    "中野": "Nakano", "中野区": "Nakano",
    "杉並": "Suginami", "杉並区": "Suginami",
    "豊島": "Toshima", "豊島区": "Toshima",
    "荒川": "Arakawa", "荒川区": "Arakawa",
    "板橋": "Itabashi", "板橋区": "Itabashi",
    "練馬": "Nerima", "練馬区": "Nerima",
    "足立": "Adachi", "足立区": "Adachi",
    "葛飾": "Katsushika", "葛飾区": "Katsushika",
    "江戸川": "Edogawa", "江戸川区": "Edogawa",
    "町田": "Machida", "町田市": "Machida",
    "八王子": "Hachioji", "八王子市": "Hachioji",
    "立川": "Tachikawa", "立川市": "Tachikawa",
    "武蔵野": "Musashino", "武蔵野市": "Musashino",
    "浦安": "Urayasu", "浦安市": "Urayasu",
    # Major Japanese cities & tourist destinations
    "横浜": "Yokohama", "横浜市": "Yokohama",
    "大阪": "Osaka", "大阪市": "Osaka", "大阪府": "Osaka",
    "名古屋": "Nagoya", "名古屋市": "Nagoya",
    "京都": "Kyoto", "京都市": "Kyoto", "京都府": "Kyoto",
    "神戸": "Kobe", "神戸市": "Kobe",
    "福岡": "Fukuoka", "福岡市": "Fukuoka", "福岡県": "Fukuoka",
    "川崎": "Kawasaki", "川崎市": "Kawasaki",
    "さいたま": "Saitama", "さいたま市": "Saitama", "埼玉県": "Saitama",
    "広島": "Hiroshima", "広島市": "Hiroshima", "広島県": "Hiroshima",
    "仙台": "Sendai", "仙台市": "Sendai",
    "千葉": "Chiba", "千葉市": "Chiba", "千葉県": "Chiba",
    "北九州": "Kitakyushu", "北九州市": "Kitakyushu",
    "堺": "Sakai", "堺市": "Sakai",
    "新潟": "Niigata", "新潟市": "Niigata", "新潟県": "Niigata",
    "浜松": "Hamamatsu", "浜松市": "Hamamatsu",
    "熊本": "Kumamoto", "熊本市": "Kumamoto", "熊本県": "Kumamoto",
    "相模原": "Sagamihara", "相模原市": "Sagamihara",
    "岡山": "Okayama", "岡山市": "Okayama", "岡山県": "Okayama",
    "静岡": "Shizuoka", "静岡市": "Shizuoka", "静岡県": "Shizuoka",
    "船橋": "Funabashi", "船橋市": "Funabashi",
    "鹿児島": "Kagoshima", "鹿児島市": "Kagoshima", "鹿児島県": "Kagoshima",
    "八戸": "Hachinohe", "八戸市": "Hachinohe",
    "金沢": "Kanazawa", "金沢市": "Kanazawa",
    "長崎": "Nagasaki", "長崎市": "Nagasaki", "長崎県": "Nagasaki",
    "那覇": "Naha", "那覇市": "Naha",
    "松山": "Matsuyama", "松山市": "Matsuyama",
    "高松": "Takamatsu", "高松市": "Takamatsu",
    "宇都宮": "Utsunomiya", "宇都宮市": "Utsunomiya",
    "奈良": "Nara", "奈良市": "Nara", "奈良県": "Nara",
    "長野": "Nagano", "長野市": "Nagano", "長野県": "Nagano",
    "松本": "Matsumoto", "松本市": "Matsumoto",
    "軽井沢": "Karuizawa", "軽井沢町": "Karuizawa",
    "白馬": "Hakuba", "白馬村": "Hakuba", "北安曇郡": "Kitaazumi",
    "高山": "Takayama", "高山市": "Takayama",
    "箱根": "Hakone", "箱根町": "Hakone", "足柄下郡": "Ashigarashimo",
    "熱海": "Atami", "熱海市": "Atami",
    "鎌倉": "Kamakura", "鎌倉市": "Kamakura",
    "藤沢": "Fujisawa", "藤沢市": "Fujisawa",
    "小田原": "Odawara", "小田原市": "Odawara",
    "日光": "Nikko", "日光市": "Nikko",
    "別府": "Beppu", "別府市": "Beppu",
    "由布": "Yufu", "由布市": "Yufu", "湯布院": "Yufuin",
    "姫路": "Himeji", "姫路市": "Himeji",
    "倉敷": "Kurashiki", "倉敷市": "Kurashiki",
    "伊勢": "Ise", "伊勢市": "Ise",
    "志摩": "Shima", "志摩市": "Shima",
    "石垣": "Ishigaki", "石垣市": "Ishigaki",
    "宮古島": "Miyakojima", "宮古島市": "Miyakojima",
    "恩納": "Onna", "恩納村": "Onna", "国頭郡": "Kunigami",
    "名護": "Nago", "名護市": "Nago",
    "北谷": "Chatan", "北谷町": "Chatan", "中頭郡": "Nakagami",
    "豊見城": "Tomigusuku", "糸満": "Itoman",
    "富士河口湖": "Fujikawaguchiko", "富士河口湖町": "Fujikawaguchiko", "南都留郡": "Minamitsuru",
    "富士吉田": "Fujiyoshida", "富士吉田市": "Fujiyoshida",
    "伊豆": "Izu", "伊豆市": "Izu", "伊東": "Ito", "伊東市": "Ito", "下田": "Shimoda", "下田市": "Shimoda",
    "草津": "Kusatsu", "草津町": "Kusatsu", "吾妻郡": "Agatsuma",
    "湯沢": "Yuzawa", "湯沢町": "Yuzawa", "南魚沼郡": "Minamiuonuma",
    "妙高": "Myoko", "妙高市": "Myoko",
    "野沢温泉": "Nozawaonsen", "野沢温泉村": "Nozawaonsen",
    "山ノ内": "Yamanouchi", "山ノ内町": "Yamanouchi", "下高井郡": "Shimotakai",
    "淡路": "Awaji", "淡路市": "Awaji",
    "鳴門": "Naruto", "鳴門市": "Naruto",
    "高知": "Kochi", "高知市": "Kochi", "高知県": "Kochi",
    "徳島": "Tokushima", "徳島市": "Tokushima", "徳島県": "Tokushima",
    "和歌山": "Wakayama", "和歌山市": "Wakayama", "和歌山県": "Wakayama",
    "白浜": "Shirahama", "白浜町": "Shirahama", "西牟婁郡": "Nishimuro",
    "大津": "Otsu", "大津市": "Otsu",
    "甲府": "Kofu", "甲府市": "Kofu",
    "前橋": "Maebashi", "前橋市": "Maebashi",
    "高崎": "Takasaki", "高崎市": "Takasaki",
    "水戸": "Mito", "水戸市": "Mito",
    "つくば": "Tsukuba", "つくば市": "Tsukuba",
    "盛岡": "Morioka", "盛岡市": "Morioka",
    "秋田": "Akita", "秋田市": "Akita", "秋田県": "Akita",
    "山形": "Yamagata", "山形市": "Yamagata", "山形県": "Yamagata",
    "福島": "Fukushima", "福島市": "Fukushima", "福島県": "Fukushima",
    "郡山": "Koriyama", "郡山市": "Koriyama",
    "会津若松": "Aizuwakamatsu", "会津若松市": "Aizuwakamatsu",
    "青森": "Aomori", "青森市": "Aomori", "青森県": "Aomori",
    "弘前": "Hirosaki", "弘前市": "Hirosaki",
    "富山": "Toyama", "富山市": "Toyama", "富山県": "Toyama",
    "福井": "Fukui", "福井市": "Fukui", "福井県": "Fukui",
    "岐阜": "Gifu", "岐阜市": "Gifu", "岐阜県": "Gifu",
    "津": "Tsu", "津市": "Tsu",
    "鳥取": "Tottori", "鳥取市": "Tottori", "鳥取県": "Tottori",
    "松江": "Matsue", "松江市": "Matsue",
    "出雲": "Izumo", "出雲市": "Izumo",
    "山口": "Yamaguchi", "山口市": "Yamaguchi", "山口県": "Yamaguchi",
    "下関": "Shimonoseki", "下関市": "Shimonoseki",
    "佐賀": "Saga", "佐賀市": "Saga", "佐賀県": "Saga",
    "大分": "Oita", "大分市": "Oita", "大分県": "Oita",
    "宮崎": "Miyazaki", "宮崎市": "Miyazaki", "宮崎県": "Miyazaki",
    "佐世保": "Sasebo", "佐世保市": "Sasebo",
    "豊田": "Toyota", "豊田市": "Toyota",
    "岡崎": "Okazaki", "岡崎市": "Okazaki",
    "豊橋": "Toyohashi", "豊橋市": "Toyohashi",
    "四日市": "Yokkaichi", "四日市市": "Yokkaichi",
    "福山": "Fukuyama", "福山市": "Fukuyama",
    "尾道": "Onomichi", "尾道市": "Onomichi",
    "廿日市": "Hatsukaichi", "廿日市市": "Hatsukaichi",
    "久留米": "Kurume", "久留米市": "Kurume",
    "指宿": "Ibusuki", "指宿市": "Ibusuki",
    "霧島": "Kirishima", "霧島市": "Kirishima",
    "沖縄": "Okinawa", "沖縄市": "Okinawa", "沖縄県": "Okinawa",
    # Remaining prefectures
    "北海道": "Hokkaido", "岩手県": "Iwate", "宮城県": "Miyagi", "茨城県": "Ibaraki",
    "栃木県": "Tochigi", "群馬県": "Gunma", "神奈川県": "Kanagawa", "石川県": "Ishikawa",
    "山梨県": "Yamanashi", "愛知県": "Aichi", "三重県": "Mie", "滋賀県": "Shiga",
    "兵庫県": "Hyogo", "島根県": "Shimane", "香川県": "Kagawa", "愛媛県": "Ehime",
}

JP_PREFECTURES = {
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県", "茨城県", "栃木県", "群馬県",
    "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県",
    "岐阜県", "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県",
    "鳥取県", "島根県", "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県", "福岡県",
    "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
}

KR_CITY_MAP = {
    "서울": "Seoul", "서울시": "Seoul", "서울특별시": "Seoul",
    "부산": "Busan", "부산시": "Busan", "부산광역시": "Busan",
    "인천": "Incheon", "인천시": "Incheon", "인천광역시": "Incheon",
    "대구": "Daegu", "대구시": "Daegu", "대구광역시": "Daegu",
    "대전": "Daejeon", "대전시": "Daejeon", "대전광역시": "Daejeon",
    "광주": "Gwangju", "광주시": "Gwangju", "광주광역시": "Gwangju",
    "울산": "Ulsan", "울산시": "Ulsan", "울산광역시": "Ulsan",
    "세종": "Sejong", "세종시": "Sejong", "세종특별자치시": "Sejong",
    "수원": "Suwon", "수원시": "Suwon",
    "제주": "Jeju", "제주시": "Jeju", "제주특별자치도": "Jeju",
    "서귀포": "Seogwipo", "서귀포시": "Seogwipo",
    "경주": "Gyeongju", "경주시": "Gyeongju",
    "강릉": "Gangneung", "강릉시": "Gangneung",
    "속초": "Sokcho", "속초시": "Sokcho",
    "전주": "Jeonju", "전주시": "Jeonju",
    "여수": "Yeosu", "여수시": "Yeosu",
    "평창": "Pyeongchang", "평창군": "Pyeongchang",
    "춘천": "Chuncheon", "춘천시": "Chuncheon",
    "창원": "Changwon", "창원시": "Changwon",
    "성남": "Seongnam", "성남시": "Seongnam",
    "고양": "Goyang", "고양시": "Goyang",
    "용인": "Yongin", "용인시": "Yongin",
    "포항": "Pohang", "포항시": "Pohang",
    "거제": "Geoje", "거제시": "Geoje",
    "통영": "Tongyeong", "통영시": "Tongyeong",
    "남해": "Namhae", "남해군": "Namhae",
    "부여": "Buyeo", "부여군": "Buyeo",
    "안동": "Andong", "안동시": "Andong",
    "목포": "Mokpo", "목포시": "Mokpo",
    "순천": "Suncheon", "순천시": "Suncheon",
    "천안": "Cheonan", "천안시": "Cheonan",
    "청주": "Cheongju", "청주시": "Cheongju",
    "충주": "Chungju", "충주시": "Chungju",
    "원주": "Wonju", "원주시": "Wonju",
    "양양": "Yangyang", "양양군": "Yangyang",
    "강남": "Gangnam", "강남구": "Gangnam",
    "종로": "Jongno", "종로구": "Jongno",
    "마포": "Mapo", "마포구": "Mapo",
    "용산": "Yongsan", "용산구": "Yongsan",
    "송파": "Songpa", "송파구": "Songpa",
    "서초": "Seocho", "서초구": "Seocho",
    "해운대": "Haeundae", "해운대구": "Haeundae",
    "수영": "Suyeong", "수영구": "Suyeong",
    "중구": "Jung-gu",
    # Hanja forms sometimes seen in Korean records
    "首爾": "Seoul", "釜山": "Busan", "仁川": "Incheon", "大邱": "Daegu",
    "大田": "Daejeon", "光州": "Gwangju", "蔚山": "Ulsan", "濟州": "Jeju", "慶州": "Gyeongju",
}

TW_CITY_MAP = {
    "台北": "Taipei", "台北市": "Taipei", "臺北": "Taipei", "臺北市": "Taipei",
    "新北": "New Taipei", "新北市": "New Taipei",
    "台中": "Taichung", "台中市": "Taichung", "臺中": "Taichung", "臺中市": "Taichung",
    "台南": "Tainan", "台南市": "Tainan", "臺南": "Tainan", "臺南市": "Tainan",
    "高雄": "Kaohsiung", "高雄市": "Kaohsiung",
    "桃園": "Taoyuan", "桃園市": "Taoyuan", "桃園縣": "Taoyuan",
    "基隆": "Keelung", "基隆市": "Keelung",
    "新竹": "Hsinchu", "新竹市": "Hsinchu", "新竹縣": "Hsinchu",
    "嘉義": "Chiayi", "嘉義市": "Chiayi", "嘉義縣": "Chiayi",
    "花蓮": "Hualien", "花蓮市": "Hualien", "花蓮縣": "Hualien",
    "台東": "Taitung", "台東市": "Taitung", "台東縣": "Taitung", "臺東": "Taitung", "臺東市": "Taitung", "臺東縣": "Taitung",
    "宜蘭": "Yilan", "宜蘭市": "Yilan", "宜蘭縣": "Yilan",
    "屏東": "Pingtung", "屏東市": "Pingtung", "屏東縣": "Pingtung",
    "南投": "Nantou", "南投市": "Nantou", "南投縣": "Nantou",
    "彰化": "Changhua", "彰化市": "Changhua", "彰化縣": "Changhua",
    "雲林": "Yunlin", "雲林縣": "Yunlin",
    "苗栗": "Miaoli", "苗栗市": "Miaoli", "苗栗縣": "Miaoli",
    "澎湖": "Penghu", "澎湖縣": "Penghu", "馬公": "Magong", "馬公市": "Magong",
    "金門": "Kinmen", "金門縣": "Kinmen",
    "連江": "Lienchiang", "連江縣": "Lienchiang",
    "墾丁": "Kenting", "恆春": "Hengchun", "恆春鎮": "Hengchun",
    "日月潭": "Sun Moon Lake", "礁溪": "Jiaoxi", "礁溪鄉": "Jiaoxi",
    "淡水": "Tamsui", "淡水區": "Tamsui",
    "北投": "Beitou", "北投區": "Beitou",
    "瑞芳": "Ruifang", "瑞芳區": "Ruifang", "九份": "Jiufen",
    "羅東": "Luodong", "羅東鎮": "Luodong",
    "知本": "Zhiben", "鹿港": "Lukang",
}

CN_CITY_MAP = {
    "北京": "Beijing", "北京市": "Beijing",
    "上海": "Shanghai", "上海市": "Shanghai",
    "广州": "Guangzhou", "广州市": "Guangzhou", "廣州": "Guangzhou", "廣州市": "Guangzhou",
    "深圳": "Shenzhen", "深圳市": "Shenzhen",
    "成都": "Chengdu", "成都市": "Chengdu",
    "杭州": "Hangzhou", "杭州市": "Hangzhou",
    "西安": "Xi'an", "西安市": "Xi'an",
    "重庆": "Chongqing", "重庆市": "Chongqing", "重慶": "Chongqing", "重慶市": "Chongqing",
    "南京": "Nanjing", "南京市": "Nanjing",
    "苏州": "Suzhou", "苏州市": "Suzhou", "蘇州": "Suzhou", "蘇州市": "Suzhou",
    "武汉": "Wuhan", "武汉市": "Wuhan", "武漢": "Wuhan", "武漢市": "Wuhan",
    "厦门": "Xiamen", "厦门市": "Xiamen", "廈門": "Xiamen", "廈門市": "Xiamen",
    "青岛": "Qingdao", "青岛市": "Qingdao", "青島": "Qingdao", "青島市": "Qingdao",
    "大连": "Dalian", "大连市": "Dalian", "大連": "Dalian", "大連市": "Dalian",
    "三亚": "Sanya", "三亚市": "Sanya", "三亞": "Sanya", "三亞市": "Sanya",
    "海口": "Haikou", "海口市": "Haikou",
    "丽江": "Lijiang", "丽江市": "Lijiang", "麗江": "Lijiang", "麗江市": "Lijiang",
    "桂林": "Guilin", "桂林市": "Guilin",
    "大理": "Dali", "大理市": "Dali",
    "昆明": "Kunming", "昆明市": "Kunming",
    "长沙": "Changsha", "长沙市": "Changsha", "長沙": "Changsha", "長沙市": "Changsha",
    "珠海": "Zhuhai", "珠海市": "Zhuhai",
    "宁波": "Ningbo", "宁波市": "Ningbo", "寧波": "Ningbo", "寧波市": "Ningbo",
    "无锡": "Wuxi", "无锡市": "Wuxi", "無錫": "Wuxi", "無錫市": "Wuxi",
    "天津": "Tianjin", "天津市": "Tianjin",
    "沈阳": "Shenyang", "沈阳市": "Shenyang", "瀋陽": "Shenyang", "瀋陽市": "Shenyang",
    "哈尔滨": "Harbin", "哈尔滨市": "Harbin", "哈爾濱": "Harbin", "哈爾濱市": "Harbin",
    "济南": "Jinan", "济南市": "Jinan", "濟南": "Jinan", "濟南市": "Jinan",
    "郑州": "Zhengzhou", "郑州市": "Zhengzhou", "鄭州": "Zhengzhou", "鄭州市": "Zhengzhou",
    "福州": "Fuzhou", "福州市": "Fuzhou",
    "合肥": "Hefei", "合肥市": "Hefei",
    "佛山": "Foshan", "佛山市": "Foshan",
    "东莞": "Dongguan", "东莞市": "Dongguan", "東莞": "Dongguan", "東莞市": "Dongguan",
    "拉萨": "Lhasa", "拉萨市": "Lhasa", "拉薩": "Lhasa", "拉薩市": "Lhasa",
    "乌鲁木齐": "Urumqi", "乌鲁木齐市": "Urumqi", "烏魯木齊": "Urumqi",
    "香港": "Hong Kong", "香港特別行政區": "Hong Kong", "香港特别行政区": "Hong Kong",
    "澳门": "Macau", "澳門": "Macau", "澳門特別行政區": "Macau", "澳门特别行政区": "Macau",
}


# ---------------- Pure-Python Kana -> Hepburn & Hangul -> RR ----------------
_KANA_DIGRAPHS = {
    "きゃ": "kya", "きゅ": "kyu", "きょ": "kyo",
    "しゃ": "sha", "しゅ": "shu", "しょ": "sho",
    "ちゃ": "cha", "ちゅ": "chu", "ちょ": "cho",
    "にゃ": "nya", "にゅ": "nyu", "にょ": "nyo",
    "ひゃ": "hya", "ひゅ": "hyu", "ひょ": "hyo",
    "みゃ": "mya", "みゅ": "myu", "みょ": "myo",
    "りゃ": "rya", "りゅ": "ryu", "りょ": "ryo",
    "ぎゃ": "gya", "ぎゅ": "gyu", "ぎょ": "gyo",
    "じゃ": "ja", "じゅ": "ju", "じょ": "jo",
    "びゃ": "bya", "びゅ": "byu", "びょ": "byo",
    "ぴゃ": "pya", "ぴゅ": "pyu", "ぴょ": "pyo",
    "ふぁ": "fa", "ふぃ": "fi", "ふぇ": "fe", "ふぉ": "fo",
    "てぃ": "ti", "でぃ": "di", "とぅ": "tu", "どぅ": "du",
    "うぃ": "wi", "うぇ": "we", "うぉ": "wo",
    "ゔぁ": "va", "ゔぃ": "vi", "ゔぇ": "ve", "ゔぉ": "vo",
    "しぇ": "she", "じぇ": "je", "ちぇ": "che",
}

_KANA_MONO = {
    "あ": "a", "い": "i", "う": "u", "え": "e", "お": "o",
    "か": "ka", "き": "ki", "く": "ku", "け": "ke", "こ": "ko",
    "さ": "sa", "し": "shi", "す": "su", "せ": "se", "そ": "so",
    "た": "ta", "ち": "chi", "つ": "tsu", "て": "te", "と": "to",
    "な": "na", "に": "ni", "ぬ": "nu", "ね": "ne", "の": "no",
    "は": "ha", "ひ": "hi", "ふ": "fu", "へ": "he", "ほ": "ho",
    "ま": "ma", "み": "mi", "む": "mu", "め": "me", "も": "mo",
    "や": "ya", "ゆ": "yu", "よ": "yo",
    "ら": "ra", "り": "ri", "る": "ru", "れ": "re", "ろ": "ro",
    "わ": "wa", "ゐ": "i", "ゑ": "e", "を": "o", "ん": "n",
    "が": "ga", "ぎ": "gi", "ぐ": "gu", "げ": "ge", "ご": "go",
    "ざ": "za", "じ": "ji", "ず": "zu", "ぜ": "ze", "ぞ": "zo",
    "だ": "da", "ぢ": "ji", "づ": "zu", "で": "de", "ど": "do",
    "ば": "ba", "び": "bi", "ぶ": "bu", "べ": "be", "ぼ": "bo",
    "ぱ": "pa", "ぴ": "pi", "ぷ": "pu", "ぺ": "pe", "ぽ": "po",
    "ゔ": "v",
    "ぁ": "a", "ぃ": "i", "ぅ": "u", "ぇ": "e", "ぉ": "o",
    "ゃ": "ya", "ゅ": "yu", "ょ": "yo",
}


def _katakana_to_hiragana(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if 0x30A1 <= o <= 0x30F6:
            out.append(chr(o - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def kana_to_hepburn(text: str) -> str:
    s = _katakana_to_hiragana(text or "")
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch in (" ", "\t", "-", "・", "·"):
            out.append(" ")
            i += 1
            continue
        if ch == "ー":
            i += 1
            continue
        if ch == "っ":
            # Sokuon: double next consonant
            nxt = ""
            if i + 2 <= len(s) and s[i + 1:i + 3] in _KANA_DIGRAPHS:
                nxt = _KANA_DIGRAPHS[s[i + 1:i + 3]]
            elif i + 1 < len(s) and s[i + 1] in _KANA_MONO:
                nxt = _KANA_MONO[s[i + 1]]
            if nxt:
                out.append("t" if nxt.startswith("ch") else nxt[0])
            i += 1
            continue
        if i + 2 <= len(s) and s[i:i + 2] in _KANA_DIGRAPHS:
            out.append(_KANA_DIGRAPHS[s[i:i + 2]])
            i += 2
            continue
        if ch in _KANA_MONO:
            out.append(_KANA_MONO[ch])
        else:
            out.append(ch)
        i += 1
    res = re.sub(r"\s+", " ", "".join(out)).strip()
    return res.title() if res else ""


_HANGUL_LEAD = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h"]
_HANGUL_VOWEL = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae", "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i"]
_HANGUL_TAIL = ["", "k", "k", "k", "n", "n", "n", "t", "l", "l", "l", "l", "l", "l", "l", "l", "m", "p", "p", "t", "t", "ng", "t", "t", "k", "t", "p", "t"]


def hangul_to_roman(text: str) -> str:
    out = []
    for ch in text or "":
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            lead = idx // 588
            vowel = (idx % 588) // 28
            tail = idx % 28
            out.append(_HANGUL_LEAD[lead] + _HANGUL_VOWEL[vowel] + _HANGUL_TAIL[tail])
        else:
            out.append(ch)
    res = re.sub(r"\s+", " ", "".join(out)).strip()
    return res.title() if res else ""


# ---------------- GeoNames Loader ----------------
_GEONAMES_CACHE: dict[str, dict[tuple[str, str], tuple[tuple[int, int], str]]] = {}


def _clean_geonames_ascii(name: str, cc: str) -> str:
    s = re.sub(r"\s+", " ", (name or "").strip())
    if cc == "JP":
        s = re.sub(r"(?:-shi|-gun|-cho|-machi|-mura|\s+Shi|\s+Gun|\s+District|\s+Subprefecture)$", "", s, flags=re.I)
    elif cc in ("KR", "TW", "CN"):
        s = re.sub(r"(?:-si|-gun|\s+City|\s+District|\s+County)$", "", s, flags=re.I)
    return s.strip()


def load_geonames_lookup(geonames_dir: str | None) -> dict[tuple[str, str], tuple[tuple[int, int], str]]:
    """Load official GeoNames TSV files (cities15000.txt, JP.txt, KR.txt, TW.txt, CN.txt, etc.).
    Maps (country_code_or_star, exact_alt_name) -> ((feature_priority, population), english_name).
    """
    if not geonames_dir:
        return {}
    key = os.path.abspath(geonames_dir)
    if key in _GEONAMES_CACHE:
        return _GEONAMES_CACHE[key]
    lookup: dict[tuple[str, str], tuple[tuple[int, int], str]] = {}
    if not os.path.isdir(geonames_dir):
        _GEONAMES_CACHE[key] = lookup
        return lookup

    preferred_files = ["cities15000.txt", "cities5000.txt", "cities1000.txt", "JP.txt", "KR.txt", "TW.txt", "CN.txt", "HK.txt", "MO.txt"]
    seen_files = []
    for fname in preferred_files:
        fp = os.path.join(geonames_dir, fname)
        if os.path.isfile(fp):
            seen_files.append(fp)
    if not seen_files:
        for fname in sorted(os.listdir(geonames_dir)):
            if fname.endswith(".txt") and not fname.startswith("readme"):
                seen_files.append(os.path.join(geonames_dir, fname))

    for fp in seen_files:
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if not line or line.startswith("#"):
                        continue
                    cols = line.rstrip("\r\n").split("\t")
                    if len(cols) < 15:
                        continue
                    name = (cols[1] or "").strip()
                    asciiname = (cols[2] or "").strip() or name
                    alts = (cols[3] or "").strip()
                    fclass = (cols[6] or "").strip()
                    fcode = (cols[7] or "").strip()
                    cc = normalize_country_code(cols[8])
                    try:
                        pop = int(cols[14] or 0)
                    except ValueError:
                        pop = 0
                    if not cc or not asciiname:
                        continue
                    # Prefer populated places (P) and admin subdivisions (A) over mountains/stations
                    fprio = 3 if fclass == "P" else (2 if fclass == "A" else 0)
                    if fcode in ("PPLC", "PPLA", "ADM1"):
                        fprio += 1
                    eng = _clean_geonames_ascii(asciiname, cc)
                    if not eng or has_east_asian_script(eng):
                        continue
                    rank = (fprio, pop)
                    candidates_keys = [name, asciiname]
                    if alts:
                        candidates_keys.extend(a.strip() for a in alts.split(",") if a.strip())
                    for alt in candidates_keys:
                        for scope in (cc, "*"):
                            k = (scope, alt)
                            prev = lookup.get(k)
                            if prev is None or rank > prev[0]:
                                lookup[k] = (rank, eng)
        except Exception:
            continue

    _GEONAMES_CACHE[key] = lookup
    return lookup


# ---------------- Clean administrative artifacts & resolve_city_name ----------------
CITY_WARNINGS: list[dict[str, str]] = []

_ADMIN_PREFIX_RE = re.compile(
    r"^(?:Municipality\s+of|City\s+of|Town\s+of|Borough\s+of|Comune\s+di|Citt[àa]\s+di|"
    r"Ville\s+de|Mairie\s+de|Ciudad\s+de|Ayuntamiento\s+de|Stadt(?:gemeinde)?|Gemeinde|"
    r"Gemeente|Gmina|Obec|M[ěe]sto)\s+",
    re.I | re.U,
)
# Only strip safe unambiguous administrative wrappers; keep "Mexico City", "New York City", etc.
_SAFE_SUFFIX_ROMAN_RE = re.compile(r"(?:-shi|-gun|-cho|-machi|-mura|\s+Subprefecture)$", re.I)


def _strip_jp_prefecture_prefix(s: str) -> str:
    for pref in JP_PREFECTURES:
        if s.startswith(pref) and len(s) > len(pref):
            return s[len(pref):].strip()
    return s


def _lookup_curated_cjk(raw: str, cc: str) -> str | None:
    tables_by_cc = {
        "JP": [JP_CITY_MAP],
        "KR": [KR_CITY_MAP],
        "TW": [TW_CITY_MAP],
        "CN": [CN_CITY_MAP],
        "HK": [CN_CITY_MAP],
        "MO": [CN_CITY_MAP],
    }
    tables = tables_by_cc.get(cc, [JP_CITY_MAP, TW_CITY_MAP, KR_CITY_MAP, CN_CITY_MAP])

    variants = [raw]
    if cc in ("JP", ""):
        stripped_pref = _strip_jp_prefecture_prefix(raw)
        if stripped_pref != raw:
            variants.append(stripped_pref)
        # Handle e.g. "札幌市中央区" -> "札幌市"
        m_city = re.match(r"^([\u4e00-\u9fff\u3040-\u30ff]{2,8}?[市郡])", stripped_pref)
        if m_city:
            variants.append(m_city.group(1))
    if cc in ("KR", ""):
        stripped_prov = re.sub(r"^(?:경기도|강원도|강원특별자치도|충청북도|충청남도|전라북도|전북특별자치도|전라남도|경상북도|경상남도|제주특별자치도)\s*", "", raw)
        if stripped_prov != raw:
            variants.append(stripped_prov)

    for v in variants:
        for tbl in tables:
            if v in tbl:
                return tbl[v]
        # Strip trailing single CJK admin suffix (市, 区, 區, 町, 村, 郡, 県, 縣, 府, 시, 군, 구)
        v2 = re.sub(r"(?:특별시|광역시|특별자치시|특별자치도|総合振興局|振興局|[市区區町村郡県縣府省州시군구읍면동])$", "", v).strip()
        if v2 and v2 != v:
            for tbl in tables:
                if v2 in tbl:
                    return tbl[v2]
    return None


def _lookup_geonames_cjk(raw: str, cc: str, geonames: dict | None) -> str | None:
    if not geonames:
        return None
    variants = [raw]
    stripped_pref = _strip_jp_prefecture_prefix(raw)
    if stripped_pref != raw:
        variants.append(stripped_pref)
    v_no_suf = re.sub(r"(?:특별시|광역시|특별자치시|総合振興局|振興局|[市区區町村郡県縣府省시군구])$", "", stripped_pref).strip()
    if v_no_suf and v_no_suf != stripped_pref:
        variants.append(v_no_suf)
    scopes = [cc] if cc else ["JP", "KR", "TW", "CN", "*"]
    for v in variants:
        for sc in scopes:
            hit = geonames.get((sc, v))
            if hit:
                return hit[1]
    return None


def _pykakasi_jp(raw: str) -> str | None:
    if _pykakasi is None:
        return None
    try:
        kks = _pykakasi.kakasi()
        tokens = kks.convert(raw)
        joined = "".join(t.get("hepburn", "") for t in tokens).strip()
        joined = re.sub(r"(?:shi|gun|ken|fu|ku|cho|machi|mura)$", "", joined, flags=re.I).strip()
        if joined and not has_east_asian_script(joined):
            return joined.title()
    except Exception:
        return None
    return None


def resolve_city_name(
    raw_city: str | None,
    cc: str | None = "",
    *,
    geonames: dict | None = None,
    geonames_dir: str | None = None,
    warnings: list | None = None,
    apply_exonym: bool = True,
) -> str:
    """Resolve and clean a city name for English display.

    Guarantees that CJK / Japanese Kana / Korean Hangul place names NEVER fall
    through blindly to `unidecode()` (preventing Mandarin Pinyin like
    "Kong Zhi Jun" for Japanese "空知郡").
    """
    raw = unicodedata.normalize("NFKC", str(raw_city or "")).strip(" \t\r\n,;/|")
    if not raw:
        return ""
    norm_cc = normalize_country_code(cc)
    if geonames is None and geonames_dir:
        geonames = load_geonames_lookup(geonames_dir)

    # 1. East Asian scripts (CJK, Kana, Hangul) — NEVER blind unidecode!
    if has_east_asian_script(raw):
        # Split bilingual forms like "札幌市 / Sapporo" or "Sapporo (札幌市)"
        latin_part = re.findall(r"[A-Za-z][A-Za-z\s\-']{2,}", raw)
        if latin_part and not re.search(r"\b(?:Shi|Jun|Xian|Qu)\b", latin_part[0]):
            cand_lat = latin_part[0].strip()
            if cand_lat:
                return resolve_city_name(cand_lat, norm_cc, geonames=geonames, warnings=warnings, apply_exonym=apply_exonym)

        # Clean whitespace/commas around CJK parts
        parts = [p.strip() for p in re.split(r"[,/]+", raw) if p.strip()]
        for part in parts:
            gn = _lookup_geonames_cjk(part, norm_cc, geonames)
            if gn:
                return gn
            cur = _lookup_curated_cjk(part, norm_cc)
            if cur:
                return cur

        # Pure Kana -> Hepburn (Japan)
        if (norm_cc in ("JP", "")) and is_pure_kana(raw):
            hep = kana_to_hepburn(re.sub(r"[市町区村郡]$", "", raw))
            if hep:
                return hep

        # Pure Hangul -> Korean Revised Romanization
        if (norm_cc in ("KR", "")) and is_pure_hangul(raw):
            base_kr = re.sub(r"(?:특별시|광역시|특별자치시|특별자치도|[시군구읍면동])$", "", raw).strip() or raw
            rom = hangul_to_roman(base_kr)
            if rom:
                return rom

        # Optional pykakasi fallback for JP only
        if norm_cc == "JP":
            pk = _pykakasi_jp(_strip_jp_prefecture_prefix(raw))
            if pk:
                return pk

        # Mainland China (CN) fallback if geonames/curated missed it (strip suffix first)
        if norm_cc == "CN":
            base_cn = re.sub(r"(?:市|区|县|省|自治区)$", "", raw).strip() or raw
            py_raw = safe_unidecode(base_cn).strip()
            if py_raw:
                # Join syllables cleanly into single capitalized word (e.g. "Hang Zhou" -> "Hangzhou")
                joined = "".join(w.lower() for w in py_raw.split() if w.isalpha()).capitalize()
                if joined:
                    return joined

        # Unresolved JP / KR / TW / unknown CJK: log warning and NEVER invent Pinyin!
        w_entry = {"raw_city": raw, "country_code": norm_cc, "reason": "unresolved_cjk"}
        if warnings is not None:
            warnings.append(w_entry)
        CITY_WARNINGS.append(w_entry)
        return raw

    # 2. Greek
    if _RE_GREEK.search(raw):
        return greek(raw)

    # 3. Clean administrative artifacts on Latin/other names without damaging accented Latin
    cleaned = _ADMIN_PREFIX_RE.sub("", raw).strip()
    if norm_cc in ("JP", "KR", "TW", "CN"):
        cleaned = _SAFE_SUFFIX_ROMAN_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;-")
    if not cleaned:
        cleaned = raw

    # 4. Non-CJK scripts beyond Latin Extended-B (e.g., Cyrillic, Arabic, Thai)
    # Preserve Latin Extended-A/B (<= 0x24F) and Latin Extended Additional (0x1E00..0x1EFF)
    if any(ord(ch) > 0x24F and not (0x1E00 <= ord(ch) <= 0x1EFF) for ch in cleaned):
        cleaned = safe_unidecode(cleaned).strip().title()

    if cleaned.isupper() or cleaned.islower():
        cleaned = cleaned.title()

    if apply_exonym:
        k0 = slugify(cleaned, separator=" ")
        cleaned = EXONYM.get(k0, cleaned)
    return cleaned


def latinize(c: str, cc: str = "") -> str:
    """Transliterate Greek/Cyrillic/CJK safely while preserving accented Latin names.
    CJK/Kana/Hangul names NEVER fall through to unidecode() Pinyin.
    """
    if not c:
        return ""
    if has_east_asian_script(c):
        return resolve_city_name(c, cc, apply_exonym=False)
    if _RE_GREEK.search(c):
        return greek(c)
    if any(ord(ch) > 0x24F and not (0x1E00 <= ord(ch) <= 0x1EFF) for ch in c):
        return safe_unidecode(c).strip().title()
    return c


def ckey(c: str, cc: str = "") -> str:
    resolved = resolve_city_name(c, cc, apply_exonym=False)
    return slugify(resolved, separator=" ")


def badge(c: dict, a: list[dict]) -> str:
    if any(x.get("assoc_kind") == "accredited" for x in a) or c.get("certification"):
        return "certified"
    if any(x.get("assoc_kind") == "association_listing" for x in a):
        return "association"
    if c.get("status") == "guest_review":
        return "guest_review"
    if any(x.get("assoc_kind") == "member_recommendation" for x in a):
        return "association_member"
    return "official"


def geo(lat, lon) -> dict:
    """Eksik ülke/şehir için çevrimdışı ters coğrafi kodlama (GeoNames)."""
    if _rg is None:
        return {}
    try:
        return _rg.search([(float(lat), float(lon))], mode=1, verbose=False)[0]
    except Exception:
        return {}


# Otel adı yerine zincir/marka adı gelen kayıtlar: doğru ad bilinmediği için yayınlanmaz (sonra düzeltilecek)
BRAND_ONLY = {
    "relais & châteaux", "relais & chateaux", "autograph collection", "meliá hotels & resorts",
    "melia hotels & resorts", "hotels and more gmbh", "my hotel", "marriott", "hilton",
    "ihg", "radisson", "accor", "best western", "leonardo hotels", "nh hotels",
    "premier inn", "hyatt", "sheraton", "westin",
}

_SMALL = {"and", "of", "the", "at", "by", "on", "de", "la", "del", "di", "le", "les", "du", "da", "in"}


def name_from_url(web: str, brand: str) -> str:
    """Marka adlı kayıtta otelin gerçek adını zincir sitesinin URL'sinden çıkar."""
    path = re.sub(r"[?#].*", "", web or "").rstrip("/")
    m = (
        re.search(r"relaischateaux\.com/.*/hotel/([a-z0-9-]+)$", path)
        or re.search(r"marriott\.com/.*/hotels/[a-z]{5}-([a-z0-9-]+)(?:/overview)?$", path)
        or re.search(r"melia\.com/.*/hotels/[a-z-]+/[a-z-]+/([a-z0-9-]+)$", path)
        or re.search(r"premierinn\.com/.*/([a-z0-9-]+)\.html$", path)
    )
    if not m:
        return ""
    words = m.group(1).split("-")
    t = " ".join(
        w if w in _SMALL and i else (w.upper() if re.fullmatch(r"[a-z]\d+|j\d+", w) else w.capitalize())
        for i, w in enumerate(words)
    )
    if "premierinn" in path:
        t = "Premier Inn " + t
    return t


def _dom(u: str) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", u or "").split("/")[0].lower())


_GEN = {
    "hotel", "hotels", "house", "lodge", "resort", "guest", "guesthouse", "apartments",
    "suites", "villa", "casa", "park", "pension", "albergo", "hostel", "motel", "garni",
    "residence", "locanda", "camping", "farm", "cottage", "manor", "the",
}


def _km(a: float, b: float, c: float, d: float) -> float:
    p = math.radians
    return 12742 * math.asin(
        math.sqrt(math.sin(p(c - a) / 2) ** 2 + math.cos(p(a)) * math.cos(p(c)) * math.sin(p(d - b) / 2) ** 2)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build site/*.json from pipeline outputs.")
    parser.add_argument("combined_files", nargs="*", help="combined*.jsonl files")
    parser.add_argument("--work-dir", default=os.environ.get("GFW", "/home/claude/work"), help="Pipeline working dir (GFW)")
    parser.add_argument("--geonames-dir", default=os.environ.get("GFHOTEL_GEONAMES_DIR") or os.environ.get("GEONAMES_DIR", ""), help="Optional GeoNames TSV dir")
    args = parser.parse_args(argv)

    import pandas as pd  # lazy import so helper functions work standalone

    W = args.work_dir
    checked = datetime.date.today().isoformat()
    geonames = load_geonames_lookup(args.geonames_dir) if args.geonames_dir else {}
    warnings_log: list[dict[str, str]] = []

    H = pd.read_parquet(
        f"{W}/out/hotels.parquet",
        columns=["id", "name", "country", "locality", "region", "address", "lat", "lon", "website"],
    ).set_index("id")

    items = {}
    for p in ["val_full.jsonl", "val_assoc.jsonl"] + [f for f in os.listdir(W) if f.startswith("val_extra")]:
        fp = f"{W}/{p}"
        if os.path.exists(fp):
            with open(fp, encoding="utf-8") as f:
                for l in f:
                    if l.strip():
                        r = json.loads(l)
                        items.setdefault(r["uid"], r)

    comb = {}
    in_files = args.combined_files or [f"{W}/combined.jsonl"]
    for p in in_files:
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for l in f:
                    if l.strip():
                        x = json.loads(l)
                        comb[x["uid"]] = x

    assoc = collections.defaultdict(list)
    assoc_path = f"{W}/assoc/assoc_matches.jsonl"
    if os.path.exists(assoc_path):
        with open(assoc_path, encoding="utf-8") as f:
            for l in f:
                if l.strip():
                    x = json.loads(l)
                    key = x["hotel_id"] or "assoc:" + x["source_url"]
                    assoc[key].append(x)

    review_path = f"{W}/review.json"
    review = json.load(open(review_path, encoding="utf-8")) if os.path.exists(review_path) else {}

    clean = lambda v: "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()

    hotels, used = [], set()
    for uid, c in comb.items():
        if c.get("status") not in ("listed", "guest_review") or review.get(uid) == "drop":
            continue
        r = items.get(uid, {})
        a = assoc.get(uid, [])
        if uid in H.index:
            o = H.loc[uid]
            name, cc, city, region, addr, lat, lon, web = (
                o["name"], o["country"], o["locality"], o["region"],
                o["address"], o["lat"], o["lon"], o["website"],
            )
        elif a:
            x = a[0]
            name, cc, city, region, addr, web = (
                x["assoc_name"], "", "", "", x.get("assoc_address", ""), (x.get("assoc_web") or [""])[0],
            )
            lat, lon = float(x["assoc_lat"]), float(x["assoc_lon"])
            m = re.search(r"\d{4,5}\s+([^,]+)", addr or "")
            city = m.group(1).strip() if m else ""
        else:
            continue

        city, region, addr, web, cc = clean(city), clean(region), clean(addr), clean(web), normalize_country_code(clean(cc))
        if str(name).strip().lower() in BRAND_ONLY:
            name = name_from_url(web, str(name))
            if not name:
                continue

        city = city or ("" if re.match(r"^[A-Z]{2}-\w+$", region or "") else region)
        if not cc or not city:
            g = geo(lat, lon)
            cc = cc or normalize_country_code(g.get("cc", ""))
            city = city or g.get("name", "")

        if city:
            city_warns: list[dict[str, str]] = []
            resolved_city = resolve_city_name(city, cc, geonames=geonames, warnings=city_warns, apply_exonym=True)
            # If unresolved CJK/Kana/Hangul remains, try coordinate-based GeoNames fallback before warning
            if has_east_asian_script(resolved_city):
                g = geo(lat, lon)
                g_name = clean(g.get("name", ""))
                if g_name and not has_east_asian_script(g_name):
                    resolved_city = resolve_city_name(g_name, cc or g.get("cc", ""), geonames=geonames, apply_exonym=True)
                else:
                    for cw in city_warns:
                        cw["uid"] = uid
                        warnings_log.append(cw)
            city = resolved_city

        name = re.sub(r"\*+\+?", "", str(name)).strip()
        base = slugify(f"{name} {city}")[:80] or slugify(uid)
        slug, k = base, 2
        while slug in used:
            slug, k = f"{base}-{k}", k + 1
        used.add(slug)

        ev = r.get("items", [{}])[0] if r else {}
        country_name = cname(cc)
        c_slug = slugify(f"{ckey(city, cc)}-{cc}") if city and not has_east_asian_script(city) else ""
        hotels.append(dict(
            id=uid,
            slug=slug,
            name=name,
            city=city,
            city_slug=c_slug,
            country_code=cc,
            country=country_name,
            region=region or "",
            address=addr or "",
            lat=round(float(lat), 6),
            lon=round(float(lon), 6),
            website=web or "",
            badge=badge(c, a),
            scope=c.get("scope", []),
            cross_contamination=c.get("cross_contamination", ""),
            certification=c.get("certification", "") or "; ".join(sorted({x["source"] for x in a if x.get("assoc_kind") == "accredited"})),
            quote=c.get("quote", ""),
            evidence_url=ev.get("url", ""),
            associations=[dict(name=x["source"], url=x["source_url"], kind=x["assoc_kind"]) for x in a],
            checked=checked,
            stay22=dict(
                hotelname=name,
                address=", ".join(p for p in [city, country_name] if p),
                link_template="https://www.stay22.com/allez/roam?aid={AID}&hotelname=" + quote(name)
                + "&address=" + quote(", ".join(p for p in [city, country_name] if p)),
            ),
        ))

    # Aynı ad + aynı şehirde iki kayıt: biri başka bir sitenin (aracı/rehber) alan adını kullanıyorsa onu at
    _grp = collections.defaultdict(list)
    for h in hotels:
        if h["city_slug"]:
            _grp[(h["name"].lower().strip(), h["city_slug"])].append(h)
    _drop = set()
    for g in _grp.values():
        if len(g) < 2 or len({_dom(h["website"]) for h in g}) < 2:
            continue
        toks = lambda h: [t for t in re.findall(r"[a-z]{4,}", safe_unidecode(h["name"].lower())) if t not in _GEN and t not in h["city_slug"]]
        own = [h for h in g if any(t in _dom(h["website"]) for t in toks(h))]
        if own:
            _drop |= {h["id"] for h in g if h not in own}
    if _drop:
        print("duplicates dropped:", len(_drop))
        hotels = [h for h in hotels if h["id"] not in _drop]

    # Aynı adlı farklı şehirler (Ashland OR / Ashland NH): 60 km'den fazla yayılıyorsa admin1 eklenir.
    _bys = collections.defaultdict(list)
    for h in hotels:
        h["admin1"] = ""
        if h["city_slug"]:
            _bys[h["city_slug"]].append(h)
    _split = 0
    for _, v in _bys.items():
        if len(v) < 2 or _rg is None:
            continue
        mla, mlo = statistics.median(x["lat"] for x in v), statistics.median(x["lon"] for x in v)
        if max(_km(x["lat"], x["lon"], mla, mlo) for x in v) <= 60:
            continue
        a1 = {x["id"]: resolve_city_name(geo(x["lat"], x["lon"]).get("admin1", ""), x["country_code"], geonames=geonames, apply_exonym=False) for x in v}
        if len(set(a1.values())) < 2:
            continue
        _split += 1
        for x in v:
            x["admin1"] = a1[x["id"]]
            x["city_slug"] = slugify(f"{ckey(x['city'], x['country_code'])}-{a1[x['id']]}-{x['country_code']}")
            addr = ", ".join(p for p in [x["city"], x["admin1"], x["country"]] if p)
            x["stay22"] = dict(
                hotelname=x["name"],
                address=addr,
                link_template="https://www.stay22.com/allez/roam?aid={AID}&hotelname=" + quote(x["name"]) + "&address=" + quote(addr),
            )
    print("same-name city groups split by region:", _split)

    cities = collections.defaultdict(list)
    for h in hotels:
        if h["city"] and h["city_slug"]:
            cities[(h["city_slug"], h["country_code"], h["country"])].append(h)
    city_rows = [
        dict(
            slug=k[0],
            name=collections.Counter(x["city"] for x in v).most_common(1)[0][0],
            admin1=collections.Counter(x["admin1"] for x in v).most_common(1)[0][0],
            country_code=k[1],
            country=k[2],
            hotel_count=len(v),
            lat=round(sum(x["lat"] for x in v) / len(v), 5),
            lon=round(sum(x["lon"] for x in v) / len(v), 5),
            stay22_map="https://www.stay22.com/embed/gm?aid={AID}"
            + f"&lat={sum(x['lat'] for x in v)/len(v):.5f}&lng={sum(x['lon'] for x in v)/len(v):.5f}",
        )
        for k, v in cities.items()
    ]
    city_rows.sort(key=lambda x: -x["hotel_count"])
    countries = collections.Counter((h["country_code"], h["country"]) for h in hotels if h["country_code"])

    os.makedirs(f"{W}/site", exist_ok=True)
    with open(f"{W}/site/hotels.json", "w", encoding="utf-8") as f:
        json.dump(hotels, f, ensure_ascii=False)
    with open(f"{W}/site/cities.json", "w", encoding="utf-8") as f:
        json.dump(city_rows, f, ensure_ascii=False)
    with open(f"{W}/site/countries.json", "w", encoding="utf-8") as f:
        json.dump([dict(code=k[0], name=k[1], hotel_count=v) for k, v in countries.most_common()], f, ensure_ascii=False)
    if warnings_log:
        with open(f"{W}/site/city_warnings.json", "w", encoding="utf-8") as f:
            json.dump(warnings_log, f, ensure_ascii=False, indent=2)
        print(f"WARNING: {len(warnings_log)} unresolved CJK city names logged to {W}/site/city_warnings.json")

    print(f"hotels={len(hotels)} cities={len(city_rows)} countries={len(countries)}", collections.Counter(h["badge"] for h in hotels))
    print("top cities:", [(c["name"], c["country_code"], c["hotel_count"]) for c in city_rows[:12]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
