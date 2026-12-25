# Master Database Status (Numeric Only)

- Updated: `2026-12-25T12:54:13Z`
- Total hotels: **14587** | Fully checked: **4098** | Any pending/retry: **10489**
- Stage 5 core pending/retry (excl. photos): **3062** | Live open reviews (excl. photos): **1634** | Photos pending (separate): **9671**
- Live drops: **1581** / **13213** checked (**11.97%**) of 13239 baseline live
- States: `{'hold': 967, 'published': 11810, 'rejected': 866, 'review': 944}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13104**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 13829 | 0 | 175 | 0 | 210 | 373 | 0 |
| `identity` | 13626 | 0 | 144 | 241 | 203 | 373 | 0 |
| `evidence` | 11390 | 0 | 1646 | 1315 | 210 | 0 | 26 |
| `location` | 14540 | 0 | 0 | 47 | 0 | 0 | 0 |
| `website` | 13356 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 | 0 |
| `translations` | 11616 | 0 | 137 | 0 | 2834 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `no_gf` | 134 | >50 (10 örnek oku) |
| `review` | `quote_not_verbatim` | 104 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 100 | >50 (10 örnek oku) |
| `review` | `b24_url` | 78 | >50 (10 örnek oku) |
| `review` | `b25_name_not_on_site` | 77 | >50 (10 örnek oku) |
| `review` | `assoc_unverified` | 60 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 50 |  |
| `rejected` | `is_lodging_no` | 48 |  |
| `review` | `nearby_or_local_heading` | 48 |  |
| `rejected` | `provider` | 43 |  |
| `rejected` | `non_lodging` | 39 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 38 |  |
| `rejected` | `offers_gf_no` | 37 |  |
| `review` | `country_mismatch` | 36 |  |
| `review` | `commitment+commitment_invalid` | 35 |  |
| `review` | `page_kind+page_kind_invalid` | 34 |  |
| `rejected` | `page_kind` | 31 |  |
| `review` | `incomplete_quote` | 31 |  |
| `review` | `commitment+commitment_invalid+offers_gf_no` | 30 |  |
| `rejected` | `commitment+offers_gf_no` | 29 |  |
| `review` | `commitment+evidence_type+offers_gf_no` | 27 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 26 |  |
| `review` | `offers_gf_no` | 25 |  |
| `review` | `external_domain` | 22 |  |
| `review` | `commitment+commitment_invalid+offers_gf_unclear` | 20 |  |
| `review` | `b24_holiday` | 18 |  |
| `review` | `commitment+commitment_invalid+evidence_type` | 18 |  |
| `rejected` | `evidence_type` | 17 |  |
| `review` | `b25_restaurant_ld_only` | 17 |  |
| `review` | `b25_restaurant_name` | 17 |  |
| `rejected` | `other_property_path` | 14 |  |
| `review` | `quote_missing_kw` | 12 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 11 |  |
| `review` | `b24_review_sig` | 11 |  |
| `review` | `allergen_only` | 10 |  |
| `review` | `commitment+evidence_type+is_this_hotel_no` | 10 |  |
| `review` | `menu_items_contradiction` | 10 |  |
| `rejected` | `commitment` | 9 |  |
| `review` | `commitment+is_lodging_no+is_this_hotel_no` | 9 |  |
| `review` | `page_kind` | 9 |  |
| `rejected` | `faq_unanswered` | 8 |  |
| `rejected` | `template` | 8 |  |
| `review` | `commitment+offers_gf_no` | 8 |  |
| `review` | `is_lodging_no` | 8 |  |
| `rejected` | `evidence_type+page_kind` | 7 |  |
| `review` | `b24_holiday+b24_url` | 7 |  |
| `review` | `b28_blog_news_post` | 7 |  |
| `rejected` | `beer_only` | 6 |  |
| `rejected` | `evidence_type+page_kind+provider` | 6 |  |
| `rejected` | `evidence_type+offers_gf_no` | 5 |  |
| `review` | `b24_template` | 5 |  |
| `review` | `location_match+location_match_invalid` | 5 |  |
| `rejected` | `commitment+evidence_type` | 4 |  |
| `rejected` | `commitment+is_this_hotel_no+page_kind` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `hold` | `readable` | 3 |  |
| `hold` | `site` | 3 |  |
| `rejected` | `evidence_type+provider` | 3 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no+page_kind` | 3 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 3 |  |
| `review` | `commitment` | 3 |  |
| `review` | `commitment+is_this_hotel_no+offers_gf_no` | 3 |  |
| `review` | `commitment+is_this_hotel_no+page_kind` | 3 |  |
| `review` | `provider` | 3 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `rejected` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `rejected` | `is_this_hotel_no` | 2 |  |
| `rejected` | `nearby_distance+template` | 2 |  |
| `rejected` | `ota_or_social_website` | 2 |  |
| `review` | `b25_chain_other_branch` | 2 |  |
| `review` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `review` | `evidence_type+offers_gf_no` | 2 |  |
| `review` | `is_this_hotel_no` | 2 |  |
| `review` | `is_this_hotel_no+page_kind` | 2 |  |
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
| `rejected` | `commitment+evidence_type+page_kind` | 1 |  |
| `rejected` | `commitment+is_this_hotel_no+offers_gf_no` | 1 |  |
| `rejected` | `cosmetic` | 1 |  |
| `rejected` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `is_lodging_no+page_kind` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind+provider` | 1 |  |
| `rejected` | `negative_no_offer` | 1 |  |
| `rejected` | `no_website` | 1 |  |
| `rejected` | `page_kind+provider` | 1 |  |
| `review` | `b24_review_sig+b24_url` | 1 |  |
| `review` | `b24_url+b25_chain_other_branch` | 1 |  |
| `review` | `b24_url+b25_name_not_on_site` | 1 |  |
| `review` | `b24_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_dining_subentity_url` | 1 |  |
| `review` | `b25_dining_subentity_url+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_name_not_on_site+b25_restaurant_ld_only` | 1 |  |
| `review` | `b25_restaurant_ld_only+b25_restaurant_name` | 1 |  |
| `review` | `commitment+commitment_invalid+menu_items_contrad` | 1 |  |
| `review` | `commitment+evidence_type+is_lodging_no` | 1 |  |
| `review` | `commitment+is_this_hotel_no` | 1 |  |
| `review` | `commitment+offers_gf_no+provider` | 1 |  |
| `review` | `country_mismatch+nearby_or_local_heading` | 1 |  |
| `review` | `is_lodging_no+is_this_hotel_no` | 1 |  |
| `review` | `is_lodging_no+is_this_hotel_no+offers_gf_no` | 1 |  |
| `review` | `is_this_hotel_no+location_match+location_match_i` | 1 |  |
| `review` | `provider+provider_invalid` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `judge-51777096522` | `judge_merge` | 1787 | 1787 | 132/1467 (9.0%) | `done` |
| `reeval-hash-51776937063-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `reeval-51776937063` | `judge_merge` | 185 | 185 | 0/185 (0.0%) | `done` |
| `enrich-51697170039-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51697170039-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
| `enrich-51697170039-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-51697170039-links` | `enrich_links` | 14587 | 14587 | - | `done` |
| `enrich-51697170039-places` | `enrich_places` | 14587 | 14587 | - | `done` |
| `judge-51667587542` | `judge_merge` | 2482 | 2482 | 257/2482 (10.35%) | `done` |
| `judge-51615678007` | `judge_merge` | 2010 | 2010 | 222/2010 (11.04%) | `done` |
