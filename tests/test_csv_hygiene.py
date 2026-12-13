from base_core.core.csv_hygiene import clean_rows, normalize_header


def test_normalize_header() -> None:
    assert normalize_header("  First Name!! ") == "first_name"
    assert normalize_header("   ") == "unnamed_col"


def test_clean_rows_splits_valid_and_quarantined() -> None:
    headers = ["Full Name", " Email "]
    rows = [[" Alice ", " alice@example.com "], ["", "   "], ["Bob"]]
    norm_h, valid, bad = clean_rows(headers, rows)
    assert norm_h == ["full_name", "email"]
    assert valid == [["Alice", "alice@example.com"]]
    assert len(bad) == 2
    assert bad[0][2] == "empty_row"
    assert bad[1][2] == "column_count_mismatch"
