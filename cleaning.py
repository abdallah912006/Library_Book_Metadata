"""Decode source-specific fields and audit cleaning decisions."""
from collections import defaultdict
import json
import logging
import re

import pandas as pd

from isbn_utils import isbn13
from publisher_evidence import handbook_evidence
from quality import GOOGLE_CREDIT_REVIEW, GOOGLE_PERSON_REVIEW, compatible_name, responsibility_credits
from text_processing import edition, edition_match, normalize, parse_date, readings, volume_number


def openlibrary_records(store, selection=None):
    authors, works, editions = {}, {}, []
    for row in store.rows:
        if selection is not None and row["file"] not in selection:
            continue
        kind, _, note = row["notes"].partition(":")
        if kind not in {"author", "ol_search", "ol_edition"}:
            continue
        payload = json.loads(store.read(row))
        if kind == "author":
            authors[payload.get("key", "")] = (payload.get("name"), row["file"])
        elif kind == "ol_search":
            for work in payload.get("docs", []):
                for item in work.get("editions", {}).get("docs", []):
                    works.setdefault(item.get("key"), []).append((work, row["file"]))
        else:
            editions.append((row, payload))
    for row, book in editions:
        key = book.get("key", "")
        matches = works.get(key, [])
        work_files = [file for _, file in matches]
        subjects = list(book.get("subjects", []))
        for work, _ in matches:
            subjects.extend(work.get("subject", []))
        author_keys = [a.get("key") or a.get("author", {}).get("key") for a in book.get("authors", [])]
        author_data = [authors[k] for k in author_keys if k in authors]
        # Search availability describes a work or selected lending identifier.
        # Preserve it with that scope rather than imputing exact-edition access.
        availability = [
            {"work_key": work.get("key"), "ebook_access": work.get("ebook_access"),
             **(work.get("availability") or {})}
            for work, _ in matches if work.get("availability") or work.get("ebook_access")
        ]
        responsibility = book.get("by_statement") or ""
        referenced = [name for name, _ in author_data if name]
        contributions = book.get("contributions", [])
        work_credits = sorted({name for work, _ in matches for name in work.get("author_name", [])})
        explicit = responsibility_credits(responsibility, contributions)
        role_evidence = [c for c in explicit if c["role"] != "uncertain"]
        credits = [c for c in role_evidence if c["role"] in {"author", "editor"}]
        for name in referenced:
            if not any(compatible_name(name, credit["name"]) for credit in role_evidence):
                credits.append(dict(name=name, role="uncertain" if role_evidence else "author",
                                    evidence="edition author reference"))
        if not role_evidence and not referenced and len({work.get("key") for work, _ in matches}) == 1:
            credits.extend(dict(name=name, role="author", evidence="linked work author") for name in work_credits
                           if not contributions)
        credited = [c["name"] for c in credits if c["role"] in {"author", "editor"}]
        credit_evidence = [*credits, *[c for c in explicit if c not in credits]]
        pagination = book.get("pagination") or ""
        pages = book.get("number_of_pages")
        if pages is None and (match := re.fullmatch(r"(?:[ivxlcdm]+,\s*)?(\d+)\s*p\.?\s*:?", pagination, re.I)):
            pages = int(match[1])
        yield dict(record_id=key, source="openlibrary", title=book.get("title", ""),
                   subtitle=book.get("subtitle"), pagination=pagination, responsibility=responsibility,
                   credit_evidence=credit_evidence, contributions=contributions, work_author_names=work_credits,
                   edition_raw=book.get("edition_name"), pages_reported=book.get("number_of_pages"),
                   source_author_names=[name for name, _ in author_data if name],
                   source_url=row["source_url"], raw_file=row["file"],
                   supporting_files=sorted(set(work_files + [f for _, f in author_data])),
                   author_ids=author_keys, authors=credited,
                   resolved_author_refs={key: authors[key][0] for key in author_keys if key in authors},
                   isbn_original=book.get("isbn_10", []) + book.get("isbn_13", []),
                   date_raw=book.get("publish_date"), pages_raw=pages,
                   publishers=book.get("publishers", []), subjects=subjects,
                   languages=[lang["key"].rsplit("/", 1)[-1] for lang in book.get("languages", [])],
                   availability=availability, edition=edition(book.get("edition_name") or book.get("title")),
                   volume=volume_number(" ".join(filter(None, (book.get("title"), book.get("subtitle"))))))


