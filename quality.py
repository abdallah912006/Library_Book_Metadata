"""Conservative normalization and reviewed edition identity decisions."""
from html import unescape
import re
import unicodedata

from manual_decisions import match_reviews, reasons, rows, values, with_reason
from text_processing import ORGANIZATION, author_list, author_name, normalize

SUBJECT_REPAIRS = values("subject_repair")
EDITION_GROUPS = values("edition_group")
EDITION_REVIEW = {**reasons("edition_group"),
                  **{target[-1]: row["decision_reason"] for target, row in rows("title_exception").items()
                     if not target[-1].startswith("/")}}
DATE_SELECTION = with_reason("date_selection")
DATE_REVIEW = {**reasons("date_selection"), **reasons("date_review")}
GOOGLE_CREDIT_REVIEW = with_reason("google_credit_role")
GOOGLE_PERSON_REVIEW = with_reason("google_person_role")
ISBN_REVIEW = reasons("shared_isbn_review")
HANDBOOK_REVIEWS = match_reviews("handbook_match")
CITATION_REVIEWS = match_reviews("citation_match")


CLASSIFICATION = re.compile(r"(?:\d+(?:[./]+\d+)*|[A-Z]{1,3}\s*\d+(?:\.\d+)?|"
                            r"[A-Z]{1,3}\s*\d+(?:\.\d+)?\s*\.[A-Z]\d+[A-Z]?"
                            r"(?:\s+[A-Z]?\d+)*(?:\s+\d{4})?|[A-Z]{3}\d{6})", re.I)


def subject_label(value):
    decoded = unicodedata.normalize("NFC", unescape(value or ""))
    if decoded in SUBJECT_REPAIRS:
        return SUBJECT_REPAIRS[decoded], "repair corroborated encoding or spelling"
    if any((unicodedata.category(c) == "Cc" and c not in "\t\r\n") or c == "\ufffd" for c in decoded):
        return "", "exclude unverified malformed label"
    decoded = " ".join(decoded.split()).rstrip(" .;,:")
    if re.fullmatch(r"business\s*(?:[/&]|and)\s*economics", decoded, re.I):
        return "Business & Economics", "consolidate equivalent Business/Economics classification"
    if decoded.casefold() == "open_syllabus_project":
        return "", "exclude metadata tag"
    if CLASSIFICATION.fullmatch(decoded):
        return "", "exclude catalog classification"
    compound = re.sub(r"(?<=[^\W\d_])\s*/\s*(?=[^\W\d_])", " / ", decoded)
    if compound != decoded:
        return compound[:1].upper() + compound[1:], "normalize spacing around compound subject separators"
    if decoded in SUBJECT_REPAIRS:
        return SUBJECT_REPAIRS[decoded], "repair corroborated encoding or spacing"
    if decoded.count("(") > decoded.count(")"):
        return decoded[:1].upper() + decoded[1:], "flag possible truncation"
    return decoded[:1].upper() + decoded[1:], "normalize Unicode, entities, whitespace and punctuation"


def name_key(value):
    return normalize(value.translate(str.maketrans("\u0142\u0141", "lL"))).split()


def same_author(first, second):
    a, b = name_key(first), name_key(second)
    if ORGANIZATION.search(first) or ORGANIZATION.search(second):
        return bool(a and a == b)
    suffixes = {"jr", "sr", "ii", "iii", "iv"}
    a_suffix = a.pop() if a and a[-1] in suffixes else None
    b_suffix = b.pop() if b and b[-1] in suffixes else None
    if a_suffix and b_suffix and a_suffix != b_suffix:
        return False
    return len(a) >= 2 and len(b) >= 2 and a[0] == b[0] and a[-1] == b[-1] and (
        a[1:-1] == b[1:-1] or not a[1:-1] or not b[1:-1])


def normalized_credit(label):
    return author_name(unicodedata.normalize("NFC", re.sub(r"\s*\((Jr|Sr)\.?\)$", r", \1", label)))


def compatible_name(first, second):
    """Permit consistent given-name initials for matching, with exact surname and suffix checks."""
    if same_author(first, second):
        return True
    a, b = name_key(normalized_credit(first)), name_key(normalized_credit(second))
    if a == b and a:
        return True
    if ORGANIZATION.search(first) or ORGANIZATION.search(second):
        return False
    suffixes = {"jr", "sr", "ii", "iii", "iv"}
    a_suffix = a.pop() if a and a[-1] in suffixes else None
    b_suffix = b.pop() if b and b[-1] in suffixes else None
    if a_suffix and b_suffix and a_suffix != b_suffix:
        return False
    return len(a) >= 2 and len(b) >= 2 and a[-1] == b[-1] and all(
        x == y or (min(len(x), len(y)) == 1 and x[0] == y[0]) for x, y in zip(a[:-1], b[:-1]))


def responsibility_credits(statement, contributions):
    """Return explicit edition credits alongside non-author responsibility evidence."""
    clauses = re.split(r"\s*;\s*|\s*,?\s+with\s+", statement or "", flags=re.I)
    credits = []
    for index, clause in enumerate(clauses):
        role = "author" if index == 0 else "collaborator"
        match = re.match(r"(edited|written|coordinated|translated|compiled) by\s+", clause, re.I)
        if match:
            role = {"edited": "editor", "written": "author", "coordinated": "coordinator",
                    "translated": "translator", "compiled": "compiler"}[match[1].lower()]
            clause = clause[match.end():]
        credits.extend({"name": name, "role": role, "evidence": "edition responsibility"}
                       for name in author_list(clause))
    for value in contributions:
        match = re.search(r"\((editor|translator|compiler|coordinator)\)\s*\.?$", value, re.I)
        name = normalized_credit(value[:match.start()] if match else value)
        if name:
            credits.append(dict(name=name, role=match[1].lower() if match else "uncertain",
                                evidence="edition contributions"))
    return credits
