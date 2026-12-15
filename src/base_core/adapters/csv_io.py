from __future__ import annotations

import csv
from pathlib import Path

from base_core.core.csv_hygiene import clean_rows


def clean_csv_file(
    input_path: Path, output_path: Path, quarantine_path: Path
) -> tuple[int, int]:
    if not input_path.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_path}")
    in_resolved = input_path.resolve()
    if in_resolved == output_path.resolve() or in_resolved == quarantine_path.resolve():
        raise ValueError("Refusing in-place overwrite of input CSV file")
    with input_path.open("r", encoding="utf-8", newline="") as f:
        rows_all = list(csv.reader(f))
    if not rows_all:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("", encoding="utf-8")
        return 0, 0
    norm_h, valid_r, bad_r = clean_rows(rows_all[0], rows_all[1:])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as out_f:
        w = csv.writer(out_f)
        w.writerow(norm_h)
        w.writerows(valid_r)
    quarantine_path.parent.mkdir(parents=True, exist_ok=True)
    with quarantine_path.open("w", encoding="utf-8", newline="") as q_f:
        qw = csv.writer(q_f)
        qw.writerow(["row_number", "reason", "raw_cells"])
        for r_num, cells, reason in bad_r:
            qw.writerow([r_num, reason, "; ".join(cells)])
    return len(valid_r), len(bad_r)
