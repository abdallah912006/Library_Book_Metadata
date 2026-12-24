"""Generate evidence reports, the six figures, and normalized CSV files."""

from collections import Counter
from collections.abc import Collection
import json
import shutil

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator, PercentFormatter
import numpy as np
import pandas as pd


LANGUAGE_NAMES = {
    "en": "English",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "it": "Italian",
    "ar": "Arabic",
    "ru": "Russian",
    "zh": "Chinese",
    "ja": "Japanese",
}


def is_missing(value):
    """Identify absent values without treating present invalid values as missing."""

    if isinstance(value, str):
        return not value.strip()

    if isinstance(value, Collection):
        return len(value) == 0

    return pd.api.types.is_scalar(value) and bool(pd.isna(value))


def profile(reports, sources, cleaned, *, overview=(), chart_notes=()):

    lines = [
        "# Data quality report",
        *overview,
        "",
        "## Source profiles",
        "",
        "The before profiles use decoded records. "
        "The after profiles reflect retained, cleaned records. "
        "Types below are observed pandas dtypes. "
        "The missing-value policy documents the published schema."
    ]

    for label, collection in [
        ("Raw decoded", sources),
        ("Cleaned", cleaned)
    ]:

        for source, records in collection.items():

            frame = pd.DataFrame(records)
            numeric_notes = []

            lines += [
                "",
                f"### {label} {source}",
                "",
                f"Dimensions {frame.shape}. "
                f"Repeated source IDs "
                f"{frame.record_id.duplicated().sum() if len(frame) else 0}.",
                "",
                "| Field | Type | Missing | Missing % | Unique known |",
                "|---|---|---:|---:|---:|"
            ]

            for column in frame:

                values = frame[column]
                known = ~values.map(is_missing).astype(bool)

                lines.append(
                    f"| {column} | {values.dtype} | "
                    f"{(~known).sum()} | "
                    f"{100 * (~known).mean():.1f} | "
                    f"{values[known].map(repr).nunique()} |"
                )

                if column in {
                    "pages_raw",
                    "pages",
                    "publication_year"
                }:

                    numeric = pd.to_numeric(
                        values,
                        errors="coerce"
                    ).dropna()

                    if len(numeric):
                        numeric_notes.append(
                            f"- {column} numeric summary "
                            f"{numeric.describe().round(2).to_dict()}"
                        )

            if numeric_notes:
                lines.extend(["", *numeric_notes])

            if label == "Raw decoded":

                ids = [
                    code
                    for record in records
                    for code in record.get("isbn_original", [])
                ]

                lines.extend([
                    "",
                    f"ISBN strings with hyphens "
                    f"{sum('-' in code for code in ids)}; "
                    f"with whitespace "
                    f"{sum(any(c.isspace() for c in code) for code in ids)}; "
                    f"total ISBN strings {len(ids)}."
                ])

    if chart_notes:

        lines += ["", "## Figures", ""]

        for slug, title, note in chart_notes:

            lines.extend([
                f"### {title}",
                "",
                f"![{title}](figures/{slug}.png)",
                "",
                note,
                ""
            ])

    (reports / "data_quality_report.md").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8"
    )


