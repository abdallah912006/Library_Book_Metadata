# Source quality evaluation

The ratings apply to the saved corpus and its acquisition workflow. **High** means the source usually meets the criterion directly for its project role. **Moderate** means the source is usable with recurring interpretation, cleanup or access limitations. **Low** means the observations show insufficient usable evidence for that role. The ratings are qualitative and use no composite score.

| Dimension | What was assessed |
|---|---|
| Reliability | Authority for the intended metadata and corroboration at the citation or edition level. |
| Readability | Consistency of human-readable structure and extraction effort for automated use. |
| Cleanliness | Missing, conflicting, inconsistent or invalid values requiring project processing. |
| Longevity | Stability of identifiers, ability to verify prior evidence and practical dependence on a live service. |

| Source | Reliability | Readability | Cleanliness | Longevity |
|---|---|---|---|---|
| MIT OpenCourseWare | High for assigned material. 12 course pages supply primary citation evidence. Citation edition fields can still disagree with catalogs. | Moderate. Reading and syllabus pages are readable in a browser. Free text, embedded lists and tables need parsing. | Moderate. 17 of 100 parsed rows have no valid ISBN. Chapters and papers occur alongside books. | Moderate. Course slugs identify offerings and cached HTML preserves evidence. Page paths and layouts can change. |
| Open Library | Moderate. 51 selected edition snapshots and 36 author snapshots provide stable edition and contributor references. Community catalog descriptions and impression dates can conflict. | High. JSON and edition identifiers support extraction, with extra joins for authors and work-level evidence. | Moderate. 4 of 51 decoded editions lack page counts after pagination extraction. The subject audit records catalog codes and spelling corrections. | Moderate. Referenced IDs and pinned snapshots permit verification. Continued access to the same API and records depends on the service. |
| Google Books | Moderate. 63 decoded volumes add imprint and edition evidence. Responses may describe other editions or use author fields for editors. | High. Volume JSON exposes identifiers, publication dates and structured access metadata, with nested fields to unpack. | Moderate. Saved date-string lengths and counts are {4: 29, 7: 2, 10: 30}, and 12 volumes report zero pages. Categories and pagination can disagree with Open Library. | Moderate. Volume IDs and snapshots preserve references. Query ranking, quotas and geographic access can affect recollection. |

Use MIT OCW for course assignment, citation wording and chapter scope. Use Open Library for edition IDs, responsibility statements and author references. Use Google Books for complementary publication, category and digital-view metadata. Review conflicting edition details against the cited evidence and use publisher or DOI records where available.

See the [snapshot inventory](../reports/snapshot_inventory.csv), [source coverage](../reports/source_evaluation.md) and [conflict audit](../reports/metadata_conflicts.csv).
