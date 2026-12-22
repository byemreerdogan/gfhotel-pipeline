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

import re
import urllib.parse
from typing import Any

from gfcore.extract import LODGING_LD_TYPES, NON_LODGING_LD_TYPES, EvidencePacket
from gfcore.fetch import SiteRecord, _norm_ws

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
    r"^\s*\d+\.\d+\s?(?:km|mi|miles?)\b|"
    r"\b\d+(?:[.,]\d+)?\s?(?:km|mi|miles?)\s+(?:away|from\s+(?:us|the\s+hotel)|this\s+.{0,40}(?:eatery|restaurant|caf[eé])|vegetarian\s+friendly))",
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
    r"valentine\w*|sightseeing|things-to-do|where-to-eat|dining-guide|area-guide|"
    r"local-area|nearby|places-to-eat|compendium|insider-tips?|cuisine-guide|eat-and-drink-nearby|"
    r"health-retreat\w*)\b|"
    r"(?:^|[/\-_])(?:wesele|wesel\w*|bankiet\w*|mariage|bruiloft|upcoming-events?\w*|past-events?\w*|"
    r"valentines?-day|community-meal|easter-monday|charity-dinner|fundraiser|"
    r"understanding-[a-z0-9\-]+-culture|jak-sie-ubrac|zasad-przestrzegac|blog-menu|etiquette|what-to-wear)\b|"
    r"/(?:noclegi|unterkunft|alojamiento|hebergement|alloggi)/[a-z0-9\-]+/[a-z0-9\-]+/\d+|"
    r"/post-|/events?-|/recommended-|/store/p\d+|/shop/product|"
    r"-guide(?:\.html|/|$)|/\d{3,}/[a-z0-9\-]{20,})",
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
    r"[^.]{0,45}\b(?:available|options?|menu|breakfast|bread|pasta|pizza|meals?|dishes?|products?|upon\s+request|on\s+request|disponibil|su\s+richiesta|bajo\s+petici|sur\s+demande|auf\s+anfrage|mevcuttur|talep\s+[üu]zerine|beschikbaar|dost[ęe]pn))",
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
    r"not\s+recommended\s+for\s+(?:severe|strict)\s+co?eliacs?|"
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
    r"bar\s*&\s*grill|\bpub\b|steakhouse|sushi|taqueria|cantina|creperie|cr[êe]perie|waffle|"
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
    r"\bthey\s+(?:have|offer|serve|also\s+have)\b|\bserved\s+at\s+nearby\b|"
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


def _norm_sub(s: str) -> str:
    return re.sub(r"[\s\"'“”„«»’`]+", " ", (s or "").replace("\u00a0", " ")).strip().lower()


