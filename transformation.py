"""Select edition metadata and create independent tidy relationships."""
import json
from collections import Counter, defaultdict
import re

import pandas as pd
from manual_decisions import reasons, values, with_reason
from quality import DATE_REVIEW, DATE_SELECTION, compatible_name, normalized_credit, same_author, subject_label
from text_processing import chapter_only_year, parse_date

CATALOG_NAMES = values("catalog_name")
CITATION_CREDITS = with_reason("citation_credit")
CREDIT_RECOVERY = values("credit_recovery")
OPEN_DATE_NOTES = reasons("date_conflict_note")
PAGE_REVIEWS = with_reason("page_review")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def book_relationships(book_id, records, changes, cited_editors=(), recovered=(), audit=None, subject_audit=None):
    groups, subjects = [], {}
    credits = []
    recovered = recovered or {}
    record_ids = {row["record_id"] for row in records}
    explicit = [credit for row in records for credit in row.get("credit_evidence", [])
                if credit["evidence"] in {"edition responsibility", "edition contributions"}
                and credit["role"] != "uncertain"]
    excluded = [credit for row in records for credit in row.get("credit_evidence", [])
                if credit["role"] not in {"author", "editor"} and not any(
                    compatible_name(credit["name"], evidence["name"]) and evidence["role"] in {"author", "editor"}
                    for evidence in explicit)]
    declared_roles = {credit["role"] for credit in explicit if credit["role"] in {"author", "editor"}}
    for row in records:
        row["subjects_normalized"] = []
        source_credits = row.get("credit_evidence", [
            dict(name=name, role=row.get("credit_role", "author"), evidence="catalog author field")
            for name in row["authors"]])
        for credit in [*source_credits, *recovered.get(row["record_id"], ())]:
            original = credit["name"]
            name = normalized_credit(original)
            review = CATALOG_NAMES.get((row["record_id"], name))
            if review and set(review["peers"]) <= record_ids:
                name = review["name"]
            if name != original:
                changes.append(("book authors", "author", "normalize or resolve reviewed credited name", original, name))
                if "authors" not in row["changes"]:
                    row["changes"].append("authors")
            role = credit["role"]
            matching_roles = {c["role"] for c in explicit if compatible_name(c["name"], name)}
            if len(matching_roles) == 1:
                role = next(iter(matching_roles))
            elif matching_roles:
                role = "uncertain"
            elif any(compatible_name(c["name"], name) for c in excluded) or (
                    declared_roles == {"editor"} and role == "author"):
                role = "uncertain"
            if role == "author" and any(compatible_name(name, editor) for editor in cited_editors):
                role = "editor"
            if audit is not None:
                audit.append(dict(book_id=book_id, source=row.get("source", ""), record_id=row["record_id"],
                                  raw_file=row.get("raw_file", ""), name=name, source_role=credit["role"],
                                  reviewed_role=role, evidence=credit["evidence"],
                                  disposition="publishable" if role in {"author", "editor"} else "provenance only"))
            if role in {"author", "editor"}:
                credits.append((name, role, row))
            if role != credit["role"] or credit in recovered.get(row["record_id"], ()):
                changes.append(("book authors", "credit_role", "apply explicit responsibility or corroborating evidence",
                                (row["record_id"], original, credit["role"]), (book_id, role, credit["evidence"])))
                if "credit_role" not in row["changes"]:
                    row["changes"].append("credit_role")
        for original in row["subjects"]:
            value, rule = subject_label(original)
            if value != original or rule == "flag possible truncation":
                changes.append(("book subjects", "subject", rule, original, value))
                if "subjects" not in row["changes"]:
                    row["changes"].append("subjects")
            if subject_audit is not None:
                subject_audit.append(dict(book_id=book_id, source=row.get("source", ""), record_id=row["record_id"],
                                          raw_file=row.get("raw_file", ""), original=original, label=value,
                                          decision=rule))
            if value:
                subjects.setdefault(value.casefold(), []).append((value, row))
                row["subjects_normalized"].append(value)
    for credit in sorted(credits, key=lambda item: (-len(item[0]), item[0].casefold())):
        name = credit[0]
        exact = [group for group in groups if name.casefold() in {entry[0].casefold() for entry in group}]
        matching = exact or [group for group in groups if all(same_author(name, entry[0]) for entry in group)]
        if len(matching) == 1:
            matching[0].append(credit)
        else:
            groups.append([credit])
    author_rows = []
    for group in groups:
        name = max((entry[0] for entry in group), key=lambda x: (len(x), sum(ord(c) > 127 for c in x)))
        role = "editor" if any(entry[1] == "editor" for entry in group) else "author"
        author_rows.append((book_id, name, role))
        for duplicate in group[1:]:
            changes.append(("book authors", "author", "consolidate repeated edition credit",
                            (book_id, duplicate[0]), (book_id, name)))
        distinct = {entry[0] for entry in group}
        for alias in sorted(distinct - {name}):
            changes.append(("book authors", "author", "merge supported same-edition author variant", alias, name))
            for label, _, row in group:
                if label == alias and "authors" not in row["changes"]:
                    row["changes"].append("authors")
    subject_rows = []
    for group in subjects.values():
        label = min((entry[0] for entry in group), key=lambda value: (value.isupper(), value))
        subject_rows.append((book_id, label))
        for alias in [entry[0] for entry in group if entry[0] != label] + [label] * (
            sum(entry[0] == label for entry in group) - 1
        ):
            changes.append(("book subjects", "subject", "consolidate equivalent edition label",
                            (book_id, alias), (book_id, label)))
    return author_rows, subject_rows


