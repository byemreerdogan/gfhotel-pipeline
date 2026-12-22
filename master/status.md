# Master Database Status (Numeric Only)

- Updated: `2026-12-22T17:25:05Z`
- Total hotels: **14587** | Fully checked: **297** | Any pending: **14290**
- States: `{'hold': 1424, 'published': 12833, 'rejected': 152, 'review': 178}`
- Sites scanned: **13276** (`{'blocked': 502, 'dead': 40, 'no_gf': 559, 'partial': 285, 'read_ok': 11431, 'temporary': 459}`)
- Pages: **151385** | Decisions locked: **1442** | Photos: **49546** | Links: **38355** | Translation quote keys: **13092**

## Checks by Field
| Field | ok | hide | review | pending | blocked |
|---|---:|---:|---:|---:|---:|
| `lodging` | 1867 | 29 | 0 | 12614 | 77 |
| `identity` | 1830 | 20 | 138 | 12522 | 77 |
| `evidence` | 1483 | 290 | 200 | 12614 | 0 |
| `location` | 14538 | 0 | 49 | 0 | 0 |
| `website` | 13372 | 100 | 0 | 0 | 1115 |
| `links` | 11923 | 2664 | 0 | 0 | 0 |
| `photos` | 3055 | 1951 | 0 | 9538 | 43 |
| `translations` | 13081 | 171 | 0 | 1335 | 0 |

## Recent Runs
| Run | Job | Expected | Processed | Status |
|---|---|---:|---:|---|
| `judge-51101663637` | `judge_merge` | 1724 | 1724 | `done` |
| `enrich-51093672050-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51093672050-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51093672050-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51093672050-links` | `enrich_links` | 14587 | 14587 | `done` |
| `enrich-51093672050-places` | `enrich_places` | 14587 | 14587 | `done` |
| `judge-51078494932` | `judge_merge` | 249 | 249 | `done` |
| `enrich-51078183481-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51078183481-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51078183481-assoc` | `enrich_assoc` | 758 | 758 | `done` |
