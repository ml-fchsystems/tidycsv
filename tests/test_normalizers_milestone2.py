import zipfile
from pathlib import Path

import pytest

from base_core.adapters.cli import main
from base_core.adapters.csv_io import merge_and_clean_files
from base_core.core.normalizers import (
    SchemaRuleSpec,
    apply_header_aliases,
    apply_schema_rules_indexed,
    normalize_currency,
    normalize_date_iso,
)


def _write_minimal_xlsx(target: Path, rows: list[list[str]]) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cell_parts: list[str] = []
        for c_idx, val in enumerate(row):
            col_letter = chr(ord("A") + c_idx)
            escaped = (
                val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )
            cell_parts.append(
                f'<c r="{col_letter}{r_idx}" t="inlineStr">'
                f"<is><t>{escaped}</t></is></c>"
            )
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_parts)}</row>')
    sheet_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>{"".join(row_xml_parts)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def test_normalize_date_iso_formats_and_leap_years() -> None:
    assert normalize_date_iso("2026-03-15") == "2026-03-15"
    assert normalize_date_iso("2026/3/5") == "2026-03-05"
    assert normalize_date_iso("03/15/2026") == "2026-03-15"
    assert normalize_date_iso("15-Mar-26") == "2026-03-15"
    assert normalize_date_iso("29-Feb-2024") == "2024-02-29"
    assert normalize_date_iso("29-Feb-2025") is None
    assert normalize_date_iso("13/01/2026") is None
    assert normalize_date_iso("bad-date") is None


def test_normalize_currency_formats_and_rejects_invalid() -> None:
    assert normalize_currency("$1,250.00") == ("USD", "1250.00")
    assert normalize_currency("PHP 63,900") == ("PHP", "63900.00")
    assert normalize_currency("₱99.5") == ("PHP", "99.50")
    assert normalize_currency("EUR 12") == ("EUR", "12.00")
    assert normalize_currency("1,200", default_currency="PHP") == ("PHP", "1200.00")
    assert normalize_currency("TBD") is None
    assert normalize_currency("$1,2,3") is None


def test_apply_header_aliases_and_schema_rules() -> None:
    headers = apply_header_aliases(
        [" Cust_Email ", "Order Date", "Price"],
        {"Cust_Email": "customer_email"},
    )
    assert headers == ["customer_email", "order_date", "price"]
    rules = SchemaRuleSpec(
        date_columns=("order_date",),
        currency_columns=("price",),
        required_columns=("customer_email",),
    )
    _, valid, bad = apply_schema_rules_indexed(
        headers,
        [
            (1, ["ada@example.com", "03/15/2026", "$1,250.00"]),
            (2, ["", "03/15/2026", "$10"]),
            (3, ["bob@example.com", "31-Feb-26", "$10"]),
            (4, ["carol@example.com", "15-Mar-26", "NOT_A_PRICE"]),
        ],
        rules,
    )
    assert valid == [(1, ["ada@example.com", "2026-03-15", "USD 1250.00"])]
    assert [reason for _, _, reason in bad] == [
        "missing_required:customer_email",
        "invalid_date:order_date",
        "invalid_currency:price",
    ]


def test_merge_mixed_utf8_cp1252_xlsx_and_reject_xlsm(tmp_path: Path) -> None:
    f_utf8 = tmp_path / "supplier_a.csv"
    f_utf8.write_text(
        "SKU,Product Name,Updated,Price\n"
        'SKU-1,"Widget, Deluxe",03/15/2026,"$1,250.00"\n'
        'SKU-BAD,"Broken Date",99/99/2026,"$10.00"\n',
        encoding="utf-8",
    )
    f_cp1252 = tmp_path / "supplier_b.csv"
    f_cp1252.write_bytes(
        "Item Code,Product Name,Updated,Price\n"
        "SKU-1,Café Set,15-Mar-26,PHP 63,900\n"
        'SKU-2,José Mug,16-Mar-26,"PHP 63,900"\n'.encode("cp1252")
    )
    f_xlsx = tmp_path / "supplier_c.xlsx"
    _write_minimal_xlsx(
        f_xlsx,
        [
            ["SKU", "Product Name", "Updated", "Price", "Warehouse"],
            ["SKU-3", "=SUM(A1:A2)", "2026-03-17", "₱450", "MNL"],
        ],
    )

    out = tmp_path / "clean_inventory.csv"
    bad = tmp_path / "quarantine_rows.csv"
    audit = tmp_path / "audit_summary.md"

    rc = main(
        [
            str(f_utf8),
            str(out),
            str(bad),
            "--extra-input",
            str(f_cp1252),
            "--extra-input",
            str(f_xlsx),
            "--rename",
            "Item Code=sku",
            "--date-col",
            "updated",
            "--currency-col",
            "price",
            "--dedup-key",
            "sku",
            "--tie-breaker",
            "first",
            "--sanitize-formulas",
            "--audit-md",
            str(audit),
        ]
    )
    assert rc == 0
    out_text = out.read_text(encoding="utf-8")
    assert "sku,product_name,updated,price,warehouse" in out_text
    assert "USD 1250.00" in out_text
    assert "PHP 63900.00" in out_text
    assert "'=SUM(A1:A2)" in out_text
    assert "PHP 450.00" in out_text
    q_text = bad.read_text(encoding="utf-8")
    assert "invalid_date:updated" in q_text
    assert "column_count_mismatch" in q_text
    assert "**Row conservation (`5 == 5`):** `PASS`" in audit.read_text(
        encoding="utf-8"
    )

    xlsm = tmp_path / "macro.xlsm"
    xlsm.write_bytes(b"fake")
    with pytest.raises(ValueError, match="macro-enabled .xlsm"):
        merge_and_clean_files([xlsm], tmp_path / "o.csv", tmp_path / "q.csv")
