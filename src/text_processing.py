"""Parse OCW bibliographic blocks and normalize matching text."""
import re
import unicodedata
from datetime import date, datetime
from html import unescape

from bs4 import BeautifulSoup, Tag
from isbn_utils import isbn13

ISBN = re.compile(r"\bISBN(?:[- ](?:10|13))?\s*:?\s*[\u200e\u200f]*"
                  r"((?:[0-9][-\s\u200e\u200f]*){9,12}[0-9Xx])", re.I)
YEAR = re.compile(r"\b(?:1[5-9]|20)\d{2}\b")
ORDINALS = {word: number for number, word in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
    "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth".split(), 1)}
ORDINAL = "|".join(ORDINALS)
EDITION = re.compile(
    rf"(?<!\w)(?:(?P<number>[-−]?\d+)(?P<suffix>st|nd|rd|th|d)?|"
    rf"(?P<ordinal>{ORDINAL})|(?P<revision>revised|updated))\s+(?:rev(?:ised)?\.?\s+)?"
    r"ed(?:ition)?\.?(?=\W|$)|\bedition\s+(?P<following>[-−]?\d+)\b", re.I)
EDITION_ALTERNATIVES = re.compile(
    rf"\b(?:\d+(?:st|nd|rd|th)?|{ORDINAL})\s*"
    rf"(?:or\b|/)\s*(?:\d+(?:st|nd|rd|th)?|{ORDINAL})\s+ed(?:ition)?\b", re.I)
ARABIC_MATCH = str.maketrans({
    "\u0622": "\u0627", "\u0623": "\u0627", "\u0625": "\u0627", "\u0671": "\u0627",
    "\u0624": "\u0648", "\u0626": "\u064a", "\u0649": "\u064a", "\u0640": None,
})
BIOGRAPHICAL_DATE = re.compile(r"(?:(?:,\s*|\s+\()(?:(?:ca\.|fl\.|b\.|d\.)\s*)?"
                               r"\d{3,4}(?:\s*[-–]\s*\d{0,4})?\)?"
                               r"|\s+(?:1[5-9]|20)\d{2}\s*[-–]\s*\d{0,4})\s*$", re.I)
ORGANIZATION = re.compile(
    r"\b(?:bureau|university|institute|association|committee|society|foundation|bank|"
    r"department|council|corporation|press|academy|research team|textbook reviews)\b", re.I)


def normalize(text):
    text = unicodedata.normalize("NFKD", unescape(text or "").translate(ARABIC_MATCH)).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", text, re.UNICODE))


def edition_match(text):
    for match in EDITION.finditer(text or ""):
        preceding = text[:match.start()]
        if match["number"] and re.search(r"\bvol(?:ume)?\.?\s*$", preceding, re.I):
            continue
        return match
    return None


def edition(text):
    if EDITION_ALTERNATIVES.search(text or ""):
        return None
    match = edition_match(text)
    if not match:
        return None
    number = match["number"] or match["following"]
    if number:
        value = int(number.replace("−", "-"))
        if value <= 0 or (1000 <= value <= 2999 and not match["suffix"]):
            return None
        return value
    return ORDINALS.get((match["ordinal"] or "").casefold())


def author_name(value):
    value = BIOGRAPHICAL_DATE.sub("", value)
    value = value.strip(" ,;.")
    if ORGANIZATION.search(value):
        return " ".join(value.split())
    suffix = re.search(r",?\s+(Jr|Sr|II|III|IV)\.?$", value, re.I)
    if suffix:
        value = value[:suffix.start()]
    parts = [part.strip() for part in value.split(",")]
    value = " ".join(reversed(parts)) if len(parts) == 2 else " ".join(value.split())
    value = re.sub(r"(?<!\w)([A-Z])\.(?=[A-Z])", r"\1. ", value)
    value = re.sub(r"(?<!\w)([A-Z])\.?(?=\s|$)", r"\1.", value)
    return value + (f", {suffix[1].title()}." if suffix and suffix[1].lower() in {"jr","sr"}
                    else f" {suffix[1].upper()}" if suffix else "")


