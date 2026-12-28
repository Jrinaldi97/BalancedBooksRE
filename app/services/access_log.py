"""Keep capability URLs, callback codes and search text out of access logs."""

import logging
import re
from urllib.parse import unquote

_LINK = re.compile(r"^/(pay|portal|print|api/ocr/intake)/[^/]+")
_REQUEST = "/api/portfolio/requests/"
# Only a small set of public payment-result flags is useful for diagnosis.
_PAYMENT_FLAGS = re.compile(
    r"(?:status=(?:success|cancel|cancelled|failed)|provider=(?:stripe|paypal|square))"
)


def masked(target: str) -> str:
    """Sanitize Uvicorn's request target without changing the request itself."""
    path, _, query = target.partition("?")
    # Uvicorn logs raw_path. Recognize encoded path prefixes too, without
    # putting decoded control characters into the log.
    decoded = unquote(path)
    if not decoded.startswith("/") or decoded.startswith("//"):
        return "[redacted]"
    match = _LINK.match(decoded)
    if match:
        suffix = decoded[match.end() :]
        if not re.fullmatch(r"(?:/[A-Za-z0-9._-]+)*/?", suffix):
            suffix = ""
        path = f"/{match[1]}/[link]{suffix}"
    elif decoded.startswith(_REQUEST):
        # Client-generated request keys may include vendor names or paths.
        path = _REQUEST + "[key]"
    if query:
        if path.startswith("/pay/") and all(
            _PAYMENT_FLAGS.fullmatch(part) for part in query.split("&")
        ):
            return f"{path}?{query}"
        return f"{path}?[redacted]"
    return path


def mask_token_addresses(record):
    """Filter before formatting so all handlers receive the same safe URL."""
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], masked(args[2]), *args[3:])
    return True


logging.getLogger("uvicorn.access").addFilter(mask_token_addresses)
