import requests
H={'User-Agent':'GFHotelIndexBot/1.0 (https://glutenfreehotelindex.com)'}
B='https://arctic-shift.photon-reddit.com'
def show(n,u,**k):
    try:
        r=requests.get(u,headers=H,timeout=60,allow_redirects=False,**k)
        print('##',n,r.status_code,dict((a,b) for a,b in r.headers.items() if a.lower() in('location','set-cookie','server','content-type','cf-mitigated','x-ratelimit-remaining')),r.text[:500],'\n',flush=True)
    except Exception as x: print('##',n,'ERR',repr(x)[:300],flush=True)
show('robots',B+'/robots.txt')
show('posts',B+'/api/posts/search',params=dict(subreddit='Celiac',after='2026-11-01',sort='asc',limit=5))
show('posts_nofields',B+'/api/posts/search?subreddit=Celiac&limit=5')
show('aggregate',B+'/api/posts/search/aggregate?subreddit=Celiac&aggregate=created_utc&frequency=month&after=2026-01-01')
show('subs',B+'/api/subreddits/search?subreddit=Celiac')
show('pp_robots','https://api.pullpush.io/robots.txt')
show('pp','https://api.pullpush.io/reddit/search/submission/?subreddit=Celiac&size=5&sort=desc&sort_type=score')
show('pp2','https://api.pullpush.io/reddit/search/submission/?subreddit=Celiac&q=travel&size=2&sort=desc&sort_type=created_utc')
show('gs_rel','https://suggestqueries.google.com/complete/search?client=chrome&hl=en&gl=us&q=gluten+free+hotels+')
show('gs_it','https://suggestqueries.google.com/complete/search?client=chrome&hl=it&gl=it&q=senza+glutine+a')
show('cc','https://data.commoncrawl.org/projects/hyperlinkgraph/cc-main-2026-oct-nov-dec/domain/cc-main-2026-oct-nov-dec-domain-ranks.txt.gz',stream=False) if 0 else None
r=requests.head('https://data.commoncrawl.org/projects/hyperlinkgraph/cc-main-2026-oct-nov-dec/domain/cc-main-2026-oct-nov-dec-domain-ranks.txt.gz',headers=H); print(r.status_code,r.headers.get('content-length'))
