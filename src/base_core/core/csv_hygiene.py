from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

_FORMULA_PREFIXES: frozenset[str] = frozenset({"=", "+", "-", "@", "\t", "\r"})
_VALID_TIE_BREAKERS: frozenset[str] = frozenset({"first", "last"})


@dataclass(frozen=True, slots=True)
class AuditSummary:
    input_rows: int
    clean_rows: int
    quarantined_rows: int
    duplicate_rows: int
    encoding_used: str
    formulas_neutralized: int

    @property
    def row_conservation_ok(self) -> bool:
        return (
            self.input_rows
            == self.clean_rows + self.quarantined_rows + self.duplicate_rows
        )


def normalize_header(name: str) -> str:
    out: list[str] = []
    word: list[str] = []
    for ch in name.lower():
        if ch.isalnum():
            word.append(ch)
        elif word:
            out.append("".join(word))
            word = []
    if word:
        out.append("".join(word))
    return "_".join(out) if out else "unnamed_col"


def sanitize_formula_cell(cell: str) -> tuple[str, bool]:
    if cell and cell[0] in _FORMULA_PREFIXES:
        return f"'{cell}", True
    return cell, False


def sanitize_rows_formulas(
    rows: Sequence[Sequence[str]],
) -> tuple[list[list[str]], int]:
    sanitized: list[list[str]] = []
    neutralized = 0
    for row in rows:
        out_row: list[str] = []
        for cell in row:
            safe_cell, changed = sanitize_formula_cell(cell)
            if changed:
                neutralized += 1
            out_row.append(safe_cell)
        sanitized.append(out_row)
    return sanitized, neutralized


def clean_rows_indexed(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> tuple[list[str], list[tuple[int, list[str]]], list[tuple[int, list[str], str]]]:
    raw_headers = [normalize_header(h) for h in headers]
    seen: set[str] = set()
    norm_headers: list[str] = []
    for col in raw_headers:
        cand = col
        n = 2
        while cand in seen:
            cand = f"{col}_{n}"
            n += 1
        seen.add(cand)
        norm_headers.append(cand)

    valid: list[tuple[int, list[str]]] = []
    quarantined: list[tuple[int, list[str], str]] = []
    for idx, row in enumerate(rows, start=1):
        trimmed = [cell.strip() for cell in row]
        if len(trimmed) != len(norm_headers):
            quarantined.append((idx, trimmed, "column_count_mismatch"))
        elif all(cell == "" for cell in trimmed):
            quarantined.append((idx, trimmed, "empty_row"))
        else:
            valid.append((idx, trimmed))
    return norm_headers, valid, quarantined


def clean_rows(
    headers: list[str],
    rows: list[list[str]],
) -> tuple[list[str], list[list[str]], list[tuple[int, list[str], str]]]:
    norm_headers, valid_indexed, quarantined = clean_rows_indexed(headers, rows)
    return norm_headers, [row for _, row in valid_indexed], quarantined


def deduplicate_indexed_rows(
    headers: Sequence[str],
    indexed_rows: Sequence[tuple[int, list[str]]],
    *,
    key_columns: Sequence[str],
    tie_breaker: str = "first",
    tie_breaker_column: str | None = None,
    case_insensitive_keys: bool = True,
) -> tuple[list[tuple[int, list[str]]], list[tuple[int, list[str], str]]]:
    if tie_breaker not in _VALID_TIE_BREAKERS:
        raise ValueError(f"Unsupported tie_breaker: {tie_breaker!r}")
    if not key_columns:
        return list(indexed_rows), []

    col_index = {name: idx for idx, name in enumerate(headers)}
    key_indices: list[int] = []
    for raw_key in key_columns:
        resolved = raw_key if raw_key in col_index else normalize_header(raw_key)
        if resolved not in col_index:
            raise ValueError(f"Unknown deduplication key column: {raw_key!r}")
        key_indices.append(col_index[resolved])

    if tie_breaker_column is not None:
        tb_resolved = (
            tie_breaker_column
            if tie_breaker_column in col_index
            else normalize_header(tie_breaker_column)
        )
        if tb_resolved not in col_index:
            raise ValueError(f"Unknown tie-breaker column: {tie_breaker_column!r}")
        tb_idx = col_index[tb_resolved]

        winners: dict[tuple[str, ...], tuple[int, list[str]]] = {}
        dups_ranked: list[tuple[int, list[str], str]] = []
        for row_num, row in indexed_rows:
            key = tuple(
                row[i].casefold() if case_insensitive_keys else row[i]
                for i in key_indices
            )
            prior = winners.get(key)
            if prior is None:
                winners[key] = (row_num, row)
                continue
            cand_rank = (1, row[tb_idx]) if row[tb_idx] != "" else (0, "")
            prior_rank = (1, prior[1][tb_idx]) if prior[1][tb_idx] != "" else (0, "")
            replace = cand_rank > prior_rank or (
                cand_rank == prior_rank and tie_breaker == "last"
            )
            if replace:
                dups_ranked.append((prior[0], prior[1], "duplicate_key"))
                winners[key] = (row_num, row)
            else:
                dups_ranked.append((row_num, row, "duplicate_key"))
        kept_ranked = sorted(winners.values(), key=lambda item: item[0])
        dups_ranked.sort(key=lambda item: item[0])
        return kept_ranked, dups_ranked

    if tie_breaker == "first":
        seen_keys: set[tuple[str, ...]] = set()
        kept: list[tuple[int, list[str]]] = []
        duplicates: list[tuple[int, list[str], str]] = []
        for row_num, row in indexed_rows:
            key = tuple(
                row[i].casefold() if case_insensitive_keys else row[i]
                for i in key_indices
            )
            if key in seen_keys:
                duplicates.append((row_num, row, "duplicate_key"))
            else:
                seen_keys.add(key)
                kept.append((row_num, row))
        return kept, duplicates

    latest_by_key: dict[tuple[str, ...], tuple[int, list[str]]] = {}
    duplicates_last: list[tuple[int, list[str], str]] = []
    for row_num, row in indexed_rows:
        key = tuple(
            row[i].casefold() if case_insensitive_keys else row[i] for i in key_indices
        )
        prior = latest_by_key.get(key)
        if prior is not None:
            duplicates_last.append((prior[0], prior[1], "duplicate_key"))
        latest_by_key[key] = (row_num, row)
    kept_last = sorted(latest_by_key.values(), key=lambda item: item[0])
    duplicates_last.sort(key=lambda item: item[0])
    return kept_last, duplicates_last


def render_audit_summary_md(summary: AuditSummary, source_label: str) -> str:
    status = "PASS" if summary.row_conservation_ok else "FAIL"
    accounted = summary.clean_rows + summary.quarantined_rows + summary.duplicate_rows
    return (
        f"# Audit Summary — `{source_label}`\n\n"
        f"- **Encoding detected:** `{summary.encoding_used}`\n"
        f"- **Input rows:** {summary.input_rows}\n"
        f"- **Clean output rows:** {summary.clean_rows}\n"
        f"- **Quarantined rows:** {summary.quarantined_rows}\n"
        f"- **Logged duplicate rows:** {summary.duplicate_rows}\n"
        f"- **Formulas neutralized:** {summary.formulas_neutralized}\n"
        f"- **Row conservation (`{summary.input_rows} == {accounted}`):** "
        f"`{status}`\n"
    )