def source_evaluation(reports, raw, manifest, selection=None):

    active = {
        row["raw_file"]
        for records in raw.values()
        for row in records
    }

    active.update(
        file
        for records in raw.values()
        for row in records
        for file in row.get("supporting_files", [])
    )

    active.update(
        file
        for row in raw["mit"]
        for file in row.get("handbook_evidence", {}).get("files", [])
    )

    active.update(
        file
        for values in (selection or {}).values()
        for file in values
    )

    def count(kind):
        return sum(
            row["file"] in active
            and row["notes"].startswith(kind + ":")
            for row in manifest
        )

    no_isbn = sum(
        not row["isbns"]
        for row in raw["mit"]
    )

    no_pages = sum(
        row["pages_raw"] is None
        for row in raw["openlibrary"]
    )

    google_dates = Counter(
        len(row["date_raw"])
        for row in raw["google"]
        if row["date_raw"]
    )

    lines = [
        "# Source evaluation",
        "",
        f"Active input selection references {len(active)} "
        f"of {len(manifest)} verified production snapshots. "
        "The remaining entries are outside record selection "
        "or support earlier acquisition. "
        "The 10-item sample has its own manifest "
        "and is excluded from these figures.",
        "",
        "## MIT OpenCourseWare",
        "",
        f"MIT publishes course materials directly. "
        f"This run references {count('mit')} HTML snapshots "
        f"and decoded {len(raw['mit'])} bibliographic blocks. "
        "HTML is readable, but citations contain free text, "
        "variable markup and missing fields. "
        f"{no_isbn} decoded blocks had no valid ISBN. "
        "Course URLs can move. "
        "The scraper checks robots.txt and caches pages.",
        "",
        "## Open Library",
        "",
        f"The Internet Archive catalog is community maintained. "
        f"This run has {count('ol_edition')} edition and "
        f"{count('author')} author snapshots. "
        "JSON is machine readable, but page counts, edition links "
        "and digital access metadata can be missing. "
        f"{no_pages} decoded edition records had no page count. "
        "Record identifiers support reference lookups "
        "and cached snapshots preserve provenance.",
        "",
        "## Google Books",
        "",
        f"This run has {count('google')} volume search responses "
        f"and {len(raw['google'])} decoded volume rows. "
        "Google's JSON API provides publisher and access metadata "
        "using nested lists. "
        f"Raw date string lengths and counts were "
        f"{dict(sorted(google_dates.items()))}. "
        "Results and digital viewability can vary by location "
        "and quota limits can interrupt collection."
    ]

    if count("publisher"):

        lines.extend([
            "",
            "## Reviewed publisher and DOI records",
            "",
            f"The review references {count('publisher')} publisher pages, "
            f"{count('crossref')} chapter DOI deposits and "
            f"{count('review_library')} supporting library records. "
            f"The review adds {len(raw.get('publisher', []))} "
            "publisher catalog rows. "
            "The stored publisher metadata retains separate "
            "edition-heading and product-detail dates. "
            "The DOI deposits identify chapter authors and print ISBNs."
        ])

    (reports / "source_evaluation.md").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8"
    )


def column_missing_counts(pairs):
    """Count absent values in every observed column over matched records."""

    counts = {}

    for index, stage in enumerate(("Before", "After")):

        records = [pair[index] for pair in pairs]

        columns = sorted({
            column
            for row in records
            for column in row
        })

        counts[stage] = {
            column: sum(
                is_missing(row.get(column))
                for row in records
            )
            for column in columns
        }

    return pd.DataFrame(
        counts,
        dtype=float
    ).sort_index()


