import csv
import zipfile
from pathlib import Path

import pytest

from base_core.adapters.cli import main as cli_main
from base_core.adapters.csv_io import merge_and_clean_files
from base_core.adapters.job_runner import main as job_main
from base_core.adapters.streaming_io import stream_merge_and_clean_files
from base_core.core.normalizers import SchemaRuleSpec


def _write_multisheet_xlsx(
    target: Path,
    sheets: list[tuple[str, list[list[str]]]],
) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def _intern(text: str) -> int:
        if text not in shared_idx:
            shared_idx[text] = len(shared)
            shared.append(text)
        return shared_idx[text]

    def _esc(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    wb_sheet_tags: list[str] = []
    rel_tags: list[str] = []
    sheet_xmls: list[tuple[str, str]] = []

    for idx, (tab_name, rows) in enumerate(sheets, start=1):
        r_id = f"rId{idx}"
        wb_sheet_tags.append(
            f'<sheet name="{_esc(tab_name)}" sheetId="{idx}" r:id="{r_id}"/>'
        )
        rel_tags.append(
            f'<Relationship Id="{r_id}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        row_xml: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cells = [
                f'<c r="{chr(ord("A") + c_idx)}{r_idx}" t="s"><v>{_intern(val)}</v></c>'
                for c_idx, val in enumerate(row)
            ]
            row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        sheet_xmls.append(
            (
                f"xl/worksheets/sheet{idx}.xml",
                (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    f'<worksheet xmlns="{ns}">'
                    f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>"
                ),
            )
        )

    ss_items = "".join(f"<si><t>{_esc(s)}</t></si>" for s in shared)
    ss_xml = f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{ns}">{ss_items}</sst>'
    wb_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{ns}" xmlns:r="{r_ns}">'
        f"<sheets>{''.join(wb_sheet_tags)}</sheets></workbook>"
    )
    rels_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{pkg_rel_ns}">{"".join(rel_tags)}</Relationships>'
    )

    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        for path_in_zip, content in sheet_xmls:
            zf.writestr(path_in_zip, content)


def test_multisheet_selection_all_sheets_and_streaming_parity(tmp_path: Path) -> None:
    wb = tmp_path / "catalog.xlsx"
    _write_multisheet_xlsx(
        wb,
        [
            (
                "Inventory",
                [
                    ["SKU", "Price", "Updated"],
                    ["SKU-1", "$10.00", "03/15/2026"],
                    ["SKU-2", "$25.00", "03/16/2026"],
                ],
            ),
            (
                "Returns",
                [
                    ["Item Code", "Price", "Updated", "Reason"],
                    ["SKU-1", "PHP 500", "19-Mar-26", "Damaged"],
                    ["SKU-BAD", "BROKEN"],
                ],
            ),
            (
                "Notes",
                [
                    ["SKU", "Price", "Updated"],
                    ["SKU-9", "$99.00", "2026-03-20"],
                ],
            ),
        ],
    )
    rules = SchemaRuleSpec(
        header_aliases={"Item Code": "sku"},
        date_columns=("updated",),
        currency_columns=("price",),
    )

    # 1. Select only Inventory + Returns (skip Notes)
    mem_sel = merge_and_clean_files(
        [wb],
        tmp_path / "sel_out.csv",
        tmp_path / "sel_q.csv",
        rules=rules,
        dedup_keys=("sku",),
        tie_breaker_column="updated",
        xlsx_sheets=("Inventory", "Returns"),
    )
    assert mem_sel.input_rows == 4
    assert mem_sel.clean_rows == 2
    assert mem_sel.quarantined_rows == 1
    assert mem_sel.duplicate_rows == 1
    q_text = (tmp_path / "sel_q.csv").read_text(encoding="utf-8")
    assert "catalog.xlsx[Returns]:2:column_count_mismatch" in q_text
    assert "SKU-9" not in (tmp_path / "sel_out.csv").read_text(encoding="utf-8")

    # 2. All sheets: in-memory vs streaming exact parity
    mem_all = merge_and_clean_files(
        [wb],
        tmp_path / "mem_all.csv",
        tmp_path / "mem_all_q.csv",
        rules=rules,
        dedup_keys=("sku",),
        tie_breaker_column="updated",
        xlsx_all_sheets=True,
    )
    str_all = stream_merge_and_clean_files(
        [wb],
        tmp_path / "str_all.csv",
        tmp_path / "str_all_q.csv",
        rules=rules,
        dedup_keys=("sku",),
        tie_breaker_column="updated",
        xlsx_all_sheets=True,
    )
    assert mem_all == str_all
    assert mem_all.clean_rows == 3
    assert (tmp_path / "mem_all.csv").read_text(encoding="utf-8") == (
        tmp_path / "str_all.csv"
    ).read_text(encoding="utf-8")

    # 3. Missing sheet & conflicting flags raise clear ValueError
    with pytest.raises(ValueError, match="available: Inventory, Returns, Notes"):
        merge_and_clean_files(
            [wb], tmp_path / "e1.csv", tmp_path / "eq1.csv", xlsx_sheets=("Nope",)
        )
    with pytest.raises(ValueError, match="Cannot specify both"):
        merge_and_clean_files(
            [wb],
            tmp_path / "e2.csv",
            tmp_path / "eq2.csv",
            xlsx_sheets=("Inventory",),
            xlsx_all_sheets=True,
        )


def test_multisheet_cli_and_job_spec(tmp_path: Path) -> None:
    wb = tmp_path / "tabs.xlsx"
    _write_multisheet_xlsx(
        wb,
        [
            ("First", [["SKU", "Qty"], ["A1", "10"]]),
            ("Second", [["SKU", "Qty"], ["B2", "20"]]),
        ],
    )
    rc = cli_main(
        [
            str(wb),
            str(tmp_path / "cli_out.csv"),
            str(tmp_path / "cli_q.csv"),
            "--all-sheets",
            "--streaming",
        ]
    )
    assert rc == 0
    with (tmp_path / "cli_out.csv").open("r", encoding="utf-8", newline="") as fh:
        assert list(csv.reader(fh)) == [["sku", "qty"], ["A1", "10"], ["B2", "20"]]

    ws_root = tmp_path / "ws"
    spec = tmp_path / "job.toml"
    spec.write_text(
        f'schema_version = "1.0"\n'
        f'job_id = "xlsx-tabs-01"\n'
        f'inputs = ["tabs.xlsx"]\n'
        f'workspace_root = "{ws_root}"\n'
        f'xlsx_sheets = ["Second"]\n',
        encoding="utf-8",
    )
    assert job_main(["--spec", str(spec)]) == 0
    with (ws_root / "xlsx-tabs-01" / "deliverables" / "clean.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        assert list(csv.reader(fh)) == [["sku", "qty"], ["B2", "20"]]
