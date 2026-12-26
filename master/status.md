# Master Database Status (Numeric Only)

- Updated: `2026-12-26T07:42:24Z`
- Total hotels: **14587** | Fully checked: **4325** | Any pending/retry: **10262**
- Stage 5 core pending/retry (excl. photos): **2979** | Live open reviews (excl. photos): **940** | Photos pending (separate): **9387**
- Live drops: **1045** / **13239** checked (**7.89%**) of 13239 baseline live
- States: `{'hold': 1749, 'published': 12454, 'rejected': 198, 'review': 186}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13116**
- Adjudications: `{'agreed_hold': 445, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 721}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14057 | 0 | 163 | 0 | 0 | 367 | 0 |
| `identity` | 13888 | 0 | 146 | 186 | 0 | 367 | 0 |
| `evidence` | 12061 | 0 | 1957 | 569 | 0 | 0 | 0 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13356 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 | 0 |
| `photos` | 3119 | 0 | 2027 | 0 | 9387 | 54 | 0 |
| `translations` | 11472 | 0 | 136 | 0 | 2979 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `hold` | `manual_read` | 473 | >50 (10 örnek oku) |
| `hold` | `no_gf` | 125 | >50 (10 örnek oku) |
| `hold` | `commitment+evidence_type+offers_gf_no` | 73 | >50 (10 örnek oku) |
| `review` | `assoc_unverified` | 60 | >50 (10 örnek oku) |
| `hold` | `commitment+evidence_type+is_this_hotel_no` | 40 |  |
| `hold` | `provider` | 27 |  |
| `hold` | `commitment+evidence_type+is_lodging_no` | 20 |  |
| `hold` | `commitment+offers_gf_no` | 18 |  |
| `hold` | `is_lodging_no` | 18 |  |
| `hold` | `non_lodging` | 17 |  |
| `hold` | `commitment+is_lodging_no+is_this_hotel_no` | 16 |  |
| `hold` | `offers_gf_no` | 16 |  |
| `hold` | `page_kind` | 16 |  |
| `rejected` | `other_property_path` | 11 |  |
| `hold` | `evidence_type` | 10 |  |
| `rejected` | `no_gf` | 9 |  |
| `hold` | `evidence_type+page_kind` | 6 |  |
| `review` | `quote_not_verbatim` | 6 |  |
| `hold` | `evidence_type+offers_gf_no` | 5 |  |
| `hold` | `evidence_type+page_kind+provider` | 5 |  |
| `hold` | `is_lodging_no+is_this_hotel_no` | 4 |  |
| `hold` | `template` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `review` | `quote_missing_kw` | 4 |  |
| `hold` | `beer_only` | 3 |  |
| `hold` | `commitment` | 3 |  |
| `hold` | `commitment+is_this_hotel_no+page_kind` | 3 |  |
| `hold` | `readable` | 3 |  |
| `hold` | `site` | 3 |  |
| `hold` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `hold` | `is_this_hotel_no` | 2 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `rejected` | `ota_or_social_website` | 2 |  |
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
| `rejected` | `no_website` | 1 |  |
| `rejected` | `non_lodging` | 1 |  |
| `review` | `allergen_only` | 1 |  |
| `review` | `b24_url` | 1 |  |
| `review` | `b25_restaurant_ld_only` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `enrich-51915135297-tr` | `translate_pending` | 2932 | 12 | - | `quota_wait` |
| `enrich-51915135297-vis` | `photos_vision` | 900 | 284 | - | `quota_wait` |
| `enrich-51915135297-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `enrich-51915135297-det` | `photos_deterministic` | 14587 | 14587 | - | `done` |
| `enrich-51915135297-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-51915135297-links` | `enrich_links` | 14587 | 14587 | - | `done` |
| `enrich-51915135297-places` | `enrich_places` | 14587 | 14587 | - | `done` |
| `manual-hash-51914985499-hash` | `translate_hash_check` | 14587 | 14587 | - | `done` |
| `manual-51914985499` | `judge_merge` | 921 | 921 | 473/921 (51.36%) | `done` |
| `judge-51914405403` | `judge_merge` | 26 | 26 | 3/26 (11.54%) | `done` |