def figures(reports, tables, raw, cleaned, merge):

    folder = reports / "figures"
    folder.mkdir(exist_ok=True)

    books = tables["books"].loc[
        tables["books"].catalog_scope.ne("search_only")
    ]

    confirmed = books.loc[
        books.catalog_scope.eq("reading_list_match")
    ]

    candidates = books.loc[
        books.catalog_scope.eq("catalog_candidate")
    ]

    excluded = len(tables["books"]) - len(books)

    years = books.publication_year.dropna().astype(int)

    language_labels = [
        LANGUAGE_NAMES.get(code, code)
        for values in books.languages
        for code in json.loads(values) or ["Unknown"]
    ]

    languages = pd.Series(
        Counter(language_labels),
        dtype=int
    ).sort_values(ascending=False)

    subjects = tables["book_subjects"].loc[
        tables["book_subjects"].book_id.isin(books.book_id),
        "subject"
    ].value_counts().head(15).sort_values()

    before = {
        (r["source"], r["record_id"]): r
        for source in raw.values()
        for r in reversed(source)
    }

    after = [
        r
        for source, values in cleaned.items()
        if source != "mit"
        for r in values
    ]

    pairs = [
        (before[r["source"], r["record_id"]], r)
        for r in after
    ]

    citation_pairs = [
        (before[row["source"], row["record_id"]], row)
        for row in cleaned["mit"]
    ]

    profile_pairs = citation_pairs + pairs

    missing_counts = column_missing_counts(profile_pairs)

    missing = 100 * missing_counts / max(
        1,
        len(profile_pairs)
    )

    missing = missing.loc[
        missing.max(axis=1).sort_values(kind="stable").index
    ]

    pages = pd.DataFrame(
        [(a.get("pages_raw"), b["pages"]) for a, b in pairs],
        columns=["Before", "After"]
    )

    pages = pages.apply(
        pd.to_numeric,
        errors="coerce"
    )

    results = pd.Series({
        "Matched\ncitations": merge["both"],
        "Left-only\ncitations": merge["left_only"],
        "Right-only\ncatalog editions": merge["right_only"]
    })

    leading_subject = (
        subjects.index[-1]
        if len(subjects)
        else None
    )

    leading_ids = set(
        tables["book_subjects"].loc[
            tables["book_subjects"].subject.eq(leading_subject),
            "book_id"
        ]
    )

    unknown_languages = int(
        languages.get("Unknown", 0)
    )

    before_isbn = sum(
        not is_missing(row.get("isbn_original"))
        for row, _ in profile_pairs
    )

    after_isbn = sum(
        not is_missing(row.get("isbns"))
        for _, row in profile_pairs
    )

    leading_years = years // 10 * 10
    decades = leading_years.value_counts()

    canonical_count = sum(
        tables["book_subjects"].book_id.isin(books.book_id)
        & tables["book_subjects"].subject.eq("Macroeconomics")
    )

    development_count = sum(
        tables["book_subjects"].book_id.isin(books.book_id)
        & tables["book_subjects"].subject.eq("Economic development")
    )

    pre = pages.Before.dropna()
    post = pages.After.dropna()

    citation_total = merge["both"] + merge["left_only"]

    notes = [
        f"{len(years)} of {len(books)} displayed editions "
        "have a known publication year."
        + (
            f" The range is {years.min()} to {years.max()}, "
            f"and a most common decade is the "
            f"{decades.index[0]}s with {decades.iloc[0]} editions."
            if len(years)
            else ""
        )
        + " This describes edition dates represented in the "
          "selected courses and catalog candidates. "
          "Years of original works can differ from these edition dates.",

        (
            f"{languages.index[0]} is the largest displayed label "
            f"with {languages.iloc[0]} editions. "
            if len(languages)
            else "No edition language observations were available. "
        )
        + f"Editions with an unknown language: {unknown_languages}. "
          "The dominant label describes this course selection. "
          "Multiple documented languages can place one edition "
          "in several bars.",

        (
            f"{leading_subject} leads the displayed ranks with "
            f"{sum(confirmed.book_id.isin(leading_ids))} linked editions "
            f"and {sum(candidates.book_id.isin(leading_ids))} "
            "plausible candidates. "
            if len(subjects)
            else "The selected catalog has no subject relationships. "
        )
        + f"Macroeconomics covers {canonical_count} displayed editions. "
          f"Economic development covers {development_count} "
          "displayed editions after consolidating equivalent labels. "
          "Provider categories can overlap, so subject counts "
          "describe tagging coverage across editions.",

        f"The chart compares {len(missing)} columns over "
        f"{len(profile_pairs)} retained pairs. "
        f"Original ISBN strings occur on {before_isbn} records, "
        f"and {after_isbn} retain at least one valid ISBN. "
        "Before cleaning, the canonical ISBN field was populated "
        "only during MIT parsing, so its bars also reflect the "
        "extension of canonical fields to catalog sources. "
        "N/A means a field has no representation at that stage. "
        "Some fields apply to only one source. "
        "Percentages use all retained pairs, not source-specific "
        "denominators. The panels separate shared fields "
        "from stage-only fields.",

        f"Numeric page counts changed from {len(pre)} "
        f"to {len(post)} after cleaning. "
        f"The raw numeric values included {int(pre.le(0).sum())} "
        "nonpositive counts."
        + (
            f" The numeric median changed from {pre.median():g} "
            f"to {post.median():g} pages."
            if len(pre) and len(post)
            else ""
        )
        + " The comparison measures source records with reported counts. "
          "Missing counts are outside the bins, and different descriptions "
          "can represent the same edition.",

        f"The outer join returned {merge['both']} matched citation rows "
        f"and {merge['left_only']} citation-only rows out of "
        f"{citation_total} citations, plus {merge['right_only']} "
        "catalog-only editions. "
        "Multiple citations can link to one edition. "
        "The chart measures matching coverage across the saved sources. "
        "Accuracy would require an independently labeled reference set."
    ]

    definitions = [
        (
            "publication_year",
            "Publication year",
            years,
            "hist",
            "Year",
            "Book editions",
            bool(len(years))
        ),
        (
            "books_by_language",
            "Books by language",
            languages,
            "bar",
            "Language",
            "Book editions",
            bool(len(languages))
        ),
        (
            "top_subjects",
            "Top 15 subjects",
            subjects,
            "barh",
            "Book editions",
            "Subject",
            bool(len(subjects))
        ),
        (
            "missing_values",
            "Missing values before and after cleaning",
            missing,
            "barh",
            "Missing values (%)",
            "Column",
            bool(profile_pairs)
        ),
        (
            "page_counts",
            "Page counts before and after cleaning",
            pages,
            "hist",
            "Pages",
            "Catalog records",
            bool(pages.count().sum())
        ),
        (
            "main_merge",
            "Course-to-edition merge",
            results,
            "bar",
            "Merge result",
            "Count",
            True
        )
    ]

    lines = [
        "# Visualization notes",
        "",
        f"Publication years, languages and subjects cover "
        f"{len(confirmed)} editions linked to resolved reading-list "
        f"items and {len(candidates)} plausible catalog candidates. "
        f"These three figures exclude {excluded} search-only editions. "
        "The missingness plot covers retained citation and catalog records. "
        "The page-count plot covers retained catalog records. "
        "The join plot includes every catalog group.",
        ""
    ]

    for definition, note in zip(definitions, notes):

        name, title, data, kind, x, y, has_data = definition

        # Missing values: separate shared and stage-only fields.
        if name == "missing_values":

            groups = [
                (
                    data.loc[data.notna().all(axis=1)],
                    "Fields represented at both stages"
                ),
                (
                    data.loc[~data.notna().all(axis=1)],
                    "Fields represented at one stage only"
                )
            ]

            groups = [
                (group, label)
                for group, label in groups
                if len(group)
            ]

            if not groups:
                groups = [(data, "No observed fields")]

            height = max(
                7,
                .55 * max(
                    len(group)
                    for group, _ in groups
                ) + 3
            )

            fig, axes = plt.subplots(
                1,
                len(groups),
                figsize=(10 * len(groups), height),
                squeeze=False,
                layout="constrained"
            )

            for axis, (group, label) in zip(
                axes[0],
                groups
            ):

                positions = np.arange(len(group))

                for i, (stage, color) in enumerate(
                    zip(
                        ("Before", "After"),
                        ("#245473", "#A84E2C")
                    )
                ):

                    offset = -.18 if i == 0 else .18

                    values = group[stage].to_numpy()

                    bars = axis.barh(
                        positions + offset,
                        np.nan_to_num(values, nan=0),
                        height=.32,
                        color=color,
                        label=stage
                    )

                    axis.bar_label(
                        bars,
                        labels=[
                            "N/A" if pd.isna(v)
                            else f"{v:.1f}%"
                            for v in values
                        ],
                        padding=3,
                        fontsize=9
                    )

                axis.set_yticks(
                    positions,
                    [
                        field.replace("_", " ")
                        for field in group.index
                    ]
                )

                axis.set_title(label, fontsize=12)
                axis.set_xlabel(x)
                axis.set_xlim(0, 115)
                axis.set_xticks(range(0, 101, 20))

                axis.xaxis.set_major_formatter(
                    PercentFormatter(
                        xmax=100,
                        decimals=0
                    )
                )

                axis.tick_params(labelsize=10)
                axis.set_axisbelow(True)
                axis.grid(axis="x", color="#DCE2E6")

                for spine in ("top", "right"):
                    axis.spines[spine].set_visible(False)

            handles, labels = (
                axes[0][0].get_legend_handles_labels()
            )

            fig.legend(
                handles,
                labels,
                loc="outside lower center",
                ncol=2,
                frameon=False
            )

            fig.suptitle(
                f"{title}\n"
                f"{len(profile_pairs)} retained record pairs; "
                "N/A = absent at that stage",
                fontsize=15
            )

        # Remaining visualizations.
        else:

            fig, axis = plt.subplots(
                figsize=(9.5, 6),
                layout="constrained"
            )

            if has_data:

                options = {
                    "color": "#245473"
                }

                if name == "publication_year":

                    options["bins"] = np.arange(
                        int(leading_years.min()),
                        int(leading_years.max()) + 11,
                        10
                    )

                # Side-by-side histograms with identical bins.
                if name == "page_counts":

                    edges = np.histogram_bin_edges(
                        pages.stack().to_numpy(),
                        bins=10
                    )

                    axis.hist(
                        [
                            pre.to_numpy(),
                            post.to_numpy()
                        ],
                        bins=edges,
                        histtype="bar",
                        color=[
                            "#245473",
                            "#A84E2C"
                        ],
                        label=[
                            "Before",
                            "After"
                        ],
                        rwidth=.9
                    )

                    axis.legend(frameon=False)

                else:

                    if kind == "bar":
                        options["rot"] = 0

                    data.plot(
                        kind=kind,
                        ax=axis,
                        **options
                    )

                if kind.startswith("bar"):

                    for bars in axis.containers:

                        axis.bar_label(
                            bars,
                            fmt="%d",
                            padding=3,
                            fontsize=9
                        )

                    axis.margins(
                        **(
                            {"x": .22}
                            if kind == "barh"
                            else {"y": .15}
                        )
                    )

            else:

                axis.text(
                    .5,
                    .5,
                    "No known values",
                    transform=axis.transAxes,
                    ha="center"
                )

            subtitle = ""

            if name in {
                "publication_year",
                "books_by_language",
                "top_subjects"
            }:

                subtitle = (
                    f"\n{len(books)} editions "
                    f"({len(confirmed)} linked + "
                    f"{len(candidates)} candidates); "
                    f"{excluded} search-only excluded"
                )

            elif name == "page_counts":

                subtitle = (
                    f"\n{len(pairs)} retained catalog record pairs; "
                    "common bin edges"
                )

            axis.set_title(
                title + subtitle,
                fontsize=13,
                pad=12
            )

            axis.set_xlabel(x, fontsize=11)
            axis.set_ylabel(y, fontsize=11)
            axis.tick_params(labelsize=10)

            count_axis = (
                axis.xaxis
                if kind == "barh"
                else axis.yaxis
            )

            count_axis.set_major_locator(
                MaxNLocator(integer=True)
            )

            axis.set_axisbelow(True)

            axis.grid(
                axis="x" if kind == "barh" else "y",
                color="#DCE2E6"
            )

            for spine in ("top", "right"):
                axis.spines[spine].set_visible(False)

        fig.savefig(
            folder / (name + ".png"),
            dpi=180
        )

        plt.close(fig)

        lines += [
            f"## {title}",
            "",
            f"![{title}](figures/{name}.png)",
            "",
            note,
            ""
        ]

    (reports / "visualization_notes.md").write_text(
        "\n".join(lines),
        encoding="utf-8"
    )

    return [
        (d[0], d[1], note)
        for d, note in zip(definitions, notes)
    ]


