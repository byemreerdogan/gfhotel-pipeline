# Master Database Status (Numeric Only)

- Updated: `2026-12-30T15:12:54Z`
- Total hotels: **14588** | Fully checked: **13713** | Any pending/retry: **875**
- Stage 5 core pending/retry (excl. photos): **0** | Live open reviews (excl. photos): **134** | Photos pending (separate): **875**
- Live drops: **421** / **13239** checked (**3.18%**) of 13239 baseline live
- States: `{'published': 13321, 'rejected': 1267}`
- Sites scanned: **13329** (`{'blocked': 512, 'dead': 40, 'no_gf': 440, 'partial': 360, 'read_ok': 11643, 'temporary': 334}`)
- Pages: **153790** | Decisions locked: **2370** | Photos: **50969** | Links: **43112** | Translation quote keys: **16388**
- Adjudications: `{'agreed_hold': 445, 'agreed_publish': 93, 'disagreement': 234, 'no_packets_review': 65, 'review_open': 721}`

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked | retry |
|---|---:|---:|---:|---:|---:|---:|---:|
| `lodging` | 14058 | 0 | 163 | 0 | 0 | 367 | 0 |
| `identity` | 13906 | 0 | 129 | 186 | 0 | 367 | 0 |
| `evidence` | 13321 | 0 | 1267 | 0 | 0 | 0 | 0 |
| `location` | 14539 | 0 | 0 | 49 | 0 | 0 | 0 |
| `website` | 13357 | 0 | 102 | 0 | 0 | 1129 | 0 |
| `links` | 0 | 12327 | 2261 | 0 | 0 | 0 | 0 |
| `photos` | 11516 | 0 | 1998 | 0 | 875 | 199 | 0 |
| `translations` | 14450 | 0 | 138 | 0 | 0 | 0 | 0 |

## Yayından Düşenler (Neden × Sayı)
| Durum | Neden | Sayı | Uyarı |
|---|---|---:|---|
| `rejected` | `manual_read` | 178 | >50 (10 örnek oku) |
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
| `manual-hash-52777950519-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `linkreview-52777950519` | `enrich_links` | 14588 | 14588 | - | `done` |
| `manual-hash-52762509163-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-hash-52756289764-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-hash-52724252806-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `manual-hash-52723874918-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52656446966-vis` | `photos_vision` | 39 | 18 | - | `quota_wait` |
| `enrich-52656446966-find` | `photo_find` | 228 | 8 | - | `quota_wait` |
| `enrich-52656446966-hash` | `translate_hash_check` | 14588 | 14588 | - | `done` |
| `enrich-52656446966-det` | `photos_deterministic` | 14588 | 14588 | - | `done` |
