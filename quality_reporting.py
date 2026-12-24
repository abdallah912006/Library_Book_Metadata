"""Report file-level provenance, row-level accounting and publication policies."""
from collections import Counter, defaultdict
import json

import pandas as pd

from manual_decisions import rows
from publishing import FIELDS, JSON_FIELDS, data_dictionary, field_definition, is_missing


AUDIT_COLUMNS = ("record_id", "course", "raw_file", "source_url", "status", "reason", "citation", "block_type", "stage")
REJECTION_COLUMNS = ("rejection_id", "course_id", "source_url", "raw_text", "block_type",
                     "reject_reason", "rejection_stage", "raw_file", "decision_status")


def write_citation_audit(paths, audit):
    frame = pd.DataFrame(audit, columns=AUDIT_COLUMNS)
    frame.to_csv(paths["reports"] / "citation_audit.csv", index=False, encoding="utf-8-sig")
    rejected = frame.loc[frame.status.ne("included")].rename(columns={
        "record_id": "rejection_id", "course": "course_id", "citation": "raw_text", "reason": "reject_reason",
        "stage": "rejection_stage", "status": "decision_status",
    })
    rejected.loc[:, list(REJECTION_COLUMNS)].to_csv(paths["rejected"] / "mit_blocks.csv", index=False,
                                                  encoding="utf-8-sig")


def snapshot_inventory(manifest, raw, selection):
    record_files = {row["raw_file"] for records in raw.values() for row in records}
    parsed_mit = {row["raw_file"] for row in raw["mit"]}
    supporting = {file for records in raw.values() for row in records for file in row.get("supporting_files", [])}
    review_files = {file for row in raw["mit"] for file in row.get("handbook_evidence", {}).get("files", [])}
    selected = {file for files in selection.values() for file in files}
    active = record_files | supporting | review_files | selected
    urls = defaultdict(list)
    for entry in manifest:
        if entry["file"] in active:
            urls[entry["source_url"]].append(entry)
    review_by_file = defaultdict(list)
    for decision in rows("handbook_match").values():
        for file in decision["evidence_source"]:
            review_by_file[file].append(decision)
    inventory = []
    for entry in manifest:
        file = entry["file"]
        kind = entry["notes"].split(":", 1)[0]
        manual = kind in {"publisher", "crossref", "review_library"}
        related = urls[entry["source_url"]]
        if file in parsed_mit:
            reason = "configured MIT page with parsed citations"
        elif file in record_files:
            reason = "decoded catalog record source"
        elif file in supporting:
            reason = "supporting metadata referenced by a catalog record"
        elif file in review_files:
            reason = "supports a verified citation-to-edition review"
        elif file in selected:
            reason = "saved API acquisition selection, including support and empty responses"
        elif kind == "robots":
            reason = "acquisition guidance checked by the crawler, outside processing selection"
        elif related and any(other["sha256"] == entry["sha256"] for other in related):
            reason = "same request URL and identical response bytes as active snapshot"
        elif related:
            reason = "alternate response bytes for an active request URL"
        elif manual:
            reason = "retained review evidence outside the current citation scope"
        elif kind == "mit":
            reason = "course page outside the active parsed course set"
        else:
            reason = "alternate acquisition request outside saved API selection"
        reviews = review_by_file[file] if manual else []
        inventory.append({
            **entry, "kind": kind, "origin": "manual supporting evidence" if manual else "automatic acquisition",
            "active": file in active, "use": reason, "active_same_url": json.dumps([r["file"] for r in related if r["file"] != file]),
            "direct_catalog_input": file in record_files - parsed_mit,
            "supports_catalog_metadata": file in supporting, "supports_citation_review": file in review_files,
            "review_targets": json.dumps([json.loads(row["target_record"]) for row in reviews]),
            "decision_ids": json.dumps([row["decision_id"] for row in reviews]),
        })
    return inventory


