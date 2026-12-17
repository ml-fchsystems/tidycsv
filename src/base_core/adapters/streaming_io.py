from __future__ import annotations

import codecs
import csv
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

from base_core.adapters.csv_io import (
    _atomic_write_text,
    _read_xlsx_sheets,
    _validate_distinct_paths,
)
from base_core.core.csv_hygiene import (
    AuditSummary,
    normalize_header,
    render_audit_summary_md,
    sanitize_formula_cell,
)
from base_core.core.normalizers import (
    SchemaRuleSpec,
    apply_header_aliases,
    normalize_currency,
    normalize_date_iso,
)

_CHUNK_BYTES = 65_536
_COMMIT_EVERY = 10_000
_VALID_TIE_BREAKERS: frozenset[str] = frozenset({"first", "last"})


def _detect_csv_encoding(input_path: Path) -> str:
    decoder = codecs.getincrementaldecoder("utf-8")()
    has_bom = False
    first_chunk = True
    try:
        with input_path.open("rb") as fb:
            while True:
                chunk = fb.read(_CHUNK_BYTES)
                if not chunk:
                    decoder.decode(b"", final=True)
                    break
                if first_chunk:
                    first_chunk = False
                    if chunk.startswith(b"\xef\xbb\xbf"):
                        has_bom = True
                        chunk = chunk[3:]
                decoder.decode(chunk, final=False)
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8-sig" if has_bom else "utf-8"


def _read_csv_header_only(input_path: Path) -> tuple[list[str] | None, str]:
    enc = _detect_csv_encoding(input_path)
    with input_path.open("r", encoding=enc, newline="") as fh:
        reader = csv.reader(fh)
        first = next(reader, None)
    return first, enc


def _iter_csv_data_rows(input_path: Path, encoding: str) -> Iterator[list[str]]:
    with input_path.open("r", encoding=encoding, newline="") as fh:
        reader = csv.reader(fh)
        next(reader, None)  # skip header row
        yield from reader


def _make_temp_file(target_path: Path) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        return Path(handle.name)


def _decode_row_json(raw_json: str) -> list[str]:
    parsed: object = json.loads(raw_json)
    if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
        raise RuntimeError("Corrupted row payload in scratch dedup store")
    return list(parsed)


def _resolve_col_indices(
    col_index: dict[str, int],
    cols: Sequence[str],
    label: str,
) -> list[tuple[str, int]]:
    resolved_list: list[tuple[str, int]] = []
    for col in cols:
        resolved = col if col in col_index else normalize_header(col)
        if resolved not in col_index:
            raise ValueError(f"Unknown {label} column: {col!r}")
        resolved_list.append((resolved, col_index[resolved]))
    return resolved_list


def _apply_row_rules(
    aligned: list[str],
    *,
    req_cols: Sequence[tuple[str, int]],
    date_cols: Sequence[tuple[str, int]],
    curr_cols: Sequence[tuple[str, int]],
    default_currency: str,
) -> tuple[list[str], str | None]:
    for col_name, idx in req_cols:
        if aligned[idx] == "":
            return aligned, f"missing_required:{col_name}"

    updated = list(aligned)
    for col_name, idx in date_cols:
        if updated[idx] == "":
            continue
        iso_val = normalize_date_iso(updated[idx])
        if iso_val is None:
            return aligned, f"invalid_date:{col_name}"
        updated[idx] = iso_val

    for col_name, idx in curr_cols:
        if updated[idx] == "":
            continue
        curr_val = normalize_currency(updated[idx], default_currency=default_currency)
        if curr_val is None:
            return aligned, f"invalid_currency:{col_name}"
        updated[idx] = f"{curr_val[0]} {curr_val[1]}"

    return updated, None


def _sanitize_row(row: Sequence[str], enabled: bool) -> tuple[list[str], int]:
    if not enabled:
        return list(row), 0
    out: list[str] = []
    count = 0
    for cell in row:
        safe, changed = sanitize_formula_cell(cell)
        if changed:
            count += 1
        out.append(safe)
    return out, count


