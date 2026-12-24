# Visualization notes

Publication years, languages and subjects cover 48 editions linked to resolved reading-list items and 7 plausible catalog candidates. These three figures exclude 21 search-only editions. The missingness plot covers retained citation and catalog records. The page-count plot covers retained catalog records. The join plot includes every catalog group.

## Publication year

![Publication year](figures/publication_year.png)

55 of 55 displayed editions have a known publication year. The range is 1967 to 2022, and a most common decade is the 1990s with 27 editions. This describes edition dates represented in the selected courses and catalog candidates. Years of original works can differ from these edition dates.

## Books by language

![Books by language](figures/books_by_language.png)

English is the largest displayed label with 54 editions. Editions with an unknown language: 1. The dominant label describes this course selection. Multiple documented languages can place one edition in several bars.

## Top 15 subjects

![Top 15 subjects](figures/top_subjects.png)

Business & Economics leads the displayed ranks with 27 linked editions and 2 plausible candidates. Macroeconomics covers 14 displayed editions. Economic development covers 6 displayed editions after consolidating equivalent labels. Provider categories can overlap, so subject counts describe tagging coverage across editions.

## Missing values before and after cleaning

![Missing values before and after cleaning](figures/missing_values.png)

The chart compares 51 columns over 216 retained pairs. Original ISBN strings occur on 184 records, and 184 retain at least one valid ISBN. Before cleaning, the canonical ISBN field was populated only during MIT parsing, so its bars also reflect the extension of canonical fields to catalog sources. N/A means a field has no representation at that stage. Some fields apply to only one source. Percentages use all retained pairs, not source-specific denominators. The panels separate shared fields from stage-only fields.

## Page counts before and after cleaning

![Page counts before and after cleaning](figures/page_counts.png)

Numeric page counts changed from 106 to 94 after cleaning. The raw numeric values included 12 nonpositive counts. The numeric median changed from 565 to 599.5 pages. The comparison measures source records with reported counts. Missing counts are outside the bins, and different descriptions can represent the same edition.

## Course-to-edition merge

![Course-to-edition merge](figures/main_merge.png)

The outer join returned 92 matched citation rows and 8 citation-only rows out of 100 citations, plus 28 catalog-only editions. Multiple citations can link to one edition. The chart measures matching coverage across the saved sources. Accuracy would require an independently labeled reference set.
