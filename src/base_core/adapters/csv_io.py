from __future__ import annotations

import csv
import io
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from pathlib import Path

from base_core.core.csv_hygiene import (
    AuditSummary,
    clean_rows_indexed,
    deduplicate_indexed_rows,
    render_audit_summary_md,
    sanitize_rows_formulas,
)
from base_core.core.normalizers import (
    SchemaRuleSpec,
    apply_schema_rules_indexed,
    merge_aligned_tables,
)

_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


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


def _col_letters_to_index(cell_ref: str) -> int:
    idx = 0
    for ch in cell_ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(idx - 1, 0)


def _read_xlsx_first_sheet(input_path: Path) -> tuple[list[list[str]], str]:
    with zipfile.ZipFile(input_path, "r") as zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{_XLSX_NS}si"):
                parts = [t.text or "" for t in si.iter(f"{_XLSX_NS}t")]
                shared_strings.append("".join(parts))

        sheet_candidates = sorted(
            n
            for n in names
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_candidates:
            return [], "xlsx"
        sheet_root = ET.fromstring(zf.read(sheet_candidates[0]))

    rows: list[list[str]] = []
    sheet_data = sheet_root.find(f"{_XLSX_NS}sheetData")
    if sheet_data is None:
        return [], "xlsx"

    for row_el in sheet_data.findall(f"{_XLSX_NS}row"):
        cells_by_col: dict[int, str] = {}
        max_col = -1
        for cell_el in row_el.findall(f"{_XLSX_NS}c"):
            ref = cell_el.attrib.get("r", "")
            col_idx = _col_letters_to_index(ref) if ref else (max_col + 1)
            cell_type = cell_el.attrib.get("t", "")
            val = ""
            if cell_type == "s":
                v_el = cell_el.find(f"{_XLSX_NS}v")
                if v_el is not None and v_el.text is not None:
                    s_idx = int(v_el.text)
                    val = shared_strings[s_idx] if s_idx < len(shared_strings) else ""
            elif cell_type == "inlineStr":
                parts = [t.text or "" for t in cell_el.iter(f"{_XLSX_NS}t")]
                val = "".join(parts)
            else:
                v_el = cell_el.find(f"{_XLSX_NS}v")
                val = v_el.text if (v_el is not None and v_el.text is not None) else ""
            cells_by_col[col_idx] = val
            max_col = max(max_col, col_idx)
        if max_col >= 0:
            rows.append([cells_by_col.get(i, "") for i in range(max_col + 1)])
    return rows, "xlsx"


def _read_tabular_file(input_path: Path) -> tuple[list[list[str]], str]:
    suffix = input_path.suffix.lower()
    if suffix == ".xlsm":
        raise ValueError(f"Refusing macro-enabled .xlsm workbook: {input_path.name}")
    if suffix == ".xlsx":
        return _read_xlsx_first_sheet(input_path)
    return _read_csv_with_encoding_fallback(input_path)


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
    input_paths: Sequence[Path],
    output_path: Path,
    quarantine_path: Path,
    audit_summary_path: Path | None,
    sample_output_path: Path | None = None,
) -> None:
    in_resolved = {p.resolve() for p in input_paths}
    out_resolved = output_path.resolve()
    q_resolved = quarantine_path.resolve()
    if out_resolved in in_resolved or q_resolved in in_resolved:
        raise ValueError("Refusing in-place overwrite of input CSV file")
    if out_resolved == q_resolved:
        raise ValueError("output_path and quarantine_path must be distinct")
    reserved = set(in_resolved) | {out_resolved, q_resolved}
    if audit_summary_path is not None:
        audit_resolved = audit_summary_path.resolve()
        if audit_resolved in reserved:
            raise ValueError(
                "audit_summary_path must be distinct from input/output/quarantine"
            )
        reserved.add(audit_resolved)
    if sample_output_path is not None:
        sample_resolved = sample_output_path.resolve()
        if sample_resolved in reserved:
            raise ValueError(
                "sample_output_path must be distinct from input/output/quarantine/audit"
            )


