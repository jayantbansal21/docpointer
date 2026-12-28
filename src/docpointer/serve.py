"""Run the migration, the API and the worker in one container. Run it with: python -m docpointer.serve

A small host starts and stops one container. If one of the two processes ends, the other one stops too, so
that the host starts the container again.
"""

import os
import signal
import subprocess
import sys
import time

from docpointer.config import get_settings
from docpointer.hardening import lock_memory
from docpointer.migrate import migrate


def main() -> int:
    lock_memory()
    migrate(get_settings().database_url)
    # The API does not use the OpenAI key, so it does not get it.
    api_env = {name: value for name, value in os.environ.items() if name.upper() != "OPENAI_API_KEY"}
    processes = [
        subprocess.Popen([sys.executable, "-m", f"docpointer.{name}"], env=env)  # noqa: S603
        for name, env in (("api", api_env), ("worker", None))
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
