from __future__ import annotations

import argparse
import re
import shlex
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base_core.adapters.cli import _parse_aliases
from base_core.adapters.csv_io import merge_and_clean_files
from base_core.core.csv_hygiene import AuditSummary
from base_core.core.normalizers import SchemaRuleSpec
from base_core.core.verifier import sha256_bytes

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DEFAULT_WORKSPACE_ROOT = Path(tempfile.gettempdir()) / "tidycsv-jobs"


@dataclass(frozen=True, slots=True)
class JobRunBundle:
    workspace_dir: Path
    deliverables_dir: Path
    clean_csv: Path
    quarantine_csv: Path
    sample_csv: Path
    audit_md: Path
    checksums_txt: Path
    purge_notice_txt: Path
    purge_after_iso: str
    summary: AuditSummary


def _is_inside_git_repo(path: Path) -> bool:
    resolved = path.resolve()
    return any((parent / ".git").exists() for parent in (resolved, *resolved.parents))


def _is_windows_mount(path: Path) -> bool:
    resolved = path.resolve()
    parts = resolved.parts
    return len(parts) >= 2 and parts[0] == "/" and parts[1] == "mnt"


def _validate_job_workspace(workspace_root: Path, job_id: str) -> Path:
    if not _JOB_ID_RE.match(job_id):
        raise ValueError(f"Invalid job_id {job_id!r}: use 1-64 chars of [A-Za-z0-9._-]")
    if _is_windows_mount(workspace_root):
        raise ValueError(
            f"Refusing Windows mount path ({workspace_root}); use native WSL2 ext4"
        )
    if _is_inside_git_repo(workspace_root):
        raise ValueError(
            f"Refusing client job workspace inside a Git repository: {workspace_root}"
        )
    workspace_dir = (workspace_root.resolve() / job_id).resolve()
    if _is_inside_git_repo(workspace_dir):
        raise ValueError(
            f"Refusing client job workspace inside a Git repository: {workspace_dir}"
        )
    return workspace_dir


