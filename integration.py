"""Conservative edition identity and auditable citation matching."""
from collections import defaultdict
from difflib import SequenceMatcher
from hashlib import sha256

import pandas as pd

from manual_decisions import values
from publisher_evidence import handbook_book_id, handbook_catalog_match
from quality import CITATION_REVIEWS, DATE_SELECTION, EDITION_GROUPS, EDITION_REVIEW, HANDBOOK_REVIEWS, compatible_name
from text_processing import EDITION, VOLUME, chapter_only_year, normalize, volume_number
import re


MATCH_CREDITS = values("match_credit")
TITLE_EXCEPTIONS = values("title_exception")


def volume(row):
    metadata = " ".join(filter(None, (row.get("title"), row.get("subtitle"), row.get("citation"))))
    return row.get("volume") or volume_number(metadata)


def set_size(row):
    match = re.match(r"([2-9]\d*)\s*v(?:ol(?:s|umes)?)?\.", row.get("pagination") or "", re.I)
    return int(match[1]) if match else None


def title_keys(row, isbn=False):
    def key(value):
        value = re.sub(r"\(([^()]*)\)", lambda m: "" if
                       EDITION.search(m[1]) or normalize(m[1]) == re.sub(
                           r" (?:1[5-9]|20)\d{2}$", "", normalize(value[:m.start()].split(",")[0]))
                       else m[0], value or "")
        value = EDITION.sub("", value)
        value = VOLUME.sub("", value) if isbn else value
        value = value.replace("&", " and ")
        value = re.sub(r",\s*(?:an?|the)\s*$", "", value, flags=re.I)
        return re.sub(r"^(?:the|an?) ", "", normalize(value))

    title = row.get("title")
    if not title:
        return {key(row.get("title_normalized"))} - {""}
    alternatives = {title}
    if not isbn and row.get("subtitle"):
        alternatives.add(f"{title} {row['subtitle']}")
    if isbn and ":" in title:
        alternatives.add(title.split(":", 1)[0])
    return {key(value) for value in alternatives} - {""}


def credits(row):
    names = [*row.get("authors", []), *row.get("editors", [])]
    return [MATCH_CREDITS.get((row.get("record_id"), name), name) for name in names]


def author_overlap(first, second):
    return any(compatible_name(a, b) for a in credits(first) for b in credits(second))


def title_score(first, second, isbn=False):
    return max((SequenceMatcher(None, a, b, autojunk=False).ratio()
                for a in title_keys(first, isbn) for b in title_keys(second, isbn)), default=0)


def contradictions(first, second, isbn=False, grouping=False):
    reasons = []
    a, b = first.get("edition"), second.get("edition")
    if a and b and a != b:
        reasons.append("conflicting edition numbers")
    a, b = volume(first), volume(second)
    if a and b and a != b and (grouping or not isbn or not (
            (a.isdigit() and b.rstrip("abcdefghijklmnopqrstuvwxyz") == a)
            or (b.isdigit() and a.rstrip("abcdefghijklmnopqrstuvwxyz") == b))):
        reasons.append("conflicting volume numbers")
    if ((a and set_size(second)) or (b and set_size(first)) or
        (grouping and set_size(first) != set_size(second) and (set_size(first) or set_size(second)))):
        reasons.append("volume and set describe different units")
    if credits(first) and credits(second) and not author_overlap(first, second):
        reasons.append("incompatible author or editor names")
    first_subtitle, second_subtitle = [normalize(
        (row.get("subtitle") or (row.get("title") or "").partition(":")[2]).replace("&", " and "))
        for row in (first, second)]
    if first_subtitle and second_subtitle:
        if (first_subtitle != second_subtitle and
                SequenceMatcher(None, first_subtitle, second_subtitle, autojunk=False).ratio() < .88 and
                not (first_subtitle.startswith(second_subtitle + " ") or
                     second_subtitle.startswith(first_subtitle + " "))):
            reasons.append("conflicting subtitles")
    if not isbn and set(first["isbns"]) and set(second["isbns"]) and not set(first["isbns"]).intersection(second["isbns"]):
        reasons.append("disjoint ISBNs")
    a, b = first.get("publication_year"), second.get("publication_year")
    if a and b and abs(a - b) > 1:
        if not isbn or (grouping and not set(first["isbns"]).intersection(second["isbns"], DATE_SELECTION)):
            # A year attached only to a cited chapter does not date its parent edition.
            if not any(chapter_only_year(row.get("citation", "")) for row in (first, second)):
                reasons.append("incompatible publication years")
    if isbn and title_keys(first, True) and title_keys(second, True):
        score = title_score(first, second, True)
        pair = tuple(sorted(row.get("record_id") or "" for row in (first, second)))
        reviewed_stub = title_keys(first, True) | title_keys(second, True) == set(TITLE_EXCEPTIONS.get(pair, ()))
        if score < 1 and not reviewed_stub and not (author_overlap(first, second) and score >= .95):
            reasons.append("incompatible titles")
    return reasons