def stream_merge_and_clean_files(
    input_paths: Sequence[Path],
    output_path: Path,
    quarantine_path: Path,
    *,
    rules: SchemaRuleSpec | None = None,
    dedup_keys: Sequence[str] = (),
    tie_breaker: str = "first",
    tie_breaker_column: str | None = None,
    sanitize_formulas: bool = False,
    audit_summary_path: Path | None = None,
    sample_output_path: Path | None = None,
    sample_rows: int = 50,
    case_insensitive_keys: bool = True,
    xlsx_sheets: Sequence[str] = (),
    xlsx_all_sheets: bool = False,
) -> AuditSummary:
    if xlsx_sheets and xlsx_all_sheets:
        raise ValueError("Cannot specify both xlsx_sheets and xlsx_all_sheets")
    if sample_rows < 1:
        raise ValueError("sample_rows must be >= 1")
    if tie_breaker not in _VALID_TIE_BREAKERS:
        raise ValueError(f"Unsupported tie_breaker: {tie_breaker!r}")
    if not input_paths:
        raise ValueError("At least one input file is required")
    for p in input_paths:
        if not p.exists():
            raise FileNotFoundError(f"Input file not found: {p}")
    _validate_distinct_paths(
        input_paths,
        output_path,
        quarantine_path,
        audit_summary_path,
        sample_output_path,
    )

    active_rules = rules if rules is not None else SchemaRuleSpec()
    file_metas: list[tuple[str, Path, str, list[str], list[list[str]] | None]] = []
    encodings: list[str] = []
    union_headers: list[str] = []
    union_seen: set[str] = set()

    for p in input_paths:
        suffix = p.suffix.lower()
        if suffix == ".xlsm":
            raise ValueError(f"Refusing macro-enabled .xlsm workbook: {p.name}")
        if suffix == ".xlsx":
            encodings.append("xlsx")
            for src_name, sheet_rows, _ in _read_xlsx_sheets(
                p, sheet_names=xlsx_sheets, all_sheets=xlsx_all_sheets
            ):
                if sheet_rows:
                    norm_h = apply_header_aliases(
                        sheet_rows[0], active_rules.header_aliases
                    )
                    for col in norm_h:
                        if col not in union_seen:
                            union_seen.add(col)
                            union_headers.append(col)
                    file_metas.append((src_name, p, "xlsx", norm_h, sheet_rows[1:]))
        else:
            raw_header, enc = _read_csv_header_only(p)
            encodings.append(enc)
            if raw_header is not None:
                norm_h = apply_header_aliases(raw_header, active_rules.header_aliases)
                for col in norm_h:
                    if col not in union_seen:
                        union_seen.add(col)
                        union_headers.append(col)
                file_metas.append((p.name, p, enc, norm_h, None))

    encoding_label = ",".join(dict.fromkeys(encodings))
    source_label = ", ".join(p.name for p in input_paths)

    if not file_metas:
        _atomic_write_text(output_path, "")
        _atomic_write_text(quarantine_path, "row_number,reason,raw_cells\r\n")
        if sample_output_path is not None:
            _atomic_write_text(sample_output_path, "")
        summary = AuditSummary(
            input_rows=0,
            clean_rows=0,
            quarantined_rows=0,
            duplicate_rows=0,
            encoding_used=encoding_label,
            formulas_neutralized=0,
        )
        if audit_summary_path is not None:
            _atomic_write_text(
                audit_summary_path, render_audit_summary_md(summary, source_label)
            )
        return summary

    col_index = {name: idx for idx, name in enumerate(union_headers)}
    req_cols = _resolve_col_indices(
        col_index, active_rules.required_columns, "required"
    )
    date_cols = _resolve_col_indices(col_index, active_rules.date_columns, "date")
    curr_cols = _resolve_col_indices(
        col_index, active_rules.currency_columns, "currency"
    )
    key_indices = [
        idx
        for _, idx in _resolve_col_indices(col_index, dedup_keys, "deduplication key")
    ]
    tb_idx: int | None = None
    if tie_breaker_column is not None:
        tb_resolved = (
            tie_breaker_column
            if tie_breaker_column in col_index
            else normalize_header(tie_breaker_column)
        )
        if tb_resolved not in col_index:
            raise ValueError(f"Unknown tie-breaker column: {tie_breaker_column!r}")
        tb_idx = col_index[tb_resolved]

    need_ranked_db = bool(key_indices) and (tie_breaker == "last" or tb_idx is not None)
    need_seen_db = bool(key_indices) and not need_ranked_db

    clean_tmp = _make_temp_file(output_path)
    q_tmp = _make_temp_file(quarantine_path)
    sample_tmp = (
        _make_temp_file(sample_output_path) if sample_output_path is not None else None
    )
    db_path: Path | None = None
    conn: sqlite3.Connection | None = None

    total_input_rows = 0
    clean_count = 0
    quarantined_count = 0
    duplicate_count = 0
    formulas_neutralized = 0
    sample_written = 0

    try:
        if need_seen_db or need_ranked_db:
            with tempfile.NamedTemporaryFile(
                dir=output_path.parent,
                prefix=f".{output_path.name}.dedup.",
                suffix=".sqlite",
                delete=False,
            ) as db_handle:
                db_path = Path(db_handle.name)
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA temp_store = FILE")
            if need_seen_db:
                conn.execute("CREATE TABLE seen_keys (dedup_key TEXT PRIMARY KEY)")
            else:
                conn.execute(
                    "CREATE TABLE winners ("
                    "dedup_key TEXT PRIMARY KEY, "
                    "row_num INTEGER NOT NULL, "
                    "rank_present INTEGER NOT NULL, "
                    "rank_val TEXT NOT NULL, "
                    "row_json TEXT NOT NULL)"
                )

        with (
            clean_tmp.open("w", encoding="utf-8", newline="") as clean_fh,
            q_tmp.open("w", encoding="utf-8", newline="") as q_fh,
        ):
            clean_w = csv.writer(clean_fh)
            q_w = csv.writer(q_fh)
            clean_w.writerow(union_headers)
            q_w.writerow(["row_number", "reason", "raw_cells"])

            sample_fh = (
                sample_tmp.open("w", encoding="utf-8", newline="")
                if sample_tmp is not None
                else None
            )
            sample_w = csv.writer(sample_fh) if sample_fh is not None else None
            if sample_w is not None:
                sample_w.writerow(union_headers)

            try:
                pending_writes = 0
                for src_label, src_path, enc, norm_h, preloaded in file_metas:
                    col_pos = {col: idx for idx, col in enumerate(norm_h)}
                    align_plan = [col_pos.get(col, -1) for col in union_headers]
                    expected_len = len(norm_h)
                    row_iter = (
                        iter(preloaded)
                        if preloaded is not None
                        else _iter_csv_data_rows(src_path, enc)
                    )

                    for local_idx, raw_row in enumerate(row_iter, start=1):
                        total_input_rows += 1
                        trimmed = [cell.strip() for cell in raw_row]
                        if len(trimmed) != expected_len:
                            quarantined_count += 1
                            q_w.writerow(
                                [
                                    total_input_rows,
                                    f"{src_label}:{local_idx}:column_count_mismatch",
                                    "; ".join(trimmed),
                                ]
                            )
                            continue
                        if all(cell == "" for cell in trimmed):
                            quarantined_count += 1
                            q_w.writerow(
                                [
                                    total_input_rows,
                                    f"{src_label}:{local_idx}:empty_row",
                                    "; ".join(trimmed),
                                ]
                            )
                            continue

                        aligned = [
                            trimmed[pos] if pos >= 0 else "" for pos in align_plan
                        ]
                        validated, err_reason = _apply_row_rules(
                            aligned,
                            req_cols=req_cols,
                            date_cols=date_cols,
                            curr_cols=curr_cols,
                            default_currency=active_rules.default_currency,
                        )
                        if err_reason is not None:
                            quarantined_count += 1
                            q_w.writerow(
                                [total_input_rows, err_reason, "; ".join(aligned)]
                            )
                            continue

                        if not key_indices:
                            safe_row, neut = _sanitize_row(validated, sanitize_formulas)
                            formulas_neutralized += neut
                            clean_w.writerow(safe_row)
                            clean_count += 1
                            if sample_w is not None and sample_written < sample_rows:
                                sample_w.writerow(safe_row)
                                sample_written += 1
                            continue

                        key_str = json.dumps(
                            [
                                validated[i].casefold()
                                if case_insensitive_keys
                                else validated[i]
                                for i in key_indices
                            ],
                            ensure_ascii=False,
                        )
                        if conn is None:
                            raise RuntimeError("Dedup scratch connection missing")

                        if need_seen_db:
                            cur = conn.execute(
                                "INSERT OR IGNORE INTO seen_keys (dedup_key) VALUES (?)",
                                (key_str,),
                            )
                            if cur.rowcount == 0:
                                duplicate_count += 1
                                q_w.writerow(
                                    [
                                        total_input_rows,
                                        "duplicate_key",
                                        "; ".join(validated),
                                    ]
                                )
                            else:
                                safe_row, neut = _sanitize_row(
                                    validated, sanitize_formulas
                                )
                                formulas_neutralized += neut
                                clean_w.writerow(safe_row)
                                clean_count += 1
                                if (
                                    sample_w is not None
                                    and sample_written < sample_rows
                                ):
                                    sample_w.writerow(safe_row)
                                    sample_written += 1
                        else:
                            cand_present = (
                                1
                                if (tb_idx is not None and validated[tb_idx] != "")
                                else 0
                            )
                            cand_val = validated[tb_idx] if tb_idx is not None else ""
                            row_payload = json.dumps(validated, ensure_ascii=False)
                            existing = conn.execute(
                                "SELECT row_num, rank_present, rank_val, row_json "
                                "FROM winners WHERE dedup_key = ?",
                                (key_str,),
                            ).fetchone()
                            if existing is None:
                                conn.execute(
                                    "INSERT INTO winners "
                                    "(dedup_key, row_num, rank_present, rank_val, row_json) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (
                                        key_str,
                                        total_input_rows,
                                        cand_present,
                                        cand_val,
                                        row_payload,
                                    ),
                                )
                            else:
                                prior_num = int(existing[0])
                                prior_rank = (int(existing[1]), str(existing[2]))
                                cand_rank = (cand_present, cand_val)
                                replace = (
                                    True
                                    if tb_idx is None
                                    else (
                                        cand_rank > prior_rank
                                        or (
                                            cand_rank == prior_rank
                                            and tie_breaker == "last"
                                        )
                                    )
                                )
                                if replace:
                                    duplicate_count += 1
                                    prior_cells = _decode_row_json(str(existing[3]))
                                    q_w.writerow(
                                        [
                                            prior_num,
                                            "duplicate_key",
                                            "; ".join(prior_cells),
                                        ]
                                    )
                                    conn.execute(
                                        "UPDATE winners SET row_num = ?, "
                                        "rank_present = ?, rank_val = ?, row_json = ? "
                                        "WHERE dedup_key = ?",
                                        (
                                            total_input_rows,
                                            cand_present,
                                            cand_val,
                                            row_payload,
                                            key_str,
                                        ),
                                    )
                                else:
                                    duplicate_count += 1
                                    q_w.writerow(
                                        [
                                            total_input_rows,
                                            "duplicate_key",
                                            "; ".join(validated),
                                        ]
                                    )

                        pending_writes += 1
                        if pending_writes >= _COMMIT_EVERY:
                            conn.commit()
                            pending_writes = 0

                if conn is not None:
                    conn.commit()

                if need_ranked_db and conn is not None:
                    cursor = conn.execute(
                        "SELECT row_json FROM winners ORDER BY row_num ASC"
                    )
                    for (raw_json,) in cursor:
                        winner_row = _decode_row_json(str(raw_json))
                        safe_row, neut = _sanitize_row(winner_row, sanitize_formulas)
                        formulas_neutralized += neut
                        clean_w.writerow(safe_row)
                        clean_count += 1
                        if sample_w is not None and sample_written < sample_rows:
                            sample_w.writerow(safe_row)
                            sample_written += 1
            finally:
                if sample_fh is not None:
                    sample_fh.close()

        summary = AuditSummary(
            input_rows=total_input_rows,
            clean_rows=clean_count,
            quarantined_rows=quarantined_count,
            duplicate_rows=duplicate_count,
            encoding_used=encoding_label,
            formulas_neutralized=formulas_neutralized,
        )
        if not summary.row_conservation_ok:
            raise RuntimeError("Row conservation invariant violated")

        os.replace(clean_tmp, output_path)
        os.replace(q_tmp, quarantine_path)
        if sample_tmp is not None and sample_output_path is not None:
            os.replace(sample_tmp, sample_output_path)

        if audit_summary_path is not None:
            _atomic_write_text(
                audit_summary_path, render_audit_summary_md(summary, source_label)
            )
        return summary
    except Exception:
        for tmp in (clean_tmp, q_tmp, sample_tmp):
            if tmp is not None and tmp.exists():
                tmp.unlink()
        raise
    finally:
        if conn is not None:
            conn.close()
        if db_path is not None and db_path.exists():
            db_path.unlink()