def run_isolated_client_job(
    *,
    job_id: str,
    input_paths: Sequence[Path],
    workspace_root: Path = _DEFAULT_WORKSPACE_ROOT,
    rules: SchemaRuleSpec | None = None,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    tie_breaker_column: str | None = None,
    sample_rows: int = 50,
    overwrite_workspace: bool = False,
    retention_days: int = 7,
) -> JobRunBundle:
    if retention_days < 1:
        raise ValueError("retention_days must be >= 1")
    workspace_dir = _validate_job_workspace(workspace_root, job_id)
    if workspace_dir.exists():
        if not overwrite_workspace:
            raise FileExistsError(
                f"Job workspace already exists: {workspace_dir} "
                "(pass overwrite_workspace=True to replace)"
            )
        shutil.rmtree(workspace_dir)

    deliverables_dir = workspace_dir / "deliverables"
    deliverables_dir.mkdir(parents=True, exist_ok=True)

    clean_csv = deliverables_dir / "clean.csv"
    quarantine_csv = deliverables_dir / "quarantine_rows.csv"
    sample_csv = deliverables_dir / f"sample_{sample_rows}.csv"
    audit_md = deliverables_dir / "audit_summary.md"

    summary = merge_and_clean_files(
        input_paths,
        clean_csv,
        quarantine_csv,
        rules=rules,
        dedup_keys=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_column,
        sanitize_formulas=True,
        audit_summary_path=audit_md,
        sample_output_path=sample_csv,
        sample_rows=sample_rows,
    )
    if not summary.row_conservation_ok:
        raise RuntimeError("Row conservation invariant violated")

    deliverable_files = sorted(
        (clean_csv, quarantine_csv, sample_csv, audit_md),
        key=lambda p: p.name,
    )
    checksum_lines = [
        f"{sha256_bytes(p.read_bytes())}  {p.name}" for p in deliverable_files
    ]
    checksums_txt = deliverables_dir / "SHA256SUMS.txt"
    checksums_txt.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    now_utc = datetime.now(UTC)
    purge_after_iso = (now_utc + timedelta(days=retention_days)).date().isoformat()
    purge_cmd = f"rm -rf {shlex.quote(str(workspace_dir))}"
    purge_notice_txt = workspace_dir / "PURGE_NOTICE.txt"
    purge_notice_txt.write_text(
        f"Job ID: {job_id}\n"
        f"Created (UTC): {now_utc.date().isoformat()}\n"
        f"Scheduled Purge After ({retention_days}d): {purge_after_iso}\n"
        f"Purge Command: {purge_cmd}\n"
        "Safety Reminder: Never open raw client inputs or quarantine_rows.csv "
        "in Windows Excel.\n",
        encoding="utf-8",
    )

    return JobRunBundle(
        workspace_dir=workspace_dir,
        deliverables_dir=deliverables_dir,
        clean_csv=clean_csv,
        quarantine_csv=quarantine_csv,
        sample_csv=sample_csv,
        audit_md=audit_md,
        checksums_txt=checksums_txt,
        purge_notice_txt=purge_notice_txt,
        purge_after_iso=purge_after_iso,
        summary=summary,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tidycsv-job",
        description=(
            "Run a client cleanup job in a disposable WSL2 ext4 workspace "
            "outside Git with formula sanitization, sign-off sample, and SHA-256 manifest."
        ),
    )
    parser.add_argument("job_id", help="Short job identifier (e.g. client-2026-001).")
    parser.add_argument("input_file", type=Path, help="Primary .csv/.xlsx input file.")
    parser.add_argument(
        "--extra-input",
        type=Path,
        action="append",
        default=[],
        help="Additional .csv/.xlsx files to merge.",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=_DEFAULT_WORKSPACE_ROOT,
        help="Disposable native WSL2 directory outside Git (default: /tmp/tidycsv-jobs).",
    )
    parser.add_argument(
        "--rename",
        action="append",
        default=[],
        help="Header alias mapping in OLD=NEW format (repeatable).",
    )
    parser.add_argument(
        "--date-col",
        action="append",
        default=[],
        help="Column name to normalize to ISO YYYY-MM-DD (repeatable).",
    )
    parser.add_argument(
        "--currency-col",
        action="append",
        default=[],
        help="Column name to normalize as '<CODE> <AMOUNT>' (repeatable).",
    )
    parser.add_argument(
        "--default-currency",
        default="USD",
        help="Default currency code when amount has no symbol/code.",
    )
    parser.add_argument(
        "--required-col",
        action="append",
        default=[],
        help="Column name required to be non-empty (repeatable).",
    )
    parser.add_argument(
        "--dedup-key",
        action="append",
        default=[],
        help="Column name for deduplication (repeatable).",
    )
    parser.add_argument(
        "--tie-breaker",
        choices=("first", "last"),
        default="first",
        help="Tie-breaker order when keys (and tie-breaker col) collide.",
    )
    parser.add_argument(
        "--tie-breaker-col",
        default=None,
        help="Column whose highest value wins dedup ties (e.g. updated_at).",
    )
    parser.add_argument(
        "--sample-rows",
        type=int,
        default=50,
        help="Rows to include in client sign-off sample CSV (default: 50).",
    )
    parser.add_argument(
        "--overwrite-workspace",
        action="store_true",
        help="Replace an existing disposable workspace with the same job_id.",
    )
    args = parser.parse_args(argv)

    rules = SchemaRuleSpec(
        header_aliases=_parse_aliases(args.rename),
        date_columns=tuple(args.date_col),
        currency_columns=tuple(args.currency_col),
        default_currency=args.default_currency,
        required_columns=tuple(args.required_col),
    )
    bundle = run_isolated_client_job(
        job_id=args.job_id,
        input_paths=[args.input_file, *args.extra_input],
        workspace_root=args.workspace_root,
        rules=rules,
        dedup_keys=tuple(args.dedup_key),
        tie_breaker=args.tie_breaker,
        tie_breaker_column=args.tie_breaker_col,
        sample_rows=args.sample_rows,
        overwrite_workspace=args.overwrite_workspace,
    )
    s = bundle.summary
    print(
        f"workspace={bundle.workspace_dir} "
        f"deliverables={bundle.deliverables_dir} "
        f"valid={s.clean_rows} "
        f"quarantined={s.quarantined_rows} "
        f"duplicates={s.duplicate_rows} "
        f"formulas_neutralized={s.formulas_neutralized} "
        f"conservation=PASS "
        f"purge_after={bundle.purge_after_iso}"
    )
    return 0
