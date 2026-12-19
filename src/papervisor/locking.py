"""A lock on a file that is read, changed and replaced (#61).

Files such as ``protocol.yaml`` and a decisions file are replaced whole,
through a temporary file and a rename. Two writers that both read the file,
then both replace it, would lose one change. :func:`file_lock` makes the
read and the replacement one step for everyone who takes it.
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on the file at ``path``.

    The lock is an ``flock`` on the file itself, so no lock file is left
    beside it. Replacing the file gives the path a new file; a writer that
    was waiting on the old one notices, and takes the lock on the new one
    before going on, so it then reads what the first writer wrote. Read the
    file again once the lock is held. Nothing to lock while the file does
    not exist. Windows has no ``flock``, so there the lock does nothing.

    Raises:
        OSError: if the file is removed while waiting for it.
    """
    path = Path(path)
    if sys.platform == "win32" or not path.is_file():
        yield
        return
    import fcntl

    while True:
        handle = open(path, "rb")
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            current = os.fstat(handle.fileno()).st_ino == os.stat(path).st_ino
        except OSError:
            handle.close()
            raise
        if current:
            break
        handle.close()  # replaced while waiting: lock the file now at the path
    try:
        yield
    finally:
        handle.close()  # closing the file releases the lock
