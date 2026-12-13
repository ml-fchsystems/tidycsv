from __future__ import annotations

import argparse
from pathlib import Path

from base_core.adapters.csv_io import clean_csv_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="csv-hygiene")
    parser.add_argument("input_csv", type=Path)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("quarantine_csv", type=Path)
    args = parser.parse_args(argv)
    valid_n, bad_n = clean_csv_file(args.input_csv, args.output_csv, args.quarantine_csv)
    print(f"valid={valid_n} quarantined={bad_n}")
    return 0
