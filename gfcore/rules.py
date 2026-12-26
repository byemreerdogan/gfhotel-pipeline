"""Single canonical rule engine for Gluten Free Hotel Index (B1-B15, D3, §4.3).

Consolidates rules previously scattered across risk2.py, combine.py, quality_gate.py,
and deep_audit.py.

Hard invariants:
- `confidence` is NEVER read or used in any decision (B10).
- Positive-with-warning ("not a gluten-free kitchen, however we offer GF options") stays
  positive with `cross_contamination='warning_stated'` and its exact `warning_quote` (B5, B14).
- Verbatim quotes only (B8): any LLM quote not appearing verbatim in stored page text is rejected.
- Every scope tag must be grounded in actual evidence text (B15).
"""
from __future__ import annotations

import difflib
import html
import re
import unicodedata
import urllib.parse
from typing import Any

from gfcore.extract import (
    LODGING_LD_TYPES,
    NAMED_OTHER_VENUE_RE,
    NON_LODGING_LD_TYPES,
    STANDALONE_DISTANCE_RE,
    EvidencePacket,
    extract_site_addresses,
)
from gfcore.fetch import SiteRecord, _norm_ws, multi_property_prefix
from gfcore.keywords import KW

# ---------------- B16: Structured page_kind taxonomy ----------------
PUBLISHABLE_PAGE_KINDS = frozenset({"hotel_dining", "faq", "services", "rooms"})
REVIEW_PAGE_KINDS = frozenset({"article"})
REJECT_PAGE_KINDS = frozenset({
    "job", "one_off_event", "nearby_guide", "other_property",
    "template", "guest_review", "directory",
})
ALL_PAGE_KINDS = tuple(sorted(PUBLISHABLE_PAGE_KINDS | REVIEW_PAGE_KINDS | REJECT_PAGE_KINDS))

# ---------------- B20: Multi-property portals & country/city normalization ----------------
DIRECTORY_PORTAL_DOMAINS = frozenset({
    "holiday.pl", "nocowanie.pl", "eholiday.pl", "meteor-turystyka.pl",
    "e-turysta.pl", "eatbu.com", "bed-and-breakfast.it", "agriturismo.it",
    "gites-de-france.com",
})
# Strict national ccTLDs (excludes generic/vanity TLDs: .io .ai .co .me .tv .cc .gg .to .ly .sh .ag .fm .la .ws .nu)
CCTLD_TO_ISO2: dict[str, str] = {
    "uk": "GB", "gb": "GB", "nz": "NZ", "au": "AU", "de": "DE", "at": "AT", "ch": "CH",
    "it": "IT", "fr": "FR", "es": "ES", "pt": "PT", "nl": "NL", "be": "BE", "pl": "PL",
    "cz": "CZ", "sk": "SK", "hu": "HU", "gr": "GR", "tr": "TR", "se": "SE", "no": "NO",
    "dk": "DK", "fi": "FI", "ie": "IE", "jp": "JP", "cn": "CN", "kr": "KR", "br": "BR",
    "ar": "AR", "mx": "MX", "cl": "CL", "uy": "UY", "ca": "CA", "za": "ZA", "in": "IN",
    "id": "ID", "th": "TH", "vn": "VN", "my": "MY", "sg": "SG", "hk": "HK", "tw": "TW",
    "il": "IL", "hr": "HR", "si": "SI", "ro": "RO", "bg": "BG", "rs": "RS", "ru": "RU",
    "ua": "UA", "is": "IS", "lu": "LU", "mt": "MT", "cy": "CY", "ee": "EE", "lv": "LV",
    "lt": "LT", "us": "US", "ma": "MA", "eg": "EG", "pe": "PE", "ec": "EC", "cr": "CR",
    "pa": "PA", "do": "DO", "ph": "PH", "lk": "LK", "ae": "AE", "sa": "SA", "qa": "QA",
    "ke": "KE", "tz": "TZ", "kh": "KH", "ad": "AD", "mc": "MC", "li": "LI", "ba": "BA",
    "mk": "MK", "al": "AL", "ge": "GE", "am": "AM", "az": "AZ", "cy": "CY",
}
_COUNTRY_NAME_TO_ISO2: dict[str, str] = {
    "uk": "GB", "gb": "GB", "gbr": "GB", "united kingdom": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "us": "US", "usa": "US", "united states": "US", "united states of america": "US",
    "de": "DE", "deu": "DE", "germany": "DE", "deutschland": "DE",
    "at": "AT", "aut": "AT", "austria": "AT", "österreich": "AT",
    "ch": "CH", "che": "CH", "switzerland": "CH", "schweiz": "CH", "suisse": "CH", "svizzera": "CH",
    "it": "IT", "ita": "IT", "italy": "IT", "italia": "IT",
    "fr": "FR", "fra": "FR", "france": "FR",
    "es": "ES", "esp": "ES", "spain": "ES", "españa": "ES",
    "pt": "PT", "prt": "PT", "portugal": "PT",
    "nl": "NL", "nld": "NL", "netherlands": "NL", "nederland": "NL", "holland": "NL",
    "be": "BE", "bel": "BE", "belgium": "BE",
    "pl": "PL", "pol": "PL", "poland": "PL", "polska": "PL",
    "cz": "CZ", "cze": "CZ", "czechia": "CZ", "czech republic": "CZ",
    "sk": "SK", "svk": "SK", "slovakia": "SK",
    "hu": "HU", "hun": "HU", "hungary": "HU",
    "gr": "GR", "grc": "GR", "greece": "GR",
    "tr": "TR", "tur": "TR", "turkey": "TR", "türkiye": "TR",
    "se": "SE", "swe": "SE", "sweden": "SE", "sverige": "SE",
    "no": "NO", "nor": "NO", "norway": "NO", "norge": "NO",
    "dk": "DK", "dnk": "DK", "denmark": "DK", "danmark": "DK",
    "fi": "FI", "fin": "FI", "finland": "FI", "suomi": "FI",
    "ie": "IE", "irl": "IE", "ireland": "IE",
    "au": "AU", "aus": "AU", "australia": "AU",
    "nz": "NZ", "nzl": "NZ", "new zealand": "NZ",
    "ca": "CA", "can": "CA", "canada": "CA",
    "mx": "MX", "mex": "MX", "mexico": "MX", "méxico": "MX",
    "ar": "AR", "arg": "AR", "argentina": "AR",
    "br": "BR", "bra": "BR", "brazil": "BR", "brasil": "BR",
    "cl": "CL", "chl": "CL", "chile": "CL",
    "uy": "UY", "ury": "UY", "uruguay": "UY",
    "jp": "JP", "jpn": "JP", "japan": "JP",
    "cn": "CN", "chn": "CN", "china": "CN",
    "kr": "KR", "kor": "KR", "south korea": "KR", "korea": "KR",
    "in": "IN", "ind": "IN", "india": "IN",
    "id": "ID", "idn": "ID", "indonesia": "ID",
    "th": "TH", "tha": "TH", "thailand": "TH",
    "vn": "VN", "vnm": "VN", "vietnam": "VN",
    "tz": "TZ", "tza": "TZ", "tanzania": "TZ", "united republic of tanzania": "TZ",
    "za": "ZA", "zaf": "ZA", "south africa": "ZA",
    "ma": "MA", "mar": "MA", "morocco": "MA",
    "hr": "HR", "hrv": "HR", "croatia": "HR",
    "si": "SI", "svn": "SI", "slovenia": "SI",
    "cy": "CY", "cyp": "CY", "cyprus": "CY",
    "il": "IL", "isr": "IL", "israel": "IL",
    "is": "IS", "isl": "IS", "iceland": "IS",
    "mc": "MC", "mco": "MC", "monaco": "MC",
}
_CITY_EXONYMS: dict[str, set[str]] = {
    "rome": {"rome", "roma"}, "roma": {"rome", "roma"},
    "florence": {"florence", "firenze"}, "firenze": {"florence", "firenze"},
    "venice": {"venice", "venezia"}, "venezia": {"venice", "venezia"},
    "milan": {"milan", "milano"}, "milano": {"milan", "milano"},
    "munich": {"munich", "munchen"}, "munchen": {"munich", "munchen"},
    "vienna": {"vienna", "wien"}, "wien": {"vienna", "wien"},
    "cologne": {"cologne", "koln"}, "koln": {"cologne", "koln"},
    "naples": {"naples", "napoli"}, "napoli": {"naples", "napoli"},
    "turin": {"turin", "torino"}, "torino": {"turin", "torino"},
    "genoa": {"genoa", "genova"}, "genova": {"genoa", "genova"},
    "prague": {"prague", "praha"}, "praha": {"prague", "praha"},
    "warsaw": {"warsaw", "warszawa"}, "warszawa": {"warsaw", "warszawa"},
    "lisbon": {"lisbon", "lisboa"}, "lisboa": {"lisbon", "lisboa"},
    "seville": {"seville", "sevilla"}, "sevilla": {"seville", "sevilla"},
    "athens": {"athens", "athina"}, "athina": {"athens", "athina"},
    "brussels": {"brussels", "bruxelles", "brussel"}, "bruxelles": {"brussels", "bruxelles", "brussel"},
    "copenhagen": {"copenhagen", "kobenhavn"}, "kobenhavn": {"copenhagen", "kobenhavn"},
    "zurich": {"zurich", "zuerich"}, "zuerich": {"zurich", "zuerich"},
    "geneva": {"geneva", "geneve"}, "geneve": {"geneva", "geneve"},
    "nuremberg": {"nuremberg", "nurnberg"}, "nurnberg": {"nuremberg", "nurnberg"},
}

# ---------------- Domains: OTA / Social / Shorteners / Parked (D3, B7) ----------------
OTA_SOCIAL_SHORTENER_DOMAINS = frozenset({
    "booking.com", "expedia.com", "expedia.co.uk", "expedia.de", "expedia.fr", "expedia.es",
    "hotels.com", "agoda.com", "tripadvisor.com", "tripadvisor.co.uk", "tripadvisor.de",
    "tripadvisor.fr", "tripadvisor.es", "tripadvisor.it", "airbnb.com", "airbnb.co.uk",
    "vrbo.com", "trivago.com", "kayak.com", "priceline.com", "orbitz.com", "travelocity.com",
    "hostelworld.com", "findmeglutenfree.com", "glutenfreetravelsite.com", "yelp.com",
    "foursquare.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com",
    "youtube.com", "linkedin.com", "pinterest.com", "wikipedia.org", "stay22.com",
    "hotelscombined.com", "hrs.com", "destinia.com", "despegar.com", "lastminute.com",
    "ebookers.com", "holidaycheck.com", "holidaycheck.de", "trip.com", "ctrip.com",
    "klook.com", "getyourguide.com", "viator.com", "maps.google.com", "goo.gl",
    "bit.ly", "tinyurl.com", "t.co", "ow.ly", "linktr.ee", "example.com", "example.org",
    "sedoparking.com", "hugedomains.com", "dan.com", "afternic.com", "parkingcrew.net",
    "bodis.com", "domainmarket.com", "buydomains.com",
})

CHAIN_DOMAINS = frozenset({
    "marriott.com", "hilton.com", "ihg.com", "accor.com", "all.accor.com", "hyatt.com",
    "wyndhamhotels.com", "choicehotels.com", "bestwestern.com", "radissonhotels.com",
    "nh-hotels.com", "melia.com", "barcelo.com", "iberostar.com", "riuhotels.com",
    "fourseasons.com", "scandichotels.com", "premierinn.com", "travelodge.co.uk",
    "omnihotels.com", "loewshotels.com", "fairmont.com", "sofitel.com", "novotel.com",
    "mercure.com", "ibis.com", "pestana.com", "h10hotels.com", "kempinski.com",
})

# ---------------- B7: Hacked / Parked / Suspended ----------------
HACKED_SPAM_RE = re.compile(
    r"(?:slot\s*gacor|maxslot\d*|ibetslot|mitrajp|patenjitu|langit99|situs\s+jitu|"
    r"situs\s+link\s+akses|slot\s+mahjong|mahjong\s+ways|scatter\s+maxwin|"
    r"judi\s+online|bandar\s+togel|situs\s+slot|sbobet|maxwin|rtp\s+slot|slot\s+online\s+terpercaya|togel\s+online|"
    r"buy\s+viagra\s+online|cheap\s+cialis|online\s+casino\s+bonus|poker\s+qq|"
    r"chilis[\s\-]menu[\s\-]prices|jack[\s\-]in[\s\-]the[\s\-]box.*gluten|subway[\s\-]gluten[\s\-]free[\s\-]menu|"
    r"account\s+(?:has\s+been\s+)?suspended|cgi-sys/suspendedpage|site\s+not\s+found\s*·\s*dreamhost|"
    r"this\s+domain\s+is\s+for\s+sale|buy\s+this\s+domain|domain\s+may\s+be\s+for\s+sale|"
    r"sedo\s+domain\s+parking|parked\s+free\s+courtesy\s+of|godaddy\.com/domainsearch|"
    r"hugedomains\.com|this\s+website\s+is\s+for\s+sale|domain\s+for\s+sale)",
    re.I,
)

# ---------------- B4: Guest Reviews & First-Person Narratives ----------------
REVIEW_URL_RE = re.compile(
    r"(?:[/\-_](?:reviews?|testimonials?|guestbook|gaestebuch|gästebuch|recensioni|"
    r"opiniones|opinioni|avis|bewertung|feedback|ospiti-dicono|livre-d-or|"
    r"libro-de-visitas|what-guests|guests-say)|tripadvisor)",
    re.I,
)
ASSOC_DIRECTORY_DOMAINS = frozenset({
    "asociaciondeceliacos.org", "celiacsdecatalunya.org", "coeliac.ie",
    "celiachia.it", "coeliac.org.uk", "face.es", "dzg-online.de",
})