def flatten(editions, changes, scope, editor_evidence, recovered=None, audits=None, citation_dates=None):
    books, authors, subjects, provenance = [], [], [], []
    audits = audits if audits is not None else {}
    for book_id, candidates in sorted(editions.items()):
        ordered = sorted(candidates, key=lambda r: (r["source"] != "openlibrary", r["record_id"]))
        author_rows, subject_rows = book_relationships(
            book_id, ordered, changes, editor_evidence.get(book_id, ()), (recovered or {}).get(book_id, {}),
            audits.setdefault("contributor_audit", []), audits.setdefault("subject_audit", []))
        authors.extend(author_rows)
        subjects.extend(subject_rows)
        fields = {}
        selected = {}
        for field in ("title", "edition", "pages", "volume"):
            row = next((r for r in ordered if r[field] is not None and r[field] != ""), None)
            fields[field] = row[field] if row else None
            if row:
                selected[field] = f'{row["source"]}:{row["record_id"]}'
        precision = {"approximate_year": 0, "year": 1, "month": 2, "day": 3}
        codes = sorted({code for row in ordered for code in row["isbns"]})
        date_rule = next((DATE_SELECTION[code] for code in codes if code in DATE_SELECTION), None)
        date_rationale = "Use an edition date and prefer greater precision when dates agree."
        date_candidates = [r for r in ordered if r["publication_date"]]
        if date_candidates:
            date_record = date_candidates[0]
            more_precise = [r for r in date_candidates if r["publication_date"].startswith(date_record["publication_date"])]
            date_record = max(more_precise, key=lambda r: precision[r["date_precision"]])
            if date_rule:
                reviewed = next((r for r in date_candidates if r["record_id"] == date_rule[0]), None)
                if reviewed:
                    date_record, date_rationale = reviewed, date_rule[1]
        else:
            date_record = {}
        for field in ("publication_date", "date_precision", "publication_year"):
            fields[field] = date_record.get(field)
        if date_record:
            selected["publication_date"] = f'{date_record["source"]}:{date_record["record_id"]}'
        for field in ("title", "edition", "pages", "volume", "publication_date"):
            observed = {f'{row["source"]}:{row["record_id"]}': row.get(field)
                        for row in ordered if row.get(field) not in (None, "")}
            if field == "publication_date":
                observed.update((citation_dates or {}).get(book_id, {}))
                for row in ordered:
                    for name, value in row.get("source_details", {}).get("date_observations", {}).items():
                        observed[f'{row["record_id"]} {name}'] = parse_date(value)[0]
            if len(set(observed.values())) <= 1 and not (field == "publication_date" and set(codes) & DATE_REVIEW.keys()):
                continue
            rationale = "Retain the selected edition field and preserve alternative source values for review."
            state = "open"
            if field == "publication_date":
                rationale = next((DATE_REVIEW[code] for code in codes if code in DATE_REVIEW), date_rationale)
                if set(codes) & DATE_REVIEW.keys() or all(
                        value.startswith(min(observed.values(), key=len)) for value in observed.values()):
                    state = "reviewed"
                if note := next((OPEN_DATE_NOTES[code] for code in codes if code in OPEN_DATE_NOTES), None):
                    rationale, state = note, "open"
            elif field == "pages":
                page_rule = next((PAGE_REVIEWS[code] for code in codes if code in PAGE_REVIEWS), None)
                if page_rule:
                    rule, reason = page_rule
                    if not rule["use_date_record"]:
                        rationale, state = reason, "reviewed"
                    elif date_rule and date_record.get("record_id") == date_rule[0] and date_record["pages"]:
                        fields[field] = date_record["pages"]
                        selected[field] = selected["publication_date"]
                        rationale, state = reason, "reviewed"
            audits.setdefault("metadata_conflicts", []).append(dict(
                book_id=book_id, field=field, selected=fields[field], selected_from=selected.get(field),
                observations=encode(observed), status=state, rationale=rationale))
        for field in ("languages", "publishers", "isbns"):
            fields[field] = encode(sorted({value for r in ordered for value in r[field]}))
        status, access = {}, {}
        for row in ordered:
            identifier = f'{row["source"]}:{row["record_id"]}'
            access[identifier] = row["availability"]
            info = row["availability"]
            if row["source"] == "google":
                view = info.get("accessInfo", {}).get("viewability")
                status[identifier] = {"ALL_PAGES": "available", "PARTIAL": "available",
                                      "NO_PAGES": "unavailable"}.get(view, "unknown")
            else:
                status[identifier] = "available" if any(
                    item.get("is_readable") or item.get("is_borrowable") or
                    item.get("ebook_access") in {"public", "borrowable"} for item in info
                ) else "unavailable" if any(
                    (item.get("is_readable") is False and item.get("is_borrowable") is False)
                    or item.get("ebook_access") == "no_ebook" for item in info
                ) else "unknown"
            provenance.append((book_id, row["source"], row["record_id"], row["source_url"],
                               row["raw_file"], encode(row["supporting_files"]), encode(row["changes"]),
                               encode({key: row.get(key) for key in ("title", "subtitle", "authors", "date_raw",
                                       "pages_raw", "isbn_original", "publishers", "edition",
                                       "subjects", "languages", "availability", "author_ids", "source_author_names",
                                       "responsibility", "credit_role", "work_author_names", "contributions",
                                       "pagination", "pages_reported", "edition_raw", "subjects_original",
                                       "authors_original", "resolved_author_refs", "credit_evidence", "volume",
                                       "original_publication_year", "cleaning_details")} |
                                      ({"publisher_evidence": row["source_details"]} if "source_details" in row else {}))))
        books.append({"book_id": book_id, **fields, "selected_from": encode(selected),
                      "availability": encode(access), "availability_status": encode(status),
                      "catalog_scope": scope.get(book_id, "catalog_candidate")})
    labels = defaultdict(Counter)
    for _, name in subjects:
        labels[name.casefold()][name] += 1
    display = {key: min(options, key=lambda label: (label.isupper(), -options[label], label))
               for key, options in labels.items()}
    consistent_subjects = []
    for book_id, old in subjects:
        name = display[old.casefold()]
        consistent_subjects.append((book_id, name))
        if old != name:
            changes.append(("book subjects", "subject", "use consistent capitalization across editions", old, name))
    return {
        "books": pd.DataFrame(books, columns=["book_id", "title", "edition", "pages", "publication_date",
                                             "date_precision", "publication_year", "volume", "languages", "publishers",
                                             "isbns", "selected_from", "availability", "availability_status",
                                             "catalog_scope"]),
        "book_authors": pd.DataFrame(authors, columns=["book_id", "author", "credit_role"]),
        "book_subjects": pd.DataFrame(consistent_subjects, columns=["book_id", "subject"]),
        "book_sources": pd.DataFrame(provenance, columns=["book_id", "source", "record_id", "source_url",
                                                          "raw_file", "supporting_files", "changes", "original_metadata"]),
    }