def author_list(value):
    value = re.sub(r"^.*?\b(?:Buy at MIT Press|TEXTBOOK DESCRIPTION)\b", "", value, flags=re.I)
    value = re.sub(r"[\u200b\u200e\u200f\ufeff*]", "", value).strip()
    value = re.sub(r"^(?:\[[^\]]+\]|[^=,]+\s*=)\s*=?\s*", "", value)
    value = BIOGRAPHICAL_DATE.sub("", value)
    value = re.sub(r"(?:,\s*|\s+|\()(?:1[5-9]|20)\d{2}\)?[.,]?\s*$", "", value)
    value = re.sub(r"\((?:eds?|editors?)\.?\)", "", value, flags=re.I)
    names = []
    for group in re.split(r"\s*;\s*|\s+(?:and\b|&|with\b)\s*", value):
        if ORGANIZATION.search(group) and not re.search(r",\s*(?:Jr|Sr)\b", group, re.I):
            names.append(author_name(group))
            continue
        parts = [p.strip(" ,;.") for p in group.split(",") if p.strip(" ,;.")]
        while parts:
            first = parts.pop(0)
            pair = [first]
            surname_first = len(first.split()) == 1 or first.split()[0].casefold() in {"de", "van", "von"}
            if surname_first and parts and parts[0].lower() not in {"jr","sr","ii","iii","iv"}:
                pair.append(parts.pop(0))
            if parts and parts[0].lower() in {"jr","sr","ii","iii","iv"}:
                pair.append(parts.pop(0))
            name = author_name(", ".join(pair))
            if name and any(c.isalpha() for c in name) and re.fullmatch(r"[\w\s.,'’\-]+", name):
                names.append(name)
    return names


def parse_citation(text, emphasized="", prefix=""):
    identifiers = ISBN.findall(text)
    valid = sorted({code for value in identifiers if (code := isbn13(value))})
    bibliographic = ISBN.split(text)[0]
    parts = re.split(r"(?<!\b[A-Z])\.\s+(?=[^\W\d_])", bibliographic)
    title = emphasized or (parts[1] if len(parts) >= 3 else "")
    authors = prefix if emphasized else (parts[0] if title else "")
    # An italicized series label may follow the actual title in plain text.
    if re.search(r"\bMonographs\b", emphasized, re.I):
        cited = re.fullmatch(r"(.*?)\b(?:1[5-9]|20)\d{2}\.\s+(.+?)\s*\.\s*", prefix)
        if cited:
            authors, title = cited.groups()
    chapter_authors, editors = [], []
    quoted = re.search(r'[“"]', authors)
    if quoted:
        chapter_authors = author_list(authors[:quoted.start()])
        authors = ""
    edited = re.search(r"\bEdited by\s+(.+?)(?<=\w\w)(?:\.(?=\s|$)|$)", text, re.I)
    if edited:
        editors = author_list(edited[1])
        if not editors:
            editors = [name.strip() for name in re.split(r"\s+and\s+|\s*&\s*", edited[1])
                       if re.fullmatch(r"[^\W\d_]+", name.strip())]
    elif quoted:
        preceding_editors = re.search(r"\bIn:?\s+(.+?)\s*\(eds?\.?\)", prefix, re.I)
        if preceding_editors:
            editors = author_list(preceding_editors[1])
    title_edition = EDITION_ALTERNATIVES.search(title) or edition_match(title)
    if title_edition:
        title = (title[:title_edition.start()] + title[title_edition.end():]).strip(" ,.;")
    else:
        title = title.strip(" ,.;")
    years = YEAR.findall(ISBN.split(text)[0])
    if years and not valid and title.casefold() == "nber macroeconomics annual":
        title += " " + years[-1]
    edition_statement = EDITION_ALTERNATIVES.search(text) or edition_match(text)
    citation_volume = volume_number(title) or volume_number(text)
    return dict(title=title, authors=author_list(authors), chapter_authors=chapter_authors, editors=editors,
                edition=edition(text), date_raw=years[-1] if years else "",
                edition_statement=edition_statement[0] if edition_statement else "",
                citation_author_text=prefix or authors,
                isbn_original=identifiers, isbns=valid, volume=citation_volume)


