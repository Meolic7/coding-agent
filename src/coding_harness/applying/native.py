"""Linux atomic exchange/no-replace; no weaker overwrite fallback is permitted."""

import ctypes
import errno
import os
import sys
from typing import Any

from coding_harness.state.apply import ApplyOperationRejected


class AtomicRename:
    def __init__(self) -> None:
        if sys.platform != "linux":
            raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
        try:
            library = ctypes.CDLL(None, use_errno=True)
            self.function: Any = library.renameat2
            self.function.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            self.function.restype = ctypes.c_int
        except AttributeError:
            raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED") from None

    def move(
        self, source: int, name: str, destination: int, target: str, *, exchange: bool = False
    ) -> None:
        if self.function(
            source, os.fsencode(name), destination, os.fsencode(target), 2 if exchange else 1
        ):
            error = ctypes.get_errno()
            code = (
                "APPLY_ATOMIC_RENAME_UNSUPPORTED"
                if error in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}
                else "APPLY_TARGET_PATH_COLLISION"
                if error == errno.EEXIST
                else "APPLY_PATH_CHANGED"
                if error == errno.ENOENT
                else "APPLY_PERMISSION_DENIED"
                if error in {errno.EPERM, errno.EACCES}
                else "APPLY_ATOMIC_IO_FAILURE"
            )
            raise ApplyOperationRejected(code)


def lock_project(descriptor: int) -> None:
    if sys.platform != "linux":
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ApplyOperationRejected("APPLY_PROJECT_CONTROLLER_ACTIVE") from None
