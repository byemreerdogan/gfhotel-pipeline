# Master Database Status (Numeric Only)

- Updated: `2026-12-22T14:10:06Z`
- Total hotels: **14587** | Fully checked: **0** | Any pending: **14587**
- States: `{'hold': 1348, 'published': 13239}`
- Sites scanned: **13276** (`{'blocked': 502, 'dead': 40, 'no_gf': 559, 'partial': 285, 'read_ok': 11431, 'temporary': 459}`)
- Pages: **151385** | Decisions locked: **1442** | Photos: **3508** | Links: **38355** | Translation quote keys: **13092**

## Checks by Field
| Field | ok | hide | review | pending | blocked |
|---|---:|---:|---:|---:|---:|
| `lodging` | 0 | 0 | 0 | 14587 | 0 |
| `identity` | 0 | 0 | 92 | 14495 | 0 |
| `evidence` | 0 | 0 | 0 | 14587 | 0 |
| `location` | 14538 | 0 | 49 | 0 | 0 |
| `website` | 13372 | 100 | 0 | 0 | 1115 |
| `links` | 11923 | 2664 | 0 | 0 | 0 |
| `photos` | 3055 | 11489 | 0 | 0 | 43 |
| `translations` | 14387 | 175 | 0 | 25 | 0 |

## Recent Runs
| Run | Job | Expected | Processed | Status |
|---|---|---:|---:|---|
| `enrich-51078183481-det` | `photos_deterministic` | 14587 | 14587 | `done` |
| `enrich-51078183481-hash` | `translate_hash_check` | 14587 | 14587 | `done` |
| `enrich-51078183481-assoc` | `enrich_assoc` | 758 | 758 | `done` |
| `enrich-51078183481-links` | `enrich_links` | 14587 | 14587 | `done` |
| `enrich-51078183481-places` | `enrich_places` | 14587 | 14587 | `done` |
| `scan-51074389986` | `scan_merge` | 14587 | 14587 | `done` |
| `import-2026-12-22T13:46:03Z` | `stage4_import` | 14587 | 14587 | `done` |
