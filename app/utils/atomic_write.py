"""Replace a file in one step, so an interrupted write never truncates it.

Phase 5: shutdown ends the process once MRD_SHUTDOWN_TIMEOUT_SECONDS runs
out, which can land in the middle of a final flush. Writing to a temporary
file next to the target and then calling os.replace() means readers (and
the next start) see either the old contents or the new ones, never half a
file. An interrupted write leaves only a ``*.tmp`` file behind.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path


def write_text_atomic(path: str | os.PathLike[str], text: str, *, encoding: str = 'utf-8') -> None:
    """Write `text` to `path` through a temporary file in the same directory.

    The temporary name is unique per call, so two writers never share one.
    If the write or the replace fails, the temporary file is removed and the
    error is raised.
    """
    target = Path(path)
    tmp = target.with_name(f'{target.name}.{uuid.uuid4().hex[:8]}.tmp')
    try:
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:  # never created, or already gone
            pass
        raise
