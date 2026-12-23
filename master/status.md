# Master Database Status (Numeric Only)

- Updated: `2026-12-23T17:10:04Z`
- Total hotels: **14587** | Fully checked: **1753** | Any pending/retry: **12834**
- Stage 5 core pending/retry (excl. photos): **10422** | Live open reviews (excl. photos): **1011** | Photos pending (separate): **9671**
- Live drops: **881** / **4456** checked (**19.77%**) of 13239 baseline live
- States: `{'hold': 1165, 'published': 12359, 'rejected': 559, 'review': 504}`
- Sites scanned: **13329** (`{'blocked': 508, 'dead': 40, 'no_gf': 439, 'partial': 371, 'read_ok': 11625, 'temporary': 346}`)
- Pages: **153563** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13104**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 5113 | 0 | 92 | 0 | 8664 | 718 | 0 |
| `identity` | 4925 | 0 | 69 | 233 | 8642 | 718 | 0 |
| `evidence` | 3428 | 0 | 1215 | 631 | 8967 | 0 | 346 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13360 | 0 | 102 | 0 | 0 | 1125 | 0 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 | 0 |
| `translations` | 13318 | 0 | 144 | 0 | 1125 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `no_gf` | 133 | >50 (10 örnek oku) |
| `review` | `quote_not_verbatim` | 66 | >50 (10 örnek oku) |
| `review` | `assoc_unverified` | 61 | >50 (10 örnek oku) |
| `review` | `b25_name_not_on_site` | 52 | >50 (10 örnek oku) |
| `review` | `b25_chain_other_branch` | 50 |  |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 39 |  |
| `rejected` | `non_lodging` | 39 |  |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 29 |  |
| `review` | `b24_url` | 24 |  |
| `rejected` | `commitment+offers_gf_no` | 20 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 18 |  |
| `review` | `b25_restaurant_name` | 17 |  |
| `rejected` | `is_lodging_no` | 16 |  |
| `rejected` | `other_property_path` | 14 |  |
| `review` | `nearby_or_local_heading` | 14 |  |
| `review` | `external_domain` | 13 |  |
| `review` | `incomplete_quote` | 13 |  |
| `rejected` | `provider` | 12 |  |
| `rejected` | `offers_gf_no` | 11 |  |
| `review` | `commitment+commitment_invalid` | 11 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 10 |  |
| `review` | `allergen_only` | 9 |  |
| `review` | `commitment+evidence_type+offers_gf_no` | 9 |  |
| `review` | `country_mismatch` | 9 |  |
| `rejected` | `faq_unanswered` | 8 |  |
| `rejected` | `page_kind` | 8 |  |
| `rejected` | `template` | 8 |  |
| `review` | `b24_holiday` | 8 |  |
| `rejected` | `commitment` | 7 |  |
| `review` | `commitment+evidence_type+is_this_hotel_no` | 7 |  |
| `rejected` | `beer_only` | 6 |  |
| `review` | `commitment+commitment_invalid+evidence_type` | 6 |  |
| `review` | `commitment+is_lodging_no+is_this_hotel_no` | 6 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 5 |  |
| `review` | `commitment+commitment_invalid+offers_gf_unclear` | 5 |  |
| `review` | `menu_items_contradiction` | 5 |  |
| `rejected` | `commitment+is_this_hotel_no+page_kind` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `review` | `b25_restaurant_ld_only` | 4 |  |
| `review` | `commitment+commitment_invalid+offers_gf_no` | 4 |  |
| `review` | `is_lodging_no` | 4 |  |
| `review` | `page_kind+page_kind_invalid` | 4 |  |
| `hold` | `readable` | 3 |  |
| `hold` | `site` | 3 |  |
| `rejected` | `evidence_type` | 3 |  |
| `review` | `b24_review_sig` | 3 |  |
| `review` | `commitment+offers_gf_no` | 3 |  |
| `review` | `location_match+location_match_invalid` | 3 |  |
| `review` | `quote_missing_kw` | 3 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `rejected` | `evidence_type+page_kind` | 2 |  |
| `rejected` | `is_this_hotel_no` | 2 |  |
| `rejected` | `nearby_distance+template` | 2 |  |
| `rejected` | `ota_or_social_website` | 2 |  |
| `review` | `b28_blog_news_post` | 2 |  |
| `review` | `commitment` | 2 |  |
| `review` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `review` | `commitment+is_this_hotel_no+offers_gf_no` | 2 |  |
| `review` | `commitment+is_this_hotel_no+page_kind` | 2 |  |
| `review` | `page_kind` | 2 |  |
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
| `rejected` | `commitment+evidence_type` | 1 |  |
| `rejected` | `commitment+is_this_hotel_no+offers_gf_no` | 1 |  |
| `rejected` | `cosmetic` | 1 |  |
| `rejected` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `evidence_type+offers_gf_no` | 1 |  |
| `rejected` | `evidence_type+page_kind+provider` | 1 |  |
| `rejected` | `evidence_type+provider` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `negative_no_offer` | 1 |  |
| `rejected` | `no_website` | 1 |  |
| `rejected` | `page_kind+provider` | 1 |  |
| `review` | `b24_holiday+b24_url` | 1 |  |
| `review` | `b24_template` | 1 |  |
| `review` | `b24_url+b25_name_not_on_site` | 1 |  |
| `review` | `b24_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_dining_subentity_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_name_not_on_site+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_restaurant_ld_only+b25_restaurant_name` | 1 |  |
| `review` | `commitment+evidence_type+is_lodging_no` | 1 |  |
| `review` | `commitment+is_this_hotel_no` | 1 |  |
| `review` | `evidence_type+offers_gf_no` | 1 |  |
| `review` | `is_this_hotel_no+location_match+location_match_i` | 1 |  |
| `review` | `offers_gf_no` | 1 |  |
| `review` | `provider` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `judge-51371013753` | `judge_merge` | 1865 | 1865 | 318/1862 (17.08%) | `done` |
| `enrich-51268225884-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51268225884-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
| `enrich-51268225884-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-51268225884-links` | `enrich_links` | 14587 | 14587 | - | `done` |
| `enrich-51268225884-places` | `enrich_places` | 14587 | 14587 | - | `done` |
| `f4-hash-51266019213-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `f4-51266019213` | `f4_restore` | 1524 | 1126 | - | `done` |
| `enrich-51263952342-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51263952342-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
