"""Command-line entry point for online collection and offline processing."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
import sys
import time

import pandas as pd
import yaml

from cleaning import clean, load_sources, write_cleaning
from discovery import Collector, Snapshots, setting_with_source
from integration import build_editions, catalog_scope, integrate
from isbn_utils import isbn13
from manual_decisions import DECISION_PATH, evidence_issues
from personal_twist import explore
from quality import HANDBOOK_REVIEWS, ISBN_REVIEW
from publishing import data_dictionary, figures, profile, publish, source_evaluation
from quality_reporting import (missing_policy, raw_evidence_report, reconciliation, snapshot_inventory,
                               source_quality, write_citation_audit)
from transformation import transform
from validation import validate, write_validation

ROOT = Path(__file__).resolve().parents[1]


def setup(config):
    required = {"raw", "interim", "rejected", "final", "reports", "log"}
    if not isinstance(config.get("paths"), dict):
        raise ValueError("Configure the paths mapping in config.yaml")
    missing = required - config["paths"].keys()
    if missing:
        raise ValueError("Missing configured paths: " + ", ".join(sorted(missing)))
    paths = {name: ROOT / value for name, value in config["paths"].items()}
    for name, path in paths.items():
        (path.parent if name == "log" else path).mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%S",
                        handlers=[logging.FileHandler(paths["log"], encoding="utf-8"), logging.StreamHandler()])
    return paths


def ingest(config, paths, selected, sample):
    raw = paths["raw"].parent / "sample" / "raw" if sample else paths["raw"]
    collector = Collector(config, Snapshots(raw), Snapshots(paths["raw"]) if sample else None)
    if collector.store.rows:
        collector.store.verify()
    citations = collector.mit(sample)
    logging.info("Collected %d citation blocks from %d courses", len(citations), len({r["course"] for r in citations}))
    if sample:
        log_path = raw.parent / "reading_items.json"
        log_path.write_text(json.dumps(citations, ensure_ascii=False, indent=2), encoding="utf-8")
        if len(citations) != sample:
            raise ValueError(f"Expected {sample} sample items; found {len(citations)}")
    if len(config["courses"]) not in range(10, 16) and not sample:
        raise ValueError("Configure 10 to 15 distinct course offerings")
    status_path = raw.parent / "collection_status.json"
    status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    scope = scope_id(config, citations)
    errors = []
    for source in ("openlibrary", "google"):
        if selected in ("all", source):
            logging.info("Collecting %s", source)
            collector.used_files.clear()
            failures = collector.collect(source, citations)
            errors.extend(failures)
            attempt = {"scope": scope, "complete": not failures, "files": sorted(collector.used_files),
                       "endpoints": {key: config[key] for key in ("mit", "openlibrary", "google")},
                       "mit_files": sorted({row["raw_file"] for row in citations})}
            if not failures or not status.get(source, {}).get("complete"):
                status[source] = attempt
            else:
                status[source]["latest_attempt"] = attempt
            scratch = status_path.with_suffix(".tmp")
            scratch.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
            scratch.replace(status_path)
    stats_path = raw.parent / "author_cache_stats.json"
    if selected in ("all", "openlibrary"):
        stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else []
        stats.append(collector.stats)
        stats_path.write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
        logging.info("Open Library author cache: %s", collector.stats)
    if errors:
        raise RuntimeError(f"{len(errors)} acquisition requests failed; successful snapshots were retained")


def scope_id(config, citations):
    scope = [[row["record_id"], row["title"], row["isbns"], row["raw_file"]] for row in citations]
    scope.sort()
    sources = [config.get(key) for key in ("openlibrary", "google", "google_pages", "google_page_size",
                                          "openlibrary_pages", "openlibrary_page_size", "openlibrary_editions_per_work")]
    return sha256(json.dumps([scope, sources], sort_keys=True).encode()).hexdigest()


def collection_failures(config, paths, citations, manifest):
    """Verify the recorded cache evidence independently of the current parser scope."""
    status_path = paths["raw"].parent / "collection_status.json"
    if not status_path.exists():
        if paths["raw"].resolve() == DECISION_PATH.parent.joinpath("raw").resolve():
            return [f"Missing saved API selection: {status_path}"]
        return []
    status = json.loads(status_path.read_text(encoding="utf-8"))
    scope = scope_id(config, citations)
    files = {row["file"] for row in manifest}
    failures = []
    for source in ("openlibrary", "google"):
        details = status.get(source, {})
        selected = details.get("files")
        endpoints = details.get("endpoints", {})
        if any(endpoints[key] != config.get(key) for key in ("mit", source) if key in endpoints):
            failures.append(f"{source}: saved acquisition endpoints differ from configuration")
        if not details.get("complete") or (selected is None and details.get("scope") != scope):
            failures.append(f"{source}: acquisition did not finish")
        elif selected is not None and (not selected or not set(selected) <= files):
            failures.append(f"{source}: acquisition selection is absent from the verified manifest")
    return failures


def cache_scope(config, paths, citations):
    status_path = paths["raw"].parent / "collection_status.json"
    status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    scope = scope_id(config, citations)
    return {source: "current acquisition scope" if status.get(source, {}).get("scope") == scope else
            "saved acquisition scope; see unresolved titles for current cache coverage"
            for source in ("openlibrary", "google")}


def integration_report(reports, citations, summary, tables, raw, cleaned, dropped, threshold, coverage):
    counts = Counter(row["match_status"] for row in citations)
    methods = Counter(row["match_method"] for row in citations if row["match_status"] == "resolved")
    lines = ["# Integration report", "",
             "Outer merge on book_id. Expected cardinality many-to-one. Pandas accepted many-to-one validation.",
             "", "| Metric | Observed |", "|---|---:|"]
    outcomes = {label: counts[label] for label in ("resolved", "ambiguous", "unresolved")}
    method_counts = {label: methods[label] for label in ("isbn13", "title", "fuzzy", "evidence_review")}
    for label, value in {**summary, **outcomes, **method_counts}.items():
        lines.append(f"| {label} | {value} |")
    lines += ["", "| Source | Raw | Cleaned | Rejected | Deduplicated |",
              "|---|---:|---:|---:|---:|"]
    for name, records in raw.items():
        dispositions = Counter(row["disposition"] for row in dropped if row["source"] == name)
        lines.append(f"| {name} | {len(records)} | {len(cleaned[name])} | "
                     f"{dispositions['rejected']} | {dispositions['deduplicated']} |")
    lines += ["", "## Published table sizes", ""]
    lines.extend(f"- {name} has {len(frame)} rows." for name, frame in tables.items())
    lines += ["", "## Catalog relevance", "",
              "The full catalog outer join includes search-only records to reconcile source coverage. "
              "The book metadata figures use reading-list matches and plausible catalog candidates."]
    lines.extend(f"- {scope}: {count}" for scope, count in
                 tables["books"].catalog_scope.value_counts().sort_index().items())
    lines += ["", "## Reviewed shared ISBNs", "",
              "| ISBN | Published groups | Evidence and disposition |", "|---|---:|---|"]
    isbn_lists = tables["books"].isbns.map(json.loads)
    lines.extend(f"| {isbn} | {sum(isbn in values for values in isbn_lists)} | {reason} |"
                 for isbn, reason in ISBN_REVIEW.items())
    rate = f"{counts['resolved'] / len(citations):.1%}" if citations else "unavailable"
    lines += ["", f"Resolution rate is {rate}. Matching accuracy requires independent edition labels.",
              f"The fuzzy title threshold is {threshold:.2f}. Candidates within 0.03 of the leading fuzzy score remain ambiguous.",
              "", "## Cache scope", "", *[f"- {source} — {scope}" for source, scope in coverage.items()],
              "", "Historical grouping reviews and current split decisions are recorded in edition_audit.csv."]
    lines += ["", "### Source evidence for each reviewed ISBN", ""]
    for isbn in ISBN_REVIEW:
        lines += [f"**{isbn}**", ""]
        for row in tables["book_sources"].itertuples():
            meta = json.loads(row.original_metadata)
            if not any(isbn13(value) == isbn for value in meta["isbn_original"]):
                continue
            title = " — ".join(filter(None, (meta["title"], meta["subtitle"])))
            identifier = f"{row.source}/{row.record_id}"
            lines.append(f"- {identifier} → {row.book_id}. {title}; "
                         f"credit {', '.join(meta['authors']) or 'unknown'}; "
                         f"date {meta['date_raw'] or 'unknown'}; "
                         f"edition {meta['edition_raw'] or meta['edition'] or 'unknown'}; "
                         f"pagination {meta['pagination'] or meta['pages_raw'] or 'unknown'}; "
                         f"publisher {', '.join(meta['publishers']) or 'unknown'}; "
                         f"ISBNs {', '.join(meta['isbn_original'])}. Snapshot `{row.raw_file}`.")
        lines.append("")
    lines += ["", "## Credit and subject reconciliation", ""]
    source_credits = sum(len(row["authors"]) for source, rows in cleaned.items() if source != "mit" for row in rows)
    source_subjects = sum(len(row["subjects"]) for source, rows in cleaned.items() if source != "mit" for row in rows)
    lines.extend([
        f"- {source_credits} cleaned source credit occurrences support {len(tables['book_authors'])} distinct edition credits.",
        f"- {source_subjects} cleaned source subject occurrences support {len(tables['book_subjects'])} edition relationships "
        "after excluding catalog fields and consolidating equivalent labels. The cleaning changelog records those operations.",
        "- Author references, original names, explicit responsibility statements and source subject values remain in book_sources.csv.",
        "- Numbered edition in course_books.csv is citation-stated. The original wording remains in edition_statement. "
        "The books.csv number is supported by catalog metadata.",
        "",
    ])
    for method in ("isbn13", "title", "fuzzy"):
        example = next((r for r in citations if r["match_status"] == "resolved" and r["match_method"] == method), None)
        if example:
            lines.append(f'- {method} example: {example["record_id"]} linked to {example["book_id"]} '
                         f'with score {example["similarity"]}.')
    lines += ["", "## Match review", ""]
    fuzzy = [row for row in citations if row["match_method"] == "fuzzy"]
    lines.append(f"{len(fuzzy)} citations used the fuzzy decision rule at the configured threshold.")
    book_sources = tables["book_sources"]
    for citation in citations:
        if citation["match_status"] != "ambiguous" and citation["match_method"] not in {"fuzzy", "evidence_review"}:
            continue
        lines += ["", f'- {citation["record_id"]} — {citation["title"]} '
                  f'({citation["match_status"]}, {citation["match_method"]}).']
        if citation["match_method"] == "evidence_review":
            lines.append(f'  - Approved edition `{citation["book_id"]}`. {citation["match_reason"]}')
            if evidence := citation.get("handbook_evidence"):
                lines.append("  - Verified evidence snapshots " + ", ".join(f"`{name}`" for name in evidence["files"]) + ".")
        for row in book_sources.loc[book_sources.book_id.isin(citation["candidate_book_ids"])].itertuples():
            meta = json.loads(row.original_metadata)
            lines.append(f'  - {row.source} {row.record_id}: {meta["title"]}; '
                         f'publication date {meta["date_raw"] or "unknown"}; '
                         f'published identifiers {", ".join(meta["isbn_original"]) or "unknown"}.')
    (reports / "integration_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    links = tables["course_books"]
    links.loc[links.match_status.ne("resolved")].to_csv(reports / "unresolved_titles.csv", index=False, encoding="utf-8-sig")
    reviews = [{"citation_id": row["record_id"], "title": row["title"], "raw_file": row["raw_file"], **item}
               for row in citations for item in row["candidate_review"]]
    columns = ["citation_id", "title", "raw_file", "book_id", "record_id", "method", "score", "status", "reason"]
    frame = pd.DataFrame(reviews, columns=columns)
    frame.to_csv(reports / "match_candidates.csv", index=False, encoding="utf-8-sig")
    frame.loc[frame.method.eq("fuzzy")].to_csv(reports / "fuzzy_matches.csv", index=False, encoding="utf-8-sig")


def update_readme(tables, raw, dropped, chart_notes):
    path = ROOT / "README.md"

    if not path.exists():
        return

    text = path.read_text(encoding="utf-8")

    count_lines = [
        "| Source | Raw decoded rows | Rejected | Deduplicated | Final retained rows |",
        "|---|---:|---:|---:|---:|"
    ]

    total_raw = 0
    total_rejected = 0
    total_deduplicated = 0
    total_final = 0

    for source, rows in raw.items():
        raw_count = len(rows)

        rejected = sum(
            r["source"] == source
            and r["disposition"] == "rejected"
            for r in dropped
        )

        deduplicated = sum(
            r["source"] == source
            and r["disposition"] == "deduplicated"
            for r in dropped
        )

        final_count = raw_count - rejected - deduplicated

        count_lines.append(
            f"| {source} | {raw_count} | "
            f"{rejected} | {deduplicated} | {final_count} |"
        )

        total_raw += raw_count
        total_rejected += rejected
        total_deduplicated += deduplicated
        total_final += final_count

    count_lines.append(
        f"| **Total** | **{total_raw}** | "
        f"**{total_rejected}** | "
        f"**{total_deduplicated}** | **{total_final}** |"
    )

    count_lines.extend([
        "",
        "Final retained rows = raw decoded rows - rejected rows "
        "- deduplicated rows.",
        "",
        "These counts describe retained source records before "
        "edition-level integration, not unique published books.",
        "",
        f"MIT course offerings: {len({r['course'] for r in raw['mit']})}.",
        "",
        "Citation outcomes: " + ", ".join(
            f"{count} {status}"
            for status, count in
            tables["course_books"]
            .match_status.value_counts()
            .sort_index()
            .items()
        ) + ".",
        ""
    ])

    published_tables = {
        **tables,
        "data_dictionary": data_dictionary(tables)
    }

    count_lines.extend(
        f"- `{name}.csv` has {len(frame)} rows."
        for name, frame in published_tables.items()
    )

    sections = {
        "counts": count_lines,
        "figures": [
            f"- [{title}](reports/figures/{slug}.png)"
            for slug, title, _ in chart_notes
        ]
    }

    for label, lines in sections.items():
        start = f"<!-- {label}:start -->"
        end = f"<!-- {label}:end -->"

        before, found, tail = text.partition(start)

        if found and end in tail:
            text = (
                before
                + start
                + "\n"
                + "\n".join(lines)
                + "\n"
                + end
                + tail.split(end, 1)[1]
            )

    path.write_text(text, encoding="utf-8")


def process(config, paths, stage):
    if stage not in {"all", "publishing"}:
        return process_stage(config, paths, stage)
    marker = paths["final"].parent / "publication_status.json"

    def status(state):
        scratch = marker.with_suffix(".tmp")
        scratch.write_text(json.dumps({"status": state, "updated_at_utc": datetime.now(timezone.utc).isoformat()})
                           + "\n", encoding="utf-8")
        scratch.replace(marker)

    status("running")
    try:
        process_stage(config, paths, stage)
    except BaseException:
        status("failed")
        raise
    status("published")


def process_stage(config, paths, stage):
    # The explorer reads the published baseline through its own command.
    config = {**config, "personal_twist": {"enabled": False}}
    if not isinstance(config.get("fuzzy_threshold"), (float, int)) or not 0 < config["fuzzy_threshold"] <= 1:
        raise ValueError("fuzzy_threshold must be above 0 and at most 1")
    logging.info("Verifying and decoding raw snapshots")
    store = Snapshots(paths["raw"])
    status_path = paths["raw"].parent / "collection_status.json"
    status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    selection = {source: set(details["files"]) for source, details in status.items() if "files" in details}
    if store.root.resolve() == DECISION_PATH.parent.joinpath("raw").resolve() and set(selection) != {"openlibrary", "google"}:
        raise ValueError(f"Missing saved Open Library or Google Books selection in {status_path}")
    citation_audit = []
    raw = load_sources(store, config, selection, citation_audit)
    inventory = snapshot_inventory(store.rows, raw, selection)
    source_evaluation(paths["reports"], raw, store.rows, selection)
    write_citation_audit(paths, citation_audit)
    pd.DataFrame(inventory).to_csv(paths["reports"] / "snapshot_inventory.csv", index=False,
                                    encoding="utf-8-sig")
    if stage == "discovery":
        return
    logging.info("Cleaning source records and normalizing dates")
    cleaned, dropped, changes = clean(raw)
    if stage == "cleaning":
        write_cleaning(paths, raw, cleaned, dropped, changes)
        profile(paths["reports"], raw, cleaned)
        return
    logging.info("Integrating citation and catalog records")
    audits = {"edition_audit": []}
    editions = build_editions(cleaned, changes, audits["edition_audit"])
    citations, merge = integrate(cleaned["mit"], editions, config["fuzzy_threshold"])
    scope = catalog_scope(citations, editions, config["fuzzy_threshold"])
    tables = transform(citations, editions, config["personal_twist"], changes, scope, audits)
    audit_columns = {
        "edition_audit": "source record_id raw_file group_key natural_key isbns volume edition decision rationale",
        "contributor_audit": "book_id source record_id raw_file name source_role reviewed_role evidence disposition",
        "subject_audit": "book_id source record_id raw_file original label decision",
        "metadata_conflicts": "book_id field selected selected_from observations status rationale",
        "twist_retained_evidence": "record_id course citation raw_file match_status candidate_book_ids match_reason",
    }
    if stage != "validation":
        for name, columns in audit_columns.items():
            pd.DataFrame(audits.get(name, []), columns=columns.split()).to_csv(
                paths["reports"] / f"{name}.csv", index=False, encoding="utf-8-sig")
    if stage in {"all", "publishing"}:
        write_cleaning(paths, raw, cleaned, dropped, changes)
    if stage != "validation":
        integration_report(paths["reports"], citations, merge, tables, raw, cleaned, dropped,
                           config["fuzzy_threshold"], cache_scope(config, paths, raw["mit"]))
    if stage == "integration":
        return
    if stage == "transformation":
        figures(paths["reports"], tables, raw, cleaned, merge)
        return
    logging.info("Validating outputs")
    checks = validate(tables, raw, cleaned, dropped, merge, config, store)
    checks.append(("Acquisition completion", "raw", collection_failures(config, paths, raw["mit"], store.rows),
                   "Recorded acquisition selections are complete and present in the verified cache."))
    accounting, discrepancies = reconciliation(inventory, citation_audit, raw, cleaned, dropped, tables, merge)
    checks.append(("Stage reconciliation", "pipeline", discrepancies,
                   "Snapshot, extraction, cleaning, integration and publication units reconcile."))
    if store.root.resolve() == DECISION_PATH.parent.joinpath("raw").resolve():
        checks.append(("Manual decision references", "raw", evidence_issues(store.rows),
                       "Approved decision evidence files appear in the verified production manifest."))
        checks.append(("Handbook review evidence", "mit", [
            row["record_id"] for row in raw["mit"]
            if row["record_id"] in HANDBOOK_REVIEWS and row["raw_file"] == HANDBOOK_REVIEWS[row["record_id"]]["raw_file"]
            and "handbook_evidence" not in row
        ], "Applicable approved handbook decisions have corroborating raw evidence."))
    write_validation(paths["reports"] / "validation_report.md", checks)
    failures = [name for name, _, rows, _ in checks if rows]
    if failures:
        raise ValueError("Validation failed: " + ", ".join(failures))
    if stage == "validation":
        return
    chart_notes = figures(paths["reports"], tables, raw, cleaned, merge)
    docs = paths.get("docs", paths["reports"].parent / "docs")
    docs.mkdir(parents=True, exist_ok=True)
    policy, missing = missing_policy(tables, data_dictionary(tables))
    (docs / "missing_value_policy.md").write_text(policy, encoding="utf-8")
    (docs / "source_quality_evaluation.md").write_text(source_quality(raw, inventory), encoding="utf-8")
    (docs / "raw_evidence_audit.md").write_text(raw_evidence_report(inventory), encoding="utf-8")
    (paths["reports"] / "row_count_reconciliation.md").write_text(accounting, encoding="utf-8")
    scopes = tables["books"].catalog_scope.value_counts()
    outcomes = tables["course_books"].match_status.value_counts()
    cleaning_rules = Counter(field for _, field, _, _, _ in changes)
    headline_fields = ("publication_date", "pages", "isbns")
    overview = [
        "", "## Dataset overview", "",
        f"The dataset links {len(tables['course_books'])} reading-list items from "
        f"{len({row['course'] for row in raw['mit']})} MIT courses to a catalog of {len(tables['books'])} editions. "
        f"{outcomes.get('resolved', 0)} citations resolved to {scopes.get('reading_list_match', 0)} distinct editions. "
        f"{outcomes.get('unresolved', 0)} remain unresolved and {outcomes.get('ambiguous', 0)} remain ambiguous.",
        "", "## Raw inputs", "",
        f"The manifest verifies {len(inventory)} saved production snapshots. "
        f"{sum(row['active'] for row in inventory)} participate in the current acquisition or processing scope. "
        "The [reconciliation](row_count_reconciliation.md) distinguishes snapshots from parsed records and join rows. "
        "The [source evaluation](../docs/source_quality_evaluation.md) compares the three primary providers.",
        "", "## Missing values", "",
        *[f"- Books with missing {field.replace('_', ' ')}: {missing['books', field]}." for field in headline_fields],
        "- Unknown scalars stay blank. Unsupported names and subjects yield no relationship rows. "
        "The [column policy](../docs/missing_value_policy.md) covers all publication and unresolved-review fields.",
        "", "## Duplicates and cleaning", "",
        f"Cleaning removed {sum(row['disposition'] == 'deduplicated' for row in dropped)} repeated source IDs and "
        f"rejected {sum(row['disposition'] == 'rejected' for row in dropped)} unusable source rows. "
        f"Edition grouping reconciled {len(tables['book_sources'])} retained catalog descriptions into "
        f"{len(tables['books'])} edition groups. Subject relationships use canonical labels with original "
        "values in source provenance. The [edition audit](edition_audit.csv) documents group keys and compatibility splits.",
        "", "Cleaning applies ISBN checksum validation, display and matching text normalization, date precision parsing, "
        "positive page-count validation and evidence-backed credit, edition and subject rules. "
        "The most frequently logged fields were " +
        (", ".join(f"{field} ({count} operations)" for field, count in cleaning_rules.most_common(4)) or "none") +
        ". [Cleaning changelog](cleaning_changelog.csv)",
        "", "## Validation", "",
        f"All {len(checks)} checks passed. They cover schema, types, date and ISBN rules, unique keys, "
        "foreign keys, edition evidence, coverage and count reconciliation. [Validation report](validation_report.md)",
        "", "## Findings and limitations", "",
        f"The catalog also contains {scopes.get('catalog_candidate', 0)} plausible candidates and "
        f"{scopes.get('search_only', 0)} search-only editions. "
        "Provider metadata varies by edition and access region. Search limits and source omissions leave "
        "some citations unresolved. The citation, contributor, subject and conflict audits preserve the supporting evidence.",
    ]
    profile(paths["reports"], raw, cleaned, overview=overview, chart_notes=chart_notes)
    publish(paths, tables)
    update_readme(tables, raw, dropped, chart_notes)
    logging.info("Published %d books and %d citation rows", len(tables["books"]), len(tables["course_books"]))


def main():
    import os
    os.chdir(ROOT)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=["run", "ingest", "verify", "probe", "explore"], default="run")
    parser.add_argument("--stage", default="all",
                        choices=["all", "discovery", "cleaning", "integration", "transformation", "validation", "publishing"])
    parser.add_argument("--source", default="all", choices=["all", "mit", "openlibrary", "google"])
    parser.add_argument("--sample", type=int, choices=[10])
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    args = parser.parse_args()
    try:
        try:
            config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            location = getattr(error, "problem_mark", None)
            where = f" at line {location.line + 1}, column {location.column + 1}" if location else ""
            raise ValueError(f"Invalid YAML configuration{where}: {args.config}") from None
        if not isinstance(config, dict):
            raise ValueError(f"Configuration must be a YAML mapping: {args.config}")
        if args.command == "explore":
            books, citations = explore(ROOT, config)
            print(f"Published Personal Twist with {books} books and {citations} linked citations")
            return 0
        if args.command in {"run", "ingest"} and not isinstance(config.get("courses"), dict):
            raise ValueError("Configure a mapping of MIT course slugs to reading-page paths")
        paths = setup(config)
        if args.command == "verify":
            store = Snapshots(paths["raw"])
            store.verify()
            logging.info("Verified %d snapshot hashes", len(store.rows))
        elif args.command == "probe":
            config["retries"] = 0
            collector = Collector(config, Snapshots(paths["raw"]))
            failures = []
            endpoints = {"mit": config["mit"] + "/robots.txt",
                         "openlibrary": config["openlibrary"] + "/search.json?q=isbn%3A9780130811325&limit=1",
                         "google": config["google"] + "?q=isbn%3A9780130811325&maxResults=1"}
            for source, url in endpoints.items():
                if args.source in ("all", source):
                    if source == "google":
                        _, credential_source = setting_with_source("GOOGLE_BOOKS_API_KEY")
                        logging.info("Google Books credential source: %s", credential_source)
                    try:
                        collector.download(url, source)
                    except RuntimeError as error:
                        failures.append(str(error))
                    else:
                        logging.info("%s probe succeeded", source)
            if failures:
                raise RuntimeError("; ".join(failures))
        elif args.command == "ingest":
            ingest(config, paths, args.source, args.sample)
        else:
            process(config, paths, args.stage)
    except KeyboardInterrupt:
        logging.error("Interrupted")
        return 130
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        logging.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
