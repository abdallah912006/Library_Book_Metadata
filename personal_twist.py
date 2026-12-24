"""Publish a reading-list view from the completed, read-only production tables."""
import json
import shutil

import pandas as pd

from publishing import PublicationRollbackError, install_generation, plt, write_tables
from transformation import filter_books, validate_twist
from validation import REQUIRED, write_validation


def read_baseline(folder):
    marker = folder.parent / "publication_status.json"
    before = marker.read_bytes()
    if json.loads(before).get("status") != "published" or (folder / ".publish-transaction").exists():
        raise ValueError("The baseline must have a completed publication before running the explorer")
    tables = {name: pd.read_csv(folder / f"{name}.csv", dtype=str, keep_default_na=False)
              for name in REQUIRED}
    if marker.read_bytes() != before or (folder / ".publish-transaction").exists():
        raise ValueError("The production publication changed while the explorer was reading it")
    for name, columns in REQUIRED.items():
        if missing := columns - set(tables[name]):
            raise ValueError(f"Missing columns in {name}.csv: {', '.join(sorted(missing))}")
    return tables


def select_collection(tables, twist):
    """Intersect the configured filters over editions with resolved course assignments."""
    validate_twist(twist)
    links = tables["course_books"]
    if department := twist.get("department"):
        links = links.loc[links.course.str.casefold().str.startswith(f"{department.casefold()}-")]
    resolved = links.loc[links.match_status.eq("resolved")]
    books = tables["books"]
    # Filter on numeric years while preserving the original CSV field strings.
    years = pd.to_numeric(books.publication_year.mask(books.publication_year.eq("")), errors="raise")
    eligible = filter_books(books.assign(publication_year=years), tables["book_subjects"], resolved, twist)
    selected = books.loc[eligible & books.book_id.isin(resolved.book_id), "book_id"]
    return {
        name: table.loc[table.book_id.isin(selected)].copy()
        for name, table in {**tables, "course_books": resolved}.items()
    } | {"unmatched_citations": links.loc[~links.match_status.eq("resolved")].copy()}


def collection_checks(baseline, result):
    keys = {
        "books": ["book_id"],
        "course_books": ["record_id"],
        "book_authors": ["book_id", "author"],
        "book_subjects": ["book_id", "subject"],
        "book_sources": ["source", "record_id"],
        "unmatched_citations": ["record_id"],
    }
    checks = []
    book_ids = set(result["books"].book_id)
    for name, frame in result.items():
        original = baseline["course_books" if name == "unmatched_citations" else name]
        checks.append(("Original row values", name, [] if frame.equals(original.loc[frame.index]) else [name],
                       "Every exported row keeps its original publication values."))
        columns = keys[name]
        invalid = frame.duplicated(columns, keep=False) | frame[columns].eq("").any(axis=1)
        checks.append(("Required unique keys", name, frame.index[invalid].tolist(), "Key values are populated and unique."))
        if name not in {"books", "unmatched_citations"}:
            checks.append(("Book foreign keys", name, sorted(set(frame.book_id) - book_ids),
                           "Each related row references an edition in the filtered collection."))
    for name in ("course_books", "book_sources"):
        checks.append(("Edition coverage", name, sorted(book_ids - set(result[name].book_id)),
                       "Every selected edition has at least one related row."))
    unmatched = result["unmatched_citations"]
    unexpected = ~unmatched.match_status.isin({"unresolved", "ambiguous"}) | unmatched.book_id.ne("")
    checks.append(("Unmatched evidence", "unmatched_citations", unmatched.loc[unexpected, "record_id"].tolist(),
                   "Unmatched citations retain their status and have no resolved book key."))
    return checks


def citations_by_course(tables):
    links = tables["course_books"]
    return links.groupby(["course", "course_title"]).size().rename("citations").reset_index()


