import csv
import datetime as dt
import zipfile
from pathlib import Path

import pytest

from base_core.adapters.cli import main
from base_core.adapters.csv_io import clean_csv_file_with_audit
from base_core.core.csv_hygiene import deduplicate_indexed_rows
from base_core.core.normalizers import normalize_date_iso


def _write_numeric_date_xlsx(target: Path, rows: list[list[tuple[str, str]]]) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells: list[str] = []
        for c_idx, (kind, val) in enumerate(row):
            col = chr(ord("A") + c_idx)
            if kind == "n":
                cells.append(f'<c r="{col}{r_idx}"><v>{val}</v></c>')
            else:
                cells.append(
                    f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>'
                )
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>{"".join(row_xml_parts)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


def test_excel_serial_date_matches_gregorian_calendar_and_rejects_ambiguous() -> None:
    epoch = dt.date(1899, 12, 30)
    for serial in (20000, 25569, 36585, 45351, 46096, 46096, 73050):
        expected = (epoch + dt.timedelta(days=serial)).isoformat()
        assert normalize_date_iso(str(serial)) == expected
        assert normalize_date_iso(f"{serial}.75") == expected
    assert normalize_date_iso("46096") == "2026-03-15"
    assert normalize_date_iso("45351") == "2024-02-29"
    assert normalize_date_iso("2026") is None
    assert normalize_date_iso("60") is None
    assert normalize_date_iso("99999") is None


def test_deduplicate_by_tie_breaker_column_latest_then_first_or_last() -> None:
    headers = ["sku", "updated_at", "label"]
    indexed = [
        (1, ["SKU-1", "2026-03-15", "older"]),
        (2, ["SKU-1", "2026-03-19", "latest_first"]),
        (3, ["SKU-1", "2026-03-19", "latest_second"]),
        (4, ["SKU-2", "", "blank_date"]),
        (5, ["SKU-2", "2026-01-01", "has_date"]),
    ]
    kept_first, dups_first = deduplicate_indexed_rows(
        headers,
        indexed,
        key_columns=("sku",),
        tie_breaker="first",
        tie_breaker_column="updated_at",
    )
    assert kept_first == [
        (2, ["SKU-1", "2026-03-19", "latest_first"]),
        (5, ["SKU-2", "2026-01-01", "has_date"]),
    ]
    assert [r_num for r_num, _, _ in dups_first] == [1, 3, 4]

    kept_last, dups_last = deduplicate_indexed_rows(
        headers,
        indexed,
        key_columns=("sku",),
        tie_breaker="last",
        tie_breaker_column="Updated At",
    )
    assert kept_last == [
        (3, ["SKU-1", "2026-03-19", "latest_second"]),
        (5, ["SKU-2", "2026-01-01", "has_date"]),
    ]
    assert [r_num for r_num, _, _ in dups_last] == [1, 2, 4]

    with pytest.raises(ValueError, match="Unknown tie-breaker column"):
        deduplicate_indexed_rows(
            headers, indexed, key_columns=("sku",), tie_breaker_column="missing"
        )


def test_cli_xlsx_serial_date_tie_breaker_col_and_sample_csv(tmp_path: Path) -> None:
    xlsx_in = tmp_path / "export.xlsx"
    _write_numeric_date_xlsx(
        xlsx_in,
        [
            [("s", "SKU"), ("s", "Updated At"), ("s", "Price")],
            [("s", "A1"), ("n", "46095"), ("s", "$10")],
            [("s", "A1"), ("n", "46096"), ("s", "$12")],
            [("s", "B2"), ("n", "46097"), ("s", "$20")],
            [("s", "C3"), ("n", "46098"), ("s", "$30")],
        ],
    )
    out = tmp_path / "clean.csv"
    bad = tmp_path / "quarantine.csv"
    sample = tmp_path / "sample.csv"
    audit = tmp_path / "audit.md"

    rc = main(
        [
            str(xlsx_in),
            str(out),
            str(bad),
            "--date-col",
            "updated_at",
            "--currency-col",
            "price",
            "--dedup-key",
            "sku",
            "--tie-breaker-col",
            "updated_at",
            "--tie-breaker",
            "first",
            "--sample-csv",
            str(sample),
            "--sample-rows",
            "2",
            "--audit-md",
            str(audit),
        ]
    )
    assert rc == 0
    with out.open("r", encoding="utf-8", newline="") as fh:
        clean_rows = list(csv.reader(fh))
    assert clean_rows == [
        ["sku", "updated_at", "price"],
        ["A1", "2026-03-15", "USD 12.00"],
        ["B2", "2026-03-16", "USD 20.00"],
        ["C3", "2026-03-17", "USD 30.00"],
    ]
    with sample.open("r", encoding="utf-8", newline="") as fh:
        sample_rows = list(csv.reader(fh))
    assert len(sample_rows) == 3  # header + 2 sample rows
    assert "**Row conservation (`4 == 4`):** `PASS`" in audit.read_text(
        encoding="utf-8"
    )

    with pytest.raises(ValueError, match="sample_output_path"):
        clean_csv_file_with_audit(
            xlsx_in, out, bad, sample_output_path=out, sample_rows=2
        )
    with pytest.raises(ValueError, match="sample_rows"):
        clean_csv_file_with_audit(
            xlsx_in, out, bad, sample_output_path=sample, sample_rows=0
        )
