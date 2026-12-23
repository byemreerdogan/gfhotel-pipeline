# Master Database Status (Numeric Only)

- Updated: `2026-12-23T00:49:26Z`
- Total hotels: **14587** | Fully checked: **1455** | Any pending: **13132**
- Stage 5 core pending (excl. photos): **11418** | Live open reviews (excl. photos): **1173** | Photos pending (separate): **9671**
- States: `{'hold': 1571, 'published': 11483, 'rejected': 833, 'review': 700}`
- Sites scanned: **13276** (`{'blocked': 502, 'dead': 40, 'no_gf': 559, 'partial': 285, 'read_ok': 11431, 'temporary': 459}`)
- Pages: **151385** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13104**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked |
|---|---:|---:|---:|---:|---:|---:|
| `lodging` | 4127 | 0 | 80 | 0 | 9626 | 754 |
| `identity` | 4007 | 0 | 59 | 163 | 9604 | 754 |
| `evidence` | 2267 | 0 | 1891 | 803 | 9626 | 0 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 |
| `website` | 13372 | 0 | 102 | 0 | 0 | 1113 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 |
| `translations` | 12623 | 0 | 156 | 0 | 1808 | 0 |

## Recent Runs
| Run | Job | Expected | Processed | Status |
|---|---|---:|---:|---|
| `enrich-51211877737-tr` | `translate_pending` | 1796 | 12 | `quota_wait` |
| `enrich-51211877737-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51211877737-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51211877737-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51211877737-places` | `enrich_places` | 14587 | 14587 | `done` |
| `enrich-51211877737-links` | `enrich_links` | 14587 | 14587 | `done` |
| `judge-51172333255` | `judge_merge` | 170 | 170 | `done` |
| `judge-51146661422` | `judge_merge` | 2795 | 2795 | `done` |
| `enrich-51137939277-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51137939277-assoc` | `enrich_assoc` | 758 | 758 | `done` |
