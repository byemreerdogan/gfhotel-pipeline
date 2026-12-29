# Master Database Status (Numeric Only)

- Updated: `2026-12-29T16:45:56Z`
- Total hotels: **14588** | Fully checked: **13587** | Any pending/retry: **1001**
- Stage 5 core pending/retry (excl. photos): **21** | Live open reviews (excl. photos): **134** | Photos pending (separate): **991**
- Live drops: **425** / **13239** checked (**3.21%**) of 13239 baseline live
- States: `{'published': 13317, 'rejected': 1271}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **2370** | Photos: **50926** | Links: **42880** | Translation quote keys: **16376**
- Adjudications: `{'agreed_hold': 445, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 721}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14058 | 0 | 163 | 0 | 0 | 367 | 0 |
| `identity` | 13906 | 0 | 129 | 186 | 0 | 367 | 0 |
| `evidence` | 13317 | 0 | 1271 | 0 | 0 | 0 | 0 |
| `location` | 14539 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13357 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 12151 | 2437 | 0 | 0 | 0 | 0 |
| `photos` | 11403 | 0 | 2003 | 0 | 991 | 191 | 0 |
| `translations` | 14429 | 0 | 138 | 0 | 21 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `manual_read` | 182 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+offers_gf_no` | 54 | >50 (10 örnek oku) |
| `rejected` | `commitment+evidence_type+is_this_hotel_no` | 24 |  |
| `rejected` | `commitment+evidence_type+is_lodging_no` | 19 |  |
| `rejected` | `commitment+is_lodging_no+is_this_hotel_no` | 14 |  |
| `rejected` | `is_lodging_no` | 14 |  |
| `rejected` | `no_gf` | 13 |  |
| `rejected` | `non_lodging` | 13 |  |
| `rejected` | `page_kind` | 12 |  |
| `rejected` | `provider` | 7 |  |
| `rejected` | `assoc_unverified` | 6 |  |
| `rejected` | `commitment+offers_gf_no` | 6 |  |
| `rejected` | `baseline_import` | 5 |  |
| `rejected` | `evidence_type+page_kind` | 5 |  |
| `rejected` | `evidence_type+page_kind+provider` | 5 |  |
| `rejected` | `offers_gf_no` | 5 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no` | 4 |  |
| `rejected` | `template` | 4 |  |
| `rejected` | `blog+tek` | 3 |  |
| `rejected` | `beer_only` | 2 |  |
| `rejected` | `evidence_type` | 2 |  |
| `rejected` | `evidence_type+offers_gf_no` | 2 |  |
| `rejected` | `is_lodging_no+is_this_hotel_no+page_kind` | 2 |  |
| `rejected` | `is_this_hotel_no` | 2 |  |
| `rejected` | `kilitli` | 2 |  |
| `rejected` | `teklif` | 2 |  |
| `rejected` | `b24_url` | 1 |  |
| `rejected` | `b25_name_not_on_site` | 1 |  |
| `rejected` | `commitment` | 1 |  |
| `rejected` | `commitment+evidence_type+page_kind` | 1 |  |
| `rejected` | `commitment+is_lodging_no+offers_gf_no` | 1 |  |
| `rejected` | `evidence_type+is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `evidence_type+provider` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind` | 1 |  |
| `rejected` | `is_this_hotel_no+page_kind+provider` | 1 |  |
| `rejected` | `konaklama` | 1 |  |
| `rejected` | `nearby_distance+template` | 1 |  |
| `rejected` | `otelin` | 1 |  |
| `rejected` | `other_property_path` | 1 |  |
| `rejected` | `page_kind+provider` | 1 |  |
| `rejected` | `sitede` | 1 |  |
| `rejected` | `yinelenen` | 1 |  |

## Recent Runs
| Run | Job | Expected | Processed | Live Drop | Status |
|---|---|---:|---:|---:|---|
| `manual-hash-52566181646-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52564060477-find` | `photo_find` | 297 | 93 | - | `quota_wait` |
| `enrich-52564060477-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52564060477-det` | `photos_deterministic` | 14588 | 14588 | - | `done` |
| `enrich-52564060477-assoc` | `enrich_assoc` | 736 | 736 | - | `done` |
| `enrich-52564060477-links` | `enrich_links` | 14588 | 14588 | - | `done` |
| `enrich-52564060477-places` | `enrich_places` | 14588 | 14588 | - | `done` |
| `enrich-52557925737-tr` | `translate_pending` | 1 | 1 | - | `done` |
| `enrich-52557925737-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-hash-52557536132-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
