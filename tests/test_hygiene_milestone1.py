from pathlib import Path

import pytest

from base_core.adapters.cli import main
from base_core.adapters.csv_io import clean_csv_file_with_audit
from base_core.core.csv_hygiene import (
    AuditSummary,
    deduplicate_indexed_rows,
    render_audit_summary_md,
    sanitize_formula_cell,
)


def test_sanitize_formula_cell_neutralizes_dangerous_prefixes() -> None:
    for payload in ("=1+1", "+cmd|' /C calc'!A0", "-2+3", "@SUM(A1:A2)"):
        safe, changed = sanitize_formula_cell(payload)
        assert changed is True
        assert safe == f"'{payload}"
    plain, changed = sanitize_formula_cell("Normal SKU-001")
    assert changed is False
    assert plain == "Normal SKU-001"


def test_deduplicate_indexed_rows_first_and_last_tie_breakers() -> None:
    headers = ["sku", "store", "qty"]
    indexed = [
        (1, ["SKU-1", "PH", "10"]),
        (2, ["sku-1", "ph", "25"]),
        (3, ["SKU-2", "PH", "5"]),
    ]
    kept_first, dup_first = deduplicate_indexed_rows(
        headers, indexed, key_columns=("sku", "store"), tie_breaker="first"
    )
    assert kept_first == [(1, ["SKU-1", "PH", "10"]), (3, ["SKU-2", "PH", "5"])]
    assert dup_first == [(2, ["sku-1", "ph", "25"], "duplicate_key")]

    kept_last, dup_last = deduplicate_indexed_rows(
        headers, indexed, key_columns=("SKU", "Store"), tie_breaker="last"
    )
    assert kept_last == [(2, ["sku-1", "ph", "25"]), (3, ["SKU-2", "PH", "5"])]
    assert dup_last == [(1, ["SKU-1", "PH", "10"], "duplicate_key")]


def test_deduplicate_rejects_unknown_key_or_tie_breaker() -> None:
    with pytest.raises(ValueError, match="Unsupported tie_breaker"):
        deduplicate_indexed_rows(["sku"], [], key_columns=("sku",), tie_breaker="mid")
    with pytest.raises(ValueError, match="Unknown deduplication key column"):
        deduplicate_indexed_rows(["sku"], [], key_columns=("missing_col",))


def test_encoding_fallback_cp1252_and_utf8_bom(tmp_path: Path) -> None:
    cp1252_in = tmp_path / "win1252.csv"
    cp1252_in.write_bytes("Name,Notes\nJosé,Café\n".encode("cp1252"))
    summary = clean_csv_file_with_audit(
        cp1252_in, tmp_path / "out1.csv", tmp_path / "q1.csv"
    )
    assert summary.encoding_used == "cp1252"
    assert summary.clean_rows == 1
    assert "José" in (tmp_path / "out1.csv").read_text(encoding="utf-8")

    bom_in = tmp_path / "bom.csv"
    bom_in.write_bytes(b"\xef\xbb\xbfName,Notes\nAda,OK\n")
    bom_summary = clean_csv_file_with_audit(
        bom_in, tmp_path / "out2.csv", tmp_path / "q2.csv"
    )
    assert bom_summary.encoding_used == "utf-8-sig"
    assert (tmp_path / "out2.csv").read_text(encoding="utf-8").startswith("name,notes")


def test_cli_dedup_formula_sanitization_audit_and_atomic_cleanup(
    tmp_path: Path,
) -> None:
    src = tmp_path / "raw.csv"
    out = tmp_path / "clean.csv"
    bad = tmp_path / "quarantine.csv"
    audit = tmp_path / "audit_summary.md"
    src.write_text(
        'SKU,Name\nA1,=HYPERLINK("http://bad")\na1,Updated Item\n,\nB2,Safe Item\n',
        encoding="utf-8",
    )
    rc = main(
        [
            str(src),
            str(out),
            str(bad),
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
    assert "'=HYPERLINK" in out.read_text(encoding="utf-8")
    q_text = bad.read_text(encoding="utf-8")
    assert "duplicate_key" in q_text
    assert "empty_row" in q_text
    audit_text = audit.read_text(encoding="utf-8")
    assert "**Row conservation (`4 == 4`):** `PASS`" in audit_text
    assert not list(tmp_path.glob("*.tmp"))


def test_path_collision_guards_and_audit_renderer(tmp_path: Path) -> None:
    src = tmp_path / "a.csv"
    out = tmp_path / "b.csv"
    src.write_text("Name\nAda\n", encoding="utf-8")
    with pytest.raises(ValueError, match="distinct"):
        clean_csv_file_with_audit(src, out, out)
    with pytest.raises(ValueError, match="audit_summary_path"):
        clean_csv_file_with_audit(src, out, tmp_path / "q.csv", audit_summary_path=out)
    broken = AuditSummary(5, 1, 1, 1, "utf-8", 0)
    assert not broken.row_conservation_ok
    assert "`FAIL`" in render_audit_summary_md(broken, "sample.csv")