def build_editions(cleaned, changes=None, audit=None):
    groups = defaultdict(list)
    all_records = [row for source, records in cleaned.items() if source != "mit" for row in records]
    # Deterministic pairwise checks prevent an underspecified record from bridging a conflict.
    for row in sorted(all_records, key=lambda r: (
        r["source"] != "openlibrary", r["record_id"]
    )):
        codes = row["isbns"]
        natural_key = codes[0] if len(codes) == 1 and not set_size(row) else f'{row["source"]}:{row["record_id"]}'
        key = EDITION_GROUPS.get(row["record_id"], natural_key)
        peers = groups[key]
        joining = bool(peers)
        reasons = sorted({reason for peer in peers for reason in contradictions(row, peer, isbn=True, grouping=True)})
        if reasons:
            key = f'{row["source"]}:{row["record_id"]}'
        groups[key].append(row)
        review = EDITION_REVIEW.get(row["record_id"], "")
        if audit is not None:
            audit.append(dict(source=row["source"], record_id=row["record_id"], raw_file=row.get("raw_file", ""),
                              group_key=key, natural_key=natural_key, isbns=row["isbns"], volume=volume(row),
                              edition=row.get("edition"), decision="split" if reasons else "grouped" if joining else "anchor",
                              rationale="; ".join(reasons) or review or "compatible group key"))
        if (key != natural_key or reasons) and changes is not None:
            rule = "; ".join(reasons) or review
            changes.append(("catalog integration", "book_id", rule, (row["record_id"], natural_key), key))
            row["changes"].append("book_id")
    return {"book-" + sha256(key.encode()).hexdigest()[:20]: candidates for key, candidates in groups.items() if candidates}


def compatible(citation, record):
    return not contradictions(citation, record)


def review_reference_matches(review, citation, reference):
    return (reference is not None and reference.get("record_id") == review["reference_id"]
            and reference.get("match_status") == "resolved" and reference.get("match_method") == "isbn13"
            and reference.get("book_id") == review["book_id"]
            and review["reference_isbn"] in reference["isbns"]
            and reference.get("course") == citation.get("course")
            and reference.get("raw_file") == citation.get("raw_file")
            and reference.get("title_normalized") == citation.get("title_normalized")
            and set(reference["authors"]) == set(citation["authors"])
            and citation.get("publication_year") in (None, reference.get("publication_year")))


def review_catalog_matches(review, records):
    corroborating = {(record["source"], record["record_id"], record.get("raw_file"))
                     for record in records if review["catalog_isbn"] in record["isbns"]}
    return {tuple(record) for record in review["catalog_records"]} <= corroborating