def reconciliation(inventory, audit, raw, cleaned, dropped, tables, merge):
    blocks = Counter(row["status"] for row in audit)
    extraction = Counter(row["status"] for row in audit if row["stage"] == "extraction")
    snapshots = Counter((row["kind"], row["active"]) for row in inventory)
    source_counts = {}
    for source, records in raw.items():
        dispositions = Counter(row["disposition"] for row in dropped if row["source"] == source)
        source_counts[source] = (len(records), dispositions["rejected"], dispositions["deduplicated"], len(cleaned[source]))
    outcomes = tables["course_books"].match_status.value_counts()
    failures = [source for source, (parsed, rejected, duplicate, retained) in source_counts.items()
                if parsed != rejected + duplicate + retained]
    identities = {
        "Unique MIT audit IDs": len({row["record_id"] for row in audit}) == len(audit),
        "MIT classification": len(audit) == sum(blocks[label] for label in ("included", "excluded", "uncertain")),
        "MIT parsing": blocks["included"] == len(raw["mit"]),
        "Published citation rows": len(cleaned["mit"]) == len(tables["course_books"]) == int(outcomes.sum()),
        "Published catalog sources": sum(len(v) for k, v in cleaned.items() if k != "mit") == len(tables["book_sources"]),
        "Catalog grouping": tables["book_sources"].book_id.nunique() == len(tables["books"]),
        "Join cardinality": merge["left_before"] == merge["both"] + merge["left_only"] == len(tables["course_books"])
                           and merge["right_before"] == tables["course_books"].book_id.dropna().nunique() + merge["right_only"]
                           and merge["after"] == merge["both"] + merge["left_only"] + merge["right_only"],
        "Citation outcomes": merge["both"] == outcomes.get("resolved", 0)
                             and merge["left_only"] == outcomes.get("unresolved", 0) + outcomes.get("ambiguous", 0),
    }
    failures.extend(name for name, passed in identities.items() if not passed)
    lines = ["# Row-count reconciliation", "",
             "## Raw snapshots", "",
             "| Snapshot kind | Raw manifest files | Active files | Outside selection |",
             "|---|---:|---:|---:|"]
    for kind in sorted({row["kind"] for row in inventory}):
        active, inactive = snapshots[kind, True], snapshots[kind, False]
        lines.append(f"| {kind} | {active+inactive} | {active} | {inactive} |")
    active_count = sum(row["active"] for row in inventory)
    lines += [
        f"| **Total** | **{len(inventory)}** | **{active_count}** | **{len(inventory)-active_count}** |", "",
        "The [snapshot inventory](snapshot_inventory.csv) lists every file, its request URL, timestamp, SHA-256, "
        "acquisition-time count, disposition and any active response at the same URL. Request counts, "
        "author lookups, pages, search hits and catalog editions have different units. Active selection includes "
        "supporting snapshots and search responses that yield zero retained rows.", "",
    ]
    inactive_reasons = Counter(row["use"] for row in inventory if not row["active"])
    lines.extend(f"- {count} — {reason}." for reason, count in sorted(inactive_reasons.items()))
    same_url = sum(row["active_same_url"] != "[]" for row in inventory if not row["active"])
    selected_digests = {row["sha256"] for row in inventory if row["active"]}
    same_bytes = sum(row["sha256"] in selected_digests for row in inventory if not row["active"])
    lines += ["", f"Outside-selection comparisons found {same_url} files sharing an active request URL and "
              f"{same_bytes} files sharing an active snapshot digest.",
              "", "Files outside selection contribute zero direct rows and zero supporting references to the final tables. "
              "The crawler guidance still documents the acquisition policy. Raw files remain available for future review.",
              "", "## Extraction and parsing", "",
              f"MIT logged **{len(audit)}** extraction or classification decisions. "
              f"Extraction excluded **{extraction['excluded']}** navigation or empty blocks. "
              f"The citation classifier examined **{len(audit)-extraction['excluded']}** content candidates, "
              f"included **{blocks['included']}** for parsing, excluded **{blocks['excluded']-extraction['excluded']}** "
              f"and held **{blocks['uncertain']}** for evidence review. The "
              "[MIT block export](../data/rejected/mit_blocks.csv) records the source and reason for every excluded or held block.",
              "", "| Source | Parsed (raw decoded) | Cleaning rejected | Deduplicated by source ID | Cleaned retained |",
              "|---|---:|---:|---:|---:|"]
    for source, counts in source_counts.items():
        lines.append(f"| {source} | " + " | ".join(map(str, counts)) + " |")
    lines += ["", "Parsed = cleaned retained + cleaning rejected + duplicate source IDs. "
              "Cleaning rejects and duplicate source rows are exported separately from the MIT block decisions.", "",
              "## Matching and final tables", "",
              f"- {len(tables['book_sources'])} retained catalog rows group into {len(tables['books'])} editions. "
              "Grouping combines compatible descriptions and preserves each contributing record.",
              f"- {len(tables['course_books'])} cleaned citations publish as {outcomes.get('resolved', 0)} matched, "
              f"{outcomes.get('unresolved', 0)} unresolved and {outcomes.get('ambiguous', 0)} ambiguous. "
              "All statuses remain in the citation table.",
              f"- {merge['both']} matched citation rows link to {tables['course_books'].book_id.dropna().nunique()} distinct editions. "
              f"The outer join adds {merge['left_only']} citation-only rows and {merge['right_only']} catalog-only editions "
              f"for {merge['after']} joined rows.", "",
              "| Final table | Rows |", "|---|---:|"]
    lines.extend(f"| {name}.csv | {len(frame)} |" for name, frame in {**tables, "data_dictionary": data_dictionary(tables)}.items())
    return "\n".join(lines) + "\n", failures


