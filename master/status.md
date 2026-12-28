# Master Database Status (Numeric Only)

- Updated: `2026-12-28T10:43:48Z`
- Total hotels: **14588** | Fully checked: **8433** | Any pending/retry: **6155**
- Stage 5 core pending/retry (excl. photos): **178** | Live open reviews (excl. photos): **134** | Photos pending (separate): **6127**
- Live drops: **596** / **13239** checked (**4.5%**) of 13239 baseline live
- States: `{'published': 13146, 'rejected': 1442}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **2370** | Photos: **50438** | Links: **38355** | Translation quote keys: **16208**
- Adjudications: `{'agreed_hold': 445, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 721}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14058 | 0 | 163 | 0 | 0 | 367 | 0 |
| `identity` | 13906 | 0 | 129 | 186 | 0 | 367 | 0 |
| `evidence` | 13146 | 0 | 1442 | 0 | 0 | 0 | 0 |
| `location` | 14539 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13357 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 12042 | 2546 | 0 | 0 | 0 | 0 |
| `photos` | 6557 | 0 | 1833 | 0 | 6127 | 71 | 0 |
| `translations` | 14272 | 0 | 138 | 0 | 178 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `manual_read` | 226 | >50 (10 örnek oku) |
| `rejected` | `no_gf` | 108 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 58 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 25 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 19 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 14 |  |
| `rejected` | `is_lodging_no` | 14 |  |
| `rejected` | `non_lodging` | 13 |  |
| `rejected` | `page_kind` | 12 |  |
| `rejected` | `offers_gf_no` | 11 |  |
| `rejected` | `assoc_unverified` | 10 |  |
| `rejected` | `commitment+offers_gf_no` | 10 |  |
| `rejected` | `provider` | 7 |  |
| `rejected` | `evidence_type+page_kind` | 6 |  |
| `rejected` | `baseline_import` | 5 |  |
| `rejected` | `evidence_type+page_kind+provider` | 5 |  |
| `rejected` | `dead` | 4 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 4 |  |
| `rejected` | `sitede` | 4 |  |
| `rejected` | `template` | 4 |  |
| `rejected` | `blog+tek` | 3 |  |
| `rejected` | `beer_only` | 2 |  |
| `rejected` | `evidence_type` | 2 |  |
| `rejected` | `evidence_type+offers_gf_no` | 2 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `rejected` | `is_this_hotel_no` | 2 |  |
| `rejected` | `kilitli` | 2 |  |
| `rejected` | `quote_missing_kw` | 2 |  |
| `rejected` | `teklif` | 2 |  |
| `rejected` | `b24_url` | 1 |  |
| `rejected` | `b25_name_not_on_site` | 1 |  |
| `rejected` | `b25_restaurant_ld_only` | 1 |  |
| `rejected` | `commitment` | 1 |  |
| `rejected` | `commitment+evidence_type+page_kind` | 1 |  |
| `rejected` | `commitment+is_lodging_no+offers_gf_no` | 1 |  |
| `rejected` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `evidence_type+provider` | 1 |  |
| `rejected` | `faq_unanswered` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind+provider` | 1 |  |
| `rejected` | `konaklama` | 1 |  |
| `rejected` | `misafir` | 1 |  |
| `rejected` | `nearby_distance+template` | 1 |  |
| `rejected` | `otelin` | 1 |  |
| `rejected` | `other_property_path` | 1 |  |
| `rejected` | `page_kind+provider` | 1 |  |
| `rejected` | `yinelenen` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `manual-hash-52270028998-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-52270028998` | `judge_merge` | 293 | 293 | 33/51 (64.71%) | `done` |
| `enrich-52259969141-vis` | `photos_vision` | 5000 | 838 | - | `quota_wait` |
| `enrich-52259969141-find` | `photo_find` | 1650 | 1650 | - | `done` |
| `enrich-52259969141-tr` | `translate_pending` | 219 | 219 | - | `done` |
| `enrich-52259969141-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52259969141-det` | `photos_deterministic` | 14588 | 14588 | - | `done` |
| `enrich-52259969141-assoc` | `enrich_assoc` | 758 | 758 | - | `done` |
| `enrich-52259969141-links` | `enrich_links` | 14588 | 14588 | - | `done` |
| `enrich-52259969141-places` | `enrich_places` | 14588 | 14588 | - | `done` |