def apply_handbook_review(citation, editions):
    review = HANDBOOK_REVIEWS[citation["record_id"]]
    evidence = citation.get("handbook_evidence")
    audit = citation["candidate_review"]
    approved = handbook_book_id(review)
    records = editions.get(approved, [])
    if (not evidence or citation["match_status"] != "unresolved" or citation["candidate_book_ids"]
            or citation["raw_file"] != review["raw_file"] or volume(citation) != review["volume"]
            or {row["book_id"] for row in audit} != set(review["original_candidates"])
            or set(citation["isbns"]) != ({review["conflicting_isbn"]} if "conflicting_isbn" in review else set())):
        return citation
    selected = next((record for record in records if handbook_catalog_match(review, record)), None)
    if selected is None:
        return citation
    accepted = dict(book_id=approved, record_id=selected["record_id"], method="evidence_review",
                    score=None, status="accepted", reason=review["reason"])
    return {**citation, "book_id": approved, "match_status": "resolved", "match_method": "evidence_review",
            "similarity": None, "match_reason": review["reason"],
            "chapter_authors": evidence["chapter_authors"],
            "changes": citation["changes"] + (["chapter_authors"] if citation["chapter_authors"] != evidence["chapter_authors"] else []),
            "candidate_book_ids": sorted(set(review["original_candidates"]) | {approved}),
            "candidate_review": [*audit, accepted]}


def apply_citation_review(citation, result, editions, references=None):
    review = CITATION_REVIEWS.get(citation.get("record_id"))
    if (review is None or citation.get("raw_file") != review["raw_file"] or
            result["match_status"] != "ambiguous" or result["match_method"] != review.get("original_method", "isbn13")):
        return result
    if review.get("reference_id") and not review_reference_matches(
            review, citation, (references or {}).get(review["reference_id"])):
        return result

    candidate_files = review["candidate_files"]
    if (set(result["candidate_book_ids"]) != candidate_files.keys() or any(
            not any(record.get("raw_file") == raw_file for record in editions[book_id])
            for book_id, raw_file in candidate_files.items())):
        return result

    approved = review["book_id"]
    if review.get("catalog_isbn") and not review_catalog_matches(review, editions[approved]):
        return result
    reviewed_candidates = [
        {**candidate, "method": "evidence_review", "score": None,
         "status": "accepted" if candidate["book_id"] == approved else "not_selected",
         "reason": review["reason"]}
        for candidate in result["candidate_review"] if candidate["status"] == "ambiguous"
    ]
    return {**result, "book_id": approved, "match_status": "resolved", "match_method": "evidence_review",
            "similarity": None, "match_reason": review["reason"],
            "candidate_review": [*result["candidate_review"], *reviewed_candidates]}