OPTIONAL_POLICIES = {
    "edition": ("Leave blank when no single edition number is supported.", "An edition can be unspecified, unnumbered or listed as alternatives."),
    "edition_statement": ("Leave blank when the citation gives no edition wording.", "An edition statement must come from the citation."),
    "volume": ("Leave blank when an explicit volume is unavailable.", "A missing number can also describe a standalone book or a set."),
    "pages": ("Keep blank for missing or invalid counts.", "Zero, unknown counts and incomplete set pagination would bias comparisons."),
    "publication_date": ("Use the supported precision or leave blank.", "A partial source date does not establish a month or day."),
    "date_precision": ("Leave blank with the publication date.", "Precision describes an observed date."),
    "publication_year": ("Leave blank when no valid source date is known.", "The year follows the supported date, including approximate year."),
    "date_raw": ("Leave blank when the parser finds no citation date.", "Original citation text remains available for review."),
    "book_id": ("Leave blank for unresolved or ambiguous citations.", "A foreign key asserts a resolved edition identity."),
    "title": ("Leave blank if a retained citation has no extractable title.", "The original citation preserves the evidence."),
    "match_method": ("Leave blank when the citation has no resolved method.", "A proposed candidate does not establish a match."),
    "similarity": ("Leave blank for unresolved items or qualitative evidence reviews.", "A manual decision has no numeric title similarity score."),
    "units": ("Leave blank for fields without a measurement unit.", "Text, roles, identifiers and categories have no measurement unit."),
}
JSON_POLICIES = {
    "authors": ("Use an empty list without a parsed credit.", "Author names require evidence."),
    "chapter_authors": ("Use an empty list without chapter-level credits.", "Chapter and book roles have different scopes."),
    "editors": ("Use an empty list without explicit editorial credit.", "A contributor's role requires evidence."),
    "languages": ("Use an empty list without a documented language.", "A book title alone cannot establish the edition language."),
    "publishers": ("Use an empty list without an attributed publisher.", "The imprint requires source evidence."),
    "isbns": ("Use an empty list without a checksum-valid ISBN.", "An invalid or missing identifier cannot establish edition identity."),
    "isbn_original": ("Use an empty list without source ISBN text.", "Original strings are retained when supplied, including invalid values."),
    "subjects": ("Use an empty list without a documented subject.", "Subject assignments require source evidence."),
    "changes": ("Use an empty list when there was no recorded change.", "An empty audit list is a valid result."),
    "supporting_files": ("Use an empty list when the source has no auxiliary snapshots.", "The primary snapshot is required separately."),
    "candidate_book_ids": ("Use an empty list when no defensible candidate exists.", "Candidate keys must come from the match process."),
    "availability": ("Keep the provider maps, including empty provider structures.", "Access hints vary by provider, region and snapshot."),
    "availability_status": ("Use unknown for providers with insufficient access evidence.", "Missing provider access evidence is inconclusive."),
    "selected_from": ("Keep the field-source map and omit entries for absent optional fields.", "Field provenance is required for selected values."),
    "original_metadata": ("Keep the source metadata object, including unknown nested values.", "The source payload is required for defensible provenance."),
}
REQUIRED_JSON = {"availability", "availability_status", "selected_from", "original_metadata"}


