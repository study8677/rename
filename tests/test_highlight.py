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


def test_preserves_the_original_text_when_a_query_matches_part_of_an_expansion():
    # "İ".lower() is "i" plus a combining dot, so searching "i" matched inside
    # the expansion and the remainder restarted at the original İ: "İİstanbul".
    assert cli._highlight("İstanbul", "i") == "[İ]stanbul"
    assert cli._highlight("İİstanbul", "i") == "[İ][İ]stanbul"


def test_highlights_greek_with_contextual_final_sigma():
    # "ΟΣ".lower() is "ος" with a final sigma, so lowering character by
    # character ("οσ") no longer matched the lowered query.
    assert cli._highlight("ΟΣ", "ΟΣ") == "[ΟΣ]"


def test_highlights_greek_sigma_inside_a_sentence():
    # The leading ΟΣ lowers to a final sigma before the space, and the already
    # lowercase "ος" in τέλος still matches too.
    assert cli._highlight("ΟΣ στο τέλος", "ΟΣ") == "[ΟΣ] στο τέλ[ος]"


def test_highlights_latin_case_insensitively():
    assert cli._highlight("Hello World", "WORLD") == "Hello [World]"


def test_falls_back_to_per_character_lowering_when_lengths_disagree():
    class OddLower(str):
        # No real character lowers to a different length under a context rule,
        # so synthesize one to pin the defensive fallback.
        def lower(self):
            return super().lower() + "!"

    assert cli._lower_with_positions(OddLower("A")) == ("a", [0, 1])


def test_skips_a_match_inside_an_already_highlighted_expansion(monkeypatch):
    # Synthetic map where one original character lowered to two identical
    # characters: the second match maps back inside text already highlighted.
    monkeypatch.setattr(cli, "_lower_with_positions", lambda text: ("xx", [0, 0, 1]))
    assert cli._highlight("X", "x") == "[X]"


@pytest.mark.parametrize(
    ("text", "query"),
    [
        ("İstanbul", "i"),
        ("İİstanbul", "i"),
        ("İstanbul API logs", "api"),
        ("ﬁle FILE", "file"),
        ("Straße STRASSE", "strasse"),
        ("ΟΣ", "ΟΣ"),
        ("ΟΣ στο τέλος", "ΟΣ"),
    ],
)
def test_highlighting_never_changes_the_original_text(text, query):
    assert cli._highlight(text, query).replace("[", "").replace("]", "") == text
