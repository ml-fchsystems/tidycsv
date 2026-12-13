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


def clean_rows(
    headers: list[str],
    rows: list[list[str]],
) -> tuple[list[str], list[list[str]], list[tuple[int, list[str], str]]]:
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

    valid: list[list[str]] = []
    quarantined: list[tuple[int, list[str], str]] = []
    for idx, row in enumerate(rows, start=1):
        trimmed = [cell.strip() for cell in row]
        if len(trimmed) != len(norm_headers):
            quarantined.append((idx, trimmed, "column_count_mismatch"))
        elif all(cell == "" for cell in trimmed):
            quarantined.append((idx, trimmed, "empty_row"))
        else:
            valid.append(trimmed)
    return norm_headers, valid, quarantined