FIELDS = {
    "book_id": "Stable edition key; references books.book_id",
    "title": "Book title as supplied by the source",
    "edition": "Extracted numbered edition when stated",
    "edition_statement": "Text of the citation's edition statement, including alternatives",
    "pages": "Positive count of pages",
    "publication_date": "ISO publication date truncated to reported precision",
    "date_precision": "Publication granularity: approximate_year, year, month or day",
    "publication_year": "Year of publication",
    "volume": "Explicit volume identifier, such as 2 or 6A",
    "languages": "Documented language codes",
    "publishers": "Publisher names from contributing records",
    "isbns": "Validated and normalized ISBN-13 identifiers",
    "selected_from": "Field to source and source identifier mapping",
    "availability": "Provider digital access metadata; physical university-library holdings are unverified",
    "availability_status": "Provider-level available, unavailable or unknown",
    "author": "One credited author name",
    "credit_role": "Catalog contributor role when evidenced (author or editor)",
    "catalog_scope": "Confirmed reading-list match, plausible catalog candidate or unrelated search-only hit",
    "chapter_authors": "People credited for the cited chapter or contribution",
    "editors": "People explicitly credited as editors in the MIT citation",
    "subject": "One normalized source subject or category label",
    "source": "Source system name",
    "record_id": "Identifier in the named source or reading-list block",
    "source_url": "Public URL used to obtain the underlying record",
    "raw_file": "File whose SHA-256 is tracked in the raw manifest",
    "supporting_files": "Files for supporting author or work metadata",
    "changes": "Cleaning fields changed for this record; see cleaning_changelog.csv",
    "original_metadata": "Source values before canonical field selection",
    "course": "OCW course offering slug",
    "course_title": "OCW course offering title",
    "citation": "Original bibliographic text",
    "citation_kind": "Standalone book, parent-book chapter reference, or assigned draft",
    "authors": "Parsed author names",
    "date_raw": "Publication date or year as extracted from citation",
    "isbn_original": "ISBN strings as written in the source",
    "title_normalized": "Unicode and punctuation normalized matching title",
    "subjects": "Subjects supplied by the source when known",
    "match_status": "Resolved, unresolved or ambiguous",
    "match_method": "ISBN, normalized title, fuzzy title or manual evidence review",
    "similarity": "Title comparison score from 0 to 1, or 1 for exact ISBN. Manual reviews leave it blank.",
    "candidate_book_ids": "Edition identifiers considered for the decision. Manual reviews retain all original candidates, including filtered alternatives.",
    "match_reason": "Evidence or unresolved reason",
}


