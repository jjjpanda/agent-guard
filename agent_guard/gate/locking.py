import errno
import os
import time
from contextlib import contextmanager

from ..core.config import store_dir


def lock(handle, release=False):
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def test_slot():
    path = store_dir() / "push-tests.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        waiting = False
        while True:
            try:
                lock(handle)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not waiting:
                    print("agent-guard: waiting for another push check's tests", flush=True)
                    waiting = True
                time.sleep(0.1)
        try:
            yield
        finally:
            lock(handle, release=True)
