"""Decode the preserved publisher pages and DOI deposits for the reviewed handbooks."""
import hashlib
import json
import logging
import re

from bs4 import BeautifulSoup

from isbn_utils import isbn13
from quality import HANDBOOK_REVIEWS
from text_processing import VOLUME, author_name, normalize, parse_date, volume_number


def handbook_book_id(review):
    return "book-" + hashlib.sha256(review["isbn"].encode()).hexdigest()[:20]


def handbook_catalog_match(review, record):
    title = record["title"]
    volume = record.get("volume") or volume_number(title)
    return (normalize(VOLUME.sub("", title)) == normalize(review["title"]) and volume == review["volume"]
            and review["isbn"] in record["isbns"]
            and record.get("publication_year") == review["year"]
            and record["record_id"] == review.get("target_record", record["record_id"]))


def publisher_page(store, row, isbn, volume):
    page = BeautifulSoup(store.read(row), "html.parser")
    meta = json.loads(page.select_one('script[type="application/ld+json"]').string)["mainEntity"]
    listed_isbn = row["source_url"].rsplit("/", 1)[-1]
    items = [element.get_text(" ", strip=True) for element in page.select("li")]
    header = next((re.fullmatch(r"(\d+)(?:st|nd|rd|th) Edition, Volume ([\da-zA-Z]+) - (.+)", value)
                   for value in items if " Edition, Volume " in value), None)
    details = next((value.removeprefix("Published: ") for value in items if value.startswith("Published: ")), "")
    if (isbn13(listed_isbn) != isbn or not header or header[2].casefold() != volume
            or f"Volume: {header[2]}" not in items or not parse_date(header[3])[0]
            or not parse_date(details)[0] or parse_date(details)[0] != meta.get("datePublished")):
        raise ValueError("Publisher volume, ISBN or dates differ from the reviewed record")
    return meta, int(header[1]), listed_isbn, header[3], details, normalize(page.get_text(" ", strip=True))


def handbook_evidence(store, citations, catalog):
    indexed = {row["notes"]: row for row in store.rows}
    additions = []
    for citation in citations:
        review = HANDBOOK_REVIEWS.get(citation["record_id"])
        if review is None or citation["raw_file"] != review["raw_file"]:
            continue
        try:
            publisher = indexed[f'publisher:{review["isbn"]}']
            deposit = indexed[f'crossref:{review["doi"]}']
            meta, edition, listed_isbn, heading, details, contents = publisher_page(
                store, publisher, review["isbn"], review["volume"])
            chapter = json.loads(store.read(deposit))["message"]
            authors = [author_name(f'{credit["given"]} {credit["family"]}') for credit in chapter["author"]]
            expected_title = normalize(review["title"])
            if (normalize(meta["name"]) != expected_title or not meta.get("editor") or not authors
                    or expected_title not in map(normalize, chapter["container-title"])
                    or chapter["DOI"].casefold() != review["doi"] or chapter["type"] != "book-chapter"
                    or review["isbn"] not in chapter["ISBN"] or chapter["page"] != review["pages"]
                    or chapter["published-print"]["date-parts"][0][0] != review["year"]
                    or parse_date(heading)[2] != review["year"] or normalize(review["chapter"]) not in contents
                    or not any(normalize(review["chapter"]) in normalize(title) for title in chapter["title"])):
                raise ValueError("The publisher and DOI deposit no longer corroborate the reviewed edition and chapter")
            support = [deposit["file"]]
            observations = {"publisher edition heading": heading, "publisher product details": details,
                            "publisher structured datePublished": meta["datePublished"],
                            "Crossref chapter print year": str(review["year"])}
            date = parse_date(heading)[0]
            if library_key := review.get("library_record"):
                library = indexed[f'review_library:{review["isbn"]}']
                item = json.loads(store.read(library))
                if (item["key"] != library_key or review["isbn"] not in map(isbn13, item["isbn_10"])
                        or parse_date(item["publish_date"])[2] != review["year"]
                        or volume_number(item["by_statement"]) != review["volume"]):
                    raise ValueError("Library record no longer corroborates the cited volume and year")
                observations["Open Library edition date"] = item["publish_date"]
                support.append(library["file"])
                date = str(review["year"])
            if conflict := review.get("conflicting_isbn"):
                sibling = indexed[f"publisher:{conflict}"]
                wrong, _, _, _, _, wrong_contents = publisher_page(store, sibling, conflict, review["sibling_volume"])
                if (citation["isbn_original"] != [review["original_isbn"]] or citation["date_raw"] != review["original_year"]
                        or normalize(wrong["name"]) != expected_title or review["sibling_contents_marker"] in wrong_contents):
                    raise ValueError("The preserved citation conflict and publisher's sibling volume could not be verified")
                support.append(sibling["file"])

            if review.get("add_catalog_record") and not any(
                handbook_catalog_match(review, {**row, "isbns": [isbn13(value) for value in row["isbn_original"]],
                                                  "publication_year": parse_date(row.get("date_raw"))[2]})
                for row in catalog
            ):
                additions.append(dict(
                    source="publisher", record_id=f'elsevier:{review["isbn"]}', source_url=publisher["source_url"],
                    raw_file=publisher["file"], supporting_files=support, title=meta["name"], subtitle=None,
                    edition=edition, edition_raw=f'{edition}st Edition, Volume {review["volume"].upper()}',
                    volume=review["volume"], date_raw=date, pages_raw=meta["numberOfPages"],
                    isbn_original=[listed_isbn, review["isbn"]], publishers=[meta["sourceOrganization"]],
                    authors=review["editors"], languages=[meta["inlanguage"]], subjects=[], availability=[],
                    credit_evidence=[dict(name=editor, role="editor", evidence="publisher and MIT volume editor credits")
                                     for editor in review["editors"]],
                    source_details={"publisher_editors": meta["editor"], "publisher_pages": meta["numberOfPages"],
                                    "date_observations": observations, "chapter_doi": chapter["DOI"],
                                    "chapter_pages": chapter["page"], "chapter_authors": authors,
                                    **({"library_record_id": library_key} if library_key else {})},
                ))
            citation["handbook_evidence"] = {"chapter_authors": authors, "files": [publisher["file"], *support]}
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            logging.warning("Handbook evidence unavailable for %s: %s", citation["record_id"], error)
    return additions
