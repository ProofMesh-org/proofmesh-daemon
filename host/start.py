"""Run migrations, bootstrap the private state, then replace PID 1 with pm-host."""
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from bootstrap import main as bootstrap, read_host_token, validate_state_path


def migrate(wait):
    deadline = time.monotonic() + wait
    while True:
        # The retry deadline never interrupts an in-flight migration. An explicit
        # container stop does, and must never fall through to bootstrap or serve.
        with subprocess.Popen(["pm-host", "--migrate"]) as child:
            try:
                status = child.wait()
            except SystemExit:
                child.terminate()
                raise
        if status == 0:
            return
        if status != 3:
            sys.exit(status if status >= 0 else 128 - status)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2, remaining))
        if time.monotonic() >= deadline:
            print("database connection remained unavailable", file=sys.stderr)
            sys.exit(3)


def stop(signum, frame):
    sys.exit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if not os.environ["PROOFMESH_DATABASE_URL"].strip():
        sys.exit("PROOFMESH_DATABASE_URL is required")
    try:
        wait = float(os.environ.get("PROOFMESH_DB_WAIT_SECONDS") or "60")
        if not math.isfinite(wait) or wait < 0:
            raise ValueError
    except ValueError:
        sys.exit("PROOFMESH_DB_WAIT_SECONDS must be a finite non-negative number")

    state = Path(os.environ.get("PROOFMESH_STATE_DIR", "/state"))
    validate_state_path(state)
    print("==> applying schema migrations", file=sys.stderr)
    migrate(wait)
    print("==> bootstrapping the Host token", file=sys.stderr)
    bootstrap(["--state-dir", str(state)])
    os.environ["PROOFMESH_RUST_HOST_TOKEN"] = read_host_token(state)
    print("==> starting pm-host", file=sys.stderr)
    os.execvp("pm-host", ["pm-host"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError):
        sys.exit("Host startup failed: check executable and private state directory")
