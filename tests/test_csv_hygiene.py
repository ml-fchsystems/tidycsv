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




def test_clean_rows_golden_fixture_duplicate_headers_and_quarantine() -> None:
    with open("tests/fixtures/messy_contacts_golden.csv", encoding="utf-8") as fh:
        fixture_lines = [line.rstrip("\r\n").split(",") for line in fh]
    headers = fixture_lines[0]
    rows = fixture_lines[1:]
    norm_h, valid, bad = clean_rows(headers, rows)
    assert norm_h == ["full_name", "email", "full_name_2", "unnamed_col"]
    assert valid == [
        ['" Alice "', '" alice@example.com "', '"A2"', '"extra_val"'],
        ['"Carol "', '" carol@example.com "', '"C2"', '""'],
    ]
    assert bad == [
        (2, ["", "", "", ""], "empty_row"),
        (3, ['"Bob"', '"bob@example.com"'], "column_count_mismatch"),
    ]