def review_citation_credits(citations, editions, changes):
    editor_evidence = defaultdict(set)
    # The ISBN and the credited name must both agree with the reviewed catalog.
    for citation in citations:
        if citation["match_method"] != "isbn13" or not citation["book_id"]:
            continue
        records = editions[citation["book_id"]]
        names = {normalized_credit(name) for row in records for name in row["authors"]}
        for (isbn, field, original), (corrected, reason) in CITATION_CREDITS.items():
            if isbn in citation["isbns"] and original in citation[field] and corrected in names:
                citation[field] = [corrected if name == original else name for name in citation[field]]
                changes.append(("mit", field, f"{reason} ISBN {isbn}",
                                original, corrected))
                if field not in citation["changes"]:
                    citation["changes"].append(field)
        editor_evidence[citation["book_id"]].update(citation["editors"])
    return editor_evidence


def validate_twist(twist):
    if not isinstance(twist, dict) or type(twist.get("enabled")) is not bool:
        raise ValueError("personal_twist.enabled must be a boolean")
    fields = {"enabled", "department", "language", "subject", "year_from", "year_to"}
    if set(twist) - fields:
        raise ValueError("Unknown Personal Twist filter")
    for name, pattern in {"department": r"[0-9]+[A-Za-z]*", "language": r"[a-z]{2,3}",
                          "subject": r"\S(?:.*\S)?"}.items():
        value = twist.get(name)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
            raise ValueError(f"Invalid Personal Twist {name}")
    if twist.get("subject") and not subject_label(twist["subject"])[0]:
        raise ValueError("Invalid Personal Twist subject")
    lower, upper = twist.get("year_from"), twist.get("year_to")
    if any(type(year) is not int or not 1 <= year <= 9999 for year in (lower, upper) if year is not None):
        raise ValueError("Personal Twist years must be positive integers from 1 to 9999")
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("Personal Twist year_from must not exceed year_to")


