from pathlib import Path

from base_core.adapters.csv_io import clean_csv_file


def test_clean_csv_file(tmp_path: Path) -> None:
    src = tmp_path / "in.csv"
    out = tmp_path / "out.csv"
    bad = tmp_path / "bad.csv"
    src.write_text("Full Name, Email\n Alice , a@b.com \n,  \n", encoding="utf-8")
    v, q = clean_csv_file(src, out, bad)
    assert (v, q) == (1, 1)
    assert "full_name,email" in out.read_text(encoding="utf-8")
