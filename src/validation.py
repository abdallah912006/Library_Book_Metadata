"""Validate source coverage, semantics, relationships, and accounting."""
import json
from datetime import date
from itertools import combinations

import pandas as pd
from integration import contradictions, review_catalog_matches, review_reference_matches
from isbn_utils import isbn13
from manual_decisions import values
from text_processing import normalize, parse_date
from publisher_evidence import handbook_book_id, handbook_catalog_match
from quality import CITATION_REVIEWS, HANDBOOK_REVIEWS, ISBN_REVIEW, subject_label
from transformation import filter_books, validate_twist


REQUIRED = {
    "books": set("book_id title isbns pages edition volume publication_date publication_year date_precision "
                 "languages publishers selected_from availability availability_status catalog_scope".split()),
    "course_books": set("record_id course course_title citation source source_url raw_file title authors chapter_authors "
                        "editors edition edition_statement volume citation_kind date_raw isbn_original isbns "
                        "title_normalized publication_date date_precision publication_year pages languages subjects "
                        "changes book_id match_status match_method similarity candidate_book_ids match_reason".split()),
    "book_authors": {"book_id", "author", "credit_role"},
    "book_subjects": {"book_id", "subject"},
    "book_sources": set("book_id source record_id source_url raw_file supporting_files changes original_metadata".split()),
}
JSON_COLUMNS = {
    "books": {"isbns": list, "languages": list, "publishers": list, "selected_from": dict,
              "availability": dict, "availability_status": dict},
    "course_books": dict.fromkeys("authors chapter_authors editors isbn_original isbns languages subjects "
                                  "changes candidate_book_ids".split(), list),
    "book_sources": {"supporting_files": list, "changes": list, "original_metadata": dict},
}


def missing(value):
    return (pd.api.types.is_scalar(value) and bool(pd.isna(value))) or isinstance(value, str) and not value.strip()


def wrong_json(value, kind):
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return True
    return not isinstance(decoded, kind) or kind is list and any(not isinstance(v, str) for v in decoded)