def absent_value(column, value):
    if column in JSON_FIELDS and isinstance(value, str) and value.strip():
        value = json.loads(value)
        if column == "availability":
            return not any(value.values())
        if column == "availability_status":
            return all(state == "unknown" for state in value.values())
    return is_missing(value)


def missing_policy(tables, dictionary):
    lines = ["# Missing-value policy", "", "The profile uses the published schemas and counts blanks, nulls and "
             "empty JSON collections. Availability counts represent editions with no provider payload or with "
             "only unknown provider statuses. Nested attributes are preserved in their source structures. "
             "Percentages use each table's row count. The unresolved review has the course-books schema.", "",
             "Relationship tables omit unsupported contributors or subjects. An absent relationship does not "
             "produce a blank relationship row.", ""]
    key_metrics = {}
    for name, table in {**tables, "data_dictionary": dictionary,
                        "unresolved_titles": tables["course_books"].loc[
                            tables["course_books"].match_status.ne("resolved")]}.items():
        lines += [f"## {name}.csv", "", f"Rows: {len(table)}.", "",
                  "| Column | Type | Missing | Missing % | Requirement | Policy | Reason |",
                  "|---|---|---:|---:|---|---|---|"]
        for column in table:
            dataset = "course_books" if name == "unresolved_titles" else name
            dtype, rule = field_definition(dataset, column)
            if column in JSON_FIELDS:
                policy, reason = JSON_POLICIES[column]
                requirement = "Required container" if column in REQUIRED_JSON else "Optional values, required list"
            elif rule != "Required":
                policy, reason = OPTIONAL_POLICIES[column]
                requirement = "Optional"
            else:
                policy = "Require a value and report invalid records during validation."
                reason = FIELDS.get(column, f"Identifies the {column.replace('_', ' ')} in the schema.")
                requirement = "Required"
            count = sum(absent_value(column, value) for value in table[column])
            rate = f"{count / len(table):.1%}" if len(table) else "N/A"
            lines.append(f"| {column} | {dtype} | {count} | {rate} | {requirement} | {policy} | {reason} |")
            key_metrics[name, column] = f"{count} of {len(table)} ({rate})"
        lines.append("")
    return "\n".join(lines), key_metrics

def source_quality(raw, inventory):
    active = Counter(row["kind"] for row in inventory if row["active"])
    mit_missing = sum(not row["isbns"] for row in raw["mit"])
    ol_missing = sum(row["pages_raw"] is None for row in raw["openlibrary"])
    google_dates = Counter(len(row["date_raw"]) for row in raw["google"] if row["date_raw"])
    google_zero = sum(row["pages_raw"] == 0 for row in raw["google"])
    return "\n".join([
        "# Source quality evaluation", "",
        "The ratings apply to the saved corpus and its acquisition workflow. "
        "**High** means the source usually meets the criterion directly for its project role. "
        "**Moderate** means the source is usable with recurring interpretation, cleanup or access limitations. "
        "**Low** means the observations show insufficient usable evidence for that role. "
        "The ratings are qualitative and use no composite score.", "",
        "| Dimension | What was assessed |", "|---|---|",
        "| Reliability | Authority for the intended metadata and corroboration at the citation or edition level. |",
        "| Readability | Consistency of human-readable structure and extraction effort for automated use. |",
        "| Cleanliness | Missing, conflicting, inconsistent or invalid values requiring project processing. |",
        "| Longevity | Stability of identifiers, ability to verify prior evidence and practical dependence on a live service. |",
        "", "| Source | Reliability | Readability | Cleanliness | Longevity |", "|---|---|---|---|---|",
        f"| MIT OpenCourseWare | High for assigned material. {active['mit']} course pages supply primary citation evidence. "
        "Citation edition fields can still disagree with catalogs. | Moderate. Reading and syllabus pages are readable "
        "in a browser. Free text, embedded lists and tables need parsing. | Moderate. "
        f"{mit_missing} of {len(raw['mit'])} parsed rows have no valid ISBN. Chapters and papers occur alongside books. | "
        "Moderate. Course slugs identify offerings and cached HTML preserves evidence. Page paths and layouts can change. |",
        f"| Open Library | Moderate. {active['ol_edition']} selected edition snapshots and {active['author']} author snapshots "
        "provide stable edition and contributor references. Community catalog descriptions and impression dates can conflict. | "
        "High. JSON and edition identifiers support extraction, with extra joins for authors and work-level evidence. | "
        f"Moderate. {ol_missing} of {len(raw['openlibrary'])} decoded editions lack page counts after pagination extraction. "
        "The subject audit records catalog codes and spelling corrections. | Moderate. Referenced IDs and pinned snapshots "
        "permit verification. Continued access to the same API and records depends on the service. |",
        f"| Google Books | Moderate. {len(raw['google'])} decoded volumes add imprint and edition evidence. "
        "Responses may describe other editions or use author fields for editors. | High. Volume JSON exposes "
        "identifiers, publication dates and structured access metadata, with nested fields to unpack. | "
        f"Moderate. Saved date-string lengths and counts are {dict(sorted(google_dates.items()))}, and "
        f"{google_zero} volumes report zero pages. Categories and pagination can disagree with Open Library. | "
        "Moderate. Volume IDs and snapshots preserve references. Query ranking, quotas and geographic access can affect recollection. |",
        "", "Use MIT OCW for course assignment, citation wording and chapter scope. Use Open Library for edition IDs, "
        "responsibility statements and author references. Use Google Books for complementary publication, category and digital-view "
        "metadata. Review conflicting edition details against the cited evidence and use publisher or DOI records where available.",
        "", "See the [snapshot inventory](../reports/snapshot_inventory.csv), [source coverage](../reports/source_evaluation.md) "
        "and [conflict audit](../reports/metadata_conflicts.csv).", "",
    ])