VOLUME = re.compile(r"\bvol(?:ume)?\.?\s*(\d+[a-z]?)(?!\w)", re.I)
BOOK_CLUE = re.compile(r"\b(?:University Press|MIT Press|Wiley|Pearson|Norton|McGraw.Hill|"
                       r"Prentice Hall|Cambridge University|Addison[ .-]?Wesley|Routledge)\b", re.I)
NON_BOOK = re.compile(r"\b(?:journal|working paper|econometrica|proceedings|"
                      r"lecture notes|YouTube|Business School (?:Case|Note)|research paper|mimeo|"
                      r"(?:Economic|Business|Quarterly) Review|Review of Economic (?:Studies|Dynamics)|"
                      r"Review of Economics and Statistics|Review of Financial Studies|Current Issues in Economics and Finance|"
                      r"Am\. Econ\. Rev|Economic Quarterly|Economic Inquiry|Economic Perspectives|"
                      r"Macroeconomic Dynamics|Metroeconomica)\b", re.I)
CHAPTER = re.compile(r"\b(?:chapters?|chs?\.?)\s*\d", re.I)
PARENT = re.compile(r"[”\"]\s*[,.:]*\s+In:?\s+(?:the\s+)?", re.I)
CHAPTER_AUTHOR_YEAR = re.compile(
    rf"[^\W\d_][^\d]*?[,\s]+({YEAR.pattern})\.\s*(?:chapter\s+\d+\s*[-–—:]\s*)?", re.I)


def chapter_only_year(text, parent=None):
    """Read the chapter's author-year header when the parent lacks a date and ISBN."""
    parent = parent or PARENT.search(text)
    if not parent or ISBN.search(text) or YEAR.search(text[parent.end():]):
        return ""
    header = re.split(r'[“"]', text[:parent.start()], maxsplit=1)
    if len(header) == 2 and (match := CHAPTER_AUTHOR_YEAR.fullmatch(header[0].lstrip("* "))):
        return match[1]
    return ""


def volume_number(text):
    match = VOLUME.search(text or "")
    return match[1].lower() if match else None


def citation_blocks(element):
    """Retain bibliographic rows in a nested table and separate explicit line breaks."""
    table = element.find("table")
    if table:
        return [cell for tr in table.find_all("tr") if (cell := tr.find("td", recursive=False))]
    if element.find("br", recursive=False):
        fragments = [""]
        for child in element.children:
            if isinstance(child, Tag) and child.name == "br":
                fragments.append("")
            else:
                fragments[-1] += str(child)
        pieces = [BeautifulSoup(fragment, "html.parser") for fragment in fragments if fragment.strip()]
        marked = [piece for piece in pieces if piece.find(["em", "i", "cite"])]
        if len(marked) >= 2 and all(
            ISBN.search(piece.get_text(" ", strip=True)) or YEAR.search(piece.get_text(" ", strip=True))
            for piece in marked
        ):
            # Keep continuation lines with their preceding bibliographic record.
            fragments = []
            for piece in pieces:
                if piece in marked or not fragments:
                    fragments.append(str(piece))
                else:
                    fragments[-1] += " " + str(piece)
            return [BeautifulSoup(fragment, "html.parser") for fragment in fragments]
    return [element]


def embedded_citations(text, marks):
    """Split adjacent emphasized citations only when independently delimited."""
    if len(marks) < 2:
        return [(text, marks)]
    labels = [match.start() for match in re.finditer(r"\[[^\]]+\]\s*=", text)]
    starts = labels[1:]
    if not starts:
        for match in ISBN.finditer(text):
            separator = re.match(r"\.\s+(?=[\w'’.-]+,\s+)", text[match.end():])
            if separator and any(mark in text[match.end() + separator.end():] for mark in marks[1:]):
                starts.append(match.end() + separator.end())
    boundaries = sorted({0, *starts})
    parts = [text[start:end].strip() for start, end in zip(boundaries, boundaries[1:] + [len(text)])]
    return [(part, [mark for mark in marks if mark in part]) for part in parts if part]


