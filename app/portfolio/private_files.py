"""Open local secrets once, verify that descriptor, then read only it."""

import os
from pathlib import Path
import stat


def private_text(path: Path, *, limit=4096, tighten=False):
    """Native setup may tighten an existing file. Adapters must only read it."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    elif path.is_symlink():
        raise ValueError("Private files cannot be symbolic links")
    try:
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (
                hasattr(os, "geteuid") and info.st_uid != os.geteuid()
            ):
                raise ValueError(
                    "Private files must be regular files owned by this user"
                )
            if info.st_size > limit:
                raise ValueError("Private file exceeds its size limit")
            if tighten and stat.S_IMODE(info.st_mode) != 0o600:
                if info.st_nlink != 1:
                    raise ValueError("Cannot change permissions of a linked file")
                os.fchmod(fd, 0o600)
            elif info.st_mode & 0o077:
                raise ValueError("Private file permissions must be owner-only (0600)")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Private file exceeds its size limit")
            return data.decode("utf-8")
        finally:
            os.close(fd)
    except (OSError, UnicodeDecodeError):
        raise ValueError("Cannot read a private file") from None
