from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from types import MappingProxyType

from base_core.core.csv_hygiene import normalize_header

_MONTH_MAP: Mapping[str, int] = MappingProxyType(
    {
        "jan": 1,
        "feb": 2,
        "mar": 3,
        "apr": 4,
        "may": 5,
        "jun": 6,
        "jul": 7,
        "aug": 8,
        "sep": 9,
        "oct": 10,
        "nov": 11,
        "dec": 12,
    }
)
_DAYS_IN_MONTH: tuple[int, ...] = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_CURRENCY_SYMBOLS: Mapping[str, str] = MappingProxyType(
    {
        "$": "USD",
        "₱": "PHP",
        "€": "EUR",
        "£": "GBP",
    }
)
_CURRENCY_CODES: frozenset[str] = frozenset(
    {"USD", "PHP", "EUR", "GBP", "JPY", "AUD", "CAD"}
)
_EMPTY_ALIASES: Mapping[str, str] = MappingProxyType({})

_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_US_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_DMY_MON_RE = re.compile(r"^(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{2}|\d{4})$")
_EXCEL_SERIAL_RE = re.compile(r"^(\d{5})(?:\.\d+)?$")
_EXCEL_SERIAL_MIN = 20000
_EXCEL_SERIAL_MAX = 73050
_CURRENCY_NUMBER_RE = re.compile(r"^-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_TWO_DP = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class SchemaRuleSpec:
    header_aliases: Mapping[str, str] = _EMPTY_ALIASES
    date_columns: tuple[str, ...] = ()
    currency_columns: tuple[str, ...] = ()
    default_currency: str = "USD"
    required_columns: tuple[str, ...] = ()


def _is_valid_ymd(year: int, month: int, day: int) -> bool:
    if year < 1900 or year > 2100 or month < 1 or month > 12 or day < 1:
        return False
    is_leap = (year % 4 == 0) and (year % 100 != 0 or year % 400 == 0)
    max_day = 29 if (month == 2 and is_leap) else _DAYS_IN_MONTH[month]
    return day <= max_day


def normalize_date_iso(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None

    m_iso = _ISO_DATE_RE.match(text)
    if m_iso is not None:
        year, month, day = (
            int(m_iso.group(1)),
            int(m_iso.group(2)),
            int(m_iso.group(3)),
        )
        if _is_valid_ymd(year, month, day):
            return f"{year:04d}-{month:02d}-{day:02d}"
        return None

    m_us = _US_DATE_RE.match(text)
    if m_us is not None:
        month, day, year = (
            int(m_us.group(1)),
            int(m_us.group(2)),
            int(m_us.group(3)),
        )
        if _is_valid_ymd(year, month, day):
            return f"{year:04d}-{month:02d}-{day:02d}"
        return None

    m_mon = _DMY_MON_RE.match(text)
    if m_mon is not None:
        day = int(m_mon.group(1))
        month_opt = _MONTH_MAP.get(m_mon.group(2).lower())
        if month_opt is None:
            return None
        year_raw = m_mon.group(3)
        year = (
            int(year_raw)
            if len(year_raw) == 4
            else (2000 + int(year_raw) if int(year_raw) <= 69 else 1900 + int(year_raw))
        )
        if _is_valid_ymd(year, month_opt, day):
            return f"{year:04d}-{month_opt:02d}-{day:02d}"
        return None

    m_serial = _EXCEL_SERIAL_RE.match(text)
    if m_serial is not None:
        serial = int(m_serial.group(1))
        if _EXCEL_SERIAL_MIN <= serial <= _EXCEL_SERIAL_MAX:
            z = serial - 25569 + 719468
            era = (z if z >= 0 else z - 146096) // 146097
            doe = z - era * 146097
            yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
            year = yoe + era * 400
            doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
            mp = (5 * doy + 2) // 153
            day = doy - (153 * mp + 2) // 5 + 1
            month = mp + 3 if mp < 10 else mp - 9
            if month <= 2:
                year += 1
            if _is_valid_ymd(year, month, day):
                return f"{year:04d}-{month:02d}-{day:02d}"

    return None


def normalize_currency(
    raw: str,
    *,
    default_currency: str = "USD",
) -> tuple[str, str] | None:
    text = raw.strip()
    if not text:
        return None

    code = default_currency.upper()
    remainder = text

    if remainder[0] in _CURRENCY_SYMBOLS:
        code = _CURRENCY_SYMBOLS[remainder[0]]
        remainder = remainder[1:].strip()
    else:
        parts = remainder.split(None, 1)
        if len(parts) == 2 and parts[0].upper() in _CURRENCY_CODES:
            code = parts[0].upper()
            remainder = parts[1].strip()
            if remainder and remainder[0] in _CURRENCY_SYMBOLS:
                remainder = remainder[1:].strip()

    if not _CURRENCY_NUMBER_RE.match(remainder):
        return None
    try:
        dec = Decimal(remainder.replace(",", ""))
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    quantized = dec.quantize(_TWO_DP, rounding=ROUND_HALF_UP)
    return code, f"{quantized:.2f}"


def apply_header_aliases(
    headers: Sequence[str],
    alias_map: Mapping[str, str],
) -> list[str]:
    norm_aliases = {
        normalize_header(src): normalize_header(dst) for src, dst in alias_map.items()
    }
    seen: set[str] = set()
    resolved: list[str] = []
    for raw_h in headers:
        base = normalize_header(raw_h)
        mapped = norm_aliases.get(base, base)
        cand = mapped
        n = 2
        while cand in seen:
            cand = f"{mapped}_{n}"
            n += 1
        seen.add(cand)
        resolved.append(cand)
    return resolved


def merge_aligned_tables(
    tables: Sequence[tuple[str, Sequence[str], Sequence[Sequence[str]]]],
    *,
    header_aliases: Mapping[str, str] = _EMPTY_ALIASES,
) -> tuple[list[str], list[tuple[int, list[str]]], list[tuple[int, list[str], str]]]:
    union_headers: list[str] = []
    union_seen: set[str] = set()
    parsed_tables: list[tuple[str, list[str], Sequence[Sequence[str]]]] = []

    for source_name, raw_headers, raw_rows in tables:
        norm_h = apply_header_aliases(raw_headers, header_aliases)
        for col in norm_h:
            if col not in union_seen:
                union_seen.add(col)
                union_headers.append(col)
        parsed_tables.append((source_name, norm_h, raw_rows))

    valid_indexed: list[tuple[int, list[str]]] = []
    quarantined: list[tuple[int, list[str], str]] = []
    global_idx = 0

    for source_name, norm_h, raw_rows in parsed_tables:
        col_pos = {col: idx for idx, col in enumerate(norm_h)}
        for local_idx, row in enumerate(raw_rows, start=1):
            global_idx += 1
            trimmed = [cell.strip() for cell in row]
            if len(trimmed) != len(norm_h):
                quarantined.append(
                    (
                        global_idx,
                        trimmed,
                        f"{source_name}:{local_idx}:column_count_mismatch",
                    )
                )
            elif all(cell == "" for cell in trimmed):
                quarantined.append(
                    (global_idx, trimmed, f"{source_name}:{local_idx}:empty_row")
                )
            else:
                aligned = [
                    trimmed[col_pos[col]] if col in col_pos else ""
                    for col in union_headers
                ]
                valid_indexed.append((global_idx, aligned))

    return union_headers, valid_indexed, quarantined


def apply_schema_rules_indexed(
    headers: Sequence[str],
    indexed_rows: Sequence[tuple[int, list[str]]],
    rules: SchemaRuleSpec,
) -> tuple[list[str], list[tuple[int, list[str]]], list[tuple[int, list[str], str]]]:
    col_index = {name: idx for idx, name in enumerate(headers)}

    def _resolve_cols(cols: Sequence[str], label: str) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        for col in cols:
            resolved = col if col in col_index else normalize_header(col)
            if resolved not in col_index:
                raise ValueError(f"Unknown {label} column: {col!r}")
            out.append((resolved, col_index[resolved]))
        return out

    req_cols = _resolve_cols(rules.required_columns, "required")
    date_cols = _resolve_cols(rules.date_columns, "date")
    curr_cols = _resolve_cols(rules.currency_columns, "currency")

    valid_out: list[tuple[int, list[str]]] = []
    quarantined_out: list[tuple[int, list[str], str]] = []

    for row_num, row in indexed_rows:
        updated = list(row)
        failure_reason: str | None = None

        for col_name, idx in req_cols:
            if updated[idx] == "":
                failure_reason = f"missing_required:{col_name}"
                break

        if failure_reason is None:
            for col_name, idx in date_cols:
                if updated[idx] == "":
                    continue
                iso_val = normalize_date_iso(updated[idx])
                if iso_val is None:
                    failure_reason = f"invalid_date:{col_name}"
                    break
                updated[idx] = iso_val

        if failure_reason is None:
            for col_name, idx in curr_cols:
                if updated[idx] == "":
                    continue
                curr_val = normalize_currency(
                    updated[idx], default_currency=rules.default_currency
                )
                if curr_val is None:
                    failure_reason = f"invalid_currency:{col_name}"
                    break
                updated[idx] = f"{curr_val[0]} {curr_val[1]}"

        if failure_reason is not None:
            quarantined_out.append((row_num, row, failure_reason))
        else:
            valid_out.append((row_num, updated))

    return list(headers), valid_out, quarantined_out