GUEST_VOICE_RE = re.compile(
    r"(?:\bwe\s+stayed\b|\bi\s+stayed\b|\bour\s+stay\s+(?:was|at)\b|\bmy\s+(?:wife|husband|daughter|son|partner|gf|mom|dad)\s+(?:is|has|was|had)\s+(?:co?eliac|gluten)|"
    r"\bi\s+am\s+(?:a\s+)?co?eliac\b|\bbeing\s+co?eliac\b|\bessendo\s+celiac[ao]\b|\bsono\s+celiac[ao]\b|"
    r"\bsoy\s+cel[ií]ac[oa]\b|\bje\s+suis\s+c(?:œ|oe)liaque\b|\bich\s+bin\s+z[öo]liak|"
    r"\bthank\s+you\s+(?:so\s+much\s+)?to\s+the\s+staff\b|\bwrote\s+a\s+review\b|\bha\s+scritto\s+una\s+recensione\b|"
    r"\bverified\s+guest\b|\breviewed\s+(?:on|by)\b|\bon\s+tripadvisor\b|\bon\s+google\b|"
    r"\b\d(?:[.,]\d)?\s*/\s*(?:5|10)\b|★{2,}|"
    r"amazingly\s+kind\s+and\s+attentive\s+staff|they\s+were\s+very\s+helpful\s+in\s+providing|"
    r"did\s+a\s+fabulous\s+job|upon\s+our\s+request|la\s+camera\s+era|"
    r"molto\s+attenti\s+anche\s+alla\s+colazione|awesome\s+staff|great\s+stay|loved\s+the\s+gluten[\s\-]?free|"
    r"^ah,\s*praticamente\s+tutto\s+[èe]\s+cucinato\s+senza\s+glutine|"
    r"[\"”]\s*[—\-–]?\s*[A-Z][a-z]+\s+[A-Z]\.?$|"
    r"\bbreakfast\s+was\s+(?:amazing|great|small|wonderful|delicious)\b)",
    re.I,
)
RECOMMENDED_MEMBER_RE = re.compile(
    r"(?:recomendado\s+por\s+(?:un\s+|dos\s+|tres\s+|\d+\s+|los\s+|nuestros\s+)?socios?|member\s+recommendation|association_member)",
    re.I,
)

# ---------------- B6: Beer-only / Cosmetic / Template / Unanswered FAQ ----------------
BEER_ONLY_RE = re.compile(
    r"(?:\bgluten[\s\-]?free\s+(?:beer|beers|lager|ale|ales|cider|vodka|gin|whisky|whiskey|spirits?|ipa|stout|pilsner|birra|bier|cerveza|bi[èe]re|bira)\b|"
    r"\b(?:cerveza|birra|bi[èe]re|bier|bira|cider|sidra)\s+(?:sin\s+gluten|senza\s+glutine|sans\s+gluten|glutensiz|sem\s+gl[uú]ten|bezgluten\w*)|"
    r"\b(?:glutenfrei\w*|glutenvrij\w*)\s+(?:bier|pils|weizen))",
    re.I,
)
DRINK_ONLY_RE = re.compile(
    r"(?:\b(?:mineral\s+water|mineralwasser|agua\s+mineral|coconut\s+water|fanta|sprite|coca[\s\-]?cola|"
    r"erfrischungsgetr[äa]nke|refrigerante|soft\s+drinks?)\b)",
    re.I,
)
SUPERMARKET_RE = re.compile(
    r"\b(?:super\s*market|mini\s*market|grocery\s+store)\b",
    re.I,
)
FOOD_WORDS_RE = re.compile(
    r"\b(?:breakfast|dinner|lunch|brunch|menu|men[uú]s?|dish|dishes|food|meal|meals|bread|pasta|pizza|"
    r"kitchen|restaurant|options?|buffet|pastry|pastries|bakery|cake|cookies?|cereal|toast|bagel|sandwich|"
    r"colazione|cena|pranzo|pane|dolci|cucina|ristorante|frühstück|essen|brot|küche|desayuno|comida|pan|cocina|"
    r"petit[\s\-]?d[ée]jeuner|repas|pain|kahvalt[ıi]|yemek|ekmek|ontbijt|maaltijd|śniadanie|frukost|завтрак)\b",
    re.I,
)
COSMETIC_PET_RE = re.compile(
    r"\b(?:shampoo|conditioner|lotion|soap|body\s+wash|skincare|skin\s+care|cosmetics?|"
    r"hair\s+(?:care|product)|moisturizer|lip\s+balm|makeup|toothpaste|bath\s+amenities|"
    r"gluten[\s\-]?free\s+(?:dog|cat|pet)\s+food|dog\s+treats?)\b",
    re.I,
)
TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"(?:lorem\s+ipsum|consectetuer\s+adipiscing|tell\s+people\s+more\s+about\s+the\s+items|"
    r"sample\s+menu\s+item|click\s+here\s+to\s+edit|enter\s+(?:a|the)\s+description|"
    r"see\s+details\s*bg\.|\bbg\.\d{3,}|the\s+perfect\s+pot\s+for\s+every\s+preparation|"
    r"dining\s+experience\s*[—–\-]|breakfast\s+options\s+a\s+variety|"
    r"convenient\s+location\s*located|nearby\s+attractions|"
    r"the\s+hotel\s+features\s+a\s+(?:modern|family[\s\-]friendly)\s+restaurant\s+serving\s+(?:international|hungarian|italian|local)\s+cuisine|"
    r"the\s+family[\s\-]friendly\s+restaurant\s+serves\s+|"
    r"guests\s+can\s+enjoy\s+breakfast\s+with\s+vegetarian,\s+vegan,\s+and\s+gluten[\s\-]?free\s+options,\s+including\s+fresh\s+pastries|"
    r"providing\s+a\s+variety\s+of\s+dining\s+experiences|"
    r"この料理の説明を入力|\[insert\s+[^\]]+\]|please\s+ask\s+your\s+server\s+for\s+additional\s+gluten\s+free\s+options.*lorem)",
    re.I,
)

DISTANCE_EATERY_RE = re.compile(
    r"(?:\d+(?:[.,]\d+)?\s?كم|"
    r"^\s*(?:approx\.?\s*|about\s*|~\s*)?\d+(?:[.,]\d+)?\s?(?:km|mi|miles?|kilomet(?:er|re)s?|m)\s*$|"
    r"\b\d+(?:[.,]\d+)?\s?(?:km|mi|miles?)\s+(?:away|from\s+(?:us|the\s+hotel)|this\s+.{0,40}(?:eatery|restaurant|caf[eé])|vegetarian\s+friendly))",
    re.I,
)
_INLINE_DIST_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s?(?:km|mi|miles?|kilomet(?:er|re)s?)\b",
    re.I,
)
_BENIGN_DIST_AFTER_RE = re.compile(
    r"^\s*(?:from|to|of|away\s+from|drive\s+to|drive\s+from|walk\s+to|walk\s+from|"
    r"de(?:\s+l['’]|\s+la|\s+le|\s+les|\s+)?|du|des|d['’]|"
    r"del(?:la|lo|l['’])?|dal(?:la|lo|l['’])?|al(?:la|lo|l['’])?|"
    r"vom|von(?:\s+der|\s+dem|\s+den)?|bis(?:\s+zu[mr])?|zu[mr]|nach|"
    r"van(?:\s+de|\s+het)?|naar|"
    r"od|do|fr[åa]n|till|til|fra)\s*(?:the\s+|our\s+|l['’]|la\s+|le\s+|les\s+|il\s+|lo\s+|el\s+|los\s+|las\s+|der\s+|die\s+|das\s+|dem\s+|den\s+|het\s+|de\s+)?"
    r"(?:airport|a[ée]roport|aeropuerto|aeroporto|flughafen|luchthaven|lotnisk\w*|flygplats\w*|"
    r"station|train|bus|metro|gare|estaci[óo]n|stazione|bahnhof|dworzec|"
    r"beach|sea|lake|ocean|river|plage|playa|spiaggia|strand|see|"
    r"city|town|village|ville|ciudad|citt[àa]|stadt|cent(?:er|re)|centro|zentrum|centrum|downtown|old\s+town|"
    r"harbou?r|port|highway|motorway|interstate|exit|autoroute|autopista|autostrada|autobahn|"
    r"ski|slope|lift|park|national\s+park|ch[âa]teau|castello|schloss|castle|mus[ée]e|museo|museum|"
    r"market|fair|plaza)\b",
    re.I,
)
_BENIGN_DIST_BEFORE_RE = re.compile(
    r"(?:elevation|altitude|height|pool|size|area|sq\.?|square|depth|length|width|run|trail|hike|hiking|cycling|route|path|"
    r"above\s+sea|sea\s+level|located|situated|situ[ée]e?\s+[àa]|ubicad[oa]\s+a|situat[oa]\s+a|gelegen(?:\s+in|\s+op|\s+bei|\s+auf|\s+ca\.?)?)\s*[:\-]?\s*$",
    re.I,
)

BLOG_DATE_URL_RE = re.compile(r"/\d{4}/\d{2}/", re.I)

EXTERNAL_PARTNER_VENUE_RE = re.compile(
    r"(?:agreement\s+with\s+a\s+(?:local\s+)?(?:pastry\s+)?(?:bar|caf[eé]|bakery|restaurant|pasticceria)|"
    r"vereinbarung\s+mit\s+einer\s+(?:patisserie[\-\s]?)?(?:bar|b[äa]ckerei|caf[eé])|"
    r"accordo\s+con\s+(?:un\s+bar|una\s+pasticceria|un\s+ristorante)|"
    r"\bconsegna\s+in\s+hotel\b|\bdelivery\s+to\s+the\s+hotel\b|\bcatena\s+locale\b|\bcadena\s+local\b|\blocal\s+chain\b)",
    re.I,
)

GENERIC_HOTEL_ARTICLE_RE = re.compile(
    r"(?:\bcan\s+typically\s+be\s+provided\b|"
    r"\bguest\s+houses?\s+(?:pride|usually|typically|often)\b|"
    r"\bmost\s+hotels\s+(?:offer|provide|can)\b|"
    r"\bsome\s+hotels\s+(?:offer|provide)\b|"
    r"\bniekt[óo]re\s+hotele\s+oferuj|"
    r"\bjak\s+si[ęe]\s+ubra[ćc]\b|"
    r"\bzasad\s+przestrzega[ćc]\b)",
    re.I,
)

HARD_NON_DINING_URL_RE = re.compile(
    r"(?:/(?:blog|blogs|post|posts|news|article|articles|recipes?|wedding\w*|matrimon\w*|hochzeit\w*|boda\w*|"
    r"catering|banquet|boardroom|conference|meeting|tagung|events?|upcoming-events?\w*|past-events?\w*|event-menus?|"
    r"jobs?|careers?|karriere|vacancies|stellenangebote|empleo|lavora-con-noi|recrutement|"
    r"valentine\w*|sightseeing|things-to-do|where-to-eat|dining-guide|area-guide|"
    r"local-area|nearby|places-to-eat|compendium|insider-tips?|cuisine-guide|eat-and-drink-nearby|"
    r"health-retreat\w*)\b|"
    r"(?:^|[/\-_])(?:wesele|wesel\w*|bankiet\w*|mariage|bruiloft|upcoming-events?\w*|past-events?\w*|"
    r"valentines?-day|community-meal|easter-monday|charity-dinner|fundraiser|"
    r"understanding-[a-z0-9\-]+-culture|jak-sie-ubrac|zasad-przestrzegac|blog-menu|etiquette|what-to-wear)\b|"
    r"/(?:noclegi|unterkunft|alojamiento|hebergement|alloggi)/[a-z0-9\-]+/[a-z0-9\-]+/\d+|"
    r"/post-|/events?-|/recommended-|/store/p\d+|/shop/product|"
    r"-guide(?:\.html|/|$))",
    re.I,
)
# B28: numeric-dir + long slug pattern must NOT reject PDF menus (e.g., /media/5652/dinner-menu-july-2025.pdf).
NUMERIC_SLUG_URL_RE = re.compile(r"/\d{3,}/[a-z0-9\-]{20,}", re.I)
# B28: /blog, /news, /post own statements route to review (even if both models say publish).
BLOG_NEWS_POST_URL_RE = re.compile(
    r"(?:/(?:blog|blogs|news|post|posts|aktualnosci|actualites|notizie|noticias|neuigkeiten|nieuws|nyheter|uutiset)(?:/|$)|/post-)",
    re.I,
)
_NEARBY_EATERY_CTX_RE = re.compile(
    r"(?:nearby|off[\s\-]?site|local\s+(?:restaurants?|cafes?|eateries|dining))",
    re.I,
)

