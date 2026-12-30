# ============================================================================
# Upload size limits for imports, attachments, logos and receipt OCR.
#
# Cap the bytes each route reads and bound the work needed to open them.
# Compressed file size alone cannot predict the decoded image size.
#
# Ported concept from the joelmacklow fork's upload_limits service.
# ============================================================================

import io
from functools import partial

import anyio
from anyio.lowlevel import RunVar
from fastapi import HTTPException, UploadFile

# Text imports (CSV/IIF/OFX bank files) are far smaller than binary media;
# 20 MB is orders of magnitude above any real statement or ledger export.
MAX_IMPORT_BYTES = 20 * 1024 * 1024


async def read_limited(
    file: UploadFile, max_bytes: int = MAX_IMPORT_BYTES, label: str = "File"
) -> bytes:
    """Read an UploadFile, rejecting bodies over max_bytes with a 413.

    Reads max_bytes + 1 so oversize detection doesn't require buffering
    the whole oversized body.
    """
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"{label} is too large " f"(limit {max_bytes // (1024 * 1024)} MB)."
            ),
        )
    return content


# Adapted for the BBRE local service from SlowBooks Pro 2.34.2 (ada5e0d9).
# Keep the limiter with its own event loop. A new server or test loop must
# never wait on an event bound to a previous one.
MAX_READS_AT_ONCE = 2
_reads_at_once = RunVar("bbre_upload_readers")


async def read_in_worker(reader, *args, **kwargs):
    """Bound concurrent expansion work without blocking the native API loop."""
    limiter = _reads_at_once.get(None)
    if limiter is None:
        limiter = anyio.CapacityLimiter(MAX_READS_AT_ONCE)
        _reads_at_once.set(limiter)
    return await anyio.to_thread.run_sync(
        partial(reader, *args, **kwargs), limiter=limiter
    )


MAX_IMAGE_PIXELS = 100_000_000
MAX_ENLARGED_PIXELS = 40_000_000
SCAN_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")
LOGO_IMAGE_FORMATS = (*SCAN_IMAGE_FORMATS, "GIF")


class ImageTooLarge(ValueError):
    """A scan or logo exceeds the pixel budget before decoding."""


def check_pixels(width: int, height: int) -> None:
    if width * height > MAX_IMAGE_PIXELS:
        raise ImageTooLarge(
            f"The image is too large to read ({width:,} x {height:,} pixels). "
            f"Save a smaller copy with at most {MAX_IMAGE_PIXELS:,} pixels."
        )


def open_image(data: bytes, formats):
    """Read the header using only the formats supported by this endpoint."""
    from PIL import Image

    try:
        image = Image.open(io.BytesIO(data), formats=list(formats))
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageTooLarge(
            "The image is too large to read. Save a smaller copy."
        ) from exc
    try:
        check_pixels(*image.size)
    except ImageTooLarge:
        image.close()
        raise
    return image


def enlargement(width: int, height: int, wanted: int, max_factor: int) -> int:
    """Bound OCR scaling while retaining the mapping to source coordinates."""
    factor = max(1, min(wanted, max_factor))
    while factor > 1 and width * height * factor * factor > MAX_ENLARGED_PIXELS:
        factor -= 1
    return factor