def raw_evidence_report(inventory):
    special = [row for row in inventory if row["origin"] == "manual supporting evidence"]
    lines = ["# Raw data and supporting evidence audit", "",
             "The acquisition command writes immutable provider responses and a manifest. The processing command reads "
             "the saved selections. The supplemental snapshots below were saved separately for the handbook review. "
             "Their original URL, retrieval timestamp and SHA-256 are stored in the production manifest.", "",
             "| File | Origin | Python consumer | Retention rationale |", "|---|---|---|---|"]
    purposes = {
        "publisher": "Verifies volume, ISBN, dates and contents for the linked review.",
        "crossref": "Verifies chapter DOI, authors, pagination, print year and ISBN for the linked review.",
        "review_library": "Corroborates the edition and year where publisher date fields disagree.",
    }
    for row in special:
        use = row["use"].capitalize() + "."
        if row["kind"] == "publisher" and row["supports_citation_review"] and not row["direct_catalog_input"]:
            use += " Supports the Volume 1B identification or rules out Volume 1A as the cited parent."
        decisions = ", ".join(json.loads(row["decision_ids"]))
        lines.append(f"| [`{row['file']}`](../data/raw/{row['file']}) | "
                     f"[Original response]({row['source_url']}) | `publisher_evidence.py` | "
                     f"{purposes[row['kind']]} {use} {decisions} |")
    lines += ["", "The handbook matches reference these files through the [decision register](../data/manual_decisions.csv), "
              "[integration report](../reports/integration_report.md), [historical audit](../reports/final_audit_report.md) "
              "and handbook regression tests. The publisher records provide two catalog entries. The remaining supplemental "
              "files corroborate those records or verify a citation link to an existing Open Library edition.", "",
              "| Data layer | Location | Purpose |", "|---|---|---|",
              "| Automatically acquired raw | `data/raw/`, `data/sample/raw/` | Acquisition snapshots. Each corpus has its own manifest. |",
              "| Manually collected evidence | `data/raw/` | Manifest kinds `publisher`, `crossref` and `review_library`. |",
              "| Processed | `data/interim/`, `data/final/` | Cleaned source records and normalized publication tables. |",
              "| Rejected and held | `data/rejected/` | MIT exclusions and evidence holds, source-row clean rejects and source-ID duplicates. |",
              "", "The [reconciliation](../reports/row_count_reconciliation.md) explains inactive snapshots. "
              "The [complete inventory](../reports/snapshot_inventory.csv) gives each snapshot its own disposition.", ""]
    return "\n".join(lines)