# ---------------- B18: Unconditional "not suitable for celiacs" (14+ languages) ----------------
NOT_SUITABLE_CELIAC_RE = re.compile(
    r"(?:\bnot\s+(?:suitable|safe|recommended|appropriate|intended)\s+for\s+(?:(?:people|guests|persons?|anyone)\s+with\s+|severe\s+|strict\s+)?co?eliac|"
    r"\bunsuitable\s+for\s+(?:severe\s+|strict\s+)?co?eliac|"
    r"\bunsafe\s+for\s+(?:severe\s+|strict\s+)?co?eliac|"
    r"\bnon\s+(?:[èe]\s+|sono\s+|risulta\s+)?(?:adatt[oaie]|indicat[oaie]|idone[oaie]|consigliat[oaie])\s+(?:a|ai|alle|per(?:\s+i|\s+gli)?)\s+celiac|"
    r"\bno\s+(?:es\s+|son\s+)?(?:apto|apta|aptos|adecuado|adecuada|recomendado|recomendada|indicado|indicada)\s+para\s+(?:personas?\s+)?cel[ií]ac|"
    r"\b(?:ne\s+convient\s+pas|n['’]est\s+pas\s+adapt[ée]s?|non\s+adapt[ée]s?|pas\s+adapt[ée]s?|d[ée]conseill[ée]s?)\s+(?:aux|pour\s+les)\s+c(?:œ|oe)liaq|"
    r"\bnicht\s+(?:f[üu]r\s+z[öo]liak\w*\s+geeignet|f[üu]r\s+z[öo]liak\w*\s+empfohlen|z[öo]liak\w*[\-\s]?geeignet)|"
    r"\bungeeignet\s+f[üu]r\s+z[öo]liak|"
    r"\bn[aã]o\s+(?:[ée]\s+|s[aã]o\s+|somos\s+)?(?:um\s+estabelecimento\s+)?(?:adequado|adequada|indicado|indicada|apto|apta|recomendado|recomendada)\s+(?:para|a|à|aos)\s+cel[ií]ac|"
    r"\bniet\s+geschikt\s+voor\s+(?:mensen\s+met\s+)?coeliak|"
    r"\b[çc][öo]lyak\w*\s+(?:hastalar[ıi]\s+)?i[çc]in\s+uygun\s+de[ğg]il|"
    r"\b(?:nieodpowiedni\w*|nie\s+nadaje\s+si[ęe]|nie\s+zaleca\s+si[ęe])\s+dla\s+(?:os[óo]b\s+z\s+)?celiaki|"
    r"\b(?:inte|ej|ikke)\s+(?:l[äa]mplig|egnet)\s+(?:f[öo]r|for)\s+(?:personer\s+med\s+)?celiaki|"
    r"\b(?:nen[ií]|nie\s+je)\s+vhodn[éea]\s+(?:pro|pre)\s+celiak|"
    r"\bc[öo]li[áa]ki[áa]s\w*\s+(?:sz[áa]m[áa]ra\s+)?nem\s+(?:aj[áa]nlott|alkalmas)|"
    r"\bei\s+sovellu\s+keliaakiko|"
    r"δεν\s+είναι\s+κατάλληλ\w*\s+για\s+(?:άτομα\s+με\s+)?κοιλιοκάκ|"
    r"не\s+подходит\s+для\s+(?:людей\s+с\s+|больных\s+)?целиаки)",
    re.I,
)

# ---------------- B19: Weak / contact-only commitment hint ----------------
CONTACT_ONLY_HINT_RE = re.compile(
    r"(?:please\s+contact\s+us\s+(?:directly|before|prior|in\s+advance)|advise\s+you\s+personally|"
    r"check\s+what\s+is\s+possible|"
    r"so\s+we\s+can\s+discuss\s+your\s+needs|merci\s+de\s+nous\s+contacter\s+directement|"
    r"pour\s+que\s+nous\s+en\s+discutions|sprechen\s+sie\s+uns\s+vor\s+ihrer\s+anreise\s+an|"
    r"mitgeteilt\s+werden,\s+damit\s+das\s+hotel\s+darauf\s+r[üu]cksicht\s+nehmen\s+kann|"
    r"darauf\s+r[üu]cksicht\s+nehmen\s+k[öo]nnen|"
    r"will\s+(?:gladly\s+)?evaluate|do\s+not\s+have\s+a\s+special\s+menu)",
    re.I,
)

# ---------------- B5: Reverse-Meaning & Allergen-Only (20+ multilingual patterns) ----------------
ALLERGEN_CONTAINS_RE = re.compile(
    r"(?:(?<!not\s)(?<!never\s)(?<!no\s)(?<!without\s)(?<!free\s)(?<!doesn['’]t\s)(?<!does\snot\s)(?<!do\snot\s)\bcontains?\s+gluten\b(?!\s*[\-‐]?\s*free)|"
    r"(?<!no\s)(?<!without\s)(?<!free\s)(?<!free\sfrom\s)(?<!avoid\s)(?<!avoiding\s)(?<!separate\sfrom\s)\bgluten[\s\-]+containing\b|"
    r"(?<!nicht\s)(?<!ohne\s)\bglutenhaltig(?:e|en|er|es)?\b|"
    r"(?<!no\s)\bcontiene\s+gluten\b(?!\s*free)|"
    r"(?<!non\s)\bcontiene\s+glutine\b|"
    r"(?<!pas\s)(?<!ne\scontient\spas\s)\bcontient\s+du\s+gluten\b|"
    r"(?<!n[aã]o\s)\bcont[eé]m\s+gl[uú]ten\b|"
    r"(?<!geen\s)\bbevat\s+gluten\b|"
    r"(?<!nie\s)\bzawiera\s+gluten\b|"
    r"\bgluten\s+i[cç]erir\b|"
    r"\ballergens?\s*:\s*[^.\n]{0,80}\bgluten\b(?!\s*[\-‐]?\s*free)|"
    r"\b(?:1|a)\s*[\)=:\-]\s*gluten\b(?!\s*[\-‐]?\s*free)|"
    r"\bcontain(?:s|ing)?\s+traces\s+of\s+gluten\b|"
    r"\bmay\s+contain\s+gluten\b)",
    re.I,
)

# Pure negation / no-GF-offer patterns ONLY.
# Cross-contamination disclaimers ("not a gluten-free kitchen", "cannot guarantee", "non possiamo garantire",
# "non abbiamo una cucina separata") belong in CC_WARN_PHRASES_RE so honest hotels go to LLM with warning flag!
NEGATIVE_NO_OFFER_RE = re.compile(
    r"(?:\bdiet\s*[:\-]?\s*no\s+gluten[\s\-]?free\b|"
    r"\bdieet\s*[:\-]?\s*nee\s+glutenvrij\b|"
    r"\b(?:we|i|the\s+hotel|our\s+kitchen|our\s+restaurant)\s+(?:do\s+not|don['’]t|does\s+not|doesn['’]t|cannot|can['’]t|are\s+unable\s+to)\s+"
    r"(?:offer|provide|serve|cater(?:\s+for|\s+to)?|accommodate|prepare)\s+(?:any\s+|for\s+)?(?:gluten[\s\-]?free|co?eliac)|"
    r"\b(?:we|the\s+hotel)\s+(?:do\s+not|don['’]t)\s+have\s+(?:any\s+)?gluten[\s\-]?free\s+(?:food|menu|options?|meals?|dishes?|breakfast|bread|baked\s+goods|products?|items?)\b|"
    r"\bno\s+gluten[\s\-]?free\s+(?:food|menu|options?|meals?|dishes?|breakfast|bread|products?|items?|diet)\b|"
    r"\bno\s+(?:co?eliac|gluten[\s\-]?free)\s+(?:menu|diet|catering|options?)\b|"
    r"\b(?:is|are|was|were)\s+(?:not|no\s+longer)\s+gluten[\s\-]?free\b|"
    r"\bnot\s+(?:suitable|safe|recommended)\s+for\s+(?:severe\s+)?co?eliacs?\b|"
    r"\bunsuitable\s+for\s+co?eliacs?\b|"
    r"\bunsafe\s+for\s+co?eliacs?\b|"
    r"\bbring\s+(?:your|their)\s+own\s+gluten[\s\-]?free\b|"
    r"\bnon\s+(?:offriamo|disponiamo|abbiamo|possiamo\s+offrire)[^.]{0,50}(?:senza\s+glutine|celiac)(?!.*?\b(?:ma\s|per[òo]\s|possiamo\s+adattare))|"
    r"\bnon\s+(?:adatto|indicato)\s+(?:a|ai|per)\s+celiac|"
    r"\bkein(?:e|en|er)?\s+glutenfrei|"
    r"\bnicht\s+(?:für\s+z[öo]liak|glutenfrei\s+geeignet)|"
    r"\bno\s+(?:ofrecemos|disponemos|podemos\s+ofrecer|apto\s+para)[^.]{0,50}(?:sin\s+gluten|cel[ií]ac)|"
    r"\bne\s+(?:proposons|convient\s+pas)[^.]{0,50}(?:sans\s+gluten|c(?:œ|oe)liaq)|"
    r"\bglutensiz\s+(?:se[çc]ene[ğg]imiz\s+)?(?:yoktur|bulunmamaktad[ıi]r|de[ğg]ildir)|"
    r"\b[çc][öo]lyak\s+i[çc]in\s+uygun\s+de[ğg]ildir|"
    r"\bgeen\s+glutenvrij|"
    r"\bnie\s+(?:oferujemy|mamy)\s+[^.]{0,30}bezgluten|"
    r"\bn[aã]o\s+(?:oferecemos|dispomos)\s+[^.]{0,30}sem\s+gl[uú]ten)",
    re.I,
)

# Affirmative GF offer indicator (used to distinguish pure rejection from positive-with-warning — B5!).
AFFIRMATIVE_GF_OFFER_RE = re.compile(
    r"(?:(?:however|but|although|though|still|nevertheless|yet|purtroppo\s+ma|ma\s+offriamo|ma\s+possiamo|pero\s+ofrecemos|jedoch\s+bieten|toutefois|ancak)[^.]{0,120}"
    r"(?:gluten[\s\-]?free|senza\s+glutine|sin\s+gluten|sans\s+gluten|glutenfrei|glutensiz|glutenvrij|sem\s+gl[uú]ten|bezgluten|adattare\s+i\s+nostri\s+piatti|preparare\s+piatti)"
    r"|\b(?:offer|offers|offering|provide|provides|providing|serve|serves|serving|prepare|prepares|available|have|has|cater|accommodate|stock|include|includes|on\s+request|upon\s+request|in\s+advance)\b[^.]{0,60}"
    r"(?:gluten[\s\-]?free|co?eliac)"
    r"|\b(?:possiamo\s+adattare|adattare\s+i\s+nostri\s+piatti|preparare\s+piatti|piatti\s+per\s+celiaci|prodotti\s+per\s+celiaci)\b"
    r"|(?:gluten[\s\-]?free|senza\s+glutine|sin\s+gluten|sans\s+gluten|glutenfrei|glutensiz|glutenvrij|sem\s+gl[uú]ten|bezgluten)"
    r"[^.]{0,45}\b(?:available|options?|menu|breakfast|bread|pasta|pizza|meals?|dishes?|products?|upon\s+request|on\s+request|disponibil|su\s+richiesta|bajo\s+petici|sur\s+demande|auf\s+anfrage|mevcuttur|talep\s+[üu]zerine|beschikbaar|dost[ęe]pn)"
    r"|\b(?:se\s+pueden?\s+hacer|puede\s+hacerse|adaptables?)\s+sin\s+gluten\b"
    r"|\bcan\s+be\s+made\s+gluten[\s\-]?free\b"
    r"|\bpu[òo]\s+essere\s+preparat[oaie]\s+senza\s+glutine\b"
    r"|\bkann\s+glutenfrei\s+zubereitet\s+werden\b"
    r"|\bpeut\s+[êe]tre\s+pr[ée]par[ée]e?\s+sans\s+gluten\b)",
    re.I,
)

# Strict phrase indicating pure negation clause that cannot itself count as affirmative.
_PURE_NEG_CHECK_RE = re.compile(
    r"(?:\bdiet\s*[:\-]?\s*no\s+gluten[\s\-]?free|\bdieet\s*[:\-]?\s*nee\s+glutenvrij|"
    r"\bno\s+gluten[\s\-]?free\b|\bnot\s+gluten[\s\-]?free\b|\bno\s+longer\s+gluten[\s\-]?free\b|"
    r"\bnot\s+(?:suitable|safe)\s+for\s+co?eliacs?\b|\b(?:do\s+not|don['’]t|cannot|can['’]t|unable\s+to)\s+(?:offer|provide|serve|cater|accommodate))",
    re.I,
)

# ---------------- B14: Cross-contamination warning phrases ----------------
CC_WARN_PHRASES_RE = re.compile(
    r"(?:cannot\s+(?:fully\s+)?guarantee|can['’]t\s+guarantee|unable\s+to\s+guarantee|no\s+guarantee|"
    r"not\s+a\s+(?:100%\s+)?(?:certified\s+)?gluten[\s\-]?free\s+(?:kitchen|facility|environment|restaurant)|"
    r"shared\s+(?:kitchen|fryer|oven|equipment|surfaces?)|"
    r"cross[\s\-]?contamination\s+(?:cannot\s+be\s+(?:ruled\s+out|avoided|guaranteed)|may\s+occur|is\s+possible|risk)|"
    r"risk\s+of\s+(?:cross[\s\-]?)?(?:contamination|contact)|"
    r"may\s+contain\s+traces|traces?\s+of\s+gluten|"
    r"non\s+(?:è\s+possibile|possiamo|si\s+pu[òo])\s+garantire|non\s+abbiamo\s+una\s+cucina\s+(?:separata|dedicata)|tracce\s+di\s+glutine|contaminazione\s+crociata|"
    r"no\s+podemos\s+garantizar|trazas\s+de\s+gluten|contaminaci[óo]n\s+cruzada|"
    r"spuren\s+von\s+gluten|kreuzkontamination|nicht\s+ausgeschlossen|nicht\s+garantiert|"
    r"peut\s+contenir\s+des\s+traces|contamination\s+crois[ée]e|ne\s+pouvons\s+pas\s+garantir|"
    r"bula[şs]\w*\s+riski|iz\s+miktarda\s+gluten|garanti\s+edil(?:e)?mez|"
    r"sporen\s+van\s+gluten|kruisbesmetting|śladowe\s+ilości\s+glutenu)",
    re.I,
)

