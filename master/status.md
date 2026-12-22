# Master Database Status (Numeric Only)

- Updated: `2026-12-22T19:41:52Z`
- Total hotels: **14587** | Fully checked: **1388** | Any pending: **13199**
- Stage 5 core pending (excl. photos): **11507** | Live open reviews (excl. photos): **1139** | Photos pending (separate): **9671**
- States: `{'hold': 1571, 'published': 11520, 'rejected': 829, 'review': 667}`
- Sites scanned: **13276** (`{'blocked': 502, 'dead': 40, 'no_gf': 559, 'partial': 285, 'read_ok': 11431, 'temporary': 459}`)
- Pages: **151385** | Decisions locked: **1468** | Photos: **49351** | Links: **38355** | Translation quote keys: **13092**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked |
|---|---:|---:|---:|---:|---:|---:|
| `lodging` | 3960 | 0 | 77 | 0 | 9796 | 754 |
| `identity` | 3854 | 0 | 56 | 149 | 9774 | 754 |
| `evidence` | 2136 | 0 | 1887 | 768 | 9796 | 0 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 |
| `website` | 13372 | 0 | 102 | 0 | 0 | 1113 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 |
| `translations` | 12701 | 0 | 159 | 0 | 1727 | 0 |

## Recent Runs
| Run | Job | Expected | Processed | Status |
|---|---|---:|---:|---|
| `judge-51146661422` | `judge_merge` | 2795 | 2795 | `done` |
| `enrich-51137939277-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51137939277-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51137939277-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51137939277-links` | `enrich_links` | 14587 | 14587 | `done` |
| `enrich-51137939277-places` | `enrich_places` | 14587 | 14587 | `done` |
| `judge-51101663637` | `judge_merge` | 1724 | 1724 | `done` |
| `enrich-51093672050-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51093672050-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51093672050-det` | `photos_deterministic` | 14587 | 14587 | `done` |
