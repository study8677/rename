import pytest

from rename import cli


@pytest.fixture(autouse=True)
def bracket_highlights(monkeypatch):
    # _c only emits ANSI on a TTY; make the highlighted span visible instead.
    monkeypatch.setattr(cli, "_c", lambda text, code: f"[{text}]")


def test_highlights_ascii_repeated_matches():
    assert cli._highlight("abc abc", "BC") == "a[bc] a[bc]"


def test_keeps_positions_after_lowercase_expansion():
    # "İ".lower() is two code points, so a position found in the lowered text
    # used to land one character late on the original.
    assert cli._highlight("İstanbul API logs", "api") == "İstanbul [API] logs"


def test_highlights_a_query_that_expands_when_lowered():
    assert cli._highlight("İstanbul", "İ") == "[İ]stanbul"


def test_repeated_matches_after_expansion():
    assert cli._highlight("İİ link LINK", "link") == "İİ [link] [LINK]"


def test_handles_empty_and_absent_query():
    assert cli._highlight("hello", "") == "hello"
    assert cli._highlight("hello", "xyz") == "hello"