def google_records(store, selection=None):
    for row in store.rows:
        if selection is not None and row["file"] not in selection:
            continue
        if not row["notes"].startswith("google:"):
            continue
        for item in json.loads(store.read(row)).get("items", []):
            book = item.get("volumeInfo", {})
            description = book.get("description") or ""
            stated_edition = next((match[0] for match in
                                    (edition_match(text) for text in re.split(r"(?i)\b(?:this|the)\s+", description)[1:])
                                    if match and match.start() == 0), None)
            title = book.get("title") or ""
            subtitle = book.get("subtitle") or ""
            original_year = re.search(r"\boriginally published in (\d{4})\b", description, re.I)
            names = book.get("authors", [])
            role, evidence = GOOGLE_CREDIT_REVIEW.get(item.get("id"), ("author", "catalog author field"))
            credits = []
            for name in names:
                source_role, source_evidence = GOOGLE_PERSON_REVIEW.get((item.get("id"), name), (role, evidence))
                credits.append(dict(name=name, role=source_role, evidence=source_evidence))
            yield dict(record_id=item.get("id"), source="google", title=book.get("title", ""),
                       subtitle=book.get("subtitle", ""),
                       edition_raw=stated_edition, description=description,
                       source_url=row["source_url"], raw_file=row["file"], supporting_files=[],
                       isbn_original=[i["identifier"] for i in book.get("industryIdentifiers", [])
                                      if i.get("type") in ("ISBN_10", "ISBN_13") and "identifier" in i],
                       authors=names, date_raw=book.get("publishedDate"),
                       credit_evidence=credits,
                       pages_raw=book.get("pageCount"), publishers=[book["publisher"]] if book.get("publisher") else [],
                       subjects=book.get("categories", []), languages=[book["language"]] if book.get("language") else [],
                       availability={k: item[k] for k in ("accessInfo", "saleInfo") if k in item},
                       edition=edition(title) or edition(stated_edition),
                       volume=volume_number(f"{title} {subtitle}"),
                       original_publication_year=int(original_year[1]) if original_year else None)


def load_sources(store, config, selection=None, citation_audit=None):
    store.verify()
    citations = []
    seen_courses = set()
    for row in store.rows:
        if row["notes"].startswith("mit:"):
            slug = row["notes"].split(":", 1)[1].split(";", 1)[0]
            if slug not in config["courses"] or slug in seen_courses:
                continue
            if base := config.get("mit"):
                expected = f'{base.rstrip("/")}/courses/{slug}/pages/{config["courses"][slug]}/'
                if row["source_url"] != expected:
                    continue
            citations.extend(readings(store.read(row), slug, row["source_url"], row["file"], citation_audit))
            seen_courses.add(slug)
    missing_courses = set(config["courses"]) - seen_courses
    if missing_courses:
        raise ValueError("Missing cached MIT reading pages: " + ", ".join(sorted(missing_courses)))
    selection = selection or {}
    sources = dict(mit=citations, openlibrary=list(openlibrary_records(store, selection.get("openlibrary"))),
                   google=list(google_records(store, selection.get("google"))))
    additions = handbook_evidence(store, citations, sources["openlibrary"] + sources["google"])
    if additions:
        sources["publisher"] = additions
    return sources


LANGUAGES = dict(eng="en", fre="fr", fra="fr", ger="de", deu="de", spa="es",
                 ita="it", ara="ar", rus="ru", chi="zh", zho="zh", jpn="ja")


