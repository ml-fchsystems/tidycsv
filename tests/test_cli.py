from pathlib import Path

from base_core.adapters.cli import main


def test_cli_main(tmp_path: Path) -> None:
    src = tmp_path / "in.csv"
    out = tmp_path / "out.csv"
    bad = tmp_path / "bad.csv"
    src.write_text("Name,Email\n Ada , ada@example.com \n", encoding="utf-8")
    code = main([str(src), str(out), str(bad)])
    assert code == 0
    assert out.exists()
    assert bad.exists()
