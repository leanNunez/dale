"""The shared environment parsers (log D111): a bad value is `None`, never an exception, and no
value is converted before it is checked for length and script."""

import pytest

from dale.apps.env import finite_number, names, text, whole_number


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", 1), ("65535", 65535), ("0", None), ("65536", None), ("-1", None), ("", 8000)],
)
def test_a_whole_number_is_from_1_to_the_maximum(value: str, expected: int | None) -> None:
    assert whole_number({"V": value}, "V", 8000, 65535) == expected


@pytest.mark.parametrize("value", ["000080", "٣", "1e3", " 7", "7.0"])
def test_a_whole_number_is_ascii_digits_within_its_length(value: str) -> None:
    assert whole_number({"V": value}, "V", 8000, 65535, max_chars=5) is None


def test_a_missing_variable_takes_the_default() -> None:
    assert whole_number({}, "V", 8000, 65535) == 8000
    assert text({}, "V", "04:00") == "04:00"


def test_a_long_or_non_ascii_text_is_refused_before_any_conversion() -> None:
    assert text({"V": "9" * 21}, "V", "1") is None and text({"V": "٣"}, "V", "1") is None
    assert text({"V": "9" * 20}, "V", "1") == "9" * 20


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("90", 90.0),
        ("0.5", 0.5),
        ("nan", None),
        ("inf", None),
        ("x", None),
        (None, None),
        ("", None),
    ],
)
def test_a_finite_number_or_none(raw: str | None, expected: float | None) -> None:
    assert finite_number(raw) == expected


def test_names_drops_blank_entries() -> None:
    assert names({"V": "a.example, ,b.example,"}, "V") == ["a.example", "b.example"]
    assert names({}, "V") == []
