from __future__ import annotations

import csv
import io
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from base_core.core.csv_hygiene import (
    AuditSummary,
    clean_rows_indexed,
    deduplicate_indexed_rows,
    render_audit_summary_md,
    sanitize_rows_formulas,
)


def _read_csv_with_encoding_fallback(
    input_path: Path,
) -> tuple[list[list[str]], str]:
    raw = input_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig")
        encoding_used = "utf-8-sig"
    else:
        try:
            text = raw.decode("utf-8")
            encoding_used = "utf-8"
        except UnicodeDecodeError:
            text = raw.decode("cp1252")
            encoding_used = "cp1252"
    rows_all = list(csv.reader(io.StringIO(text, newline="")))
    return rows_all, encoding_used


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
        raise


def _atomic_write_csv(
    target_path: Path,
    rows: Sequence[Sequence[str | int]],
) -> None:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerows(rows)
    _atomic_write_text(target_path, buf.getvalue())


def _validate_distinct_paths(
    input_path: Path,
    output_path: Path,
    quarantine_path: Path,
    audit_summary_path: Path | None,
) -> None:
    in_resolved = input_path.resolve()
    out_resolved = output_path.resolve()
    q_resolved = quarantine_path.resolve()
    if in_resolved in (out_resolved, q_resolved):
        raise ValueError("Refusing in-place overwrite of input CSV file")
    if out_resolved == q_resolved:
        raise ValueError("output_path and quarantine_path must be distinct")
    if audit_summary_path is not None:
        audit_resolved = audit_summary_path.resolve()
        if audit_resolved in (in_resolved, out_resolved, q_resolved):
            raise ValueError(
                "audit_summary_path must be distinct from input/output/quarantine"
            )


def clean_csv_file_with_audit(
    input_path: Path,
    output_path: Path,
    quarantine_path: Path,
    *,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
) -> AuditSummary:
    if not input_path.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_path}")
    _validate_distinct_paths(
        input_path, output_path, quarantine_path, audit_summary_path
    )

    rows_all, encoding_used = _read_csv_with_encoding_fallback(input_path)
    if not rows_all:
        _atomic_write_text(output_path, "")
        _atomic_write_csv(quarantine_path, [["row_number", "reason", "raw_cells"]])
        summary = AuditSummary(
            input_rows=0,
            clean_rows=0,
            quarantined_rows=0,
            duplicate_rows=0,
            encoding_used=encoding_used,
            formulas_neutralized=0,
        )
        if audit_summary_path is not None:
            _atomic_write_text(
                audit_summary_path,
                render_audit_summary_md(summary, input_path.name),
            )
        return summary

    input_row_count = len(rows_all) - 1
    norm_h, valid_indexed, bad_r = clean_rows_indexed(rows_all[0], rows_all[1:])
    kept_indexed, dup_r = deduplicate_indexed_rows(
        norm_h,
        valid_indexed,
        key_columns=dedup_keys,
        tie_breaker=tie_breaker,
    )
    clean_data = [row for _, row in kept_indexed]
    formulas_neutralized = 0
    if sanitize_formulas:
        clean_data, formulas_neutralized = sanitize_rows_formulas(clean_data)

    summary = AuditSummary(
        input_rows=input_row_count,
        clean_rows=len(clean_data),
        quarantined_rows=len(bad_r),
        duplicate_rows=len(dup_r),
        encoding_used=encoding_used,
        formulas_neutralized=formulas_neutralized,
    )
    if not summary.row_conservation_ok:
        raise RuntimeError("Row conservation invariant violated")

    _atomic_write_csv(output_path, [norm_h, *clean_data])

    combined_non_clean = sorted([*bad_r, *dup_r], key=lambda item: item[0])
    q_rows: list[Sequence[str | int]] = [["row_number", "reason", "raw_cells"]]
    for r_num, cells, reason in combined_non_clean:
        q_rows.append([r_num, reason, "; ".join(cells)])
    _atomic_write_csv(quarantine_path, q_rows)

    if audit_summary_path is not None:
        _atomic_write_text(
            audit_summary_path,
            render_audit_summary_md(summary, input_path.name),
        )
    return summary


def clean_csv_file(
    input_path: Path,
    output_path: Path,
    quarantine_path: Path,
    *,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
) -> tuple[int, int]:
    summary = clean_csv_file_with_audit(
        input_path,
        output_path,
        quarantine_path,
        dedup_keys=dedup_keys,
        tie_breaker=tie_breaker,
        sanitize_formulas=sanitize_formulas,
        audit_summary_path=audit_summary_path,
    )
    return summary.clean_rows, summary.quarantined_rows + summary.duplicate_rows