def filter_books(books, subjects, links, twist):
    mask = pd.Series(True, index=books.index, dtype=bool)
    if twist.get("language"):
        mask &= books.languages.map(lambda value: twist["language"] in json.loads(value)).astype(bool)
    if twist.get("subject"):
        label = subject_label(twist["subject"])[0].casefold()
        allowed = subjects.loc[subjects.subject.str.casefold().eq(label), "book_id"]
        mask &= books.book_id.isin(allowed)
    for field, compare in [("year_from", "ge"), ("year_to", "le")]:
        if twist.get(field) is not None:
            mask &= getattr(books.publication_year, compare)(twist[field]).fillna(False)
    if twist.get("department"):
        mask &= books.book_id.isin(links.book_id)
    return mask


def transform(citations, editions, twist, changes, scope, audits=None):
    validate_twist(twist)
    editor_evidence = review_citation_credits(citations, editions, changes)
    catalog = {row["record_id"]: row for records in editions.values() for row in records}
    recovered = defaultdict(dict)
    cited_dates = defaultdict(dict)
    for row in citations:
        book_id = row.get("book_id")
        if book_id and row.get("publication_date") and not chapter_only_year(row.get("citation", "")):
            cited_dates[book_id][f'mit:{row["record_id"]}'] = row["publication_date"]
        if not book_id or row["match_method"] != "title":
            continue
        for record in editions[book_id]:
            target = record["record_id"]
            review = CREDIT_RECOVERY.get(target)
            if not review or row["record_id"] != review["citation"]:
                continue
            name = review["name"]
            related = catalog.get(review["record"], {})
            if name in related.get("authors", []) and any(compatible_name(name, credit) for credit in row["authors"]):
                recovered[book_id][target] = [
                    dict(name=name, role="author", evidence=f'MIT {row["record_id"]} and Google {review["record"]}')
                ]
    tables = flatten(editions, changes, scope, editor_evidence, recovered, audits, cited_dates)
    links = []
    for row in citations:
        links.append({key: encode(value) if isinstance(value, list) else value for key, value in row.items()})
    columns = ["record_id", "course", "course_title", "citation", "source", "source_url", "raw_file",
               "title", "authors", "chapter_authors", "editors", "edition", "edition_statement", "volume", "citation_kind",
               "date_raw", "isbn_original", "isbns", "title_normalized",
               "publication_date", "date_precision", "publication_year", "pages", "languages", "subjects",
               "changes", "book_id", "match_status", "match_method", "similarity", "candidate_book_ids", "match_reason"]
    tables["course_books"] = pd.DataFrame(links, columns=columns)
    resolved = set(tables["course_books"].loc[tables["course_books"].match_status.eq("resolved"), "book_id"])
    tables["books"].loc[tables["books"].book_id.isin(resolved), "catalog_scope"] = "reading_list_match"
    if twist["enabled"]:
        books = tables["books"]
        links = tables["course_books"]
        if twist.get("department"):
            links = links.loc[links["course"].str.startswith(twist["department"] + "-")]
        mask = filter_books(books, tables["book_subjects"], links, twist)
        allowed = books.loc[mask, "book_id"]
        removed = links["match_status"].eq("resolved") & ~links["book_id"].isin(allowed)
        published_links = links.loc[~removed].copy()
        if audits is not None:
            audits["twist_retained_evidence"] = links.loc[links.match_status.ne("resolved")].to_dict("records")
        # Ambiguous evidence remains in the review report. Published candidate IDs
        # stay referentially valid in the filtered catalog.
        for index, row in published_links.loc[published_links.match_status.eq("ambiguous")].iterrows():
            candidates = [key for key in json.loads(row.candidate_book_ids) if key in set(allowed)]
            published_links.at[index, "candidate_book_ids"] = encode(candidates)
            if len(candidates) < 2:
                published_links.loc[index, ["match_status", "match_method", "similarity", "candidate_book_ids", "match_reason"]] = (
                    "unresolved", "", None, "[]", "pre-filter ambiguity retained in the match review")
        tables["course_books"] = published_links
        for name in ("books", "book_authors", "book_subjects", "book_sources"):
            tables[name] = tables[name].loc[tables[name]["book_id"].isin(allowed)].copy()
    for name in ("books", "course_books"):
        table = tables[name]
        for field in ("edition", "pages", "publication_year"):
            table[field] = table[field].astype("Int64")
    return tables
