import csv
from pathlib import Path

import pytest

from base_core.adapters.job_runner import load_job_spec, main


def test_job_spec_end_to_end_with_relative_inputs_and_cli_overrides(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "client_pkg"
    job_dir.mkdir()
    (job_dir / "a.csv").write_text(
        "SKU,Name,Updated,Price\n"
        "SKU-1,=SUM(A1:A2),03/15/2026,$10.00\n"
        "SKU-2,Widget,03/16/2026,$20.00\n",
        encoding="utf-8",
    )
    (job_dir / "b.csv").write_bytes(
        "Item Code,Name,Updated,Price\nSKU-1,Café Newer,19-Mar-26,PHP 500\n".encode(
            "cp1252"
        )
    )

    ws_root = tmp_path / "ws_from_spec"
    spec_path = job_dir / "job.toml"
    spec_path.write_text(
        f'schema_version = "1.0"\n'
        f'job_id = "acme-toml-01"\n'
        f'inputs = ["a.csv", "b.csv"]\n'
        f'workspace_root = "{ws_root}"\n'
        f'default_currency = "USD"\n'
        f'tie_breaker = "first"\n'
        f'tie_breaker_col = "updated"\n'
        f"sample_rows = 1\n"
        f"retention_days = 14\n"
        f"overwrite_workspace = false\n\n"
        f"[rules]\n"
        f'date_columns = ["updated"]\n'
        f'currency_columns = ["price"]\n'
        f'required_columns = ["sku"]\n'
        f'dedup_keys = ["sku"]\n\n'
        f"[rules.header_aliases]\n"
        f'"Item Code" = "sku"\n',
        encoding="utf-8",
    )

    rc = main(["--spec", str(spec_path)])
    assert rc == 0
    deliv = ws_root / "acme-toml-01" / "deliverables"
    with (deliv / "clean.csv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows == [
        ["sku", "name", "updated", "price"],
        ["SKU-2", "Widget", "2026-03-16", "USD 20.00"],
        ["SKU-1", "Café Newer", "2026-03-19", "PHP 500.00"],
    ]
    with (deliv / "sample_1.csv").open("r", encoding="utf-8", newline="") as fh:
        sample = list(csv.reader(fh))
    assert len(sample) == 2
    purge_txt = (ws_root / "acme-toml-01" / "PURGE_NOTICE.txt").read_text(
        encoding="utf-8"
    )
    assert "Scheduled Purge After (14d):" in purge_txt

    # CLI override (--overwrite-workspace and --sample-rows 2)
    rc2 = main(
        ["--spec", str(spec_path), "--overwrite-workspace", "--sample-rows", "2"]
    )
    assert rc2 == 0
    assert (deliv / "sample_2.csv").is_file()


def test_job_spec_validation_rejects_typos_and_bad_types(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_job_spec(tmp_path / "missing.toml")

    bad_key = tmp_path / "bad_key.toml"
    bad_key.write_text(
        'schema_version = "1.0"\njob_id = "x"\ninputs = ["a.csv"]\ntypo_key = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unknown keys in job spec"):
        load_job_spec(bad_key)

    bad_rule_key = tmp_path / "bad_rule.toml"
    bad_rule_key.write_text(
        'schema_version = "1.0"\njob_id = "x"\ninputs = ["a.csv"]\n'
        '[rules]\ndedup_key = ["sku"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unknown keys in \\[rules\\]"):
        load_job_spec(bad_rule_key)

    bad_bool_int = tmp_path / "bad_bool.toml"
    bad_bool_int.write_text(
        'schema_version = "1.0"\njob_id = "x"\ninputs = ["a.csv"]\nsample_rows = true\n',
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match="must be an integer"):
        load_job_spec(bad_bool_int)

    bad_ver = tmp_path / "bad_ver.toml"
    bad_ver.write_text(
        'schema_version = "2.0"\njob_id = "x"\ninputs = ["a.csv"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsupported job spec schema_version"):
        load_job_spec(bad_ver)

    with pytest.raises(SystemExit) as exc_info:
        main([])
    assert exc_info.value.code == 2
