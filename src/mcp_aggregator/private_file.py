"""Owner-only access for files that hold credentials."""

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)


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


def restrict_to_owner(path: Path) -> None:
    """Set an existing file to 0600 if group or others have access. Best effort."""
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            path.chmod(0o600)
    except OSError as e:
        logger.warning("Could not restrict %s to its owner; others may read it: %s", path, e)
