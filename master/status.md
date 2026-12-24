# Master Database Status (Numeric Only)

- Updated: `2026-12-24T17:05:55Z`
- Total hotels: **14587** | Fully checked: **3002** | Any pending/retry: **11585**
- Stage 5 core pending/retry (excl. photos): **6451** | Live open reviews (excl. photos): **1477** | Photos pending (separate): **9671**
- Live drops: **1377** / **9290** checked (**14.82%**) of 13239 baseline live
- States: `{'hold': 1165, 'published': 11863, 'rejected': 726, 'review': 833}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13104**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 9738 | 0 | 132 | 0 | 4301 | 416 | 0 |
| `identity` | 9484 | 0 | 99 | 309 | 4279 | 416 | 0 |
| `evidence` | 7606 | 0 | 1391 | 1111 | 4453 | 0 | 26 |
| `location` | 14540 | 0 | 0 | 47 | 0 | 0 | 0 |
| `website` | 13356 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 | 0 |
| `translations` | 12456 | 0 | 144 | 0 | 1987 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `no_gf` | 134 | >50 (10 örnek oku) |
| `review` | `quote_not_verbatim` | 124 | >50 (10 örnek oku) |
| `review` | `b25_chain_other_branch` | 103 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 78 | >50 (10 örnek oku) |
| `review` | `assoc_unverified` | 60 | >50 (10 örnek oku) |
| `review` | `b25_name_not_on_site` | 60 | >50 (10 örnek oku) |
| `review` | `b24_url` | 52 | >50 (10 örnek oku) |
| `rejected` | `non_lodging` | 39 |  |
| `review` | `nearby_or_local_heading` | 38 |  |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 36 |  |
| `rejected` | `provider` | 34 |  |
| `rejected` | `is_lodging_no` | 33 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 27 |  |
| `rejected` | `offers_gf_no` | 26 |  |
| `review` | `incomplete_quote` | 26 |  |
| `rejected` | `page_kind` | 24 |  |
| `rejected` | `commitment+offers_gf_no` | 23 |  |
| `review` | `external_domain` | 22 |  |
| `review` | `commitment+commitment_invalid` | 21 |  |
| `review` | `country_mismatch` | 21 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 19 |  |
| `review` | `commitment+evidence_type+offers_gf_no` | 18 |  |
| `review` | `b25_restaurant_name` | 17 |  |
| `review` | `b24_holiday` | 16 |  |
| `review` | `page_kind+page_kind_invalid` | 16 |  |
| `rejected` | `other_property_path` | 14 |  |
| `review` | `commitment+commitment_invalid+offers_gf_unclear` | 13 |  |
| `review` | `commitment+commitment_invalid+evidence_type` | 12 |  |
| `review` | `commitment+commitment_invalid+offers_gf_no` | 12 |  |
| `review` | `offers_gf_no` | 12 |  |
| `review` | `allergen_only` | 10 |  |
| `review` | `b25_restaurant_ld_only` | 10 |  |
| `review` | `quote_missing_kw` | 10 |  |
| `rejected` | `evidence_type` | 9 |  |
| `review` | `b24_review_sig` | 9 |  |
| `review` | `commitment+evidence_type+is_this_hotel_no` | 9 |  |
| `rejected` | `commitment` | 8 |  |
| `rejected` | `faq_unanswered` | 8 |  |
| `rejected` | `template` | 8 |  |
| `review` | `commitment+is_lodging_no+is_this_hotel_no` | 8 |  |
| `review` | `menu_items_contradiction` | 8 |  |
| `rejected` | `beer_only` | 6 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 6 |  |
| `review` | `b24_holiday+b24_url` | 6 |  |
| `review` | `is_lodging_no` | 6 |  |
| `review` | `page_kind` | 6 |  |
| `rejected` | `evidence_type+page_kind` | 5 |  |
| `rejected` | `evidence_type+page_kind+provider` | 5 |  |
| `review` | `b28_blog_news_post` | 5 |  |
| `rejected` | `commitment+evidence_type` | 4 |  |
| `rejected` | `commitment+is_this_hotel_no+page_kind` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `rejected` | `evidence_type+offers_gf_no` | 4 |  |
| `review` | `location_match+location_match_invalid` | 4 |  |
| `hold` | `readable` | 3 |  |
| `hold` | `site` | 3 |  |
| `rejected` | `evidence_type+provider` | 3 |  |
| `review` | `commitment` | 3 |  |
| `review` | `commitment+is_this_hotel_no+offers_gf_no` | 3 |  |
| `review` | `commitment+is_this_hotel_no+page_kind` | 3 |  |
| `review` | `commitment+offers_gf_no` | 3 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `rejected` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `rejected` | `is_this_hotel_no` | 2 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 2 |  |
| `rejected` | `nearby_distance+template` | 2 |  |
| `rejected` | `ota_or_social_website` | 2 |  |
| `review` | `b24_template` | 2 |  |
| `review` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `review` | `provider` | 2 |  |
| `review` | `tiny_quote` | 2 |  |
| `hold` | `b25_name_not_on_site` | 1 |  |
| `hold` | `beer-only` | 1 |  |
| `hold` | `blog+not` | 1 |  |
| `hold` | `breakfast+not` | 1 |  |
| `hold` | `commitment+evidence_type+offers_gf_no` | 1 |  |
| `hold` | `crawl` | 1 |  |
| `hold` | `directs+not` | 1 |  |
| `hold` | `medical+medicalclinic+no` | 1 |  |
| `hold` | `not+prior` | 1 |  |
| `hold` | `not+separate` | 1 |  |
| `hold` | `not+wrong` | 1 |  |
| `hold` | `only` | 1 |  |
| `hold` | `pdf` | 1 |  |
| `hold` | `points` | 1 |  |
| `hold` | `unanswered` | 1 |  |
| `hold` | `website+wrong` | 1 |  |
| `rejected` | `beer_only+blog_or_event_url` | 1 |  |
| `rejected` | `blog_or_event_url+not_suitable_celiac` | 1 |  |
| `rejected` | `commitment+is_this_hotel_no+offers_gf_no` | 1 |  |
| `rejected` | `cosmetic` | 1 |  |
| `rejected` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind+provider` | 1 |  |
| `rejected` | `negative_no_offer` | 1 |  |
| `rejected` | `no_website` | 1 |  |
| `rejected` | `page_kind+provider` | 1 |  |
| `review` | `b24_url+b25_chain_other_branch` | 1 |  |
| `review` | `b24_url+b25_name_not_on_site` | 1 |  |
| `review` | `b24_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_dining_subentity_url` | 1 |  |
| `review` | `b25_dining_subentity_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_name_not_on_site+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_restaurant_ld_only+b25_restaurant_name` | 1 |  |
| `review` | `commitment+evidence_type+is_lodging_no` | 1 |  |
| `review` | `commitment+is_this_hotel_no` | 1 |  |
| `review` | `commitment+offers_gf_no+provider` | 1 |  |
| `review` | `evidence_type+offers_gf_no` | 1 |  |
| `review` | `is_lodging_no+is_this_hotel_no+offers_gf_no` | 1 |  |
| `review` | `is_this_hotel_no` | 1 |  |
| `review` | `is_this_hotel_no+location_match+location_match_i` | 1 |  |
| `review` | `provider+provider_invalid` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `judge-51615678007` | `judge_merge` | 2010 | 2010 | 222/2010 (11.04%) | `done` |
| `scan-51596932981` | `scan_retry` | 376 | 376 | - | `done` |
| `enrich-51477627104-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51477627104-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
| `enrich-51477627104-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-51477627104-links` | `enrich_links` | 14587 | 14587 | - | `done` |
| `enrich-51477627104-places` | `enrich_places` | 14587 | 14587 | - | `done` |
| `judge-51438654998` | `judge_merge` | 2852 | 2852 | 275/2852 (9.64%) | `done` |
| `judge-51371013753` | `judge_merge` | 1865 | 1865 | 318/1862 (17.08%) | `done` |
| `enrich-51268225884-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
