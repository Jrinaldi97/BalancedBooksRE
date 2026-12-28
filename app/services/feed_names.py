"""Mask account numbers embedded in bank-supplied labels (SlowBooks 81fecaf7)."""

import re

_NUMBER = re.compile(r"\d{7,}|\d{4}(?:[ -]\d{4}){2,}")
_YEAR = re.compile(r"(?:19|20)\d{2}")


def last_four_only(label: str) -> str:
    """Retain short branch codes and dates, including lists of years."""

    def display(match):
        parts = re.split(r"[ -]", match[0])
        if all(_YEAR.fullmatch(part) for part in parts):
            return match[0]
        return "…" + match[0][-4:]

    return _NUMBER.sub(display, label)