JSON_FIELDS = set(
    "languages publishers isbns selected_from availability "
    "availability_status supporting_files changes original_metadata "
    "authors chapter_authors editors isbn_original subjects "
    "candidate_book_ids".split()
)


OPTIONAL_FIELDS = set(
    "edition edition_statement volume pages publication_date "
    "date_precision publication_year date_raw match_method "
    "similarity".split()
)


class PublicationRollbackError(RuntimeError):
    """The transaction workspace contains recovery files that must be retained."""


def install_generation(workspace, replacements, marker=None):
    """Install staged files and roll back any replacements on failure."""

    previous = workspace / "previous"
    previous.mkdir()

    for entry, target in replacements:

        if target.exists() or target.is_symlink():

            shutil.copy2(
                target,
                previous / entry.name,
                follow_symlinks=False
            )

    scratch = workspace / "running.json"

    if marker is not None:

        scratch.write_text(
            '{"status": "running"}\n',
            encoding="utf-8"
        )

    try:

        if marker is not None:
            scratch.replace(marker)

        for entry, target in replacements:
            entry.replace(target)

    except BaseException as error:

        # A completed rename consumes the staged file
        # even if it is interrupted.
        installed = [
            (entry, target)
            for entry, target in replacements
            if not entry.exists()
            or (
                target == marker
                and not scratch.exists()
            )
        ]

        failures = []

        # Restore the completion marker last.
        for entry, target in sorted(
            reversed(installed),
            key=lambda item: item[1] == marker
        ):

            backup = previous / entry.name

            try:

                if target == marker and failures:

                    scratch.write_text(
                        '{"status": "failed"}\n',
                        encoding="utf-8"
                    )

                    scratch.replace(marker)

                    continue

                if backup.exists() or backup.is_symlink():

                    backup.replace(target)

                else:

                    target.unlink(missing_ok=True)

            except OSError:

                failures.append(entry.name)

        if failures:

            raise PublicationRollbackError(
                f"Publication rollback could not restore "
                f"{', '.join(failures)}. "
                f"Recovery files are in {workspace}."
            ) from error

        raise


