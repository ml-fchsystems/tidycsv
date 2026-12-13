from base_core.core.verifier import check_syntax, sha256_bytes


def test_check_syntax_valid_and_invalid() -> None:
    assert check_syntax("x = 1") is True
    assert check_syntax("def bad(:") is False


def test_sha256_bytes_deterministic() -> None:
    assert sha256_bytes(b"hello") == sha256_bytes(b"hello")
