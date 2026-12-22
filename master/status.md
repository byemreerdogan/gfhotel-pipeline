# Master Database Status (Numeric Only)

- Updated: `2026-12-22T18:36:54Z`
- Total hotels: **14587** | Fully checked: **292** | Any pending: **14295**
- Stage 5 core pending (excl. photos): **13917** | Live open reviews (excl. photos): **681** | Photos pending (separate): **9671**
- States: `{'hold': 1424, 'published': 12833, 'rejected': 152, 'review': 178}`
- Sites scanned: **13276** (`{'blocked': 502, 'dead': 40, 'no_gf': 559, 'partial': 285, 'read_ok': 11431, 'temporary': 459}`)
- Pages: **151385** | Decisions locked: **1442** | Photos: **49351** | Links: **38355** | Translation quote keys: **13092**

## Checks by Field
| Field | ok | format_ok | hide | review | pending | blocked |
|---|---:|---:|---:|---:|---:|---:|
| `lodging` | 1867 | 0 | 29 | 0 | 12614 | 77 |
| `identity` | 1830 | 0 | 20 | 138 | 12522 | 77 |
| `evidence` | 1483 | 0 | 290 | 200 | 12614 | 0 |
| `location` | 14538 | 0 | 0 | 49 | 0 | 0 |
| `website` | 13372 | 0 | 100 | 0 | 0 | 1115 |
| `links` | 0 | 11645 | 2453 | 489 | 0 | 0 |
| `photos` | 2862 | 0 | 2011 | 0 | 9671 | 43 |
| `translations` | 13088 | 0 | 171 | 0 | 1328 | 0 |

## Recent Runs
| Run | Job | Expected | Processed | Status |
|---|---|---:|---:|---|
| `enrich-51137939277-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51137939277-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51137939277-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51137939277-links` | `enrich_links` | 14587 | 14587 | `done` |
| `enrich-51137939277-places` | `enrich_places` | 14587 | 14587 | `done` |
| `judge-51101663637` | `judge_merge` | 1724 | 1724 | `done` |
| `enrich-51093672050-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51093672050-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51093672050-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51093672050-links` | `enrich_links` | 14587 | 14587 | `done` |