def write_figures(folder, tables):
    years = tables["books"].publication_year
    courses = citations_by_course(tables)
    subjects = tables["book_subjects"].subject.value_counts().head(10).sort_values()
    charts = [
        ("publication_year.png", "Selected editions by publication year",
         years.loc[years.ne("")].value_counts().sort_index(), "bar", "Publication year", "Editions"),
        ("citations_by_course.png", "Selected citations by MIT course",
         courses.set_index("course_title").citations.sort_values(), "barh", "Citations", "MIT course"),
        ("top_subjects.png", "Top subjects in the selected collection",
         subjects, "barh", "Editions", "Subject"),
    ]
    for filename, title, values, kind, x_label, y_label in charts:
        figure, axis = plt.subplots(figsize=(9.5, 5.5), layout="constrained")
        try:
            if values.empty:
                axis.text(.5, .5, "No records to plot", ha="center", va="center", transform=axis.transAxes)
                axis.set_xticks([])
                axis.set_yticks([])
            else:
                values.plot(kind=kind, ax=axis, color="#245473", rot=0 if kind == "barh" else 45)
                axis.bar_label(axis.containers[0], padding=3)
                axis.margins(**({"x": .15} if kind == "barh" else {"y": .15}))
                axis.set_axisbelow(True)
                axis.grid(axis="x" if kind == "barh" else "y", alpha=.25)
            axis.set(title=title, xlabel=x_label, ylabel=y_label)
            figure.savefig(folder / filename, dpi=135)
        finally:
            plt.close(figure)


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def write_summary(path, twist, tables):
    def value(key):
        return cell(twist[key]) if twist.get(key) is not None else "Any"

    courses = citations_by_course(tables)
    books = tables["books"]
    links = tables["course_books"]
    unmatched = tables["unmatched_citations"]
    lines = [
        "# Personalized Reading List Explorer", "", "## Filters", "",
        "| Filter | Value |", "|---|---|",
        f"| MIT department | {value('department')} |",
        f"| Book language | {value('language')} |",
        f"| Catalog subject | {value('subject')} |",
        f"| Earliest publication year, inclusive | {value('year_from')} |",
        f"| Latest publication year, inclusive | {value('year_to')} |", "",
        "## Results", "",
        f"The selected collection has **{len(books)} editions** and **{len(links)} linked citations** "
        f"across **{len(courses)} MIT course offerings**.",
        f"The separate evidence export contains {len(unmatched)} unmatched citations in the department scope. "
        "Book-level filters cannot be evaluated for those citations.", "",
        "| Export | Rows |", "|---|---:|",
        *[f"| `{name}.csv` | {len(frame)} |" for name, frame in tables.items()], "",
    ]
    if books.empty:
        lines.extend(["No editions match this combination. Adjust the filters to broaden the search.", ""])
    else:
        lines.extend(["### Selected editions", "", "| Edition | Publication year | Book ID |", "|---|---:|---|"])
        for book in books.sort_values(["publication_year", "title"]).itertuples():
            lines.append(f"| {cell(book.title)} | {book.publication_year or 'Unknown'} | `{book.book_id}` |")
        lines.extend(["", "### Selected course offerings", "", "| Course | OCW offering | Citations |", "|---|---|---:|"])
        for course in courses.itertuples():
            lines.append(f"| {cell(course.course_title)} | `{course.course}` | {course.citations} |")
        lines.append("")
    lines.extend([
        "## Figures", "",
        "- [Publication year](figures/publication_year.png)",
        "- [Linked citations by course](figures/citations_by_course.png)",
        "- [Top catalog subjects](figures/top_subjects.png)", "",
        "[Explorer validation results](validation_report.md)", "",
    ])
    path.write_text("\n".join(lines), encoding="utf-8")


def explore(root, config):
    twist = config.get("personal_twist")
    validate_twist(twist)
    if not twist["enabled"]:
        raise ValueError("Set personal_twist.enabled to true to run the explorer")

    root = root.resolve()
    data = root / "data" / "personal_twist"
    reports = root / "reports" / "personal_twist"
    figures = reports / "figures"
    paths = {key: (root / value).resolve() for key, value in config["paths"].items()}
    # Reject redirected output directories and an alternate configuration that
    # points a production path into the explorer's reserved output tree.
    for target in (data, reports, figures):
        if target.resolve() != target or any(
            target == path or path.is_relative_to(target) or (
                key in {"raw", "interim", "rejected", "final"} and target.is_relative_to(path))
            for key, path in paths.items()
        ):
            raise ValueError(f"Personal Twist output overlaps a protected path: {target}")

    baseline = read_baseline(paths["final"])
    tables = select_collection(baseline, twist)
    checks = collection_checks(baseline, tables)
    if failures := [f"{name} ({table})" for name, table, keys, _ in checks if keys]:
        raise ValueError("Personal Twist validation failed: " + ", ".join(failures))

    reports.mkdir(parents=True, exist_ok=True)
    workspace = reports / ".explorer-transaction"
    workspace.mkdir()

    preserve_backup = False
    try:
        staged = workspace / "staged"
        staged.mkdir()
        write_tables(staged, tables)
        write_summary(staged / "summary.md", twist, tables)
        write_validation(staged / "validation_report.md", checks)
        write_figures(staged, tables)
        data.mkdir(parents=True, exist_ok=True)
        figures.mkdir(exist_ok=True)
        output_folders = {".csv": data, ".png": figures, ".md": reports}
        replacements = [(entry, output_folders[entry.suffix] / entry.name) for entry in sorted(staged.iterdir())]
        status = staged / "publication_status.json"
        status.write_text('{"status": "published"}\n', encoding="utf-8")
        marker = reports / status.name
        install_generation(workspace, [*replacements, (status, marker)], marker)
    except PublicationRollbackError:
        preserve_backup = True
        raise
    finally:
        if not preserve_backup and workspace.resolve() == workspace:
            shutil.rmtree(workspace)
    return len(tables["books"]), len(tables["course_books"])