def readings(content, slug, source_url, file, audit=None):
    soup = BeautifulSoup(content, "html.parser")
    main = soup.select_one("#course-content-section") or soup.select_one("main")
    if main is None:
        raise ValueError(f"No OCW course content for {slug}")
    og_title = soup.select_one('meta[property="og:title"]')
    metadata_title = og_title.get("content") if og_title else soup.title.get_text() if soup.title else ""
    segments = metadata_title.split("|") if metadata_title else []
    course_title = segments[1].strip() if len(segments) > 1 else ""
    heading = soup.select_one("#course-title")
    page_heading = heading.get_text(" ", strip=True) if heading else segments[0].strip() if segments else ""
    rows, candidates = [], []
    aliases = {}
    draft_titles = set()
    navigation = soup.select('nav, [role="navigation"]')
    navigation_ids = {id(element) for element in navigation}

    def audit_block(record_id, text, block_type, status, reason, stage="classification"):
        if audit is not None:
            audit.append(dict(record_id=record_id, course=slug, raw_file=file, source_url=source_url,
                              status=status, reason=reason, citation=text, block_type=block_type,
                              stage=stage))

    for index, element in enumerate(navigation, 1):
        if not any(id(parent) in navigation_ids for parent in element.parents):
            audit_block(f"{slug}:nav-{index}", element.get_text(" ", strip=True), "navigation",
                        "excluded", "navigation landmark", "extraction")
    for position, element in enumerate(main.select("p, li"), 1):
        # Nested nodes are handled as part of the enclosing block.
        if (element.find_parent("li") or element.find(["p", "li"])
                or any(id(parent) in navigation_ids for parent in (element, *element.parents))):
            continue
        aliases[position] = element
        for fragment, block in enumerate(citation_blocks(element), 1):
            text = block.get_text(" ", strip=True)
            if not text:
                audit_block(f"{slug}:{position}.empty-{fragment}", "", block.name or element.name,
                            "excluded", "empty content", "extraction")
                continue
            marks = [mark.get_text(" ", strip=True) for mark in block.find_all(["em", "cite", "i"])]
            candidates.extend((position, part, titles, block.name or element.name)
                              for part, titles in embedded_citations(text, marks))
    by_label = {}
    occurrences = {}
    for position, text, marks, block_type in candidates:
        occurrences[position] = occurrences.get(position, 0) + 1
        number = occurrences[position]
        record_id = f"{slug}:{position}" + (f".{number}" if number > 1 else "")
        parent = PARENT.search(text)
        title = next((mark for mark in marks if not parent or mark in text[parent.end():]), "")
        prefix = text.split(title, 1)[0] if title else ""
        label = re.match(r"\[([^\]]+)\]\s*=", text)
        parent_alias = re.search(r"\bchapter\s+\d+\s+in\s+\[([^\]]+)\]", text, re.I)
        prior = by_label.get(parent_alias[1]) if parent_alias else None
        author_prefix = re.sub(r"\s*[.,]?\s*(?:1[5-9]|20)\d{2}[.,]?\s*$", "", prefix)
        named_author = bool(title and re.match(
            r"^[*\s]*(?:[^,.:]{1,45},|[\w-]+\s+[A-Z]\.)", author_prefix))
        draft = bool(title and not ISBN.search(text) and (
            re.search(r"\b(?:unpublished manuscript|book draft|draft textbook)\b", text, re.I) or
            re.search(r"\.pdf(?:\W|$)", str(aliases[position]), re.I)
            and re.search(r": Massachusetts Institute of Technology, \d{4}", text)))
        if draft:
            draft_titles.add(normalize(title))
        draft_reference = bool(title and normalize(title) in draft_titles and not ISBN.search(text))
        explicit_book = bool(ISBN.search(text) or prior or
                             (title and (BOOK_CLUE.search(text) or edition_match(text) or label or
                                         (parent and re.search(r"\(eds?\.?\)|edited by|\bvol\.", text, re.I)) or
                                         (CHAPTER.search(text) and (named_author or draft_reference)))))
        outcome, reason = "excluded", "no bibliographic book evidence"
        if not ISBN.search(text) and NON_BOOK.search(text) and not explicit_book:
            reason = "article, working paper, lecture, case or other non-book material"
        elif explicit_book or draft:
            if draft or draft_reference:
                outcome, reason = "included", "course-assigned prepublication manuscript"
            elif parent or prior or CHAPTER.search(text):
                outcome, reason = "included", "chapter or section assigned in a named parent book"
            else:
                outcome, reason = "included", "standalone book citation"
        elif (parent_alias or parent or
              (re.search(r"[“”]", text) and re.search(r"\b(?:symposium|Joint Economic Committee)\b", text, re.I)) or
              (title and ((named_author and YEAR.search(text)) or re.search(r"[“”]", text)))):
            outcome, reason = "uncertain", "insufficient evidence to identify a book or parent edition"
        audit_block(record_id, text, block_type, outcome, reason)
        if outcome != "included":
            continue
        parsed = parse_citation(text, title, prefix)
        if prior:
            parsed.update({key: prior[key] for key in
                           ("title", "authors", "editors", "date_raw", "isbn_original", "isbns", "edition",
                            "edition_statement", "volume")})
        # Keep an explicit author-year header as the chapter citation's date.
        if parent and not ISBN.search(text) and not YEAR.search(text[parent.end():]):
            parsed["date_raw"] = chapter_only_year(text, parent)
        if re.match(r"\s*[—–-]{2,}", prefix):
            previous = aliases[position].find_previous_sibling(["p", "li"])
            if previous:
                prior_citation = previous.get_text(" ", strip=True)
                if re.search(r'[“"]', prior_citation):
                    parsed["authors"] = author_list(re.split(r'[“"]', prior_citation, maxsplit=1)[0])
        rows.append(dict(record_id=record_id, course=slug, course_title=course_title,
                         course_page_heading=page_heading,
                         citation=text, source="mit", source_url=source_url, raw_file=file,
                         citation_kind="draft" if draft or draft_reference else "chapter" if
                         (parent or prior or CHAPTER.search(text)) else "book", **parsed))
        if label:
            by_label[label[1]] = parsed
    return rows


