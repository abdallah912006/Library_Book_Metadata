"""Filtering and isolated publication tests for the reading list explorer."""
import csv
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from personal_twist import collection_checks, explore, select_collection


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.tables = {
            "books": pd.DataFrame([
                ("a", '["en"]', "1980"),
                ("b", '["en"]', "2010"),
                ("c", '["fr"]', "2000"),
                ("d", '["en"]', "2020"),
                ("e", '["en"]', ""),
                ("search-only", '["en"]', "2000"),
            ], columns=["book_id", "languages", "publication_year"]),
            "course_books": pd.DataFrame([
                ("1", "14-alpha", "a", "resolved", '["a","b"]', "Original α citation"),
                ("2", "18-beta", "a", "resolved", '["a"]', "Cross-department assignment"),
                ("3", "14-alpha", "b", "resolved", '["b"]', "Original B citation"),
                ("4", "14-alpha", "c", "resolved", '["c"]', "Original C citation"),
                ("5", "18-beta", "d", "resolved", '["d"]', "Original D citation"),
                ("6", "14-alpha", "e", "resolved", '["e"]', "Unknown publication year"),
                ("7", "14-alpha", "", "unresolved", "[]", "Original unmatched citation"),
                ("8", "18-beta", "", "ambiguous", '["a","b"]', "Review still open"),
            ], columns=["record_id", "course", "book_id", "match_status", "candidate_book_ids", "citation"]),
            "book_authors": pd.DataFrame([(key, f"Author {key}") for key in "abcde"], columns=["book_id", "author"]),
            "book_subjects": pd.DataFrame([
                ("a", "Business & Economics"), ("b", "Business & Economics"), ("c", "Business & Economics"),
                ("d", "Mathematics"), ("e", "Mathematics"), ("search-only", "Business & Economics"),
            ], columns=["book_id", "subject"]),
            "book_sources": pd.DataFrame([("catalog", key, key) for key in "abcde"],
                                         columns=["source", "record_id", "book_id"]),
        }

    def select(self, **filters):
        return select_collection(self.tables, {"enabled": True, **filters})

    def test_department_limits_citations_as_well_as_editions(self):
        result = self.select(department="14")
        self.assertEqual(result["books"].book_id.tolist(), ["a", "b", "c", "e"])
        self.assertEqual(result["course_books"].record_id.tolist(), ["1", "3", "4", "6"])
        self.assertEqual(result["unmatched_citations"].record_id.tolist(), ["7"])

    def test_language_uses_catalog_codes(self):
        self.assertEqual(self.select(language="fr")["books"].book_id.tolist(), ["c"])

    def test_subject_uses_the_existing_label_normalizer(self):
        self.assertEqual(self.select(subject="business/economics")["books"].book_id.tolist(), ["a", "b", "c"])

    def test_year_range_is_inclusive_and_excludes_unknown_years(self):
        self.assertEqual(self.select(year_from=1980, year_to=2010)["books"].book_id.tolist(), ["a", "b", "c"])
        self.assertEqual(self.select(year_to=1980)["books"].book_id.tolist(), ["a"])
        self.assertEqual(self.select(year_from=2010)["books"].book_id.tolist(), ["b", "d"])

    def test_combined_filters_preserve_relationships_and_citation_values(self):
        result = self.select(department="14", language="en", subject="Business & Economics",
                             year_from=1980, year_to=2010)
        self.assertEqual(result["books"].book_id.tolist(), ["a", "b"])
        self.assertEqual(result["course_books"].record_id.tolist(), ["1", "3"])
        self.assertEqual(result["course_books"].iloc[0].candidate_book_ids, '["a","b"]')
        for name in ("book_authors", "book_subjects", "book_sources"):
            self.assertEqual(result[name].book_id.tolist(), ["a", "b"])
        self.assertFalse([failures for _, _, failures, _ in collection_checks(self.tables, result) if failures])
        result["book_sources"].loc[0, "book_id"] = "unknown"
        self.assertIn(("Book foreign keys", "book_sources", ["unknown"]),
                      [(name, table, failures) for name, table, failures, _ in collection_checks(self.tables, result)])

    def test_empty_selection_keeps_separate_unmatched_evidence(self):
        result = self.select(language="ar")
        self.assertTrue(all(frame.empty for name, frame in result.items() if name != "unmatched_citations"))
        pd.testing.assert_frame_equal(result["unmatched_citations"], self.tables["course_books"].loc[[6, 7]])

    def test_invalid_filters(self):
        for options in ({"department": 14}, {"language": "English"}, {"subject": "Qc 340"},
                        {"year_from": "1980"}, {"year_from": 2010, "year_to": 1980}, {"unexpected": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.select(**options)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        shutil.copytree(ROOT / "data/final", self.root / "data/final")
        shutil.copy2(ROOT / "data/publication_status.json", self.root / "data/publication_status.json")
        (self.root / "data/raw").mkdir()
        (self.root / "data/raw/input.json").write_bytes(b"fixture raw input")
        (self.root / "reports").mkdir()
        (self.root / "reports/match_candidates.csv").write_bytes(b"fixture matching audit")
        self.config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        self.config["personal_twist"] = {"enabled": True, "department": "14", "language": "en",
                                         "subject": "Macroeconomics", "year_from": 1980, "year_to": 2010}

    def contents(self, path):
        return {file.relative_to(self.root): file.read_bytes() for file in path.rglob("*") if file.is_file()}

    def test_publication_repeats_byte_for_byte_and_preserves_production(self):
        before = self.contents(self.root)
        first = explore(self.root, self.config)
        self.assertEqual(first, (9, 13))
        published = pd.read_csv(self.root / "data/personal_twist/book_subjects.csv")
        self.assertIn("book-f88034d8f6cb9ae53745",
                      set(published.loc[published.subject.eq("Macroeconomics"), "book_id"]))
        after = self.contents(self.root)
        self.assertEqual({key: after[key] for key in before}, before)
        self.assertEqual(explore(self.root, self.config), first)
        self.assertEqual(self.contents(self.root), after)
        self.assertEqual(len(list((self.root / "data/personal_twist").glob("*.csv"))), 7)
        self.assertEqual(len(list((self.root / "reports/personal_twist/figures").glob("*.png"))), 3)
        with (self.root / "data/personal_twist/unmatched_citations.csv").open(encoding="utf-8", newline="") as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 8)

    def test_empty_publication_has_csv_headers_figures_and_a_summary(self):
        self.config["personal_twist"]["department"] = "99"
        self.assertEqual(explore(self.root, self.config), (0, 0))
        summary = self.root / "reports/personal_twist/summary.md"
        self.assertIn("No editions match", summary.read_text(encoding="utf-8"))
        self.assertEqual(len(list((summary.parent / "figures").glob("*.png"))), 3)
        self.assertEqual(len((self.root / "data/personal_twist/books.csv").read_text().splitlines()), 1)

    def test_failed_late_report_install_restores_entire_previous_view(self):
        self.assertEqual(explore(self.root, self.config), (9, 13))
        previous = self.contents(self.root)
        self.config["personal_twist"]["year_from"] = 1990
        replace = Path.replace

        def reject_report(path, target):
            if path.parent.name == "staged" and path.name == "summary.md":
                self.assertNotEqual(self.contents(self.root)[Path("data/personal_twist/books.csv")],
                                    previous[Path("data/personal_twist/books.csv")])
                raise PermissionError("locked Explorer summary")
            return replace(path, target)

        with patch.object(Path, "replace", reject_report), self.assertRaisesRegex(PermissionError, "locked"):
            explore(self.root, self.config)
        self.assertEqual(self.contents(self.root), previous)

    def test_invalid_or_unstable_input_does_not_publish(self):
        before = self.contents(self.root)
        with self.assertRaisesRegex(ValueError, "overlaps a protected path"):
            explore(self.root, {**self.config, "paths": {**self.config["paths"], "final": "data/personal_twist"}})
        self.assertEqual(self.contents(self.root), before)
        status = self.root / "data/publication_status.json"
        status.write_text(json.dumps({"status": "running"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "completed publication"):
            explore(self.root, self.config)
        self.assertFalse((self.root / "data/personal_twist").exists())
        self.assertFalse((self.root / "reports/personal_twist").exists())


if __name__ == "__main__":
    unittest.main()