def validate(tables, raw, clean, dropped, merge, config, store):
    checks = []

    def check(name, dataset, failures, description):
        checks.append((name, dataset, list(failures), description))

    for name, required in REQUIRED.items():
        table = tables.get(name)
        failures = ["missing table"] if not isinstance(table, pd.DataFrame) else [
            *sorted(required - set(table.columns)), *table.columns[table.columns.duplicated()].tolist()]
        check("Required schema", name, failures, "Required published columns are present and uniquely named.")
    if any(failures for _, _, failures, _ in checks):
        return checks
    for name, required in REQUIRED.items():
        table = tables[name]
        non_text = {"edition", "pages", "publication_year", "similarity"}
        malformed = [f"{column} row {index}" for column in sorted(required - non_text)
                     for index, value in table[column].items()
                     if not isinstance(value, str) and not missing(value)]
        check("Text field types", name, malformed, "Text fields contain strings or documented missing values.")
    for name, fields in JSON_COLUMNS.items():
        for column, kind in fields.items():
            table = tables[name]
            bad = table[column].map(lambda value: wrong_json(value, kind))
            check("JSON field shape", name, [f"{column} row {index}" for index in table.index[bad]],
                  "JSON columns contain the documented collection type.")
    try:
        validate_twist(config.get("personal_twist"))
    except ValueError as error:
        check("Personal Twist configuration", "config", [str(error)], "Filter values are structurally valid.")
    if any(failures for _, _, failures, _ in checks):
        return checks
    books, links = tables["books"], tables["course_books"]
    ids = set(books.book_id.dropna())
    check("Numeric types", "books and course_books",
          [f"{name}.{column}" for name in ("books", "course_books")
           for column in ("edition", "pages", "publication_year")
           if str(tables[name][column].dtype) != "Int64"],
          "Edition, page count and year use nullable integer types.")
    if checks[-1][2]:
        return checks
    found = {r["course"] for r in raw["mit"]}
    missing_courses = set(config["courses"]) - found
    check("MIT coverage", "mit", sorted(missing_courses) + ([] if 10 <= len(found) <= 15 else [len(found)]),
          "All configured courses have citations and course count is between 10 and 15.")
    check("API coverage", "raw", [s for s in ("openlibrary", "google") if not raw[s]],
          "Each mandatory API contributes edition or volume records.")
    check("ISBN checksums", "books and course_books",
          [r[0] for t, key in [(books, "book_id"), (links, "record_id")]
           for r in t[[key, "isbns"]].itertuples(index=False, name=None)
           if any(isbn13(i) != i for i in json.loads(r[1]))],
          "Every retained canonical ISBN is valid.")
    check("Publication years", "books", books.loc[books.publication_year.gt(date.today().year), "book_id"],
          "Publication year does not exceed the execution year.")
    for name, table, key in (("books", books, "book_id"), ("course_books", links, "record_id")):
        bad_precision, bad_year = [], []
        for row in table.itertuples():
            identifier = getattr(row, key)
            value = None if missing(row.publication_date) else row.publication_date
            precision = None if missing(row.date_precision) else row.date_precision
            year = None if missing(row.publication_year) else row.publication_year
            canonical, parsed_precision, parsed_year = parse_date(value)
            valid_precision = "year" if precision == "approximate_year" else precision
            if (value, valid_precision) != (canonical, parsed_precision):
                bad_precision.append(identifier)
            if year != parsed_year:
                bad_year.append(identifier)
        check("Date precision", name, bad_precision, "Stored precision agrees with the canonical calendar representation.")
        check("Publication date and year consistency", name, bad_year, "Date and year carry the same bibliographic year.")
        check("Positive edition number", name, table.loc[table.edition.le(0), key],
              "Numbered editions are positive when known.")
    known_chapter_years = values("chapter_year_check")
    bad_citation_years = []
    for row in links.loc[links.record_id.isin(known_chapter_years)].itertuples():
        year = known_chapter_years[row.record_id]
        observed = (row.date_raw, row.publication_date, row.date_precision, row.publication_year)
        if any(missing(value) for value in observed) or observed != (str(year), str(year), "year", year):
            bad_citation_years.append(row.record_id)
    check("Known MIT chapter citation years", "course_books", bad_citation_years,
          "The stored citation dates preserve the explicit author-year headers on the three reviewed MIT readings.")
    check("Citation resolution", "course_books",
          [r.record_id for r in links.itertuples() if r.match_status not in {"resolved", "unresolved", "ambiguous"}
           or (not missing(r.book_id)) != (r.match_status == "resolved")], "Every citation is resolved or explicitly flagged.")
    check("Primary keys", "books and course_books",
          [*books.loc[books.book_id.duplicated(False), "book_id"],
           *links.loc[links.record_id.duplicated(False), "record_id"]], "Book and reading identifiers are unique.")
    for name, keys in (("books", ["book_id"]), ("course_books", ["record_id"]),
                       ("book_authors", ["book_id", "author"]), ("book_subjects", ["book_id", "subject"]),
                       ("book_sources", ["source", "record_id", "book_id"])):
        table = tables[name]
        check("Non-null keys", name, [i for i, row in zip(table.index, table[keys].itertuples(index=False, name=None))
                                     if any(missing(value) for value in row)], "Every required key value is populated.")
    for name in ("course_books", "book_authors", "book_subjects", "book_sources"):
        table = tables[name]
        check("Book foreign keys", name, set(table.book_id.dropna()) - ids, "All non-null references locate a book.")
    for name, label in (("book_authors", "author"), ("book_subjects", "subject")):
        table = tables[name]
        check("Relationship uniqueness", name, table.loc[table.duplicated(["book_id", label]), "book_id"],
              "Each book-label pair occurs once.")
    check("Positive page count", "books", books.loc[books.pages.le(0), "book_id"], "Known page counts are positive.")
    check("Required titles", "books", [r.book_id for r in books.itertuples()
                                      if missing(r.title) or not isinstance(r.title, str) or not normalize(r.title)],
          "Each edition has a non-empty matching title.")
    check("Normalized citation titles", "course_books",
          [r.record_id for r in links.itertuples() if missing(r.title_normalized) or
           not isinstance(r.title_normalized, str) or not normalize(r.title_normalized)],
          "Each included citation has a non-empty matching title.")
    check("Allowed author roles", "book_authors",
          tables["book_authors"].loc[~tables["book_authors"].credit_role.isin({"author", "editor"}), "book_id"],
          "Published relationship roles are author or editor.")
    check("Citation candidate consistency", "course_books",
          [r.record_id for r in links.itertuples() if not valid_candidates(
              r, ids, config["fuzzy_threshold"], filtered=config["personal_twist"]["enabled"])],
          "Status, candidate IDs, score, method and resolved foreign key describe the same outcome.")
    check("Edition provenance", "books", ids - set(tables["book_sources"].book_id),
          "Every book edition has a source record.")
    isbn_counts = {}
    for row in books.itertuples():
        for code in json.loads(row.isbns):
            isbn_counts[code] = isbn_counts.get(code, 0) + 1
    check("Shared ISBN review", "books",
          sorted(code for code, count in isbn_counts.items() if count > 1 and code not in ISBN_REVIEW),
          "Each ISBN assigned to multiple edition groups has a recorded evidence review.")
    subjects = tables["book_subjects"]
    check("Subject label integrity", "book_subjects",
          [row.subject for row in subjects.itertuples() if missing(row.subject) or not subject_label(row.subject)[0]],
          "Published subjects exclude classification codes and metadata tags.")
    check("Normalized subject uniqueness", "book_subjects",
          subjects.loc[subjects.assign(label=subjects.subject.map(
              lambda v: "" if missing(v) else subject_label(v)[0].casefold()))
                       .duplicated(["book_id", "label"]), "book_id"],
          "Equivalent normalized subjects occur once per edition.")
    check("Course title integrity", "course_books",
          [r.record_id for r in links.itertuples()
           if not r.course_title or r.course_title.strip().casefold() in {"readings", "syllabus", "readings and assignments"}],
          "Each retained row has an OCW course title instead of its page heading.")
    check("Source record preservation", "book_sources",
          [] if config["personal_twist"]["enabled"] else sorted(
              {(r["source"], r["record_id"]) for name, rows in clean.items() if name != "mit" for r in rows}
              .symmetric_difference(zip(tables["book_sources"].source, tables["book_sources"].record_id))),
          "Every cleaned source record belongs to a published catalog group.")
    source_table = tables["book_sources"]
    check("Source record uniqueness", "book_sources",
          source_table.loc[source_table.duplicated(["source", "record_id"], keep=False), "record_id"],
          "A source record can contribute to only one published edition.")
    source_map = {(r["source"], r["record_id"]): r for name, rows in clean.items() if name != "mit" for r in rows}
    clean_links = {row["record_id"]: row for row in clean["mit"]}
    groups = {}
    mismatched_source = []
    for row in source_table.itertuples():
        source_row = source_map.get((row.source, row.record_id))
        if source_row is None or source_row["raw_file"] != row.raw_file:
            mismatched_source.append(row.record_id)
        else:
            groups.setdefault(row.book_id, []).append(source_row)
    check("Source row identity", "book_sources", mismatched_source, "Published source keys and files agree with interim rows.")
    check("Edition grouping compatibility", "books",
          [book_id for book_id, rows in groups.items() if any(
              contradictions(a, b, isbn=True, grouping=True) for a, b in combinations(rows, 2))],
          "Integrated editions preserve distinct volumes, incompatible titles, authors and numbered editions.")
    published = {r.book_id: r for r in books.itertuples()}
    check("Edition ISBN provenance", "books", [r.book_id for r in books.itertuples() if set(json.loads(r.isbns)) !=
          {isbn for row in groups.get(r.book_id, []) for isbn in row["isbns"]}],
          "Published ISBNs equal the verified identifiers from the edition's source rows.")
    published_links = {r.record_id: r for r in links.itertuples()}
    check("ISBN match consistency", "course_books", [
        r.record_id for r in published_links.values() if str(r.match_status) == "resolved"
        and str(r.match_method) in {"isbn13", "evidence_review"} and not
        isbn_evidence_matches(r, published.get(r.book_id), clean_links, published_links, groups.get(r.book_id, []))],
        "ISBN evidence comes from the citation, its reviewed same-course reference, or corroborating catalogs.")
    check("Matched bibliographic compatibility", "course_books", [
        r.record_id for r in links.itertuples() if str(r.match_status) == "resolved" and (
            r.record_id not in clean_links or not compatible_link(r, clean_links[r.record_id], groups.get(r.book_id, [])))],
        "Resolved links have compatible catalog evidence and no edition or volume contradiction.")
    check("Published edition fields", "books", [
        r.book_id for r in books.itertuples() if any(
            not missing(getattr(r, field)) and getattr(r, field) not in
            {source.get(field) for source in groups.get(r.book_id, [])} for field in ("edition", "volume"))],
        "Edition and volume values are supported by the linked catalog records.")
    check("Merge cardinality", "integration",
          [] if merge["left_before"] == merge["both"] + merge["left_only"] and
          merge["after"] == merge["left_before"] + merge["right_only"] and merge["right_unique_book_keys"]
          else [merge], "Many reading entries may reference one edition; no left-side row multiplication.")
    check("Source reconciliation", "raw, interim and rejected",
          [s for s in raw if len(raw[s]) != len(clean[s]) + sum(r["source"] == s for r in dropped)],
          "Raw source rows equal cleaned rows plus recorded drops.")
    check("Rejected reasons", "rejected", [r["record_id"] for r in dropped if not r["reject_reason"]],
          "Every dropped row records a reason.")
    files = {row["file"] for row in store.rows}
    supporting = {f for value in tables["book_sources"].supporting_files for f in json.loads(value)}
    check("Snapshot references", "book_sources and course_books",
          sorted((set(links.raw_file) | set(tables["book_sources"].raw_file) | supporting) - files),
          "Every published raw filename occurs in the verified manifest.")
    if not config["personal_twist"]["enabled"]:
        check("Citation completeness", "course_books",
              sorted({r["record_id"] for r in clean["mit"]}.symmetric_difference(links.record_id)),
              "All retained MIT citation IDs appear in the course-book output.")
    else:
        twist = config["personal_twist"]
        check("Personal Twist books", "books", books.loc[~filter_books(books, subjects, links, twist), "book_id"],
              "Every edition satisfies all configured filters.")
        department = twist.get("department")
        check("Personal Twist citation scope", "course_books",
              [row.record_id for row in links.itertuples() if department and not row.course.startswith(department + "-")],
              "Course evidence respects the requested department.")
    return checks