# ---------------- B3: Lodging vs Non-lodging ----------------
LODGING_WORDS_RE = re.compile(
    r"\b(?:hotel|hotels|hoteli|hotell|h[ôo]tel|inn|inns|resort|resorts|hostel|hostels|motel|motels|lodge|lodges|"
    r"b\s*&\s*b|bnb|bed\s*(?:&|and)\s*breakfast|guesthouse|guest\s*house|pension|pensione|pensiune|agriturismo|"
    r"agr[ií]tur|chambres?(?:\s*d['’]?h[ôo]tes?)?|g[îi]tes?|auberge|domaine|bastide|mas|hostal|parador|"
    r"finca|quinta|herdade|landhaus|schloss|rifugio|refugio|podere|casale|cascina|dimora|ostello|"
    r"aparthotel|apartahotel|rooms?|retreat|ranch|estate|maison|logis|kro|herberge|bauernhof|hof|"
    r"therme[n]?|surf\s*house|lodging|boathouse|treehouse|yurt|glamp\w*|holiday\s*(?:home|park|village|let)|"
    r"vacation\s*rental|arms|tavern|m[üu]hle|riad|villa|villas|apart[\w\-]*|suites?|relais|albergo|locanda|"
    r"casa\s+rural|posada|pousada|ryokan|onsen|manor|castle|palace|ch[âa]teau|chalet|chalets|cabin|cabins|"
    r"cottage|cottages|camp(?:ground|ing)?|farm\s*stay|residence|residencia|masseria|borgo|tenuta|"
    r"palazzo|herberg|gasthof|gasthaus|landgasthof|ferienwohnung|zimmer|accommodation|accomodation|stay|spa)\b",
    re.I,
)
NON_LODGING_STRONG_RE = re.compile(
    r"\b(?:cheeseworld|cheese\s+shop|deli|delicatessen|restaurant|ristorante|trattoria|osteria|pizzeria|"
    r"bistro|brasserie|bakery|patisserie|p[âa]tisserie|boulangerie|pastisseria|pasteler[ií]a|panetteria|"
    r"forno|gelateria|ice\s*cream|caf[eé]|coffee\s*(?:house|shop)|tea\s*room|tearoom|brewpub|brewery|"
    r"taproom|winery|supermarket|grocery|market\s*hall|butcher|bridal|wedding\s+venue|tour\s+operator|"
    r"tours?\b|travel\s*agency|ski\s*(?:school|area|resort\s+lifts)|cooking\s*class|catering|food\s*truck|"
    r"dormitory|student\s*housing|river\s+hall|hospital|clinic|pharmacy|fashion\s+(?:shop|boutique)|"
    r"bar\s*&\s*grille?|grille?|\bpub\b|steakhouse|sushi|taqueria|cantina|creperie|cr[êe]perie|waffle|"
    r"boardwalk|beach\s+club|country\s+club|ocean\s+club|golf\s+club)\b",
    re.I,
)

# ---------------- B2 & §4.3: Nearby / Blog / Event / Chain flags ----------------
NEARBY_RE = re.compile(
    r"(?:\b\d+(?:[.,]\d+)?\s?(?:miles?|mi|km|kilometers?|kilometres?)\b(?!\s*(?:from\s+the|to\s+the)\s+(?:airport|station|beach|centre|center))|"
    r"\d+(?:[.,]\d+)?\s?كم|"
    r"\bwithin\s+\d+\s*(?:min|minute|minutes|km|m\b|miles?)\s+(?:walk|drive)|"
    r"\bnearby\s+restaurants?\b|\brestaurants?\s+(?:in\s+the\s+area|near\s+the\s+hotel|nearby)\b|"
    r"\blocal\s+(?:dining|restaurants?|eateries|chain)\b|\bcatena\s+locale\b|"
    r"\bconsegna\s+in\s+hotel\b|\bdelivery\s+to\s+the\s+hotel\b|\bpartner\s+bar\b|\bbyo\s+licen[cs]e\b|"
    r"\bserved\s+at\s+nearby\b|"
    r"\bacross\s+the\s+street\b|\bnext\s+door\s+restaurant\b|"
    r"\bwalking\s+distance\s+(?:to|from)\s+(?:several\s+)?(?:restaurants?|cafes?|eateries)\b|"
    r"\bsuper\s*market\b|\bmini\s*market\b|\bgrocery\s+store\b|"
    r"\bmost\s+hotels\s+(?:can|offer)\b|\bbest\s+gluten[\s\-]?free\s+restaurants\b)",
    re.I,
)
NEARBY_STRONG_RE = re.compile(
    r"(?:\d+(?:[.,]\d+)?\s?كم|"
    r"\bnearby\s+restaurants?\b|\brestaurants?\s+(?:in\s+the\s+area|near\s+the\s+hotel|nearby)\b|"
    r"\blocal\s+(?:dining|restaurants?|eateries|chain)\b|\bcatena\s+locale\b|"
    r"\bconsegna\s+in\s+hotel\b|\bdelivery\s+to\s+the\s+hotel\b|\bpartner\s+bar\b|\bbyo\s+licen[cs]e\b|"
    r"\bserved\s+at\s+nearby\b|"
    r"\bacross\s+the\s+street\b|\bnext\s+door\s+restaurant\b|"
    r"\bwalking\s+distance\s+(?:to|from)\s+(?:several\s+)?(?:restaurants?|cafes?|eateries)\b|"
    r"\bsuper\s*market\b|\bmini\s*market\b|\bgrocery\s+store\b|"
    r"\bmost\s+hotels\s+(?:can|offer)\b|\bbest\s+gluten[\s\-]?free\s+restaurants\b)",
    re.I,
)
BLOG_EVENT_URL_RE = re.compile(
    r"(?:/blog/|/blogs/|/\d{4}/\d{2}/|/news/|/article/|/articles/|/posts?/|/post-|/recipes?/|"
    r"/wedding|/matrimon|/hochzeit|/boda|/catering|/banquet|/events?/|/events?-|/upcoming-events|/past-events|"
    r"/boardroom|/conference|/meeting|/christmas|/festive|/valentine|/nearby|/local-area|"
    r"/area-guide|/things-to-do|/where-to-eat|/dining-guide|/explore/|/places-to-eat|"
    r"/insider-tips?|/sightseeing|/compendium|/recommended-|/eat-drink|/restaurants?-in-|/restaurants?-near-|"
    r"/(?:[a-z0-9]+-){6,}[a-z0-9]+/?$)",
    re.I,
)

# ---------------- B15: Scope grounding regexes ----------------
SCOPE_GROUND_RE: dict[str, re.Pattern[str]] = {
    "breakfast": re.compile(r"(?:breakfast|colazion|desayun|esmorzar|petit[\s\-]?d[ée]jeuner|fr[üu]hst[üu]ck|fruhst|ontbijt|kahvalt|pequeno[\s\-]?almo|caf[eé][\s\-]?da[\s\-]?manh|śniadan|sniadan|frukost|завтрак|reggeli|sn[ií]dan|朝食|早餐|조식)", re.I),
    "restaurant": re.compile(r"(?:restaurant|ristorante|restaurante|dining|dinner|lunch|pranzo|cena|speisen|kitchen|menu|men[uù]|carte|carta|bistro|eatery|evening\s+meal|ak[şs]am\s+yeme|restoran|ресторан|yemek|pizzeria|pasta|pizza|chef|dishes|meals?)", re.I),
    "room_service": re.compile(r"(?:room\s+service|in[\s\-]?room\s+dining|servizio\s+in\s+camera|servicio\s+de\s+habitaci|zimmerservice|oda\s+servisi)", re.I),
    "packaged_products": re.compile(r"(?:packaged|pre[\s\-]?pack|wrapped|sealed|single[\s\-]?pack|confezionat|envasad|abgepackt|emball[ée]|paketli|verpakt|pakowan)", re.I),
    "dedicated_gf_kitchen": re.compile(r"(?:dedicated\s+(?:gluten[\s\-]?free|gf|co?eliac)?\s*kitchen|separate\s+(?:gluten[\s\-]?free\s+)?kitchen|100%\s*gluten[\s\-]?free|cucina\s+(?:separata|dedicata)|cocina\s+(?:separada|exclusiva|dedicada)|getrennte\s+k[üu]che|cuisine\s+s[ée]par[ée]e|ayr[ıi]\s+mutfak|separate\s+keuken)", re.I),
    "on_request": re.compile(r"(?:on\s+request|upon\s+request|in\s+advance|let\s+us\s+know|inform\s+us|notify\s+us|prior\s+notice|su\s+richiesta|bajo\s+petici|previo\s+aviso|sur\s+demande|auf\s+anfrage|vorab|op\s+aanvraag|talep\s+[üu]zerine|önceden\s+bildir|na\s+żądanie|na\s+życzenie|förbeställ|a\s+pedido)", re.I),
}

CITY_STOPWORDS = frozenset({"the", "hotel", "hotels", "inn", "resort", "spa", "and", "of", "at", "in", "by", "de", "la", "le", "del", "di", "da", "el", "los", "las", "san", "st", "saint"})
ALLOWED_SCOPES = tuple(SCOPE_GROUND_RE.keys())
MIN_QUOTE_LEN = 20


def _domain_of(url: str) -> str:
    if not url:
        return ""
    u = url if re.match(r"^https?://", url, re.I) else "http://" + url
    try:
        return (urllib.parse.urlparse(u).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _reg_domain(dom: str) -> str:
    parts = [p for p in dom.split(".") if p]
    if len(parts) <= 2:
        return dom
    if parts[-2] in ("co", "com", "org", "net", "gov", "ac") and len(parts[-1]) == 2 and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9\u00c0-\u024f]{3,}", (s or "").lower()) if t not in CITY_STOPWORDS}


def _fold_ascii(s: str) -> str:
    nfd = unicodedata.normalize("NFKD", (s or "").lower())
    ascii_s = "".join(ch for ch in nfd if not unicodedata.combining(ch))
    ascii_s = ascii_s.replace("ø", "o").replace("ł", "l").replace("ß", "ss")
    ascii_s = re.sub(r"([aou])e", r"\1", ascii_s)
    return re.sub(r"[^a-z0-9]+", " ", ascii_s).strip()


def _city_variants(city: str) -> set[str]:
    base = _fold_ascii(city)
    if not base:
        return set()
    out = {base}
    if base in _CITY_EXONYMS:
        out.update(_CITY_EXONYMS[base])
    for t in base.split():
        if t in _CITY_EXONYMS:
            out.update(_CITY_EXONYMS[t])
    return out


def _own_domains(hotel: dict[str, Any], site_record: SiteRecord | None = None) -> set[str]:
    """B23: Registered website AND its redirected final_url both count as the hotel's own domain."""
    doms: set[str] = set()
    for raw in (hotel.get("website"), hotel.get("final_url"), site_record.final_url if site_record else ""):
        d = _reg_domain(_domain_of(str(raw or "")))
        if d:
            doms.add(d)
    return doms


def normalize_country_iso2(raw: str) -> str:
    s = _norm_ws(raw).lower()
    if not s:
        return ""
    if s in _COUNTRY_NAME_TO_ISO2:
        return _COUNTRY_NAME_TO_ISO2[s]
    if len(s) == 2 and s.isalpha():
        return "GB" if s == "uk" else s.upper()
    return ""


def check_country_mismatch(
    hotel: dict[str, Any],
    packets: list[EvidencePacket],
    site_record: SiteRecord | None = None,
) -> tuple[bool, str]:
    """B20: Flag when ccTLD or JSON-LD addressCountry clearly differs from hotel country_code."""
    rec_cc = normalize_country_iso2(str(hotel.get("country_code") or ""))
    if not rec_cc:
        return False, ""
    urls = [str(hotel.get("final_url") or ""), str(hotel.get("website") or "")] + [p.page_url for p in packets]
    for u in urls:
        dom = _domain_of(u)
        if not dom or dom in OTA_SOCIAL_SHORTENER_DOMAINS or _reg_domain(dom) in ASSOC_DIRECTORY_DOMAINS:
            continue
        tld = dom.rsplit(".", 1)[-1] if "." in dom else ""
        cc = CCTLD_TO_ISO2.get(tld, "")
        if cc and cc != rec_cc:
            return True, f"cctld:{tld}!={rec_cc}"
    addrs = list(hotel.get("site_addresses") or [])
    if not addrs and site_record is not None:
        addrs = extract_site_addresses(site_record)
    lodg_addrs = [a for a in addrs if str(a.get("parent_type") or "").lower() in LODGING_LD_TYPES]
    addr_ccs = {
        normalize_country_iso2(str(a.get("country") or ""))
        for a in (lodg_addrs or addrs)
        if normalize_country_iso2(str(a.get("country") or ""))
    }
    if addr_ccs and rec_cc not in addr_ccs:
        other = sorted(addr_ccs)[0]
        return True, f"ld_country:{other}!={rec_cc}"
    return False, ""


def is_wrong_directory_property_path(hotel: dict[str, Any], pkt: EvidencePacket) -> bool:
    """B20: On directory/chain/multi-property portals, only the registered property's own path is valid."""
    reg_urls = [str(u) for u in (hotel.get("website"), hotel.get("final_url")) if u]
    p_dom = _reg_domain(_domain_of(pkt.page_url))
    p_root, p_prop = multi_property_prefix(pkt.page_url)
    for ru in reg_urls:
        r_dom = _reg_domain(_domain_of(ru))
        if not r_dom or r_dom != p_dom:
            continue
        r_root, r_prop = multi_property_prefix(ru)
        if r_root and p_root == r_root and p_prop != r_prop:
            return True
    if p_dom in DIRECTORY_PORTAL_DOMAINS:
        for ru in reg_urls:
            if _reg_domain(_domain_of(ru)) == p_dom:
                r_root, r_prop = multi_property_prefix(ru)
                if r_root and (p_root != r_root or p_prop != r_prop):
                    return True
    return False


def has_nearby_distance(pkt: EvidencePacket) -> bool:
    """B17/B28: True if neighbor card block or inline distance indicates a separate named nearby venue."""
    if pkt.nearby_distance_signal:
        return True
    ctx_win = " ".join(x for x in (pkt.prev_paragraph, pkt.paragraph, pkt.next_paragraph) if x)
    has_other_venue = bool(NAMED_OTHER_VENUE_RE.search(ctx_win) or _NEARBY_EATERY_CTX_RE.search(ctx_win))
    for fld in (pkt.prev_paragraph, pkt.next_paragraph):
        if fld and STANDALONE_DISTANCE_RE.match(_norm_ws(fld)) and has_other_venue:
            return True
    for fld in (pkt.prev_paragraph, pkt.paragraph, pkt.next_paragraph):
        if fld and DISTANCE_EATERY_RE.search(fld):
            return True
    for fld in (pkt.prev_paragraph, pkt.paragraph, pkt.next_paragraph):
        for m in _INLINE_DIST_RE.finditer(fld or ""):
            before = (fld or "")[max(0, m.start() - 50) : m.start()]
            after = (fld or "")[m.end() : m.end() + 80]
            if _BENIGN_DIST_BEFORE_RE.search(before):
                continue
            if _BENIGN_DIST_AFTER_RE.search(after):
                continue
            if has_other_venue:
                return True
    return False


