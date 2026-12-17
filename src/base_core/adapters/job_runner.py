from __future__ import annotations

import argparse
import re
import shlex
import shutil
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

from base_core.adapters.cli import _parse_aliases
from base_core.adapters.csv_io import merge_and_clean_files
from base_core.adapters.streaming_io import stream_merge_and_clean_files
from base_core.core.csv_hygiene import AuditSummary
from base_core.core.normalizers import SchemaRuleSpec
from base_core.core.verifier import sha256_bytes

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DEFAULT_WORKSPACE_ROOT = Path(tempfile.gettempdir()) / "tidycsv-jobs"
_ALLOWED_SPEC_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "job_id",
        "inputs",
        "workspace_root",
        "default_currency",
        "tie_breaker",
        "tie_breaker_col",
        "sample_rows",
        "retention_days",
        "overwrite_workspace",
        "streaming",
        "xlsx_sheets",
        "xlsx_all_sheets",
        "rules",
    }
)
_ALLOWED_RULES_KEYS: frozenset[str] = frozenset(
    {
        "header_aliases",
        "date_columns",
        "currency_columns",
        "required_columns",
        "dedup_keys",
    }
)
_VALID_TIE_BREAKERS: frozenset[str] = frozenset({"first", "last"})


@dataclass(frozen=True, slots=True)
class JobSpec:
    job_id: str
    inputs: tuple[Path, ...]
    workspace_root: Path
    rules: SchemaRuleSpec
    dedup_keys: tuple[str, ...]
    tie_breaker: str
    tie_breaker_column: str | None
    sample_rows: int
    retention_days: int
    overwrite_workspace: bool
    streaming: bool = False
    xlsx_sheets: tuple[str, ...] = ()
    xlsx_all_sheets: bool = False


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


def _expect_str(
    data: Mapping[str, object], key: str, *, default: str | None = None
) -> str:
    if key not in data:
        if default is not None:
            return default
        raise ValueError(f"Missing required field in job spec: {key!r}")
    val = data[key]
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Field {key!r} must be a non-empty string")
    return val


def _expect_optional_str(data: Mapping[str, object], key: str) -> str | None:
    if key not in data:
        return None
    val = data[key]
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Field {key!r} must be a non-empty string")
    return val


def _expect_int(data: Mapping[str, object], key: str, *, default: int) -> int:
    if key not in data:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"Field {key!r} must be an integer")
    return val


def _expect_bool(data: Mapping[str, object], key: str, *, default: bool) -> bool:
    if key not in data:
        return default
    val = data[key]
    if not isinstance(val, bool):
        raise TypeError(f"Field {key!r} must be a boolean")
    return val


def _expect_str_list(data: Mapping[str, object], key: str) -> tuple[str, ...]:
    if key not in data:
        return ()
    val = data[key]
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValueError(f"Field {key!r} must be a list of strings")
    return tuple(val)


