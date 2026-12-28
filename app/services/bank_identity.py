"""Compare bank identifiers without rewriting the original statement text."""


def numeric_check(value) -> str:
    """Only a number can contradict a different numeric check reference."""
    text = str(value or "").strip()
    return text.lstrip("0") if text.isascii() and text.isdigit() else ""


def check_key(value) -> str:
    """Keep an alphanumeric check reference intact. Ignore numeric zero padding."""
    return numeric_check(value) or str(value or "").strip()