def enrich_short_gf_packet(pkt: EvidencePacket) -> EvidencePacket:
    """B29: Expand short (<20 char) GF items on main/menu/faq/pdf using heading + short sibling context.

    Leaves packets with no usable heading/sibling context unchanged so `tiny_quote` still triggers.
    """
    if pkt.zone not in ("main", "menu", "faq", "pdf"):
        return pkt
    base_q = _norm_ws(pkt.quote or pkt.paragraph)
    if not base_q or len(base_q) >= MIN_QUOTE_LEN or base_q.rstrip().endswith("?"):
        return pkt
    if not KW.search(base_q):
        return pkt
    last_h = (pkt.heading_path.split(">")[-1].strip() if pkt.heading_path else "") or (pkt.menu_section or "").strip()
    cand = f"{last_h}: {base_q}" if (last_h and last_h.lower() not in base_q.lower()) else base_q
    if len(cand) < MIN_QUOTE_LEN:
        sibs: list[str] = []
        for sraw in (pkt.next_paragraph, pkt.prev_paragraph):
            stxt = _norm_ws(sraw or "")
            if (
                not stxt
                or len(stxt) > 120
                or stxt.rstrip().endswith("?")
                or STANDALONE_DISTANCE_RE.match(stxt)
                or (last_h and stxt.lower() == last_h.lower())
            ):
                continue
            sibs.append(stxt)
        if sibs:
            joined_items = ", ".join([base_q] + sibs)
            cand = f"{last_h}: {joined_items}" if (last_h and last_h.lower() not in joined_items.lower()) else joined_items
    if len(cand) < MIN_QUOTE_LEN or cand == base_q:
        return pkt
    from dataclasses import replace as _dc_replace

    return _dc_replace(pkt, quote=cand[:450], paragraph=_norm_ws(f"{cand} {pkt.paragraph}")[:1100] if pkt.paragraph and pkt.paragraph not in cand else cand[:1100])


def _norm_sub(s: str) -> str:
    txt = html.unescape(s or "").replace("\u00a0", " ")
    txt = re.sub(r"[\s\"'“”„«»’`]+", " ", txt).strip().lower()
    txt = re.sub(r"\s+([,.;:!?])", r"\1", txt)
    return txt


def verify_verbatim_quote(quote: str, stored_texts: list[str]) -> bool:
    """B8: Quote MUST appear verbatim (normalized whitespace/case/quotes) in stored text."""
    nq = _norm_sub(quote)
    if not nq:
        return False
    if nq.endswith("…") or nq.endswith("..."):
        nq = nq.rstrip(".… ").strip()
    if not nq:
        return False
    for raw in stored_texts:
        if nq in _norm_sub(raw):
            return True
    return False


_SNAP_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…。！？])\s+|\n+")


_FAQ_PREFIX_RE = re.compile(r"(?:^|\s)(?:FAQ\s+)?[QA]\s*:\s*", re.I)


def _strip_faq_prefixes(s: str) -> str:
    return _norm_ws(_FAQ_PREFIX_RE.sub(" ", s or ""))


def snap_verbatim_quote(quote: str, stored_texts: list[str], min_ratio: float = 0.90) -> tuple[str, bool]:
    """B23/B26: Return exact source text if verbatim OR >= min_ratio similar full sentence from source.

    Strips echoed FAQ Q:/FAQ A: prompt labels before matching. ALWAYS returns source text.
    """
    cleaned_q = _strip_faq_prefixes(quote) if _FAQ_PREFIX_RE.search(quote or "") else (quote or "")
    nq = _norm_sub(cleaned_q)
    if nq.endswith("…") or nq.endswith("..."):
        nq = nq.rstrip(".… ").strip()
    if not nq:
        return "", False

    for raw in stored_texts:
        if not raw:
            continue
        if nq in _norm_sub(raw):
            sents = [s.strip() for s in _SNAP_SENT_SPLIT_RE.split(_norm_ws(raw)) if s.strip()]
            for s in sents:
                if nq in _norm_sub(s) and len(s) <= 600:
                    return s, True
            for i in range(len(sents) - 1):
                pair = f"{sents[i]} {sents[i + 1]}"
                if nq in _norm_sub(pair) and len(pair) <= 600:
                    return pair, True
            return _norm_ws(cleaned_q), True

    best_r = 0.0
    best_cand = ""
    seen: set[str] = set()
    for raw in stored_texts:
        cleaned = _norm_ws(raw)
        if not cleaned:
            continue
        sents = [s.strip() for s in _SNAP_SENT_SPLIT_RE.split(cleaned) if s.strip()]
        cands = list(sents)
        cands.extend(f"{sents[i]} {sents[i + 1]}" for i in range(len(sents) - 1))
        if len(cleaned) <= 700:
            cands.append(cleaned)
        for c in cands:
            nc = _norm_sub(c)
            if not nc or nc in seen:
                continue
            seen.add(nc)
            if len(nc) > len(nq) * 2.5 or len(nq) > len(nc) * 2.5:
                continue
            r = difflib.SequenceMatcher(None, nq, nc).ratio()
            if r > best_r:
                best_r = r
                best_cand = c
    if best_r >= min_ratio and best_cand:
        return best_cand[:600], True
    return "", False


MAX_DISPLAY_QUOTE = 320
_LEAD_JUNK_RE = re.compile(r"^[\s+\-•*>|·–—]+")


def quote_is_messy(quote: str) -> bool:
    """B32: breadcrumb/heading glued to the sentence, list bullet, repeated heading or a whole menu as a quote."""
    q = _norm_ws(quote)
    return bool(
        " > " in q
        or re.match(r"[+\-•*>|]\s", q)
        or re.search(r"\b(\w{3,}(?: \w+){1,6})\s+\1\b", q)
        or len(q) > MAX_DISPLAY_QUOTE + 30
    )