def valid_candidates(row, ids, threshold, filtered=False):
    candidates = json.loads(row.candidate_book_ids)
    if str(row.match_method) == "evidence_review":
        if handbook := HANDBOOK_REVIEWS.get(row.record_id):
            approved = handbook_book_id(handbook)
            return (str(row.match_status) == "resolved" and str(row.raw_file) == handbook["raw_file"]
                    and str(row.book_id) == approved and approved in ids
                    and candidates == sorted(set(handbook["original_candidates"]) | {approved})
                    and (filtered or set(candidates) <= ids)
                    and missing(row.similarity) and str(row.match_reason) == handbook["reason"])
        review = CITATION_REVIEWS.get(row.record_id)
        return (review is not None and str(row.match_status) == "resolved" and str(row.raw_file) == review["raw_file"]
                and str(row.book_id) == review["book_id"] and row.book_id in ids
                and sorted(candidates) == sorted(review["candidate_files"])
                and (filtered or set(candidates) <= ids)
                and missing(row.similarity) and str(row.match_reason) == review["reason"])
    if len(set(candidates)) != len(candidates) or not set(candidates) <= ids or missing(row.match_reason):
        return False
    if row.match_status == "unresolved":
        return not candidates and missing(row.match_method) and missing(row.similarity)
    if missing(row.similarity) or not isinstance(row.similarity, (int, float)):
        return False
    score = row.similarity
    method = row.match_method
    valid_score = method in {"isbn13", "title"} and score == 1 or method == "fuzzy" and threshold <= score < 1
    return valid_score and (candidates == [row.book_id] if row.match_status == "resolved" else len(candidates) >= 2)


