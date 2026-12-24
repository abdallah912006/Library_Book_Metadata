"""Load and validate the repository's evidence-backed manual decision register."""
import csv
from datetime import date
import json
from pathlib import Path

DECISION_PATH = Path(__file__).resolve().parents[1] / "data" / "manual_decisions.csv"
FIELDS = ("decision_id", "decision_type", "target_record", "original_value", "corrected_value",
          "decision_reason", "evidence_source", "decision_status", "timestamp")
TARGET_LENGTH = {"google_person_role": 2, "title_exception": 2, "match_credit": 2,
                 "catalog_name": 2, "citation_credit": 3}
TEXT_VALUES = {"subject_repair", "edition_group", "date_selection", "match_credit", "citation_credit"}
NOTES = {"date_review", "date_conflict_note", "shared_isbn_review"}
ROLES = {"google_credit_role", "google_person_role"}
OBJECT_FIELDS = {
    "catalog_name": {"name", "peers"},
    "credit_recovery": {"record", "citation", "name"},
    "page_review": {"use_date_record"},
    "citation_match": {"raw_file", "book_id", "candidate_files"},
    "handbook_match": {"raw_file", "isbn", "title", "volume", "year", "doi", "chapter",
                       "pages", "editors", "original_candidates"},
}


def text_list(value):
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) and v.strip() for v in value)


def valid_correction(kind, value):
    if kind in TEXT_VALUES:
        return isinstance(value, str) and bool(value.strip())
    if kind == "chapter_year_check":
        return type(value) is int and 1500 <= value <= 2099
    if kind in NOTES:
        return value is None
    if kind in ROLES:
        return isinstance(value, str) and value in {"author", "editor", "uncertain"}
    if kind == "title_exception":
        return text_list(value) and len(value) == 2
    if not isinstance(value, dict) or not OBJECT_FIELDS[kind] <= value.keys():
        return False
    for key, entry in value.items():
        if key in {"peers", "editors", "original_candidates"}:
            valid = text_list(entry)
        elif key in {"use_date_record", "add_catalog_record"}:
            valid = isinstance(entry, bool)
        elif key == "year":
            valid = type(entry) is int and 1500 <= entry <= 2099
        elif key == "candidate_files":
            valid = isinstance(entry, dict) and text_list(list(entry)) and text_list(list(entry.values()))
        elif key == "catalog_records":
            valid = isinstance(entry, list) and all(text_list(row) and len(row) == 3 for row in entry)
        elif key in OBJECT_FIELDS[kind] or key in {
            "original_method", "catalog_isbn", "reference_id", "reference_isbn", "library_record",
            "target_record", "conflicting_isbn", "original_isbn", "original_year", "sibling_volume", "sibling_contents_marker",
        }:
            valid = isinstance(entry, str) and bool(entry.strip())
        else:
            valid = False
        if not valid:
            return False
    if kind == "citation_match":
        return (value["book_id"] in value["candidate_files"]
                and ("reference_id" in value) == ("reference_isbn" in value)
                and ("catalog_isbn" in value) == ("catalog_records" in value))
    if kind == "handbook_match" and "conflicting_isbn" in value:
        return {"original_isbn", "original_year", "sibling_volume", "sibling_contents_marker"} <= value.keys()
    return True


def load_decisions(path=DECISION_PATH):
    """Fail closed on malformed entries and index approved entries by type and target."""
    path = Path(path)
    approved = {}
    ids = set()
    try:
        stream = path.open(encoding="utf-8-sig", newline="")
    except FileNotFoundError as error:
        raise ValueError(f"Missing required manual decision register: {path}") from error
    with stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError(f"Invalid manual decision columns: {path}")
        for row in reader:
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("wrong number of CSV fields")
                kind, identifier = row["decision_type"], row["decision_id"]
                if kind not in TEXT_VALUES | NOTES | ROLES | OBJECT_FIELDS.keys() | {"title_exception", "chapter_year_check"}:
                    raise ValueError(f"unsupported decision type {kind!r}")
                if not identifier.strip() or identifier in ids:
                    raise ValueError("missing or duplicate decision ID")
                ids.add(identifier)
                target, original, corrected, evidence = (
                    json.loads(row[field]) for field in ("target_record", "original_value", "corrected_value", "evidence_source")
                )
                if kind in TARGET_LENGTH:
                    if not text_list(target) or len(target) != TARGET_LENGTH[kind]:
                        raise ValueError("invalid compound target")
                    target = tuple(target)
                elif not isinstance(target, str) or not target.strip():
                    raise ValueError("invalid target")
                if kind == "citation_credit" and target[1] not in {"authors", "editors"}:
                    raise ValueError("invalid citation credit field")
                if not text_list(evidence) or any(Path(file).name != file or file in {".", ".."} for file in evidence):
                    raise ValueError("expected supporting raw snapshot filenames")
                if not row["decision_reason"].strip() or row["decision_status"] not in {"approved", "pending", "rejected"}:
                    raise ValueError("missing rationale or invalid status")
                if row["timestamp"]:
                    date.fromisoformat(row["timestamp"])
                if row["decision_status"] != "approved":
                    continue
                if not valid_correction(kind, corrected):
                    raise ValueError("invalid correction for decision type")
                if isinstance(corrected, dict):
                    required_files = {corrected["raw_file"]} if "raw_file" in corrected else set()
                    required_files.update(corrected.get("candidate_files", {}).values())
                    required_files.update(record[2] for record in corrected.get("catalog_records", []))
                    if not required_files <= set(evidence):
                        raise ValueError("correction references snapshots absent from its evidence list")
                index = approved.setdefault(kind, {})
                if target in index:
                    raise ValueError("duplicate approved decision target")
                index[target] = {**row, "original_value": original, "corrected_value": corrected,
                                 "evidence_source": evidence}
            except (TypeError, ValueError) as error:
                raise ValueError(f"Invalid manual decision in {path}, line {reader.line_num}: {error}") from error
    return approved


DECISIONS = load_decisions()


def evidence_issues(manifest):
    files = {row["file"] for row in manifest}
    return [f'{row["decision_id"]}: {file}'
            for index in DECISIONS.values() for row in index.values()
            for file in row["evidence_source"] if file not in files]


def rows(kind):
    return DECISIONS.get(kind, {})


def values(kind):
    return {target: row["corrected_value"] for target, row in rows(kind).items()}


def with_reason(kind):
    return {target: (row["corrected_value"], row["decision_reason"]) for target, row in rows(kind).items()}


def reasons(kind):
    return {target: row["decision_reason"] for target, row in rows(kind).items()}


def match_reviews(kind):
    return {target: {**value, "reason": reason} for target, (value, reason) in with_reason(kind).items()}