def _kw_window(text: str, width: int = 220) -> str:
    """Words around the first gluten keyword of a very long line (menus without sentence marks)."""
    m = KW.search(text)
    if not m:
        return ""
    a, b = max(0, m.start() - width * 2 // 3), min(len(text), m.end() + width // 3)
    if a > 0:
        a = text.find(" ", a) + 1
    if b < len(text):
        b = text.rfind(" ", m.end(), b) if text.rfind(" ", m.end(), b) > 0 else b
    return text[a:b].strip(" ,;|·•–—-")


def tidy_quote(quote: str, packets: list[EvidencePacket]) -> str:
    """B32: cut a messy quote down to one clean sentence that is still verbatim on the page; else return it unchanged."""
    q = _norm_ws(quote)
    if not q or not quote_is_messy(q):
        return q
    nq = _norm_sub(q)
    best = ""
    for p in packets:
        parts = [p.paragraph, f"{p.faq_question} {p.faq_answer}".strip(), p.faq_answer, p.quote, p.next_paragraph, p.prev_paragraph]
        for part in parts:
            for s in _SNAP_SENT_SPLIT_RE.split(_strip_faq_prefixes(part or "")):
                s = _LEAD_JUNK_RE.sub("", _norm_ws(s))
                if len(s) < MIN_QUOTE_LEN or not KW.search(s) or s.endswith("?") or _norm_sub(s) not in nq:
                    continue
                if len(s) > MAX_DISPLAY_QUOTE:
                    s = _kw_window(s)
                if not quote_is_messy(s) and len(s) > len(best) and is_complete_quote(s):
                    best = s
    if best:
        return best
    tail = _LEAD_JUNK_RE.sub("", q)
    if len(tail) > MAX_DISPLAY_QUOTE:
        tail = _kw_window(tail)
    return tail if KW.search(tail) and is_complete_quote(tail) and not quote_is_messy(tail) else q


def ensure_quote_has_kw(quote: str, packets: list[EvidencePacket]) -> tuple[str, bool]:
    """B22: Every published quote must contain a GF/celiac keyword; pair FAQ Q+A when answer lacks KW."""
    q = _norm_ws(quote)
    if not q:
        return "", False
    if KW.search(q):
        return q, True
    nq = _norm_sub(q)
    for p in packets:
        hay = _norm_sub(p.full_context_text())
        if nq and nq[:40] in hay:
            if p.faq_question and KW.search(p.faq_question):
                combined = _norm_ws(f"{p.faq_question} {q}")
                if KW.search(combined):
                    return combined[:600], True
            if p.prev_paragraph and KW.search(p.prev_paragraph) and p.prev_paragraph.rstrip().endswith("?"):
                combined = _norm_ws(f"{p.prev_paragraph} {q}")
                if KW.search(combined):
                    return combined[:600], True
            if p.quote and KW.search(p.quote) and is_complete_quote(p.quote, p.faq_answer):
                return _norm_ws(p.quote)[:600], True
    return "", False


def should_preserve_prior_quote(prior_quote: str, packets: list[EvidencePacket]) -> bool:
    """F4: True iff prior_quote is complete, GF-keyworded, safe, and still verbatim in non-review packets."""
    pq = _norm_ws(prior_quote)
    if not is_complete_quote(pq):
        return False
    if not KW.search(pq):
        return False
    if NOT_SUITABLE_CELIAC_RE.search(pq):
        return False
    if GUEST_VOICE_RE.search(pq):
        return False
    if RECOMMENDED_MEMBER_RE.search(pq):
        return False
    if NEGATIVE_NO_OFFER_RE.search(pq) and not _has_pure_positive_gf(pq):
        return False
    non_review_texts: list[str] = []
    for p in packets or []:
        if p.zone == "review":
            continue
        non_review_texts.append(p.full_context_text())
        if p.paragraph:
            non_review_texts.append(p.paragraph)
        if p.quote:
            non_review_texts.append(p.quote)
    return verify_verbatim_quote(pq, non_review_texts)


def is_b13_verified_association(
    hotel: dict[str, Any],
    packets: list[EvidencePacket] | None = None,
) -> tuple[bool, str]:
    """B13 + B23: Verify celiac association membership without calling the LLM.

    - Rejects member recommendations ('recomendado por socio' / badge='association_member').
    - Rejects assoc_name mismatch.
    - Returns (True, 'b13_verified') when badge is association/certified and B13 criteria hold.
    """
    badge = str(hotel.get("badge") or "").lower()
    prior_q = str(hotel.get("prior_quote") or "")
    assoc_list = hotel.get("assoc") if isinstance(hotel.get("assoc"), list) else []
    has_member_kind = any(
        isinstance(a, dict) and (
            "member" in str(a.get("kind") or "").lower()
            or RECOMMENDED_MEMBER_RE.search(str(a.get("name") or "") + " " + str(a.get("note") or ""))
        )
        for a in assoc_list
    )
    if badge == "association_member" or has_member_kind or RECOMMENDED_MEMBER_RE.search(prior_q):
        return False, "member_recommendation"
    if badge not in ("association", "certified"):
        return False, "not_association"
    assoc_name = str(hotel.get("assoc_name") or "").strip()
    if assoc_name:
        ctoks = _tokens(str(hotel.get("city") or ""))
        h_toks = _tokens(str(hotel.get("name") or "")) - ctoks
        a_toks = _tokens(assoc_name) - ctoks
        if h_toks and a_toks and not (h_toks & a_toks):
            return False, "assoc_mismatch"
    if hotel.get("assoc_verified") is True:
        return True, "b13_verified"
    match_info = hotel.get("assoc_match")
    if isinstance(match_info, dict) and match_info.get("name_match") is True:
        dist_m = match_info.get("distance_m")
        close = isinstance(dist_m, (int, float)) and dist_m <= 250
        if close or match_info.get("same_domain") is True or match_info.get("same_address") is True:
            return True, "b13_verified"
    return False, "assoc_unverified"


def is_complete_quote(quote: str, faq_answer: str = "") -> bool:
    """B1: >= 20 chars, not just a lone question, not an obvious mid-word truncation fragment."""
    q = _norm_ws(quote)
    if len(q) < MIN_QUOTE_LEN:
        return False
    if q.endswith("?") and not faq_answer:
        return False
    if re.fullmatch(r"[\d\W]+", q):
        return False
    return True


def _has_pure_positive_gf(text: str) -> bool:
    """True when text contains an affirmative GF offer NOT solely inside a negation clause."""
    if not AFFIRMATIVE_GF_OFFER_RE.search(text):
        return False
    if re.search(r"(?:however|but|although|though|still|nevertheless|yet|purtroppo|pero|jedoch|toutefois|ancak|hoewel|maar|mas|ale)\b.{0,140}(?:gluten[\s\-]?free|senza\s+glutine|sin\s+gluten|sans\s+gluten|glutenfrei|glutensiz|glutenvrij|sem\s+gl[uú]ten|bezgluten)", text, re.I | re.S):
        return True
    stripped = NEGATIVE_NO_OFFER_RE.sub(" ", text)
    stripped = ALLERGEN_CONTAINS_RE.sub(" ", stripped)
    return bool(AFFIRMATIVE_GF_OFFER_RE.search(stripped))


def enforce_cross_contamination(
    evidence_text: str,
    llm_cc: str = "not_mentioned",
    llm_warning_quote: str = "",
) -> tuple[str, str]:
    """B14: If a warning phrase exists anywhere in evidence_text, cc MUST be 'warning_stated' with quote."""
    txt = _norm_ws(evidence_text)
    m = CC_WARN_PHRASES_RE.search(txt)
    if m:
        sents = re.split(r"(?<=[.!?…。！？])\s+|\n+", txt)
        w_quote = next((s.strip() for s in sents if CC_WARN_PHRASES_RE.search(s)), "")
        if not w_quote:
            w_quote = txt[max(0, m.start() - 60) : m.end() + 100].strip()
        return "warning_stated", w_quote[:350]
    if llm_cc == "warning_stated" and llm_warning_quote and verify_verbatim_quote(llm_warning_quote, [txt]):
        return "warning_stated", _norm_ws(llm_warning_quote)[:350]
    if llm_cc == "precautions_stated":
        return "precautions_stated", ""
    return "not_mentioned", ""


def ground_scope_tags(llm_scope: list[str] | None, evidence_text: str) -> tuple[list[str], dict[str, str]]:
    """B15: Keep each scope tag ONLY if grounded in evidence_text."""
    txt = _norm_ws(evidence_text)
    grounded: list[str] = []
    proof: dict[str, str] = {}
    for raw_tag in llm_scope or []:
        tag = str(raw_tag).strip().lower()
        pat = SCOPE_GROUND_RE.get(tag)
        if not pat or tag in grounded:
            continue
        m = pat.search(txt)
        if m:
            grounded.append(tag)
            lo = max(0, m.start() - 40)
            hi = min(len(txt), m.end() + 60)
            proof[tag] = txt[lo:hi].strip()
    return grounded, proof


def is_hacked_or_parked(hotel: dict[str, Any], packets: list[EvidencePacket], site_record: SiteRecord | None = None) -> bool:
    """B7: Check titles, URLs, and text for gambling/pharma/spam/parked/suspended signals."""
    blobs = [str(hotel.get("site_title") or ""), str(hotel.get("website") or "")]
    for p in packets:
        blobs.extend([p.page_url, p.page_title, p.paragraph[:1200]])
    if site_record:
        for pg in site_record.pages[:3]:
            blobs.extend([pg.final_url, pg.title, pg.clean_text[:2500]])
    return any(HACKED_SPAM_RE.search(b) for b in blobs if b)


def check_non_lodging_certain(hotel: dict[str, Any], packets: list[EvidencePacket], site_record: SiteRecord | None = None) -> bool:
    """B3: Return True only when strongly non-lodging with zero lodging evidence."""
    name = str(hotel.get("name") or "")
    dom = _domain_of(str(hotel.get("website") or ""))
    ld_types = {t.lower() for p in packets for t in (p.json_ld_types or [])}
    if site_record:
        for pg in site_record.pages:
            for obj in pg.json_ld or []:
                t = obj.get("@type")
                if isinstance(t, str):
                    ld_types.add(t.lower())
                elif isinstance(t, list):
                    ld_types.update(str(x).lower() for x in t)
    has_lodging_ld = bool(ld_types & LODGING_LD_TYPES)
    has_non_lodging_ld = bool(ld_types & NON_LODGING_LD_TYPES)
    has_lodging_txt = any(p.lodging_text_signal for p in packets)

    if has_lodging_ld:
        return False
    if has_non_lodging_ld and not LODGING_WORDS_RE.search(name) and not has_lodging_txt:
        return True
    if NON_LODGING_STRONG_RE.search(name):
        strong_hotel_word = re.search(
            r"\b(?:hotel|h[ôo]tel|hoteli|hotell|inn|resort|hostel|motel|lodge|b\s*&\s*b|bnb|bed\s*(?:&|and)\s*breakfast|"
            r"guesthouse|guest\s*house|pension|pensione|agriturismo|aparthotel|apartahotel|suites?|albergo|locanda|"
            r"posada|pousada|ryokan|hostal|parador|auberge|gasthof|gasthaus)\b",
            name,
            re.I,
        )
        if not strong_hotel_word and not has_lodging_txt:
            return True
        if not LODGING_WORDS_RE.search(name):
            if re.search(r"\b(?:cheeseworld|cheese\s+shop|deli|bakery|tour\s+operator|dormitory|river\s+hall|fashion\s+shop|boardwalk|beach\s+club|ocean\s+club)\b", name, re.I):
                return True
    if re.match(r"^(?:restaurant|ristorante|pizzeria|bakery|boulangerie|caf[eé]|skiworld)\.", dom) and not LODGING_WORDS_RE.search(name):
        return True
    all_urls = " ".join([str(hotel.get("website") or "")] + [p.page_url for p in packets])
    if re.search(r"\.(?:edu|ac\.uk)(?:[/:?#]|$)", dom + "/", re.I) or re.search(r"(?:/campus[\-_]life/|/dinewest/|/chalet[\-_]menus|skiworld\.co\.uk)", all_urls, re.I):
        return True
    strong_hotel_word_any = re.search(
        r"\b(?:hotel|h[ôo]tel|hoteli|hotell|inn|resort|hostel|motel|lodge|b\s*&\s*b|bnb|bed\s*(?:&|and)\s*breakfast|"
        r"guesthouse|guest\s*house|pension|pensione|agriturismo|aparthotel|apartahotel|suites?|albergo|locanda|"
        r"posada|pousada|ryokan|hostal|parador|auberge|gasthof|gasthaus)\b",
        name,
        re.I,
    )
    if not strong_hotel_word_any:
        web_path = ""
        try:
            web_path = urllib.parse.urlparse(str(hotel.get("website") or "")).path.lower()
        except Exception:
            web_path = ""
        if re.search(r"/(?:vara-pubar|our-pubs|pubs|farm-park|animal-park|wildlife-park|zoo|theme-park)(?:/|$)", web_path, re.I):
            return True
        if re.search(r"(?:animals|farmpark|wildlife|cheeseworld)\.(?:co\.uk|com|org|net)$", dom, re.I):
            return True
    return False


def collect_second_opinion_flags(
    hotel: dict[str, Any],
    packets: list[EvidencePacket],
    site_record: SiteRecord | None = None,
    primary_res: dict[str, Any] | None = None,
) -> list[str]:
    """Collect rule-based flags from §4.3 & B17–B23 (NO confidence score — B10!)."""
    flags: list[str] = []
    name = str(hotel.get("name") or "")
    city = str(hotel.get("city") or "")
    own_doms = _own_domains(hotel, site_record)
    web_dom = _reg_domain(_domain_of(str(hotel.get("final_url") or hotel.get("website") or "")))
    all_text = " ".join(p.full_context_text() for p in packets)
    all_urls = " ".join(p.page_url for p in packets)
    all_titles = " ".join(p.page_title for p in packets)

    # 1. name_city_mismatch + external_domain (B23: redirected final_url counts as own domain!)
    if own_doms and any(
        (pd := _reg_domain(_domain_of(p.page_url))) and pd not in own_doms
        for p in packets
    ):
        flags.append("external_domain")
        flags.append("name_city_mismatch")

    ntoks = _tokens(name)
    ctoks = _tokens(city)
    if "name_city_mismatch" not in flags and ntoks and (all_titles or all_urls):
        hay = (all_titles + " " + all_urls + " " + all_text[:1500]).lower()
        name_hit = any(t in hay for t in ntoks)
        city_hit = (not ctoks) or any(t in hay for t in ctoks)
        if not name_hit or (ctoks and not city_hit and web_dom in CHAIN_DOMAINS):
            flags.append("name_city_mismatch")

    # 2. chain_domain
    if web_dom in CHAIN_DOMAINS or any(_reg_domain(_domain_of(p.page_url)) in CHAIN_DOMAINS for p in packets):
        flags.append("chain_domain")

    # 3. nearby_or_local_heading (B17: non-overridable by second model; B28: live landmark distances use b28_nearby_distance)
    is_live_h = bool(hotel.get("is_live_hotel", False))
    if is_live_h:
        if any(
            NEARBY_STRONG_RE.search(p.heading_path + " " + p.page_title + " " + p.full_context_text())
            for p in packets
        ):
            flags.append("nearby_or_local_heading")
    else:
        if any(
            has_nearby_distance(p)
            or NEARBY_RE.search(p.heading_path + " " + p.page_title + " " + p.full_context_text())
            for p in packets
        ):
            flags.append("nearby_or_local_heading")

    # 4. restaurant_like_name
    if NON_LODGING_STRONG_RE.search(name):
        flags.append("restaurant_like_name")

    # 5. review_like_language
    if any(p.zone == "review" or REVIEW_URL_RE.search(p.page_url) or GUEST_VOICE_RE.search(p.full_context_text()) for p in packets):
        flags.append("review_like_language")

    # 6. negation_word_present
    if (
        NEGATIVE_NO_OFFER_RE.search(all_text)
        or NOT_SUITABLE_CELIAC_RE.search(all_text)
        or ALLERGEN_CONTAINS_RE.search(all_text)
        or CC_WARN_PHRASES_RE.search(all_text)
        or re.search(r"(?:do\s+not\s+have\s+a\s+special\s+menu|will\s+(?:gladly\s+)?evaluate|allergen[es]?\s*[\-_]?info|/allergen(?:s|e))", all_text + " " + all_urls, re.I)
    ):
        flags.append("negation_word_present")

    # 7. footer_or_menu_only
    if packets and all(p.zone in ("footer", "nav", "menu") for p in packets):
        flags.append("footer_or_menu_only")

    # 8. blog_or_event_url
    if BLOG_EVENT_URL_RE.search(all_urls):
        flags.append("blog_or_event_url")

    # 9. conflicts_with_prior
    prior_dec = str(hotel.get("prior_decision") or "").lower()
    if prior_dec and primary_res:
        prim_yes = (
            primary_res.get("is_lodging") == "yes"
            and primary_res.get("is_this_hotel") == "yes"
            and primary_res.get("offers_gf") == "yes"
        )
        if (prior_dec in ("rejected", "hold") and prim_yes) or (prior_dec == "published" and not prim_yes):
            flags.append("conflicts_with_prior")

    # 10. non_lodging_uncertain
    ld_types = {t.lower() for p in packets for t in (p.json_ld_types or [])}
    if site_record:
        for pg in site_record.pages:
            for obj in pg.json_ld or []:
                t = obj.get("@type")
                if isinstance(t, str):
                    ld_types.add(t.lower())
                elif isinstance(t, list):
                    ld_types.update(str(x).lower() for x in t)
    if (
        not LODGING_WORDS_RE.search(name)
        and not (ld_types & LODGING_LD_TYPES)
        and not any(p.lodging_text_signal for p in packets)
    ):
        flags.append("non_lodging_uncertain")

    # 11. B19: weak / contact-only commitment hint
    if CONTACT_ONLY_HINT_RE.search(all_text):
        flags.append("weak_commitment")

    # 12. B20: country mismatch (ccTLD or JSON-LD addressCountry; non-overridable!)
    cm, _ = check_country_mismatch(hotel, packets, site_record)
    if cm:
        flags.append("country_mismatch")

    # 13. B20: city mismatch check directly on structured JSON-LD addresses
    c_vars = _city_variants(city)
    if c_vars:
        addrs = list(hotel.get("site_addresses") or [])
        if not addrs and site_record is not None:
            addrs = extract_site_addresses(site_record)
        loc_addrs = [a for a in addrs if str(a.get("locality") or "").strip()]
        if loc_addrs:
            addr_hay = _fold_ascii(" ".join(
                f"{a.get('locality') or ''} {a.get('region') or ''} {a.get('street') or ''}"
                for a in loc_addrs
            ))
            if not any(cv in addr_hay for cv in c_vars):
                flags.append("city_mismatch_check")

    return flags


def evaluate_pre_llm(
    hotel: dict[str, Any],
    packets: list[EvidencePacket],
    site_record: SiteRecord | None = None,
) -> tuple[str, list[str], list[str], dict[str, Any]]:
    """Deterministic Stage-2 pre-LLM triage (B1-B23).

    Returns: (decision, reject_codes, second_opinion_flags, extras)
    decision: 'reject' (hard reject, skip LLM) | 'pass_to_llm' | 'no_evidence'
    """
    reject_codes: list[str] = []
    extras: dict[str, Any] = {"drop_website": False}

    # B7: hacked / parked / suspended (drops BOTH evidence and website)
    if is_hacked_or_parked(hotel, packets, site_record):
        reject_codes.append("hacked_spam")
        extras["drop_website"] = True
        return "reject", reject_codes, [], extras

    # D3: OTA / social / shortener masquerading as hotel website
    wdom = _domain_of(str(hotel.get("website") or ""))
    if wdom and (wdom in OTA_SOCIAL_SHORTENER_DOMAINS or _reg_domain(wdom) in OTA_SOCIAL_SHORTENER_DOMAINS):
        reject_codes.append("ota_or_social_website")
        extras["drop_website"] = True
        if not packets or all(_reg_domain(_domain_of(p.page_url)) in OTA_SOCIAL_SHORTENER_DOMAINS for p in packets):
            return "reject", reject_codes, [], extras

    # B23: own domains include redirected final_url
    own_doms = _own_domains(hotel, site_record)
    has_official_own_site_pkt = any(
        p.zone in ("main", "faq", "menu", "pdf")
        and _reg_domain(_domain_of(p.page_url)) in own_doms
        and not RECOMMENDED_MEMBER_RE.search(p.paragraph)
        for p in packets
    )

    badge = str(hotel.get("badge") or "").lower()
    assoc_list = hotel.get("assoc") if isinstance(hotel.get("assoc"), list) else []
    has_member_assoc = any(
        isinstance(a, dict) and (
            "member" in str(a.get("kind") or "").lower()
            or RECOMMENDED_MEMBER_RE.search(f"{a.get('name') or ''} {a.get('note') or ''}")
        )
        for a in assoc_list
    )
    if (badge == "association_member" or has_member_assoc or RECOMMENDED_MEMBER_RE.search(str(hotel.get("prior_quote") or ""))) and not has_official_own_site_pkt:
        reject_codes.append("member_recommendation")
        return "reject", reject_codes, [], extras
    if packets and all(RECOMMENDED_MEMBER_RE.search(p.paragraph) for p in packets):
        reject_codes.append("member_recommendation")
        return "reject", reject_codes, [], extras

    assoc_name = str(hotel.get("assoc_name") or "").strip()
    if assoc_name and not has_official_own_site_pkt:
        ctoks = _tokens(str(hotel.get("city") or ""))
        h_toks = _tokens(str(hotel.get("name") or "")) - ctoks
        a_toks = _tokens(assoc_name) - ctoks
        if h_toks and a_toks and not (h_toks & a_toks):
            reject_codes.append("assoc_mismatch")
            return "reject", reject_codes, [], extras

    # Bug A: unverified association directory URLs only (not the hotel's own site) -> no_evidence
    if packets and all(_reg_domain(_domain_of(p.page_url)) in ASSOC_DIRECTORY_DOMAINS for p in packets):
        if hotel.get("assoc_verified") is not True:
            return "no_evidence", [], [], extras

    # B3: Certain non-lodging places
    if check_non_lodging_certain(hotel, packets, site_record):
        reject_codes.append("non_lodging")
        return "reject", reject_codes, [], extras

    if not packets:
        return "no_evidence", [], [], extras

    def _norm_locale_path(url: str) -> str:
        try:
            pth = urllib.parse.urlparse(url).path.lower()
        except Exception:
            pth = (url or "").lower()
        return re.sub(r"^/(?:[a-z]{2}(?:_[a-z]{2})?)/", "/", pth)

    is_live_hotel = bool(hotel.get("is_live_hotel", False))
    surviving: list[EvidencePacket] = []
    b28_soft_pkts: list[EvidencePacket] = []
    b28_soft_flags: set[str] = set()
    saw_reasons: set[str] = set()
    dropped_partner_paths: set[str] = set()
    for p in packets:
        # B29: expand short GF items on main/menu/faq/pdf with heading/sibling context before tiny_quote.
        p = enrich_short_gf_packet(p)
        txt = p.full_context_text()
        q = p.quote
        try:
            url_path = urllib.parse.urlparse(p.page_url).path.lower()
        except Exception:
            url_path = p.page_url.lower()

        # B20: Directory / multi-property portal wrong property path
        if is_wrong_directory_property_path(hotel, p):
            saw_reasons.add("other_property_path")
            continue

        # B6: template / placeholder text
        if TEMPLATE_PLACEHOLDER_RE.search(txt):
            saw_reasons.add("template")
            continue

        # B18: UNCONDITIONAL "not suitable for celiacs" (never bypassed by affirmative offers!)
        if NOT_SUITABLE_CELIAC_RE.search(txt):
            saw_reasons.add("not_suitable_celiac")
            continue

        # E4: external partner pastry bar / local delivery chain (also drops sibling locale copies)
        if EXTERNAL_PARTNER_VENUE_RE.search(txt):
            saw_reasons.add("external_partner_or_delivery")
            dropped_partner_paths.add(_norm_locale_path(p.page_url))
            continue

        # E5: generic third-person hotel/etiquette article
        if GENERIC_HOTEL_ARTICLE_RE.search(txt):
            saw_reasons.add("generic_article")
            continue

        # B6: supermarket / mini-market without hotel food words
        if SUPERMARKET_RE.search(txt) and not FOOD_WORDS_RE.search(txt):
            saw_reasons.add("nearby_supermarket")
            continue

        # B6: beer/soft-drink-only without food words
        if (BEER_ONLY_RE.search(txt) or DRINK_ONLY_RE.search(txt)) and not FOOD_WORDS_RE.search(txt):
            saw_reasons.add("beer_only")
            continue

        # B6: cosmetic / pet food without guest food words
        if COSMETIC_PET_RE.search(txt) and not FOOD_WORDS_RE.search(txt):
            saw_reasons.add("cosmetic")
            continue

        # B6: unanswered FAQ question
        if q.rstrip().endswith("?") and not p.faq_answer:
            saw_reasons.add("faq_unanswered")
            continue

        # B1: broken/tiny quote with no full context (after B29 enrichment)
        if len(_norm_ws(p.paragraph)) < MIN_QUOTE_LEN and len(_norm_ws(q)) < MIN_QUOTE_LEN:
            saw_reasons.add("tiny_quote")
            continue

        # B5: allergen-only or reverse-meaning WITHOUT affirmative GF offer
        has_neg = bool(NEGATIVE_NO_OFFER_RE.search(txt))
        has_alg = bool(ALLERGEN_CONTAINS_RE.search(txt))
        if (has_neg or has_alg) and not _has_pure_positive_gf(txt):
            saw_reasons.add("negative_no_offer" if has_neg else "allergen_only")
            continue

        # B28 soft-flaggable checks (live hotels only: become mandatory 2-model flags; non-live: hard rejects!)
        pkt_b28_codes: list[str] = []
        if p.zone == "review" or REVIEW_URL_RE.search(p.page_url) or GUEST_VOICE_RE.search(p.paragraph):
            pkt_b28_codes.append("guest_review")
        if has_nearby_distance(p):
            pkt_b28_codes.append("nearby_distance")
        is_blog_or_event = bool(
            url_path and (
                HARD_NON_DINING_URL_RE.search(url_path)
                or (NUMERIC_SLUG_URL_RE.search(url_path) and not url_path.endswith(".pdf"))
                or (
                    BLOG_DATE_URL_RE.search(url_path)
                    and "/wp-content/uploads/" not in url_path
                    and not url_path.endswith(".pdf")
                )
            )
        )
        if is_blog_or_event:
            pkt_b28_codes.append("blog_or_event_url")

        if pkt_b28_codes:
            for c in pkt_b28_codes:
                saw_reasons.add(c)
            if is_live_hotel:
                b28_soft_pkts.append(p)
                for c in pkt_b28_codes:
                    b28_soft_flags.add(f"b28_{c}")
                if "blog_or_event_url" in pkt_b28_codes and url_path and BLOG_NEWS_POST_URL_RE.search(url_path):
                    b28_soft_flags.add("b28_blog_news_post")
            continue

        surviving.append(p)

    if dropped_partner_paths:
        surviving = [p for p in surviving if _norm_locale_path(p.page_url) not in dropped_partner_paths]
        b28_soft_pkts = [p for p in b28_soft_pkts if _norm_locale_path(p.page_url) not in dropped_partner_paths]

    chosen_pkts = surviving
    used_b28_soft = False
    if not chosen_pkts and is_live_hotel and b28_soft_pkts:
        chosen_pkts = b28_soft_pkts
        used_b28_soft = True

    if not chosen_pkts:
        return "reject", sorted(saw_reasons or {"no_valid_evidence"}), [], extras

    flags = collect_second_opinion_flags(hotel, chosen_pkts, site_record)
    if used_b28_soft:
        flags = sorted(set(flags) | b28_soft_flags)
    extras["surviving_count"] = len(chosen_pkts)
    extras["surviving_packets"] = chosen_pkts
    if used_b28_soft:
        extras["b28_soft_flags"] = sorted(b28_soft_flags)
    return "pass_to_llm", [], flags, extras


# ---------------- B26: Technical failure codes (review, never reject) ----------------
TECHNICAL_REVIEW_CODES = frozenset({
    "tiny_quote",
    "quote_not_verbatim",
    "allergen_only",
    "quote_missing_kw",
    "incomplete_quote",
})

# ---------------- B24: Post-LLM code gate (non-overridable -> review) ----------------
B24_URL_RE = re.compile(
    r"(?:(?:^|[/\-_])(?:"
    r"recipes?|recipe[-_]category|rezepte?|ricett[ae]|recetas?|recettes?|recept(?:y|en)?|przepisy?|tarif(?:ler|i)?|resept(?:er|it)?|"
    r"catering|traiteur|partyservice|"
    r"weddings?|wesel[ae]|komuni[a-z]*|hochzeit(?:en)?|matrimon(?:io|i)|bodas?|mariages?|bruiloft(?:en)?|casamentos?|"
    r"conferences?|banquets?|events?|eventi|eventos|veranstaltungen|evenements?|wydarzenia|konferencje|tagung(?:en)?|"
    r"private[-_]dining|specjalne[-_]menu|special[-_]events?|"
    r"festive|christmas|xmas|noel|weihnacht(?:en|s)?|natale|navidad|ostern|pasqua|pascua|paques|sylwester|thanksgiving|valentine(?:s)?|halloween|"
    r"local[-_](?:shops|eats|guide|dining)|eating[-_]out|eat[-_]out|things[-_]to[-_]do|sightseeing|area[-_]guide|nearby|where[-_]to[-_]eat|places[-_]to[-_]eat|"
    r"blogs?|news|aktualnosci|actualites|notizie|noticias|neuigkeiten|nieuws|nyheter|uutiset|articles?|journal|magazine|stories|"
    r"jobs?|careers?|karriere|vacancies|stellenangebote|empleo|lavora[-_]con[-_]noi|recrutement|"
    r"denni[-_]menu|daily[-_]menu|tageskarte|menu[-_]del[-_](?:giorno|dia)|menu[-_]du[-_]jour|"
    r"menu[-_]\d{1,2}[-_]\d{1,2}[-_]\d{2,4}|menu[-_]\d{4}[-_]\d{2}[-_]\d{2}|"
    r"20(?:1\d|2[0-5])[-_](?:menu|carta|speisekarte)|menu[-_]20(?:1\d|2[0-5])"
    r")(?:$|[/\-_.?#])"
    r"|/\d{2,6}-[a-z0-9_\-]{8,}\.html?$)",
    re.I,
)

B24_REVIEW_SIG_RE = re.compile(
    r"(?:[\"”»’]\s*[—\-–|]?\s*[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,}\s+[A-ZÀ-ÖØ-Þ]\."
    r"|\b(?:yelp|tripadvisor|google\s+reviews?|booking\.com\s+reviews?|expedia\s+reviews?|verified\s+guest|reviewed\s+by)\b)",
    re.I,
)

B24_HOLIDAY_RE = re.compile(
    r"\b(?:christmas|xmas|festive\s+(?:menu|afternoon|dining|season|package|feast)|"
    r"new\s+year['’]?s\s+(?:eve|day|dinner|menu)|thanksgiving|"
    r"easter\s+(?:menu|brunch|lunch|dinner|monday|sunday)|"
    r"valentine['’]?s\s+(?:day|menu|dinner)|"
    r"weihnachts(?:men[üu]|feier|essen)|men[uù]\s+d[ei]\s+(?:no[ëe]l|natale|navidad)|"
    r"przyj[ęe]cie\s+komunijne|komunijn[aeoy]|sylwester)\b",
    re.I,
)

B24_TEMPLATE_RE = re.compile(
    r"(?:\[[^\]]{3,80}(?:gluten|sin\s+gluten|sans\s+gluten|senza\s+glutine|glutenfrei|vegan|vegetarian)[^\]]*\]"
    r"|\blorem\s+ipsum\b)",
    re.I,
)


def check_b24_post_llm_gate(
    evidence_url: str,
    heading_path: str,
    quote: str,
    full_context: str = "",
) -> list[str]:
    """B24: Non-overridable post-LLM code gate -> review.

    Excludes /wp-content/uploads/ from URL path checks and never flags 6+ word slugs alone.
    """
    reasons: list[str] = []
    if evidence_url:
        try:
            url_path = urllib.parse.urlparse(evidence_url).path.lower()
        except Exception:
            url_path = evidence_url.lower()
        if url_path and "/wp-content/uploads/" not in url_path and B24_URL_RE.search(url_path):
            reasons.append("b24_url")
    sig_hay = f"{quote or ''} {full_context or ''}"
    if sig_hay.strip() and B24_REVIEW_SIG_RE.search(sig_hay):
        reasons.append("b24_review_sig")
    hol_hay = f"{heading_path or ''} {quote or ''}"
    if hol_hay.strip() and B24_HOLIDAY_RE.search(hol_hay):
        reasons.append("b24_holiday")
    if sig_hay.strip() and B24_TEMPLATE_RE.search(sig_hay):
        reasons.append("b24_template")
    return reasons


# ---------------- B25: Identity, restaurant sub-entity & chain-branch gate (non-overridable -> review) ----------------
B25_DINING_SUBENTITY_URL_RE = re.compile(
    r"/(?:dining|culinary|restaurants?|ristorante|bars?|eat-and-drink)/[a-z0-9\-]{2,}",
    re.I,
)
B25_RESTAURANT_LD_TYPES = frozenset({
    "restaurant", "barorpub", "cafeorcoffeeshop", "bakery", "fastfoodrestaurant",
})
B25_STOP_NAME_TOKS = frozenset({
    "hotel", "hotels", "hoteli", "hotell", "inn", "inns", "resort", "resorts", "spa",
    "suites", "suite", "lodge", "hostel", "motel", "pension", "pensione", "gasthof",
    "gasthaus", "genussgasthof", "landgasthof", "vitalhotel", "biohotel", "bio",
    "boutique", "grand", "park", "city", "beach", "royal", "palace", "central", "plaza",
    "villa", "villas", "casa", "residence", "apartments", "apartment", "rooms", "house",
    "guesthouse", "bnb", "bed", "breakfast", "restaurant", "ristorante", "bar", "grille",
    "grill", "cafe", "the", "and", "for", "with", "der", "die", "das", "und", "del",
    "della", "les", "des", "los", "las", "san", "santa", "saint", "van", "von", "zum",
    "zur", "b", "at", "in", "by", "of", "on", "de", "la", "le", "di", "da", "el",
})
B25_GENERIC_URL_SEGS = frozenset({
    "about", "dining", "restaurant", "restaurants", "breakfast", "food", "menu", "menus",
    "faq", "faqs", "services", "amenities", "rooms", "suites", "stay", "offers", "packages",
    "info", "contact", "gallery", "wellness", "spa", "hotel", "hotels", "home", "page",
    "pages", "en", "de", "fr", "it", "es", "nl", "pt", "pl", "sv", "cs", "tr", "uk", "us",
    "wp-content", "uploads", "assets", "files", "media", "pdf", "pdfs", "en-us", "en-gb",
})
B25_STD_SUBPAGES = frozenset({
    "faq", "faqs", "dining", "restaurant", "breakfast", "rooms", "services", "menu",
    "menus", "food", "eat", "culinary", "stay", "info", "about",
})
_LOCALE_SEG_RE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2})?$", re.I)