def publish(paths, tables):

    final = paths["final"].resolve()

    final.mkdir(
        parents=True,
        exist_ok=True
    )

    # Keep the final directory and its ACL in place.
    workspace = final / ".publish-transaction"

    try:

        workspace.mkdir()

    except FileExistsError as error:

        raise RuntimeError(
            f"Publication workspace already exists at {workspace}. "
            "Check for an active run or a retained backup."
        ) from error

    staged = workspace / "staged"

    preserve_backup = False

    try:

        staged.mkdir()

        write_tables(
            staged,
            tables
        )

        install_generation(
            workspace,
            [
                (entry, final / entry.name)
                for entry in sorted(staged.iterdir())
            ]
        )

    except PublicationRollbackError:

        preserve_backup = True

        raise

    finally:

        if (
            not preserve_backup
            and workspace.resolve() == workspace
        ):

            shutil.rmtree(workspace)


def field_definition(dataset, column):

    dtype = (
        "JSON"
        if column in JSON_FIELDS
        else "integer"
        if column in {
            "edition",
            "pages",
            "publication_year"
        }
        else "decimal"
        if column == "similarity"
        else "text"
    )

    optional = (
        column in OPTIONAL_FIELDS
        or (
            dataset in {
                "course_books",
                "unmatched_citations"
            }
            and column in {
                "book_id",
                "title"
            }
        )
    )

    if optional:

        rule = "Empty when unknown or inapplicable"

    elif dtype == "JSON":

        rule = "Empty JSON collection when none known"

    elif (
        dataset == "data_dictionary"
        and column == "units"
    ):

        rule = "Empty when inapplicable"

    else:

        rule = "Required"

    return dtype, rule


def data_dictionary(tables):

    entries = []

    for dataset, table in tables.items():

        for column in table:

            dtype, rule = field_definition(
                dataset,
                column
            )

            entries.append((
                dataset,
                column,
                FIELDS[column],
                dtype,
                rule,
                {
                    "pages": "pages",
                    "publication_year": "year",
                    "similarity": "unitless"
                }.get(column, "")
            ))

    fields = [
        "dataset",
        "column",
        "description",
        "data_type",
        "missing_rule",
        "units"
    ]

    entries.extend(
        (
            "data_dictionary",
            column,
            "Dictionary " + column.replace("_", " "),
            *field_definition("data_dictionary", column),
            ""
        )
        for column in fields
    )

    return pd.DataFrame(
        entries,
        columns=fields
    )


def write_tables(folder, tables):

    for dataset, table in {
        **tables,
        "data_dictionary": data_dictionary(tables)
    }.items():

        table.to_csv(
            folder / f"{dataset}.csv",
            index=False,
            encoding="utf-8-sig",
            lineterminator="\n"
        )