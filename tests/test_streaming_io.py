import csv
import zipfile
from pathlib import Path

import pytest

from base_core.adapters.cli import main as cli_main
from base_core.adapters.csv_io import merge_and_clean_files
from base_core.adapters.job_runner import main as job_main
from base_core.adapters.streaming_io import stream_merge_and_clean_files
from base_core.core.normalizers import SchemaRuleSpec


def _write_xlsx(target: Path, rows: list[list[str]]) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    row_xml: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells = [
            f'<c r="{chr(ord("A") + c_idx)}{r_idx}" t="inlineStr">'
            f"<is><t>{val}</t></is></c>"
            for c_idx, val in enumerate(row)
        ]
        row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>{"".join(row_xml)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


@pytest.mark.parametrize(
    ("tie_breaker", "tie_breaker_col"),
    [
        ("first", None),
        ("last", None),
        ("first", "updated"),
        ("last", "updated"),
    ],
)
def test_streaming_matches_in_memory_clean_output_across_modes(
    tmp_path: Path,
    tie_breaker: str,
    tie_breaker_col: str | None,
) -> None:
    f1 = tmp_path / "a_bom.csv"
    f1.write_bytes(
        b"\xef\xbb\xbfSKU,Name,Updated,Price\n"
        b"SKU-1,=1+1,03/15/2026,$10.00\n"
        b"SKU-2,Alpha,03/16/2026,$20.00\n"
        b",,,\n"
        b"SKU-BAD,BadDate,99/99/2026,$5.00\n"
    )
    f2 = tmp_path / "b_cp1252.csv"
    f2.write_bytes(
        "Item Code,Name,Updated,Price\n"
        "sku-1,Café Update,19-Mar-26,PHP 500\n"
        "SKU-1,Café SameDate,19-Mar-26,PHP 550\n"
        "SKU-SHORT,Broken\n".encode("cp1252")
    )
    f3 = tmp_path / "c.xlsx"
    _write_xlsx(
        f3,
        [
            ["SKU", "Name", "Updated", "Price", "Warehouse"],
            ["SKU-3", "Flask", "2026-03-20", "₱900", "MNL"],
        ],
    )
    rules = SchemaRuleSpec(
        header_aliases={"Item Code": "sku"},
        date_columns=("updated",),
        currency_columns=("price",),
        required_columns=("sku",),
    )

    mem_dir = tmp_path / "mem"
    str_dir = tmp_path / "str"
    mem_summary = merge_and_clean_files(
        [f1, f2, f3],
        mem_dir / "clean.csv",
        mem_dir / "q.csv",
        rules=rules,
        dedup_keys=("sku",),
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_col,
        sanitize_formulas=True,
        sample_output_path=mem_dir / "sample.csv",
        sample_rows=2,
        audit_summary_path=mem_dir / "audit.md",
    )
    str_summary = stream_merge_and_clean_files(
        [f1, f2, f3],
        str_dir / "clean.csv",
        str_dir / "q.csv",
        rules=rules,
        dedup_keys=("sku",),
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_col,
        sanitize_formulas=True,
        sample_output_path=str_dir / "sample.csv",
        sample_rows=2,
        audit_summary_path=str_dir / "audit.md",
    )

    assert str_summary == mem_summary
    assert str_summary.row_conservation_ok
    assert (str_dir / "clean.csv").read_text(encoding="utf-8") == (
        mem_dir / "clean.csv"
    ).read_text(encoding="utf-8")
    assert (str_dir / "sample.csv").read_text(encoding="utf-8") == (
        mem_dir / "sample.csv"
    ).read_text(encoding="utf-8")
    assert not list(str_dir.glob("*.sqlite"))
    assert not list(str_dir.glob("*.tmp"))


def test_streaming_cli_and_job_spec_flag_and_xlsm_rejection(tmp_path: Path) -> None:
    src = tmp_path / "sales.csv"
    src.write_text(
        "SKU,Price\nA1,$10\na1,$20\nB2,$30\n",
        encoding="utf-8",
    )
    rc = cli_main(
        [
            str(src),
            str(tmp_path / "out.csv"),
            str(tmp_path / "q.csv"),
            "--dedup-key",
            "sku",
            "--streaming",
            "--audit-md",
            str(tmp_path / "audit.md"),
        ]
    )
    assert rc == 0
    with (tmp_path / "out.csv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows == [["sku", "price"], ["A1", "$10"], ["B2", "$30"]]

    ws_root = tmp_path / "jobs"
    spec = tmp_path / "job.toml"
    spec.write_text(
        f'schema_version = "1.0"\n'
        f'job_id = "stream-job-1"\n'
        f'inputs = ["sales.csv"]\n'
        f'workspace_root = "{ws_root}"\n'
        f"streaming = true\n"
        f'[rules]\ndedup_keys = ["sku"]\n',
        encoding="utf-8",
    )
    assert job_main(["--spec", str(spec)]) == 0
    assert (ws_root / "stream-job-1" / "deliverables" / "clean.csv").is_file()

    xlsm = tmp_path / "bad.xlsm"
    xlsm.write_bytes(b"fake")
    with pytest.raises(ValueError, match="macro-enabled .xlsm"):
        stream_merge_and_clean_files([xlsm], tmp_path / "o.csv", tmp_path / "q2.csv")