def merge_and_clean_files(
    input_paths: Sequence[Path],
    output_path: Path,
    quarantine_path: Path,
    *,
    rules: SchemaRuleSpec | None = None,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    tie_breaker_column: str | None = None,
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
    sample_output_path: Path | None = None,
    sample_rows: int = 50,
) -> AuditSummary:
    if sample_rows < 1:
        raise ValueError("sample_rows must be >= 1")
    if not input_paths:
        raise ValueError("At least one input file is required")
    for p in input_paths:
        if not p.exists():
            raise FileNotFoundError(f"Input file not found: {p}")
    _validate_distinct_paths(
        input_paths,
        output_path,
        quarantine_path,
        audit_summary_path,
        sample_output_path,
    )

    tables: list[tuple[str, Sequence[str], Sequence[Sequence[str]]]] = []
    encodings: list[str] = []
    total_input_rows = 0
    for p in input_paths:
        rows_all, enc = _read_tabular_file(p)
        encodings.append(enc)
        if rows_all:
            tables.append((p.name, rows_all[0], rows_all[1:]))
            total_input_rows += len(rows_all) - 1

    encoding_label = ",".join(dict.fromkeys(encodings))
    source_label = ", ".join(p.name for p in input_paths)

    if not tables:
        _atomic_write_text(output_path, "")
        _atomic_write_csv(quarantine_path, [["row_number", "reason", "raw_cells"]])
        summary = AuditSummary(
            input_rows=0,
            clean_rows=0,
            quarantined_rows=0,
            duplicate_rows=0,
            encoding_used=encoding_label,
            formulas_neutralized=0,
        )
        if sample_output_path is not None:
            _atomic_write_text(sample_output_path, "")
        if audit_summary_path is not None:
            _atomic_write_text(
                audit_summary_path, render_audit_summary_md(summary, source_label)
            )
        return summary

    active_rules = rules if rules is not None else SchemaRuleSpec()
    norm_h, valid_indexed, bad_struct = merge_aligned_tables(
        tables, header_aliases=active_rules.header_aliases
    )
    norm_h, valid_after_rules, bad_rules = apply_schema_rules_indexed(
        norm_h, valid_indexed, active_rules
    )
    kept_indexed, dup_r = deduplicate_indexed_rows(
        norm_h,
        valid_after_rules,
        key_columns=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_column,
    )
    clean_data = [row for _, row in kept_indexed]
    formulas_neutralized = 0
    if sanitize_formulas:
        clean_data, formulas_neutralized = sanitize_rows_formulas(clean_data)

    all_bad = [*bad_struct, *bad_rules]
    summary = AuditSummary(
        input_rows=total_input_rows,
        clean_rows=len(clean_data),
        quarantined_rows=len(all_bad),
        duplicate_rows=len(dup_r),
        encoding_used=encoding_label,
        formulas_neutralized=formulas_neutralized,
    )
    if not summary.row_conservation_ok:
        raise RuntimeError("Row conservation invariant violated")

    _atomic_write_csv(output_path, [norm_h, *clean_data])
    if sample_output_path is not None:
        _atomic_write_csv(sample_output_path, [norm_h, *clean_data[:sample_rows]])

    combined_non_clean = sorted([*all_bad, *dup_r], key=lambda item: item[0])
    q_rows: list[Sequence[str | int]] = [["row_number", "reason", "raw_cells"]]
    for r_num, cells, reason in combined_non_clean:
        q_rows.append([r_num, reason, "; ".join(cells)])
    _atomic_write_csv(quarantine_path, q_rows)

    if audit_summary_path is not None:
        _atomic_write_text(
            audit_summary_path, render_audit_summary_md(summary, source_label)
        )
    return summary


def clean_csv_file_with_audit(
    input_path: Path,
    output_path: Path,
    quarantine_path: Path,
    *,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    tie_breaker_column: str | None = None,
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
    sample_output_path: Path | None = None,
    sample_rows: int = 50,
) -> AuditSummary:
    if sample_rows < 1:
        raise ValueError("sample_rows must be >= 1")
    if not input_path.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_path}")
    _validate_distinct_paths(
        (input_path,),
        output_path,
        quarantine_path,
        audit_summary_path,
        sample_output_path,
    )

    rows_all, encoding_used = _read_tabular_file(input_path)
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
        if sample_output_path is not None:
            _atomic_write_text(sample_output_path, "")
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
        tie_breaker_column=tie_breaker_column,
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
    if sample_output_path is not None:
        _atomic_write_csv(sample_output_path, [norm_h, *clean_data[:sample_rows]])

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
    tie_breaker_column: str | None = None,
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
    sample_output_path: Path | None = None,
    sample_rows: int = 50,
) -> tuple[int, int]:
    summary = clean_csv_file_with_audit(
        input_path,
        output_path,
        quarantine_path,
        dedup_keys=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_column,
        sanitize_formulas=sanitize_formulas,
        audit_summary_path=audit_summary_path,
        sample_output_path=sample_output_path,
        sample_rows=sample_rows,
    )
    return summary.clean_rows, summary.quarantined_rows + summary.duplicate_rows
