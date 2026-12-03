# gfhotel-pipeline

Open-source crawler that finds hotels mentioning gluten-free / coeliac options.
Sources: Overture Maps Places (hotel list), Common Crawl archives, and a polite live crawl
(respects robots.txt, identifies itself as `GFHotelFinder`, max 3 parallel requests per site).
Results are stored encrypted.