def isbn_evidence_matches(row, book, clean_links, published_links, records):
    original = clean_links.get(row.record_id)
    cited = set(json.loads(row.isbns))
    if book is None or original is None or cited != set(original["isbns"]):
        return False
    book_isbns = set(json.loads(book.isbns))
    if row.match_method == "evidence_review" and (handbook := HANDBOOK_REVIEWS.get(row.record_id)):
        evidence = original.get("handbook_evidence")
        expected = {handbook["conflicting_isbn"]} if "conflicting_isbn" in handbook else set()
        return (evidence is not None and cited == expected and handbook["isbn"] in book_isbns
                and json.loads(row.isbn_original) == original["isbn_original"]
                and ("original_year" not in handbook or row.date_raw == handbook["original_year"])
                and json.loads(row.chapter_authors) == evidence["chapter_authors"]
                and any(handbook_catalog_match(handbook, record) for record in records))
    review = CITATION_REVIEWS.get(row.record_id, {}) if row.match_method == "evidence_review" else {}
    if reference_id := review.get("reference_id"):
        reference = published_links.get(reference_id)
        evidence = clean_links.get(reference_id)
        if reference is None or evidence is None or set(json.loads(reference.isbns)) != set(evidence["isbns"]):
            return False
        return review["reference_isbn"] in book_isbns and review_reference_matches(
            review, original, {**evidence, "book_id": reference.book_id,
                               "match_status": reference.match_status, "match_method": reference.match_method})
    if catalog_isbn := review.get("catalog_isbn"):
        return catalog_isbn in book_isbns and review_catalog_matches(review, records)
    return bool(cited & book_isbns)


