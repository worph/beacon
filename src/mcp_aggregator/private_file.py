"""Atomic writes for files that hold credentials."""

import os
from pathlib import Path


def write_private_file(path: Path, text: str) -> None:
    """Atomically replace `path` with `text`, readable by the owner only.

    The temporary file is created 0600 before anything is written to it, so the
    content is never exposed under a wider mode.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    # A leftover from an interrupted write would keep its own, maybe wider, mode.
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.replace(path)