def parse_date(value):
    value = value.strip() if isinstance(value, str) else ""
    if match := re.fullmatch(r"(?:ca?\.?\s*|©)\s*(\d{4})", value, re.I):
        parsed, _, year = parse_date(match[1])
        return (parsed, "approximate_year", year) if parsed else (None, None, None)
    formats = [("%Y-%m-%d", "day", r"\d{4}-\d{2}-\d{2}"),
               ("%Y-%m", "month", r"\d{4}-\d{2}"),
               ("%Y", "year", r"\d{4}"),
               ("%Y/%m/%d", "day", r"\d{4}/\d{2}/\d{2}"),
               ("%d %B %Y", "day", r"\d{1,2} [A-Za-z]+ \d{4}"),
               ("%d %b %Y", "day", r"\d{1,2} [A-Za-z]+ \d{4}"),
               ("%B %Y", "month", r"[A-Za-z]+ \d{4}"),
               ("%b %Y", "month", r"[A-Za-z]+ \d{4}"),
               ("%B %d, %Y", "day", r"[A-Za-z]+ \d{1,2}, \d{4}"),
               ("%b %d, %Y", "day", r"[A-Za-z]+ \d{1,2}, \d{4}")]
    for fmt, precision, pattern in formats:
        if re.fullmatch(pattern, value):
            try:
                parsed = datetime.strptime(value, fmt)
            except ValueError:
                continue
            if parsed.year <= date.today().year:
                length = {"year": 4, "month": 7, "day": 10}[precision]
                return parsed.date().isoformat()[:length], precision, parsed.year
    return None, None, None
