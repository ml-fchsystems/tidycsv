from __future__ import annotations

import argparse
from pathlib import Path

from base_core.adapters.csv_io import clean_csv_file_with_audit, merge_and_clean_files
from base_core.adapters.streaming_io import stream_merge_and_clean_files
from base_core.core.normalizers import SchemaRuleSpec


def _parse_aliases(items: list[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --rename spec (expected OLD=NEW): {item!r}")
        src, dst = item.split("=", 1)
        aliases[src] = dst
    return aliases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="csv-hygiene")
    parser.add_argument("input_csv", type=Path)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("quarantine_csv", type=Path)
    parser.add_argument(
        "--extra-input",
        type=Path,
        action="append",
        default=[],
        help="Additional .csv/.xlsx files to merge with input_csv.",
    )
    parser.add_argument(
        "--rename",
        action="append",
        default=[],
        help="Header alias mapping in OLD=NEW format (repeatable).",
    )
    parser.add_argument(
        "--date-col",
        action="append",
        default=[],
        help="Column name to normalize to ISO YYYY-MM-DD (repeatable).",
    )
    parser.add_argument(
        "--currency-col",
        action="append",
        default=[],
        help="Column name to normalize as '<CODE> <AMOUNT>' (repeatable).",
    )
    parser.add_argument(
        "--default-currency",
        default="USD",
        help="Default currency code when amount has no symbol/code.",
    )
    parser.add_argument(
        "--required-col",
        action="append",
        default=[],
        help="Column name required to be non-empty (repeatable).",
    )
    parser.add_argument(
        "--dedup-key",
        action="append",
        default=[],
        help="Column name for deduplication (repeatable for composite keys).",
    )
    parser.add_argument(
        "--tie-breaker",
        choices=("first", "last"),
        default="first",
        help="Which duplicate row to keep when keys collide.",
    )
    parser.add_argument(
        "--tie-breaker-col",
        default=None,
        help="Column whose highest value wins dedup ties (e.g. updated_at).",
    )
    parser.add_argument(
        "--sanitize-formulas",
        action="store_true",
        help="Neutralize Excel CSV formula-injection prefixes (=, +, -, @).",
    )
    parser.add_argument(
        "--sample-csv",
        type=Path,
        default=None,
        help="Optional path to write a client sign-off sample CSV.",
    )
    parser.add_argument(
        "--sample-rows",
        type=int,
        default=50,
        help="Number of cleaned data rows in --sample-csv (default: 50).",
    )
    parser.add_argument(
        "--sheet",
        action="append",
        default=[],
        help="Named .xlsx worksheet to read (repeatable).",
    )
    parser.add_argument(
        "--all-sheets",
        action="store_true",
        help="Merge all worksheets from .xlsx workbooks in tab order.",
    )
    parser.add_argument(
        "--streaming",
        action="store_true",
        help="Use O(1)-RAM streaming reader with SQLite spill-to-disk dedup.",
    )
    parser.add_argument(
        "--audit-md",
        type=Path,
        default=None,
        help="Optional path to write Markdown audit summary.",
    )
    args = parser.parse_args(argv)

    use_merge_pipeline = bool(
        args.streaming
        or args.sheet
        or args.all_sheets
        or args.extra_input
        or args.rename
        or args.date_col
        or args.currency_col
        or args.required_col
    )
    if use_merge_pipeline:
        rules = SchemaRuleSpec(
            header_aliases=_parse_aliases(args.rename),
            date_columns=tuple(args.date_col),
            currency_columns=tuple(args.currency_col),
            default_currency=args.default_currency,
            required_columns=tuple(args.required_col),
        )
        runner_fn = (
            stream_merge_and_clean_files if args.streaming else merge_and_clean_files
        )
        summary = runner_fn(
            [args.input_csv, *args.extra_input],
            args.output_csv,
            args.quarantine_csv,
            rules=rules,
            dedup_keys=tuple(args.dedup_key),
            tie_breaker=args.tie_breaker,
            tie_breaker_column=args.tie_breaker_col,
            sanitize_formulas=args.sanitize_formulas,
            audit_summary_path=args.audit_md,
            sample_output_path=args.sample_csv,
            sample_rows=args.sample_rows,
            xlsx_sheets=tuple(args.sheet),
            xlsx_all_sheets=args.all_sheets,
        )
    else:
        summary = clean_csv_file_with_audit(
            args.input_csv,
            args.output_csv,
            args.quarantine_csv,
            dedup_keys=tuple(args.dedup_key),
            tie_breaker=args.tie_breaker,
            tie_breaker_column=args.tie_breaker_col,
            sanitize_formulas=args.sanitize_formulas,
            audit_summary_path=args.audit_md,
            sample_output_path=args.sample_csv,
            sample_rows=args.sample_rows,
        )
    print(
        f"valid={summary.clean_rows} "
        f"quarantined={summary.quarantined_rows} "
        f"duplicates={summary.duplicate_rows} "
        f"encoding={summary.encoding_used}"
    )
    return 0