def verify_verbatim_quote(quote: str, stored_texts: list[str]) -> bool:
    """B8: Quote MUST appear verbatim (normalized whitespace/case/quotes) in stored text."""
    nq = _norm_sub(quote)
    if not nq:
        return False
    # Strip trailing ellipsis only if the core >= 20 chars matches verbatim.
    if nq.endswith("…") or nq.endswith("..."):
        nq = nq.rstrip(".… ").strip()
    if not nq:
        return False
    for raw in stored_texts:
        if nq in _norm_sub(raw):
            return True
    return False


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
    # If the text contains a contrast connector ("however"/"but"/"although"/"ma"/"pero"/"jedoch") followed by GF offer, it's positive-with-warning!
    if re.search(r"(?:however|but|although|though|still|nevertheless|yet|purtroppo|pero|jedoch|toutefois|ancak|hoewel|maar|mas|ale)\b.{0,140}(?:gluten[\s\-]?free|senza\s+glutine|sin\s+gluten|sans\s+gluten|glutenfrei|glutensiz|glutenvrij|sem\s+gl[uú]ten|bezgluten)", text, re.I | re.S):
        return True
    # Otherwise strip matched negation snippets and see if affirmative offer still remains.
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
    # E3: university / campus dining / ski tour operator / pub chain / farm-park URLs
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
    """Collect all 9 rule-based flags from §4.3 item 3 (+ external_domain; NO confidence score — B10!)."""
    flags: list[str] = []
    name = str(hotel.get("name") or "")
    city = str(hotel.get("city") or "")
    web_dom = _reg_domain(_domain_of(str(hotel.get("website") or "")))
    all_text = " ".join(p.full_context_text() for p in packets)
    all_urls = " ".join(p.page_url for p in packets)
    all_titles = " ".join(p.page_title for p in packets)

    # 1. name_city_mismatch + external_domain
    if web_dom and any(_reg_domain(_domain_of(p.page_url)) and _reg_domain(_domain_of(p.page_url)) != web_dom for p in packets):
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

    # 3. nearby_or_local_heading
    if any(NEARBY_RE.search(p.heading_path + " " + p.page_title + " " + p.full_context_text()) for p in packets):
        flags.append("nearby_or_local_heading")

    # 4. restaurant_like_name
    if NON_LODGING_STRONG_RE.search(name):
        flags.append("restaurant_like_name")

    # 5. review_like_language
    if any(p.zone == "review" or REVIEW_URL_RE.search(p.page_url) or GUEST_VOICE_RE.search(p.full_context_text()) for p in packets):
        flags.append("review_like_language")

    # 6. negation_word_present (also includes generic allergen notices and "will evaluate" disclaimers)
    if (
        NEGATIVE_NO_OFFER_RE.search(all_text)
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

    return flags


def evaluate_pre_llm(
    hotel: dict[str, Any],
    packets: list[EvidencePacket],
    site_record: SiteRecord | None = None,
) -> tuple[str, list[str], list[str], dict[str, Any]]:
    """Deterministic Stage-2 pre-LLM triage.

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
        # Only hard-reject evidence if evidence itself is on OTA/social or missing
        if not packets or all(_reg_domain(_domain_of(p.page_url)) in OTA_SOCIAL_SHORTENER_DOMAINS for p in packets):
            return "reject", reject_codes, [], extras

    # Emre decision: member_recommendation / assoc_mismatch (production fields only, never test labels)
    badge = str(hotel.get("badge") or "").lower()
    wdom_reg = _reg_domain(wdom)
    has_official_own_site_pkt = any(
        p.zone in ("main", "faq", "menu", "pdf")
        and wdom_reg
        and _reg_domain(_domain_of(p.page_url)) == wdom_reg
        and not RECOMMENDED_MEMBER_RE.search(p.paragraph)
        for p in packets
    )
    if badge == "association_member" and not has_official_own_site_pkt:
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

    # Bug A: unverified association directory URLs only (not the hotel's own site) -> no_evidence (never auto-publish!)
    if packets and all(_reg_domain(_domain_of(p.page_url)) in ASSOC_DIRECTORY_DOMAINS for p in packets):
        if hotel.get("assoc_verified") is not True:
            return "no_evidence", [], [], extras

    # B3: Certain non-lodging places
    if check_non_lodging_certain(hotel, packets, site_record):
        reject_codes.append("non_lodging")
        return "reject", reject_codes, [], extras

    if not packets:
        return "no_evidence", [], [], extras

    # Evaluate each packet for deterministic traps; keep surviving packets.
    def _norm_locale_path(url: str) -> str:
        try:
            pth = urllib.parse.urlparse(url).path.lower()
        except Exception:
            pth = (url or "").lower()
        return re.sub(r"^/(?:[a-z]{2}(?:_[a-z]{2})?)/", "/", pth)

    surviving: list[EvidencePacket] = []
    saw_reasons: set[str] = set()
    dropped_partner_paths: set[str] = set()
    for p in packets:
        txt = p.full_context_text()
        q = p.quote
        try:
            url_path = urllib.parse.urlparse(p.page_url).path.lower()
        except Exception:
            url_path = p.page_url.lower()

        # B4: guest review zone, URL, or first-person guest narrative
        if p.zone == "review" or REVIEW_URL_RE.search(p.page_url) or GUEST_VOICE_RE.search(p.paragraph):
            saw_reasons.add("guest_review")
            continue

        # B6: template / placeholder text
        if TEMPLATE_PLACEHOLDER_RE.search(txt):
            saw_reasons.add("template")
            continue

        # E1: distance to external restaurant/eatery (incl. Arabic كم)
        if DISTANCE_EATERY_RE.search(txt):
            saw_reasons.add("nearby_distance")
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

        # E2: blog / event / catering / guide / store URLs (never standalone proof!)
        if url_path and (
            HARD_NON_DINING_URL_RE.search(url_path)
            or (
                BLOG_DATE_URL_RE.search(url_path)
                and "/wp-content/uploads/" not in url_path
                and not url_path.endswith(".pdf")
            )
        ):
            saw_reasons.add("blog_or_event_url")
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

        # B1: broken/tiny quote with no full context
        if len(_norm_ws(p.paragraph)) < MIN_QUOTE_LEN and len(_norm_ws(q)) < MIN_QUOTE_LEN:
            saw_reasons.add("tiny_quote")
            continue

        # B5: allergen-only or reverse-meaning WITHOUT affirmative GF offer
        has_neg = bool(NEGATIVE_NO_OFFER_RE.search(txt))
        has_alg = bool(ALLERGEN_CONTAINS_RE.search(txt))
        if (has_neg or has_alg) and not _has_pure_positive_gf(txt):
            saw_reasons.add("negative_no_offer" if has_neg else "allergen_only")
            continue

        surviving.append(p)

    if dropped_partner_paths:
        surviving = [p for p in surviving if _norm_locale_path(p.page_url) not in dropped_partner_paths]

    if not surviving:
        return "reject", sorted(saw_reasons or {"no_valid_evidence"}), [], extras

    flags = collect_second_opinion_flags(hotel, surviving, site_record)
    extras["surviving_count"] = len(surviving)
    extras["surviving_packets"] = surviving
    return "pass_to_llm", [], flags, extras
