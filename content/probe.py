import requests,sys,json,re
H={'User-Agent':'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)'}
T=[
('crux','https://raw.githubusercontent.com/zakird/crux-top-lists/main/data/global/current.csv.gz'),
('crux_tree','https://api.github.com/repos/zakird/crux-top-lists/contents/data'),
('topdomains','https://api.github.com/repos/lkarlslund/topdomains/contents/'),
('tranco_id','https://tranco-list.eu/api/lists/date/latest'),
('ccgraph','https://index.commoncrawl.org/graphinfo.json'),
('pinterest','https://widgets.pinterest.com/v1/urls/count.json?url=https://www.legalnomads.com/gluten-free/'),
('pinterest_api','https://api.pinterest.com/v1/urls/count.json?url=https://www.legalnomads.com/gluten-free/'),
('pinterest_robots','https://widgets.pinterest.com/robots.txt'),
('arctic','https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=Celiac&after=2026-11-01&sort=asc&limit=100&fields=id,title,score,num_comments,created_utc'),
('arctic_url','https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=Celiac&url=https://www.legalnomads.com&limit=100&fields=id,title,url'),
('psi','https://www.googleapis.com/pagespeedonline/v5/runPagespeed?url=https://www.legalnomads.com/gluten-free/&category=seo&strategy=mobile'),
('wiki','https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/Rome/monthly/20251201/20261130'),
('yt_rss','https://www.youtube.com/feeds/videos.xml?user=beckyexcell'),
('yt_robots','https://www.youtube.com/robots.txt'),
('google_robots','https://www.google.com/robots.txt'),
('gsuggest_robots','https://suggestqueries.google.com/robots.txt'),
('gsuggest','https://suggestqueries.google.com/complete/search?client=firefox&hl=en&q=gluten+free+rome'),
('bing_robots','https://api.bing.com/robots.txt'),
('bing','https://api.bing.com/osjson.aspx?query=gluten+free+rome&mkt=en-US'),
('ddg_robots','https://duckduckgo.com/robots.txt'),
('ddg','https://duckduckgo.com/ac/?q=gluten+free+rome&type=list'),
('worldbank','https://api.worldbank.org/v2/country/all/indicator/ST.INT.ARVL?format=json&per_page=5&mrnev=1'),
]
for n,u in T:
    try:
        r=requests.get(u,headers=H,timeout=90)
        b=r.text if 'gz' not in u else f'<{len(r.content)} bytes>'
        if 'robots' in n and len(b)>1500:
            b='\n'.join(l for l in b.splitlines() if re.search(r'complete|ac/|osjson|feeds|user-agent: \*|v1',l,re.I))
        print(f'## {n} {r.status_code} {r.headers.get("content-type")} {len(r.content)}\n{b[:700]}\n',flush=True)
    except Exception as x: print('##',n,'ERR',repr(x)[:300],flush=True)