_LOCALE3 = frozenset({"eng", "deu", "ger", "ita", "fra", "fre", "esp", "spa", "nld", "pol", "rus", "por"})
# A facility of the same hotel (its bistro, spa...) is never a sister branch.
_FACILITY_SEG_RE = re.compile(r"bistro|restaurant|ristorante|brasserie|trattoria|osteria|gasthof|cafe|caffe|wellness|-spa$|^spa-|bem-estar|bienestar", re.I)


def _branch_segs(url: str) -> tuple[str, str, str]:
    """(locale, first path segment, standard sub-page) of `url`, or ("", "", "") (B31)."""
    try:
        segs = [s.lower() for s in (urllib.parse.urlparse(url).path or "").split("/") if s]
    except Exception:
        return "", "", ""
    loc: list[str] = []
    while segs and (_LOCALE_SEG_RE.match(segs[0]) or segs[0] in _LOCALE3):
        loc.append(segs[0])
        segs = segs[1:]
    if len(segs) < 2:
        return "", "", ""
    seg1, seg2 = segs[0], segs[1].split(".")[0]
    if seg1 in B25_GENERIC_URL_SEGS or seg1.isdigit() or seg2 not in B25_STD_SUBPAGES:
        return "", "", ""
    if _FACILITY_SEG_RE.search(seg1):
        return "", "", ""
    return "/".join(loc), seg1, seg2


