# Master Database Status (Numeric Only)

- Updated: `2026-12-26T00:42:56Z`
- Total hotels: **14587** | Fully checked: **4087** | Any pending/retry: **10500**
- Stage 5 core pending/retry (excl. photos): **3009** | Live open reviews (excl. photos): **1544** | Photos pending (separate): **9671**
- Live drops: **1488** / **13213** checked (**11.26%**) of 13239 baseline live
- States: `{'hold': 1275, 'published': 12011, 'rejected': 432, 'review': 869}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13104**
- Adjudications: `{'agreed_hold': 444, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 719}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14037 | 0 | 177 | 0 | 0 | 373 | 0 |
| `identity` | 13823 | 0 | 148 | 243 | 0 | 373 | 0 |
| `evidence` | 11592 | 0 | 1717 | 1252 | 0 | 0 | 26 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13356 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 | 0 |
| `translations` | 11468 | 0 | 136 | 0 | 2983 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `hold` | `no_gf` | 125 | >50 (10 örnek oku) |
| `review` | `b24_url` | 78 | >50 (10 örnek oku) |
| `review` | `b25_name_not_on_site` | 77 | >50 (10 örnek oku) |
| `hold` | `commitment+evidence_type+offers_gf_no` | 73 | >50 (10 örnek oku) |
| `review` | `assoc_unverified` | 60 | >50 (10 örnek oku) |
| `review` | `nearby_or_local_heading` | 48 |  |
| `hold` | `commitment+evidence_type+is_this_hotel_no` | 40 |  |
| `review` | `country_mismatch` | 36 |  |
| `review` | `commitment+commitment_invalid` | 35 |  |
| `review` | `page_kind+page_kind_invalid` | 34 |  |
| `rejected` | `is_lodging_no` | 30 |  |
| `review` | `commitment+commitment_invalid+offers_gf_no` | 30 |  |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 28 |  |
| `hold` | `provider` | 27 |  |
| `review` | `commitment+evidence_type+offers_gf_no` | 27 |  |
| `review` | `offers_gf_no` | 25 |  |
| `rejected` | `non_lodging` | 22 |  |
| `review` | `external_domain` | 22 |  |
| `review` | `incomplete_quote` | 22 |  |
| `rejected` | `offers_gf_no` | 21 |  |
| `hold` | `commitment+evidence_type+is_lodging_no` | 20 |  |
| `review` | `commitment+commitment_invalid+offers_gf_unclear` | 20 |  |
| `review` | `quote_not_verbatim` | 20 |  |
| `hold` | `is_lodging_no` | 18 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 18 |  |
| `review` | `b24_holiday` | 18 |  |
| `review` | `commitment+commitment_invalid+evidence_type` | 18 |  |
| `hold` | `commitment+offers_gf_no` | 17 |  |
| `hold` | `non_lodging` | 17 |  |
| `review` | `b25_restaurant_ld_only` | 17 |  |
| `review` | `b25_restaurant_name` | 17 |  |
| `hold` | `commitment+is_lodging_no+is_this_hotel_no` | 16 |  |
| `hold` | `offers_gf_no` | 16 |  |
| `hold` | `page_kind` | 16 |  |
| `rejected` | `provider` | 16 |  |
| `rejected` | `page_kind` | 15 |  |
| `rejected` | `other_property_path` | 13 |  |
| `rejected` | `commitment+offers_gf_no` | 12 |  |
| `review` | `quote_missing_kw` | 12 |  |
| `review` | `b24_review_sig` | 11 |  |
| `hold` | `evidence_type` | 10 |  |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 10 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 10 |  |
| `review` | `allergen_only` | 10 |  |
| `review` | `commitment+evidence_type+is_this_hotel_no` | 10 |  |
| `review` | `menu_items_contradiction` | 10 |  |
| `rejected` | `no_gf` | 9 |  |
| `review` | `commitment+is_lodging_no+is_this_hotel_no` | 9 |  |
| `review` | `page_kind` | 9 |  |
| `review` | `commitment+offers_gf_no` | 8 |  |
| `review` | `is_lodging_no` | 8 |  |
| `rejected` | `evidence_type` | 7 |  |
| `rejected` | `faq_unanswered` | 7 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 7 |  |
| `review` | `b24_holiday+b24_url` | 7 |  |
| `review` | `b28_blog_news_post` | 7 |  |
| `hold` | `evidence_type+page_kind` | 6 |  |
| `rejected` | `commitment` | 6 |  |
| `hold` | `evidence_type+offers_gf_no` | 5 |  |
| `hold` | `evidence_type+page_kind+provider` | 5 |  |
| `review` | `b24_template` | 5 |  |
| `review` | `location_match+location_match_invalid` | 5 |  |
| `hold` | `is_lodging_no+is_this_hotel_no` | 4 |  |
| `hold` | `template` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `rejected` | `template` | 4 |  |
| `hold` | `beer_only` | 3 |  |
| `hold` | `commitment` | 3 |  |
| `hold` | `commitment+is_this_hotel_no+page_kind` | 3 |  |
| `hold` | `readable` | 3 |  |
| `hold` | `site` | 3 |  |
| `rejected` | `beer_only` | 3 |  |
| `rejected` | `commitment+evidence_type` | 3 |  |
| `review` | `commitment` | 3 |  |
| `review` | `commitment+is_this_hotel_no+offers_gf_no` | 3 |  |
| `review` | `commitment+is_this_hotel_no+page_kind` | 3 |  |
| `review` | `provider` | 3 |  |
| `hold` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `hold` | `is_this_hotel_no` | 2 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `rejected` | `evidence_type+provider` | 2 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 2 |  |
| `rejected` | `ota_or_social_website` | 2 |  |
| `review` | `b25_chain_other_branch` | 2 |  |
| `review` | `commitment+is_lodging_no+offers_gf_no` | 2 |  |
| `review` | `evidence_type+offers_gf_no` | 2 |  |
| `review` | `is_this_hotel_no` | 2 |  |
| `review` | `is_this_hotel_no+page_kind` | 2 |  |
| `review` | `tiny_quote` | 2 |  |
| `hold` | `b25_name_not_on_site` | 1 |  |
| `hold` | `beer-only` | 1 |  |
| `hold` | `beer_only+blog_or_event_url` | 1 |  |
| `hold` | `blog+not` | 1 |  |
| `hold` | `breakfast+not` | 1 |  |
| `hold` | `commitment+evidence_type` | 1 |  |
| `hold` | `commitment+evidence_type+page_kind` | 1 |  |
| `hold` | `commitment+is_lodging_no+offers_gf_no` | 1 |  |
| `hold` | `commitment+is_this_hotel_no+offers_gf_no` | 1 |  |
| `hold` | `crawl` | 1 |  |
| `hold` | `directs+not` | 1 |  |
| `hold` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `hold` | `evidence_type+provider` | 1 |  |
| `hold` | `faq_unanswered` | 1 |  |
| `hold` | `is_this_hotel_no+page_kind` | 1 |  |
| `hold` | `is_this_hotel_no+page_kind+provider` | 1 |  |
| `hold` | `medical+medicalclinic+no` | 1 |  |
| `hold` | `nearby_distance+template` | 1 |  |
| `hold` | `not+prior` | 1 |  |
| `hold` | `not+separate` | 1 |  |
| `hold` | `not+wrong` | 1 |  |
| `hold` | `only` | 1 |  |
| `hold` | `other_property_path` | 1 |  |
| `hold` | `page_kind+provider` | 1 |  |
| `hold` | `pdf` | 1 |  |
| `hold` | `points` | 1 |  |
| `hold` | `unanswered` | 1 |  |
| `hold` | `website+wrong` | 1 |  |
| `rejected` | `blog_or_event_url+not_suitable_celiac` | 1 |  |
| `rejected` | `commitment+is_lodging_no+offers_gf_no` | 1 |  |
| `rejected` | `commitment+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `cosmetic` | 1 |  |
| `rejected` | `evidence_type+page_kind` | 1 |  |
| `rejected` | `evidence_type+page_kind+provider` | 1 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `is_lodging_no+page_kind` | 1 |  |
| `rejected` | `nearby_distance+template` | 1 |  |
| `rejected` | `negative_no_offer` | 1 |  |
| `rejected` | `no_website` | 1 |  |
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
| `enrich-51872156229-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51872156229-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
| `enrich-51872156229-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-51872156229-links` | `enrich_links` | 14587 | 14587 | - | `done` |
| `enrich-51872156229-places` | `enrich_places` | 14587 | 14587 | - | `done` |
| `judge-51803300915` | `judge_merge` | 210 | 210 | - | `done` |
| `judge-51777096522` | `judge_merge` | 1787 | 1787 | 132/1467 (9.0%) | `done` |
| `reeval-hash-51776937063-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `reeval-51776937063` | `judge_merge` | 185 | 185 | 0/185 (0.0%) | `done` |
| `enrich-51697170039-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
