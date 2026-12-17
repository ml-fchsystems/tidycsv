# tidycsv

[![CI](https://github.com/ml-fchsystems/tidycsv/actions/workflows/ci.yml/badge.svg)](https://github.com/ml-fchsystems/tidycsv/actions/workflows/ci.yml)

A lightweight, deterministic Python CLI and library for cleaning messy CSV files without silently dropping bad data.

`tidycsv` normalizes inconsistent column headers, deduplicates repeated header names, trims cell whitespace, and separates valid rows from malformed or empty rows into a quarantine file so every record is accounted for.

---

## Features

- **Header Normalization:** Converts messy column names (`" Full Name!! "`) into clean `snake_case` (`full_name`), falling back to `unnamed_col` for blank headers.
- **Duplicate Header Deduplication:** Automatically suffixes repeated normalized headers (`email`, `email_2`, `email_3`) to prevent downstream column collisions.
- **Non-Destructive Quarantine:** Writes valid cleaned rows to your output CSV and routes blank rows or rows with mismatched column counts—along with their original 1-based row index and reason—to a separate quarantine CSV.
- **Strict Quality Gates:** Built with zero runtime third-party dependencies, verified under `mypy --strict`, `ruff`, and `pytest`.

---

## Quick Example

### Input (`raw_leads.csv`)
```csv
Full Name, Email , email ,
 Alice , a@b.com , alt@b.com ,
 ,  ,  ,
 Bob , bob@b.com