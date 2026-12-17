from __future__ import annotations

import csv
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable, Sequence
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
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _read_csv_with_encoding_fallback(
    input_path: Path,
) -> tuple[list[list[str]], str]:
    with input_path.open("rb") as fb:
        has_bom = fb.read(3) == b"\xef\xbb\xbf"
    primary_enc = "utf-8-sig" if has_bom else "utf-8"
    try:
        with input_path.open("r", encoding=primary_enc, newline="") as fh:
            return list(csv.reader(fh)), primary_enc
    except UnicodeDecodeError:
        with input_path.open("r", encoding="cp1252", newline="") as fh:
            return list(csv.reader(fh)), "cp1252"


def _col_letters_to_index(cell_ref: str) -> int:
    idx = 0
    for ch in cell_ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(idx - 1, 0)


def _parse_xlsx_sheet_xml(
    sheet_root: ET.Element,
    shared_strings: Sequence[str],
) -> list[list[str]]:
    rows: list[list[str]] = []
    sheet_data = sheet_root.find(f"{_XLSX_NS}sheetData")
    if sheet_data is None:
        return rows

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
    return rows


def _discover_xlsx_sheet_entries(
    zf: zipfile.ZipFile,
    names: set[str],
) -> list[tuple[str, str]]:
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_targets: dict[str, str] = {}
        for rel in rels_root.findall(f"{_PKG_REL_NS}Relationship"):
            r_id = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "").lstrip("/")
            if r_id and target:
                norm_target = target if target.startswith("xl/") else f"xl/{target}"
                rel_targets[r_id] = norm_target

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheets_el = wb_root.find(f"{_XLSX_NS}sheets")
        if sheets_el is not None:
            entries: list[tuple[str, str]] = []
            for sheet_el in sheets_el.findall(f"{_XLSX_NS}sheet"):
                tab_name = sheet_el.attrib.get("name", "")
                r_id = sheet_el.attrib.get(f"{_REL_NS}id", "")
                target_path = rel_targets.get(r_id, "")
                if tab_name and target_path in names:
                    entries.append((tab_name, target_path))
            if entries:
                return entries

    fallback = sorted(
        n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
    )
    return [(f"Sheet{i}", path) for i, path in enumerate(fallback, start=1)]


def _read_xlsx_sheets(
    input_path: Path,
    *,
    sheet_names: Sequence[str] = (),
    all_sheets: bool = False,
) -> list[tuple[str, list[list[str]], str]]:
    if sheet_names and all_sheets:
        raise ValueError("Cannot specify both xlsx_sheets and xlsx_all_sheets")
    with zipfile.ZipFile(input_path, "r") as zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{_XLSX_NS}si"):
                parts = [t.text or "" for t in si.iter(f"{_XLSX_NS}t")]
                shared_strings.append("".join(parts))

        entries = _discover_xlsx_sheet_entries(zf, names)
        if not entries:
            return []

        if not sheet_names and not all_sheets:
            _, target_path = entries[0]
            rows = _parse_xlsx_sheet_xml(
                ET.fromstring(zf.read(target_path)), shared_strings
            )
            return [(input_path.name, rows, "xlsx")]

        if all_sheets:
            selected = entries
        else:
            by_name = dict(entries)
            available = ", ".join(name for name, _ in entries)
            selected = []
            for req in sheet_names:
                if req not in by_name:
                    raise ValueError(
                        f"Sheet {req!r} not found in {input_path.name}; "
                        f"available: {available}"
                    )
                selected.append((req, by_name[req]))

        out: list[tuple[str, list[list[str]], str]] = []
        for tab_name, target_path in selected:
            rows = _parse_xlsx_sheet_xml(
                ET.fromstring(zf.read(target_path)), shared_strings
            )
            out.append((f"{input_path.name}[{tab_name}]", rows, "xlsx"))
        return out


def _read_xlsx_first_sheet(input_path: Path) -> tuple[list[list[str]], str]:
    sheets = _read_xlsx_sheets(input_path)
    if not sheets:
        return [], "xlsx"
    _, rows, enc = sheets[0]
    return rows, enc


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
    rows: Iterable[Sequence[str | int]],
) -> None:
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
            writer = csv.writer(handle)
            writer.writerows(rows)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
        raise


def _iter_table_rows(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> Iterable[Sequence[str | int]]:
    yield header
    yield from rows


def _iter_quarantine_rows(
    records: Sequence[tuple[int, list[str], str]],
) -> Iterable[Sequence[str | int]]:
    yield ("row_number", "reason", "raw_cells")
    for r_num, cells, reason in records:
        yield (r_num, reason, "; ".join(cells))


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
    xlsx_sheets: Sequence[str] = (),
    xlsx_all_sheets: bool = False,
) -> AuditSummary:
    if sample_rows < 1:
        raise ValueError("sample_rows must be >= 1")
    if xlsx_sheets and xlsx_all_sheets:
        raise ValueError("Cannot specify both xlsx_sheets and xlsx_all_sheets")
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
        if p.suffix.lower() == ".xlsx":
            sheet_tables = _read_xlsx_sheets(
                p, sheet_names=xlsx_sheets, all_sheets=xlsx_all_sheets
            )
            encodings.append("xlsx")
            for src_label, rows_all, _ in sheet_tables:
                if rows_all:
                    tables.append((src_label, rows_all[0], rows_all[1:]))
                    total_input_rows += len(rows_all) - 1
        else:
            rows_all, enc = _read_tabular_file(p)
            encodings.append(enc)
            if rows_all:
                tables.append((p.name, rows_all[0], rows_all[1:]))
                total_input_rows += len(rows_all) - 1
            del rows_all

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
    del tables

    norm_h, valid_after_rules, bad_rules = apply_schema_rules_indexed(
        norm_h, valid_indexed, active_rules
    )
    del valid_indexed

    kept_indexed, dup_r = deduplicate_indexed_rows(
        norm_h,
        valid_after_rules,
        key_columns=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_column,
    )
    del valid_after_rules

    clean_data = [row for _, row in kept_indexed]
    del kept_indexed

    formulas_neutralized = 0
    if sanitize_formulas:
        clean_data, formulas_neutralized = sanitize_rows_formulas(clean_data)

    all_bad = [*bad_struct, *bad_rules]
    del bad_struct, bad_rules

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

    _atomic_write_csv(output_path, _iter_table_rows(norm_h, clean_data))
    if sample_output_path is not None:
        _atomic_write_csv(
            sample_output_path, _iter_table_rows(norm_h, clean_data[:sample_rows])
        )
    del clean_data

    combined_non_clean = sorted([*all_bad, *dup_r], key=lambda item: item[0])
    del all_bad, dup_r
    _atomic_write_csv(quarantine_path, _iter_quarantine_rows(combined_non_clean))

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
    del rows_all

    kept_indexed, dup_r = deduplicate_indexed_rows(
        norm_h,
        valid_indexed,
        key_columns=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_column,
    )
    del valid_indexed

    clean_data = [row for _, row in kept_indexed]
    del kept_indexed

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

    _atomic_write_csv(output_path, _iter_table_rows(norm_h, clean_data))
    if sample_output_path is not None:
        _atomic_write_csv(
            sample_output_path, _iter_table_rows(norm_h, clean_data[:sample_rows])
        )
    del clean_data

    combined_non_clean = sorted([*bad_r, *dup_r], key=lambda item: item[0])
    del bad_r, dup_r
    _atomic_write_csv(quarantine_path, _iter_quarantine_rows(combined_non_clean))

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