def match_citation(citation, editions, threshold):
    audit = []
    def decision(candidates, method, score, reason):
        for row in audit:
            if row["status"] == "eligible":
                row["status"] = ("accepted" if len(candidates) == 1 else "ambiguous") if (
                    row["book_id"] in candidates and row["method"] == method) else "rejected"
                if row["status"] == "rejected":
                    row["reason"] = "lower-ranked candidate or exact evidence took precedence"
        result = {**select(candidates, method, score, reason), "candidate_review": audit}
        return apply_citation_review(citation, result, editions)

    if citation.get("citation_kind") == "draft":
        return decision([], "", None, "course manuscript preserved independently of published editions")
    isbn = set(citation["isbns"])
    exact = {}
    for key, records in editions.items():
        shared = [record for record in records if isbn.intersection(record["isbns"])]
        if not shared:
            continue
        group_blockers = {reason for record in records for reason in contradictions(citation, record, isbn=True)
                          if reason in {"conflicting edition numbers", "conflicting volume numbers",
                                        "volume and set describe different units"}}
        for record in shared:
            blockers = sorted(set(contradictions(citation, record, isbn=True)) | group_blockers)
            audit.append(dict(book_id=key, record_id=record.get("record_id", ""), method="isbn13", score=1.0,
                              status="rejected" if blockers else "eligible",
                              reason="; ".join(blockers) or "shared ISBN with compatible bibliographic evidence"))
            if not blockers:
                exact.setdefault(key, []).append(record)
    if exact:
        evidence = "shared validated ISBN and compatible bibliographic evidence"
        if len(exact) > 1:
            year = citation.get("publication_year")
            same_year = {key for key, records in exact.items() if year and any(
                year == r.get("publication_year") for r in records)}
            if same_year and len(same_year) < len(exact):
                exact = {key: exact[key] for key in same_year}
                evidence += "; cited publication year narrows compatible ISBN groups"
            # Prefer an explicitly cited edition over an unspecified one only when
            # it does not eliminate competing records with equally strong year evidence.
            if len(exact) > 1 and volume(citation):
                stated = {key for key, records in exact.items() if any(volume(citation) == volume(r) for r in records)}
                if stated and len(stated) < len(exact):
                    exact = {key: exact[key] for key in stated}
                    evidence += "; explicit cited volume"
        return decision(sorted(exact), "isbn13", 1.0, evidence)
    if audit:
        return decision([], "", None, "shared ISBN candidates contradicted citation metadata")

    scored = []
    for key, records in editions.items():
        for record in records:
            score = title_score(citation, record)
            if score < max(.55, threshold - .17) and score != 1:
                continue
            method = "title" if score == 1 else "fuzzy"
            blockers = contradictions(citation, record)
            for peer in records:
                blockers.extend(reason for reason in contradictions(citation, peer) if reason in {
                    "conflicting edition numbers", "conflicting volume numbers",
                    "volume and set describe different units", "disjoint ISBNs"})
            if volume(citation) and not any(volume(citation) == volume(peer) for peer in records):
                blockers.append("title matching requires the cited volume to be documented")
            if method == "fuzzy":
                if not author_overlap(citation, record):
                    blockers.append("fuzzy matching requires compatible credited people")
                if score < threshold:
                    blockers.append("below configured similarity threshold")
            audit.append(dict(book_id=key, record_id=record.get("record_id", ""), method=method, score=round(score, 4),
                              status="rejected" if blockers else "eligible",
                              reason="; ".join(dict.fromkeys(blockers)) or "title and compatible bibliographic evidence"))
            if not blockers:
                scored.append((score, key))
    if not scored:
        reason = "shared ISBN candidates contradicted citation metadata" if any(
            row["method"] == "isbn13" for row in audit) else "no compatible cached title candidate"
        return decision([], "", None, reason)
    best = max(score for score, _ in scored)
    contenders = sorted({key for score, key in scored if best - score < (0.001 if best == 1 else 0.03)})
    method = "title" if best == 1 else "fuzzy"
    return decision(contenders, method, best, "normalized title and compatible bibliographic fields")


def catalog_scope(citations, editions, threshold):
    relevant = set()
    for citation in citations:
        for candidate in citation.get("candidate_review", []):
            if candidate["status"] in {"accepted", "ambiguous"} or candidate["reason"].startswith("lower-ranked"):
                relevant.add(candidate["book_id"])
    return {key: "catalog_candidate" if key in relevant else "search_only" for key in editions}


def select(candidates, method, score, reason):
    book_id = candidates[0] if len(candidates) == 1 else None
    status = "resolved" if book_id else "ambiguous" if candidates else "unresolved"
    return dict(book_id=book_id, match_status=status, match_method=method,
                similarity=score, candidate_book_ids=candidates, match_reason=reason)


def integrate(citations, editions, threshold):
    # Publisher supplements are approved for named reviews. They do not enter automatic matching.
    automatic = {key: [record for record in records if record.get("source") != "publisher"]
                 for key, records in editions.items()}
    automatic = {key: records for key, records in automatic.items() if records}
    rows = [{**citation, **match_citation(citation, automatic, threshold)} for citation in citations]
    references = {row["record_id"]: row for row in rows}
    rows = [apply_handbook_review(row, editions) if row["record_id"] in HANDBOOK_REVIEWS
            else apply_citation_review(row, row, editions, references) for row in rows]
    left = pd.DataFrame([(row["record_id"], row["book_id"] or "") for row in rows],
                        columns=["record_id", "book_id"])
    right = pd.DataFrame([(key,) for key in editions], columns=["book_id"])
    right["book_id"] = right["book_id"].astype(object)
    merged = left.merge(right, on="book_id", how="outer", validate="many_to_one", indicator=True)
    counts = merged["_merge"].value_counts().to_dict()
    summary = {"left_before": len(left), "right_before": len(right), "after": len(merged),
               "left_unique_book_keys": bool(left["book_id"].is_unique),
               "right_unique_book_keys": bool(right["book_id"].is_unique),
               **{label: int(counts.get(label, 0)) for label in ("both", "left_only", "right_only")}}
    return rows, summary