def load_job_spec(spec_path: Path) -> JobSpec:
    if not spec_path.exists():
        raise FileNotFoundError(f"Job spec file not found: {spec_path}")
    try:
        raw_obj: object = tomllib.loads(spec_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML in {spec_path}: {exc}") from exc
    if not isinstance(raw_obj, dict):
        raise TypeError("Job spec root must be a TOML table")

    raw: dict[str, object] = raw_obj
    unknown_top = sorted(set(raw.keys()) - _ALLOWED_SPEC_KEYS)
    if unknown_top:
        raise ValueError(f"Unknown keys in job spec: {', '.join(unknown_top)}")

    version = _expect_str(raw, "schema_version")
    if version != "1.0":
        raise ValueError(f"Unsupported job spec schema_version: {version!r}")

    job_id = _expect_str(raw, "job_id")
    raw_inputs = _expect_str_list(raw, "inputs")
    if not raw_inputs:
        raise ValueError("Field 'inputs' must be a non-empty list of file paths")
    base_dir = spec_path.resolve().parent
    resolved_inputs = tuple(
        Path(item) if Path(item).is_absolute() else (base_dir / item).resolve()
        for item in raw_inputs
    )

    ws_raw = _expect_optional_str(raw, "workspace_root")
    workspace_root = Path(ws_raw) if ws_raw is not None else _DEFAULT_WORKSPACE_ROOT
    default_currency = _expect_str(raw, "default_currency", default="USD")
    tie_breaker = _expect_str(raw, "tie_breaker", default="first")
    if tie_breaker not in _VALID_TIE_BREAKERS:
        raise ValueError(f"Unsupported tie_breaker in job spec: {tie_breaker!r}")
    tie_breaker_col = _expect_optional_str(raw, "tie_breaker_col")
    sample_rows = _expect_int(raw, "sample_rows", default=50)
    retention_days = _expect_int(raw, "retention_days", default=7)
    overwrite_workspace = _expect_bool(raw, "overwrite_workspace", default=False)
    streaming = _expect_bool(raw, "streaming", default=False)
    xlsx_sheets = _expect_str_list(raw, "xlsx_sheets")
    xlsx_all_sheets = _expect_bool(raw, "xlsx_all_sheets", default=False)
    if xlsx_sheets and xlsx_all_sheets:
        raise ValueError("Cannot specify both xlsx_sheets and xlsx_all_sheets")

    rules_obj = raw.get("rules", {})
    if not isinstance(rules_obj, dict):
        raise TypeError("Section [rules] must be a TOML table")
    rules_map: dict[str, object] = rules_obj
    unknown_rules = sorted(set(rules_map.keys()) - _ALLOWED_RULES_KEYS)
    if unknown_rules:
        raise ValueError(f"Unknown keys in [rules]: {', '.join(unknown_rules)}")

    aliases_obj = rules_map.get("header_aliases", {})
    if not isinstance(aliases_obj, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in aliases_obj.items()
    ):
        raise ValueError("[rules.header_aliases] must map string keys to string values")

    rules = SchemaRuleSpec(
        header_aliases=MappingProxyType(dict(aliases_obj)),
        date_columns=_expect_str_list(rules_map, "date_columns"),
        currency_columns=_expect_str_list(rules_map, "currency_columns"),
        default_currency=default_currency,
        required_columns=_expect_str_list(rules_map, "required_columns"),
    )
    dedup_keys = _expect_str_list(rules_map, "dedup_keys")

    return JobSpec(
        job_id=job_id,
        inputs=resolved_inputs,
        workspace_root=workspace_root,
        rules=rules,
        dedup_keys=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_col,
        sample_rows=sample_rows,
        retention_days=retention_days,
        overwrite_workspace=overwrite_workspace,
        streaming=streaming,
        xlsx_sheets=xlsx_sheets,
        xlsx_all_sheets=xlsx_all_sheets,
    )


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
    streaming: bool = False,
    xlsx_sheets: Sequence[str] = (),
    xlsx_all_sheets: bool = False,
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

    runner_fn = stream_merge_and_clean_files if streaming else merge_and_clean_files
    summary = runner_fn(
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
        xlsx_sheets=xlsx_sheets,
        xlsx_all_sheets=xlsx_all_sheets,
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
    parser.add_argument(
        "job_id",
        nargs="?",
        default=None,
        help="Short job identifier (optional if --spec is provided).",
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        type=Path,
        default=None,
        help="Primary .csv/.xlsx input file (optional if --spec is provided).",
    )
    parser.add_argument(
        "--spec",
        type=Path,
        default=None,
        help="Declarative TOML job specification file (schema_version = '1.0').",
    )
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
        default=None,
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
        default=None,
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
        default=None,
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
        default=None,
        help="Rows to include in client sign-off sample CSV (default: 50).",
    )
    parser.add_argument(
        "--overwrite-workspace",
        action="store_true",
        help="Replace an existing disposable workspace with the same job_id.",
    )
    parser.add_argument(
        "--sheet",
        action="append",
        default=[],
        help="Named .xlsx worksheet to read (repeatable).",
    )
    parser.add_argument(
        "--all-sheets",
        action="store_true",
        help="Merge all worksheets from .xlsx workbooks in tab order.",
    )
    parser.add_argument(
        "--streaming",
        action="store_true",
        help="Use O(1)-RAM streaming pipeline with SQLite spill-to-disk dedup.",
    )
    args = parser.parse_args(argv)

    if args.spec is not None:
        spec = load_job_spec(args.spec)
        job_id = args.job_id if args.job_id is not None else spec.job_id
        input_paths: list[Path] = (
            [args.input_file, *args.extra_input]
            if args.input_file is not None
            else [*spec.inputs, *args.extra_input]
        )
        workspace_root = (
            args.workspace_root
            if args.workspace_root is not None
            else spec.workspace_root
        )
        merged_aliases = {
            **dict(spec.rules.header_aliases),
            **_parse_aliases(args.rename),
        }
        rules = SchemaRuleSpec(
            header_aliases=merged_aliases,
            date_columns=(
                tuple(args.date_col) if args.date_col else spec.rules.date_columns
            ),
            currency_columns=(
                tuple(args.currency_col)
                if args.currency_col
                else spec.rules.currency_columns
            ),
            default_currency=(
                args.default_currency
                if args.default_currency is not None
                else spec.rules.default_currency
            ),
            required_columns=(
                tuple(args.required_col)
                if args.required_col
                else spec.rules.required_columns
            ),
        )
        dedup_keys = tuple(args.dedup_key) if args.dedup_key else spec.dedup_keys
        tie_breaker = (
            args.tie_breaker if args.tie_breaker is not None else spec.tie_breaker
        )
        tie_breaker_col = (
            args.tie_breaker_col
            if args.tie_breaker_col is not None
            else spec.tie_breaker_column
        )
        sample_rows = (
            args.sample_rows if args.sample_rows is not None else spec.sample_rows
        )
        overwrite_workspace = args.overwrite_workspace or spec.overwrite_workspace
        streaming = args.streaming or spec.streaming
        xlsx_sheets = tuple(args.sheet) if args.sheet else spec.xlsx_sheets
        xlsx_all_sheets = args.all_sheets or spec.xlsx_all_sheets
        retention_days = spec.retention_days
    else:
        if args.job_id is None or args.input_file is None:
            parser.error("job_id and input_file are required unless --spec is provided")
        job_id = args.job_id
        input_paths = [args.input_file, *args.extra_input]
        workspace_root = (
            args.workspace_root
            if args.workspace_root is not None
            else _DEFAULT_WORKSPACE_ROOT
        )
        rules = SchemaRuleSpec(
            header_aliases=_parse_aliases(args.rename),
            date_columns=tuple(args.date_col),
            currency_columns=tuple(args.currency_col),
            default_currency=(
                args.default_currency if args.default_currency is not None else "USD"
            ),
            required_columns=tuple(args.required_col),
        )
        dedup_keys = tuple(args.dedup_key)
        tie_breaker = args.tie_breaker if args.tie_breaker is not None else "first"
        tie_breaker_col = args.tie_breaker_col
        sample_rows = args.sample_rows if args.sample_rows is not None else 50
        overwrite_workspace = args.overwrite_workspace
        streaming = args.streaming
        xlsx_sheets = tuple(args.sheet)
        xlsx_all_sheets = args.all_sheets
        retention_days = 7

    bundle = run_isolated_client_job(
        job_id=job_id,
        input_paths=input_paths,
        workspace_root=workspace_root,
        rules=rules,
        dedup_keys=dedup_keys,
        tie_breaker=tie_breaker,
        tie_breaker_column=tie_breaker_col,
        sample_rows=sample_rows,
        overwrite_workspace=overwrite_workspace,
        retention_days=retention_days,
        streaming=streaming,
        xlsx_sheets=xlsx_sheets,
        xlsx_all_sheets=xlsx_all_sheets,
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
