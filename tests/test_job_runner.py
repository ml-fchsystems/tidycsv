from pathlib import Path

import pytest

from base_core.adapters.job_runner import main, run_isolated_client_job
from base_core.core.verifier import sha256_bytes


def test_job_runner_refuses_git_repo_windows_mount_and_bad_job_id(
    tmp_path: Path,
) -> None:
    sample_in = tmp_path / "in.csv"
    sample_in.write_text("SKU,Price\nA1,$10\n", encoding="utf-8")

    fake_repo = tmp_path / "fake_git_repo"
    (fake_repo / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="inside a Git repository"):
        run_isolated_client_job(
            job_id="job-1",
            input_paths=[sample_in],
            workspace_root=fake_repo / "nested",
        )

    with pytest.raises(ValueError, match="Windows mount"):
        run_isolated_client_job(
            job_id="job-1",
            input_paths=[sample_in],
            workspace_root=Path("/mnt/c/temp/jobs"),
        )

    with pytest.raises(ValueError, match="Invalid job_id"):
        run_isolated_client_job(
            job_id="../escape",
            input_paths=[sample_in],
            workspace_root=tmp_path / "jobs",
        )


def test_job_runner_packages_verified_deliverables_checksums_and_purge_notice(
    tmp_path: Path,
) -> None:
    raw_dir = tmp_path / "client_raw"
    raw_dir.mkdir()
    in_a = raw_dir / "export_a.csv"
    in_b = raw_dir / "export_b.csv"
    raw_a_bytes = (
        b"SKU,Name,Updated,Price\n"
        b'SKU-1,=HYPERLINK("http://bad"),03/15/2026,$10.00\n'
        b"SKU-2,Widget,03/16/2026,$25.00\n"
    )
    raw_b_bytes = (
        "Item Code,Name,Updated,Price\nSKU-1,Café Safe Updated,19-Mar-26,PHP 500\n"
    ).encode("cp1252")
    in_a.write_bytes(raw_a_bytes)
    in_b.write_bytes(raw_b_bytes)

    ws_root = tmp_path / "disposable_jobs"
    rc = main(
        [
            "acme-2026-01",
            str(in_a),
            "--extra-input",
            str(in_b),
            "--workspace-root",
            str(ws_root),
            "--rename",
            "Item Code=sku",
            "--date-col",
            "updated",
            "--currency-col",
            "price",
            "--dedup-key",
            "sku",
            "--tie-breaker-col",
            "updated",
            "--sample-rows",
            "25",
        ]
    )
    assert rc == 0

    job_dir = ws_root / "acme-2026-01"
    deliv = job_dir / "deliverables"
    expected_files = (
        deliv / "clean.csv",
        deliv / "quarantine_rows.csv",
        deliv / "sample_25.csv",
        deliv / "audit_summary.md",
        deliv / "SHA256SUMS.txt",
    )
    for f in expected_files:
        assert f.is_file(), f"Missing deliverable: {f}"

    clean_text = (deliv / "clean.csv").read_text(encoding="utf-8")
    assert "PHP 500.00" in clean_text
    assert "2026-03-19" in clean_text
    assert "USD 25.00" in clean_text

    # Verify SHA256SUMS.txt matches actual deliverable bytes
    manifest_lines = (deliv / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
    assert len(manifest_lines) == 4
    for line in manifest_lines:
        digest, fname = line.split("  ", 1)
        assert digest == sha256_bytes((deliv / fname).read_bytes())

    purge_text = (job_dir / "PURGE_NOTICE.txt").read_text(encoding="utf-8")
    assert "rm -rf " in purge_text
    assert "Scheduled Purge After (7d):" in purge_text

    # Raw inputs are completely untouched
    assert in_a.read_bytes() == raw_a_bytes
    assert in_b.read_bytes() == raw_b_bytes

    # Refuses accidental overwrite without flag, succeeds with --overwrite-workspace
    with pytest.raises(FileExistsError):
        run_isolated_client_job(
            job_id="acme-2026-01",
            input_paths=[in_a],
            workspace_root=ws_root,
        )
    rc2 = main(
        [
            "acme-2026-01",
            str(in_a),
            "--workspace-root",
            str(ws_root),
            "--overwrite-workspace",
        ]
    )
    assert rc2 == 0
    assert "'=HYPERLINK" in (deliv / "clean.csv").read_text(encoding="utf-8")
