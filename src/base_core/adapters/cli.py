from __future__ import annotations

import argparse
from pathlib import Path

from base_core.adapters.csv_io import clean_csv_file_with_audit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="csv-hygiene")
    parser.add_argument("input_csv", type=Path)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("quarantine_csv", type=Path)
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
        "--sanitize-formulas",
        action="store_true",
        help="Neutralize Excel CSV formula-injection prefixes (=, +, -, @).",
    )
    parser.add_argument(
        "--audit-md",
        type=Path,
        default=None,
        help="Optional path to write Markdown audit summary.",
    )
    args = parser.parse_args(argv)
    summary = clean_csv_file_with_audit(
        args.input_csv,
        args.output_csv,
        args.quarantine_csv,
        dedup_keys=tuple(args.dedup_key),
        tie_breaker=args.tie_breaker,
        sanitize_formulas=args.sanitize_formulas,
        audit_summary_path=args.audit_md,
    )
    print(
        f"valid={summary.clean_rows} "
        f"quarantined={summary.quarantined_rows} "
        f"duplicates={summary.duplicate_rows} "
        f"encoding={summary.encoding_used}"
    )
    return 0
