"""Keep the secrets away from the process that opens files of strangers."""

import ctypes
import os
import re
import resource
import signal
import sys
from pathlib import Path

from pydantic import SecretStr

from docpointer.config import Settings

_PR_SET_PDEATHSIG = 1
_PR_SET_DUMPABLE = 4
# The only variables that a pipeline process gets. A new secret stays out by default.
_SAFE_ENV = re.compile(
    r"PATH|HOME|LANG|LC_\w+|TZ|TMPDIR|PYTHON\w+|VIRTUAL_ENV|\w+_NUM_THREADS|MALLOC_\w+|SSL_CERT_(FILE|DIR)"
)


def drop_secret_env() -> None:
    """Remove the secrets from the environment that the child processes get."""
    for name in list(os.environ):
        if not _SAFE_ENV.fullmatch(name):
            del os.environ[name]


def without_secrets(settings: Settings) -> Settings:
    return settings.model_copy(update={"openai_api_key": SecretStr(""), "database_url": ""})


def lock_memory() -> None:
    """Stop other processes of the same user from reading the memory and the environment of this one."""
    _prctl(_PR_SET_DUMPABLE, 0)


def end_with_parent() -> None:
    """End this process when its parent ends, also in the middle of native code."""
    parent = os.getppid()
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    if os.getppid() != parent:  # the parent ended before the call
        os._exit(1)


def limit_memory(megabytes: int) -> None:
    """Limit the memory that a job can add. A hostile file then ends one job, and not the whole container.

    Linux counts reserved memory too. The libraries reserve some for each processor of the host, so the limit
    starts from the present value.
    """
    if megabytes and sys.platform == "linux":
        status = Path("/proc/self/status").read_text()
        present = int(re.search(r"^VmData:\s+(\d+) kB", status, re.M)[1]) * 1024  # type: ignore[index]
        resource.setrlimit(resource.RLIMIT_DATA, (present + megabytes * 1024 * 1024,) * 2)


def _prctl(option: int, value: int) -> None:
    if sys.platform != "linux":
        return
    if ctypes.CDLL(None, use_errno=True).prctl(option, ctypes.c_ulong(value), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl failed")
