"""Run the migration, the API and the worker in one container. Run it with: python -m docpointer.serve

A small host starts and stops one container. If one of the two processes ends, the other one stops too, so
that the host starts the container again.
"""

import signal
import subprocess
import sys
import time

from docpointer.config import get_settings
from docpointer.migrate import migrate


def main() -> int:
    migrate(get_settings().database_url)
    processes = [
        subprocess.Popen([sys.executable, "-m", f"docpointer.{name}"])  # noqa: S603
        for name in ("api", "worker")
    ]
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping and all(p.poll() is None for p in processes):
        time.sleep(0.2)
    for process in processes:
        process.terminate()
    codes = [process.wait() for process in processes]
    return 0 if stopping else max(1, *codes)


if __name__ == "__main__":
    sys.exit(main())
