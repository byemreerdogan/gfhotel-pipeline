"""Shared helpers for the content research pipeline (which travel topics do coeliac readers want?).

Rules of this project: identify ourselves, respect robots.txt, never work around a bot wall, no platform scraping.
"""
import json, re, unicodedata
from urllib.parse import urlparse

UA = 'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)'
H = {'User-Agent': UA, 'Accept-Language': 'en;q=0.9,*;q=0.5'}

# Platforms, stores, journals: only open popularity lists are used for these, their pages are not fetched.
PLATFORMS = {'reddit.com', 'youtube.com', 'findmeglutenfree.com', 'getyourguide.com', 'play.google.com', 'apps.apple.com',
             'atly.com', 'academic.oup.com', 'pmc.ncbi.nlm.nih.gov', 'mumsnet.com', 'community.ricksteves.com', 'facebook.com',
             'instagram.com', 'spokin.com', 'ikyu.com', 'tripadvisor.com', 'booking.com', 'google.com'}

GF = re.compile(r'glut[ei]n|gluut|celiac|celiaq|coeliac|celiak|celiach|c[oe]+liaq|z[oe]+liak|coliak|colyak|koiliok|sintacc|sin-tacc|bezglut|bezlep|keliak|tsoliaak', re.I)
TRAVEL = re.compile(r'travel|trip|holiday|vacation|hotel|resort|cruise|airline|airport|flight|flying|guide|itinerar|city|cities|countr|abroad|'
                    r'disney|theme-park|camping|hostel|ski|beach|all-inclusive|restaurant|eating-out|dining|where-to-eat|bakery|bakeries|translation|'
                    r'card|language|suitcase|packing|pack|tsa|customs|luggage|insurance|train|ferry|road-trip|backpack|honeymoon|christmas-market|'
                    r'mcdonald|starbucks|reis|urlaub|flug|kreuzfahrt|voyag|vacance|sejour|croisiere|avion|viaj|vacacion|vuelo|crucero|viagg|vacanz|'
                    r'crocier|volo|aereo|vakantie|vlieg|resa|semester|flyg|rejse|ferie|podroz|wakacj|dovolen|cestov|tatil|seyahat|gezi|otel|ucus|viagem|hoteis|matk', re.I)
RECIPE = re.compile(r'recipe|recette|receta|ricett|rezept|przepis|tarif(i|leri)?(-|/|$)|muffin|cookie|brownie|pancake|waffle|cupcake|casserole|flour-blend', re.I)
SKIP = re.compile(r'/(tag|tags|author|category/page|page|feed|wp-content|cart|checkout|product|shop|my-account|attachment)/', re.I)


def norm(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')


def host(u):
    h = urlparse(u).netloc.lower().split(':')[0]
    return h[4:] if h.startswith('www.') else h


def jl(path):
    return [json.loads(x) for x in open(path, encoding='utf-8') if x.strip()]


def dump(rows, path):
    with open(path, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print(path, len(rows), flush=True)
