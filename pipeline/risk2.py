"""Ek risk kuralları (5 Aralık denetiminden): kanıt metni/URL'sine bakar, isabet eden kuralların listesini döner."""
import re
from urllib.parse import urlparse

R_URL = {
    "url_restaurant_guide": r"/(restaurants?|ristoranti|restaurantes|dining-guide|where-to-eat|things-to-do|a-voir-a-faire|offres|cosa-fare|eat-and-drink-nearby|local-area|insider-tips?|sightseeing|recommended[a-z-]*|places-to-eat|explore|area-guide|nearby|mountain-news)(/|-|\.|$)",
    "url_event_catering": r"(wedding|matrimon|hochzeit|boda|party-food|catering|banquet|bankiet|conference|meeting|tagung|funeral|christmas|xmas|weihnacht|natale|festive|valentine|/events?/|event-menu)",
    "url_blog_slug": r"(/blog/\d{4}/|/\d{4}/\d{2}/|/\d{3,}/[a-z0-9-]{25,}|/[a-z0-9]+(-[a-z0-9]+){7,}/?$)",
    "url_listing_other": r"/(alloggio|accommodation|noclegi|hotels?|unterkunft|alojamiento|hebergement)/[a-z0-9-]+/[a-z0-9-]+",
}
R_TXT = {
    "txt_spam_template": r"(See details\s*BG\.|\bBG\.\d{3,}|Dining Experience\s*[—-]|The Perfect Pot For Every Preparation)",
    "txt_distance": r"\b\d+(?:[.,]\d+)?\s?(?:Miles?|mi|KM|km)\b",
    "txt_third_party": r"(on Google|TripAdvisor|Open in Google Maps|\(\d[\d,.]* reviews\)|locally owned|popular with locals)",
    "txt_placeholder": r"(Tell people more about the items|lorem ipsum|この料理の説明を入力|enter (?:a|the) description|sample menu item)",
    "txt_cannot": r"(cannot (?:cater|guarantee|offer) gluten|no (?:celiac|coeliac|gluten[- ]free) menu|bring (?:your|their) own gluten|non (?:abbiamo|disponiamo)[^.]{0,40}(?:celiac|senza glutine)|kein(?:e|en)? glutenfrei)",
}
CR = {k: re.compile(v, re.I) for k, v in {**R_URL, **R_TXT}.items()}


def risk2(row):
    """row: val_* satırı (name, locality, website, items[{url, snippet}])."""
    out = set()
    items = row.get("items") or []
    for it in items:
        path = urlparse(it.get("url", "")).path.lower()
        for k in R_URL:
            if CR[k].search(path): out.add(k)
        for k in R_TXT:
            if CR[k].search(it.get("snippet", "")): out.add(k)
    name = (row.get("name") or "").strip()
    dom = urlparse(row.get("website") or "").netloc.lower()
    if re.search(r"\b(bar|pub|konsortium|consortium|ski area|skiing|restaurant|ristorante|pizzeria|café|cafe)\b", name, re.I) or re.match(r"(www\.)?(restaurang|restaurant|ristorante|pizzeria)", dom):
        out.add("name_not_lodging")
    if "!!" in name or (row.get("locality") and name.lower() == str(row["locality"]).lower()):
        out.add("name_is_place_or_junk")
    return sorted(out)
