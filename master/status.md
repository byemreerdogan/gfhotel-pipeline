# Master Database Status (Numeric Only)

- Updated: `2026-12-28T07:38:47Z`
- Total hotels: **14588** | Fully checked: **7575** | Any pending/retry: **7013**
- Stage 5 core pending/retry (excl. photos): **222** | Live open reviews (excl. photos): **468** | Photos pending (separate): **6943**
- Live drops: **575** / **13239** checked (**4.34%**) of 13239 baseline live
- States: `{'hold': 1354, 'published': 12925, 'rejected': 178, 'review': 131}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **1464** | Photos: **49418** | Links: **38355** | Translation quote keys: **16015**
- Adjudications: `{'agreed_hold': 445, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 721}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14058 | 0 | 163 | 0 | 0 | 367 | 0 |
| `identity` | 13906 | 0 | 129 | 186 | 0 | 367 | 0 |
| `evidence` | 12532 | 0 | 1542 | 514 | 0 | 0 | 0 |
| `location` | 14539 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13357 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 12042 | 2546 | 0 | 0 | 0 | 0 |
| `photos` | 5490 | 0 | 2131 | 0 | 6943 | 24 | 0 |
| `translations` | 14226 | 0 | 140 | 0 | 222 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `hold` | `manual_read` | 197 | >50 (10 örnek oku) |
| `hold` | `no_gf` | 105 | >50 (10 örnek oku) |
| `hold` | `commitment+evidence_type+offers_gf_no` | 58 | >50 (10 örnek oku) |
| `hold` | `commitment+evidence_type+is_this_hotel_no` | 25 |  |
| `hold` | `commitment+evidence_type+is_lodging_no` | 19 |  |
| `hold` | `commitment+is_lodging_no+is_this_hotel_no` | 14 |  |
| `hold` | `is_lodging_no` | 14 |  |
| `hold` | `non_lodging` | 13 |  |
| `hold` | `page_kind` | 12 |  |
| `review` | `assoc_unverified` | 12 |  |
| `hold` | `offers_gf_no` | 11 |  |
| `hold` | `commitment+offers_gf_no` | 10 |  |
| `hold` | `provider` | 7 |  |
| `hold` | `evidence_type+page_kind` | 6 |  |
| `hold` | `evidence_type+page_kind+provider` | 5 |  |
| `hold` | `is_lodging_no+is_this_hotel_no` | 4 |  |
| `hold` | `template` | 4 |  |
| `rejected` | `dead` | 4 |  |
| `hold` | `evidence_type` | 3 |  |
| `hold` | `evidence_type+offers_gf_no` | 3 |  |
| `hold` | `readable` | 3 |  |
| `rejected` | `no_gf` | 3 |  |
| `review` | `quote_missing_kw` | 3 |  |
| `hold` | `beer_only` | 2 |  |
| `hold` | `commitment` | 2 |  |
| `hold` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `hold` | `is_this_hotel_no` | 2 |  |
| `hold` | `standalone` | 2 |  |
| `hold` | `wrong` | 2 |  |
| `hold` | `b25_name_not_on_site` | 1 |  |
| `hold` | `blog+not` | 1 |  |
| `hold` | `breakfast+not` | 1 |  |
| `hold` | `commitment+evidence_type+page_kind` | 1 |  |
| `hold` | `commitment+is_lodging_no+offers_gf_no` | 1 |  |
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
| `hold` | `points` | 1 |  |
| `hold` | `site` | 1 |  |
| `hold` | `unanswered` | 1 |  |
| `hold` | `website+wrong` | 1 |  |
| `rejected` | `other_property_path` | 1 |  |
| `review` | `allergen_only` | 1 |  |
| `review` | `b24_url` | 1 |  |
| `review` | `b25_restaurant_ld_only` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `manual-hash-52249467559-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-52249467559` | `judge_merge` | 382 | 382 | 0/382 (0.0%) | `done` |
| `enrich-52194011480-vis` | `photos_vision` | 5000 | 42 | - | `quota_wait` |
| `enrich-52194011480-find` | `photo_find` | 1575 | 9 | - | `quota_wait` |
| `enrich-52194011480-tr` | `translate_pending` | 1 | 1 | - | `done` |
| `enrich-52194011480-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52194011480-det` | `photos_deterministic` | 14588 | 14588 | - | `done` |
| `enrich-52194011480-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-52194011480-links` | `enrich_links` | 14588 | 14588 | - | `done` |
| `enrich-52194011480-places` | `enrich_places` | 14588 | 14588 | - | `done` |