def build_branch_ctx(page_urls: list[str], known_cities: set[str] | frozenset[str]) -> dict[str, list[str]]:
    """B31: which first path segments of this site really look like a branch.

    `other_city`: segment is a known city name. `siblings`: >=2 different first segments carry the SAME sub-page
    within the same language version (`/uebers-x/faq` and `/en/about-us/faq` are one page in two languages).
    """
    by_sub: dict[tuple[str, str], set[str]] = {}
    cities: set[str] = set()
    for u in page_urls:
        loc, s1, s2 = _branch_segs(u)
        if not s1:
            continue
        by_sub.setdefault((loc, s2), set()).add(s1)
        if _fold_ascii(s1).strip() in known_cities:
            cities.add(s1)
    sib = {s for group in by_sub.values() if len(group) >= 2 for s in group}
    return {"other_city": sorted(cities), "siblings": sorted(sib)}


def check_b25_identity_gate(
    hotel: dict[str, Any],
    packets: list[EvidencePacket],
    site_identity: dict[str, list[str]] | None = None,
    evidence_url: str = "",
    decision_by: str = "",
) -> list[str]:
    """B25: Non-overridable post-LLM identity & restaurant-subentity gate -> review.

    Strictly checks titles + JSON-LD names/types + headings + URLs (NEVER nav/body clean_text).
    Skipped for association_b13 decisions. Name/LD checks skipped on blocked-prior without site_identity.
    """
    if decision_by == "association_b13":
        return []
    reasons: list[str] = []
    name = str(hotel.get("name") or "").strip()
    city = str(hotel.get("city") or "").strip()
    website = str(hotel.get("website") or "").strip()
    has_lodging_word = bool(LODGING_WORDS_RE.search(name))

    # (a) Restaurant/bar/grille-only name
    if name and NON_LODGING_STRONG_RE.search(name) and not has_lodging_word:
        reasons.append("b25_restaurant_name")

    # (b) Dining sub-entity registered URL (e.g., /dining/crudo)
    if website and not has_lodging_word:
        try:
            wpath = urllib.parse.urlparse(website).path.lower()
        except Exception:
            wpath = website.lower()
        if B25_DINING_SUBENTITY_URL_RE.search(wpath):
            reasons.append("b25_dining_subentity_url")

    ident = site_identity if isinstance(site_identity, dict) else {}
    has_ident = any(bool(ident.get(k)) for k in ("titles", "ld_names", "ld_types", "headings", "urls"))
    skip_site_checks = bool(hotel.get("used_prior_blocked")) and not has_ident

    if not skip_site_checks:
        # (c) Restaurant-only JSON-LD types
        ld_types = {str(t).lower() for t in (ident.get("ld_types") or [])}
        for p in packets:
            ld_types.update(str(t).lower() for t in (p.json_ld_types or []))
        if (ld_types & B25_RESTAURANT_LD_TYPES) and not (ld_types & LODGING_LD_TYPES) and not has_lodging_word:
            reasons.append("b25_restaurant_ld_only")

        # (d) Distinctive hotel name tokens absent from site identity (titles + ld_names + urls + headings ONLY)
        hay_parts: list[str] = []
        for k in ("titles", "ld_names", "urls", "headings"):
            hay_parts.extend(str(v) for v in (ident.get(k) or []) if v)
        for p in packets:
            if p.page_title:
                hay_parts.append(p.page_title)
            if p.page_url:
                hay_parts.append(p.page_url)
            if p.heading_path:
                hay_parts.append(p.heading_path)
        if name and hay_parts:
            raw_hay = " ".join(hay_parts)
            folded_hay = _fold_ascii(raw_hay)
            compact_hay = folded_hay.replace(" ", "")
            city_toks = set()
            for cv in _city_variants(city):
                city_toks.update(cv.split())
            name_toks = [t for t in _fold_ascii(name).split() if len(t) >= 3]
            dtoks = [t for t in name_toks if t not in B25_STOP_NAME_TOKS and t not in city_toks]
            if dtoks and not any((t in folded_hay or t in compact_hay) for t in dtoks):
                # Check structured address fallback (must match city AND distinctive street/name token if present)
                addr_ok = False
                addrs = hotel.get("site_addresses") or []
                if isinstance(addrs, list) and addrs and city_toks:
                    for a in addrs:
                        if not isinstance(a, dict):
                            continue
                        aloc = _fold_ascii(str(a.get("locality") or ""))
                        astreet = _fold_ascii(str(a.get("street") or ""))
                        if aloc and any(ct in aloc for ct in city_toks) and any(dt in astreet for dt in dtoks):
                            addr_ok = True
                            break
                if not addr_ok:
                    reasons.append("b25_name_not_on_site")

    # (e) Chain / multi-branch wrong branch path (e.g., carathotels.com/basel/faq/ for carat-hotel-rheingau.de)
    ev_u = evidence_url or (packets[0].page_url if packets else "")
    if website and ev_u:
        try:
            w_path = (urllib.parse.urlparse(website).path or "").strip("/")
            e_segs_raw = [s for s in (urllib.parse.urlparse(ev_u).path or "").split("/") if s]
        except Exception:
            w_path, e_segs_raw = "", []
        e_segs = [s.lower() for s in e_segs_raw]
        while e_segs and _LOCALE_SEG_RE.match(e_segs[0]):
            e_segs = e_segs[1:]
        if (not w_path) and len(e_segs) >= 2:
            seg1, seg2 = e_segs[0], e_segs[1].split(".")[0]
            # B31: an unknown word is not a branch. Needs a known other city or sibling branches on the same site.
            # Without a computed context (legacy callers) the stricter old behaviour is kept.
            bctx = hotel.get("branch_ctx")
            looks_branch = True
            if isinstance(bctx, dict):
                looks_branch = seg1 in (bctx.get("other_city") or []) or seg1 in (bctx.get("siblings") or [])
            if looks_branch and seg1 not in B25_GENERIC_URL_SEGS and seg2 in B25_STD_SUBPAGES and not seg1.isdigit():
                f_seg1 = _fold_ascii(seg1)
                self_hay = _fold_ascii(f"{name} {city} {hotel.get('slug') or ''}")
                if f_seg1 and f_seg1 not in self_hay and f_seg1.replace(" ", "") not in self_hay.replace(" ", ""):
                    ev_title = packets[0].page_title if packets else ""
                    ev_hay = _fold_ascii(f"{ev_u} {ev_title}")
                    check_toks = [
                        t for t in _fold_ascii(f"{name} {city}").split()
                        if len(t) >= 3 and t not in B25_STOP_NAME_TOKS
                    ]
                    if check_toks and any(t not in ev_hay and t not in ev_hay.replace(" ", "") for t in check_toks):
                        reasons.append(f"b25_chain_other_branch:{seg1}")

    return reasons


# ---------------- G15: Risk-ordered judge queue (verdicts & rules unchanged) ----------------
G15_PRIORITY_COUNTRIES = frozenset({"US", "CA", "GB"})
_G15_RESTAURANT_NAME_RE = re.compile(
    r"\b(?:restaurant|ristorante|restaurace|trattoria|osteria|pizzeria|bistro|brasserie|taverne?|steakhouse|bakery|pastry|caf[eé]|eatery|diner|catering|pub|bar|grill|grille)\b",
    re.I,
)


def _g15_eval_tier0_and_flags(item: dict[str, Any]) -> tuple[bool, list[str]]:
    """Classify whether an item resolves deterministically before LLM (Tier 0) and return pre-LLM rule_flags."""
    import datetime as _dt
    from gfcore.extract import packets_from_raw_snippets

    pkts: list[EvidencePacket] = []
    for p in item.get("packets") or []:
        if isinstance(p, EvidencePacket):
            pkts.append(p)
        elif isinstance(p, dict):
            pkts.append(EvidencePacket.from_dict(p))

    fetch_status = str(item.get("fetch_status") or "")
    prior_checked = str(item.get("prior_checked") or "")
    it_eff = item

    allow_prior = (fetch_status == "blocked") and bool(item.get("is_live_hotel", False))
    if allow_prior and item.get("prior_quote") and not pkts:
        pkts = packets_from_raw_snippets(
            [{"url": str(item.get("evidence_url") or item.get("website") or ""), "snippet": str(item["prior_quote"])}],
            name=str(item.get("name") or ""),
        )
        it_eff = {**item, "used_prior_blocked": True}
        if prior_checked:
            try:
                dt = _dt.date.fromisoformat(prior_checked[:10])
                if (_dt.date.today() - dt).days > 365:
                    return True, []
            except ValueError:
                pass

    dec, rej_codes, rule_flags, _ = evaluate_pre_llm(it_eff, pkts)
    fatal_rej = bool(
        {"hacked_spam", "ota_or_social_website", "non_lodging", "member_recommendation", "assoc_mismatch"}
        & set(rej_codes)
    )
    assoc_ok, _ = is_b13_verified_association(it_eff, pkts)
    if assoc_ok and not fatal_rej:
        return True, list(rule_flags or [])
    if dec in ("reject", "no_evidence"):
        return True, list(rule_flags or [])

    if dec == "pass_to_llm" and pkts:
        own_doms: set[str] = set()
        for u in (it_eff.get("website"), it_eff.get("final_url")):
            d = _reg_domain(_domain_of(str(u or "")))
            if d:
                own_doms.add(d)
        check_pkts = [
            p for p in pkts
            if p.zone != "review" and (not own_doms or _reg_domain(_domain_of(p.page_url)) in own_doms)
        ]
        if any(NOT_SUITABLE_CELIAC_RE.search(p.full_context_text()) for p in check_pkts):
            return True, list(rule_flags or [])
    return False, list(rule_flags or [])


def g15_priority_key(
    item: dict[str, Any],
    *,
    pre_llm_decided: bool | None = None,
    rule_flags: list[str] | set[str] | None = None,
    city_counts: dict[tuple[str, str], int] | None = None,
) -> tuple[int, str]:
    """Return G15 risk-priority sort key `(tier, hotel_id)` (lower tier runs first)."""
    iid = str(item.get("id") or "")
    computed_flags: list[str] = []
    if pre_llm_decided is None:
        is_t0, computed_flags = _g15_eval_tier0_and_flags(item)
    else:
        is_t0 = bool(pre_llm_decided)

    if is_t0:
        return (0, iid)

    is_live = bool(item.get("is_live_hotel", False)) and str(item.get("prior_decision") or "") != "hold"
    if not is_live:
        return (4, iid)

    flags = set(str(f) for f in (rule_flags if rule_flags is not None else computed_flags))

    # Tier 1 signals for risky live hotels
    pq = _norm_ws(str(item.get("prior_quote") or ""))
    short_or_empty_quote = len(pq) < 20

    web_reg = _reg_domain(_domain_of(str(item.get("website") or "")))
    fin_reg = _reg_domain(_domain_of(str(item.get("final_url") or "")))
    own_regs = {r for r in (web_reg, fin_reg) if r}
    ev_reg = _reg_domain(_domain_of(str(item.get("evidence_url") or "")))
    ext_ev = ("external_domain" in flags) or (bool(ev_reg) and bool(own_regs) and ev_reg not in own_regs)

    name_city_flag = ("name_city_mismatch" in flags) or bool(item.get("has_name_city_flag"))

    is_chain = ("chain_domain" in flags) or any(r in CHAIN_DOMAINS for r in own_regs)

    name = str(item.get("name") or "").strip()
    rest_like = bool(
        name
        and (NON_LODGING_STRONG_RE.search(name) or _G15_RESTAURANT_NAME_RE.search(name))
        and not LODGING_WORDS_RE.search(name)
    )

    if short_or_empty_quote or ext_ev or name_city_flag or is_chain or rest_like:
        return (1, iid)

    cc = str(item.get("country_code") or "").strip().upper()
    c_count = int(item.get("city_hotel_count") or 0)
    if not c_count and city_counts:
        cs = str(item.get("city_slug") or "").strip().lower()
        cn = str(item.get("city") or "").strip().lower()
        c_count = int(city_counts.get((cc, cs or cn), 0))

    if cc in G15_PRIORITY_COUNTRIES or c_count >= 5:
        return (2, iid)

    return (3, iid)


def sort_items_g15(
    items: list[dict[str, Any]],
    *,
    city_counts: dict[tuple[str, str], int] | None = None,
) -> list[dict[str, Any]]:
    """Sort candidate items in G15 risk order (Tier 0 -> 1 -> 2 -> 3 -> 4, tie-break by id)."""
    keyed = [(g15_priority_key(it, city_counts=city_counts), idx, it) for idx, it in enumerate(items)]
    keyed.sort(key=lambda t: (t[0][0], t[0][1], t[1]))
    return [t[2] for t in keyed]