def compatible_link(row, original, records):
    citation = {**original, "edition": None if missing(row.edition) else row.edition,
                "volume": None if missing(row.volume) else row.volume}
    if row.match_method == "evidence_review" and (handbook := HANDBOOK_REVIEWS.get(row.record_id)):
        if "conflicting_isbn" in handbook:
            # The edition-level review explicitly accounts for the verified sibling ISBN.
            citation["isbns"] = []
        return any(handbook_catalog_match(handbook, record) and
                   not contradictions(citation, record) for record in records)
    isbn = row.match_method == "isbn13" or (
        row.match_method == "evidence_review" and
        CITATION_REVIEWS.get(row.record_id, {}).get("original_method", "isbn13") == "isbn13")
    if any(reason in {"conflicting edition numbers", "conflicting volume numbers", "volume and set describe different units"}
           for record in records for reason in contradictions(citation, record, isbn=isbn)):
        return False
    return any(not contradictions(citation, record, isbn=isbn) and (
        not isbn or set(citation["isbns"]).intersection(record["isbns"])) for record in records)


def write_validation(path, checks):
    lines = ["# Validation report", "", "| Check | Dataset | Status | Failing rows | Description | Examples |",
             "|---|---|---|---:|---|---|"]
    for name, dataset, failures, description in checks:
        examples = str(failures[:5]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {name} | {dataset} | {'FAIL' if failures else 'PASS'} | {len(failures)} | {description} | {examples} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
