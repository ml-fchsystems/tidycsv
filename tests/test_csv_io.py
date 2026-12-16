from pathlib import Path

from base_core.core.csv_hygiene import clean_rows, normalize_header


def test_normalize_header() -> None:
    assert normalize_header("  Full Name!! ") == "full_name"
    assert normalize_header("   ") == "unnamed_col"


def test_clean_rows_quarantines_bad_rows() -> None:
    headers, valid, quarantined = clean_rows(
        ["Name", "Email"],
        [
            [" Alice ", " a@b.com "],
            ["", "  "],
            ["only_one_col"],
        ],
    )
    assert headers == ["name", "email"]
    assert valid == [["Alice", "a@b.com"]]
    assert quarantined == [
        (2, ["", ""], "empty_row"),
        (3, ["only_one_col"], "column_count_mismatch"),
    ]


def test_clean_rows_deduplicates_headers() -> None:
    h, v, q_rows = clean_rows(
        ["Email", "email", "Email"],
        [["1", "2", "3"]],
    )
    assert h == ["email", "email_2", "email_3"]
    assert v == [["1", "2", "3"]] and q_rows == []


def test_clean_csv_file_rejects_in_place_overwrite(tmp_path: Path) -> None:
    import pytest

    from base_core.adapters.csv_io import clean_csv_file

    src = tmp_path / "data.csv"
    src.write_text("Name,Age\nAda,30\n", encoding="utf-8")
    q = tmp_path / "quarantine.csv"
    with pytest.raises(ValueError, match="in-place"):
        clean_csv_file(src, src, q)