def clean(sources):
    cleaned, dropped, changes = {}, [], []
    for source, records in sources.items():
        seen = set()
        cleaned[source] = []
        for original in records:
            first_change = len(changes)
            row = original.copy()
            row["changes"] = []
            identifier = (source, row["record_id"])
            reason = None
            if not row["record_id"]:
                reason = "missing source identifier"
            elif source != "mit" and not normalize(row["title"]):
                reason = "missing metadata title"
            elif identifier in seen:
                reason = "duplicate source identifier"
            if reason:
                dropped.append({**row, "reject_reason": reason,
                                "disposition": "deduplicated" if reason.startswith("duplicate") else "rejected"})
                changes.append((source, "record_id", reason, row["record_id"], None))
                continue
            seen.add(identifier)
            if source == "mit":
                parsed_roles = {key: row[key] for key in ("authors", "chapter_authors", "editors")}
                if row.get("citation_author_text") and any(parsed_roles.values()):
                    changes.append((source, "authors", "parse citation credits by role", row["citation_author_text"],
                                    parsed_roles))
                    row["changes"].append("authors")
                if row.get("course_page_heading") != row.get("course_title"):
                    changes.append((source, "course_title", "use OCW course title metadata",
                                    row.get("course_page_heading"), row.get("course_title")))
                    row["changes"].append("course_title")
                if row.get("edition_statement") and not row["edition"]:
                    changes.append((source, "edition", "retain alternatives without choosing a numbered edition",
                                    row["edition_statement"], None))
                    row["changes"].append("edition")
            else:
                row["subjects_original"] = row["subjects"]
                row["authors_original"] = row["authors"]
            if source == "openlibrary" and row["authors"] != row.get("source_author_names"):
                changes.append((source, "authors", "recover credits from edition statement, contributions or linked work",
                                row.get("source_author_names"), row["authors"]))
                row["changes"].append("authors")
            if row.get("pagination") and row.get("pages_reported") != row.get("pages_raw"):
                changes.append((source, "pages", "parse explicit page count in pagination",
                                row.get("pagination"), row.get("pages_raw")))
                row["changes"].append("pages")
            date, precision, year = parse_date(row.get("date_raw"))
            if row.get("date_raw") and not date:
                logging.warning("Unrecognized or future publication date for %s %s: %r",
                                source, row["record_id"], row["date_raw"])
            page = row.get("pages_raw")
            valid_page = int(page) if str(page).isascii() and str(page).isdigit() and int(page) > 0 else None
            values = {
                "title_normalized": normalize(" ".join(filter(None, (row["title"], row.get("subtitle"))))),
                "isbns": sorted({code for value in row["isbn_original"] if (code := isbn13(value))}),
                "authors": sorted({" ".join(a.split()) for a in row["authors"] if normalize(a)}, key=str.casefold),
                "publication_date": date, "date_precision": precision,
                "publication_year": year, "pages": valid_page,
                "languages": sorted({LANGUAGES.get(l.lower(), l.lower()) for l in row.get("languages", [])}),
                "subjects": sorted({s for s in row.get("subjects", []) if normalize(s)}),
            }
            originals = dict(title_normalized="title", isbns="isbn_original",
                             publication_date="date_raw", pages="pages_raw")
            for column, value in values.items():
                before = row.get(originals.get(column, column))
                if before != value and (before or value):
                    changes.append((source, column, "standardize " + column, before, value))
                    row["changes"].append(column)
            row.update(values)
            row["cleaning_details"] = [dict(field=field, rule=rule, before=before, after=after)
                                       for _, field, rule, before, after in changes[first_change:]]
            cleaned[source].append(row)
    return cleaned, dropped, changes


def write_cleaning(paths, sources, cleaned, dropped, changes):
    for source, rows in cleaned.items():
        pd.DataFrame(rows, columns=list(rows[0]) if rows else ["record_id", "source"]).to_csv(
            paths["interim"] / f"{source}.csv", index=False, encoding="utf-8-sig")
    columns = list(dict.fromkeys(["record_id", "source", "reject_reason", "disposition"] +
                                 [key for row in dropped for key in row]))
    pd.DataFrame(dropped, columns=columns).to_csv(paths["rejected"] / "records.csv", index=False, encoding="utf-8-sig")
    grouped = defaultdict(list)
    for source, column, rule, before, after in changes:
        grouped[source, column, rule].append((before, after))
    rows = [(f"{source} cleaning", column, rule, len(values), repr(values[0][0]), repr(values[0][1]))
            for (source, column, rule), values in sorted(grouped.items())]
    pd.DataFrame(rows, columns=["step", "column", "rule", "rows_affected", "before_example", "after_example"]).to_csv(
        paths["reports"] / "cleaning_changelog.csv", index=False, encoding="utf-8-sig")
