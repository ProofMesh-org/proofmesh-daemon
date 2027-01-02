"""One local journal for a pre-provisioned PMEV Docker staging project.

The caller holds the site-wide lock and checks the installed templates. Only
Stack changes containers. Neither releases nor recovery restore state volumes.
Exit codes: 0 verified, 10 refused, 20 failed but restored, 30 unconfirmed.
"""

import json
import os
import stat
import tempfile
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path

from .package import validate_manifest

_DIGESTS = ("runtime_digest", "compatibility_digest")


class _Busy(BlockingIOError):
    """Another transaction holds the project lock."""


class _Uncertain(OSError):
    """A rename may have committed. Re-read the journal before taking action."""


def _write(root, fd, state):
    tmp = tempfile.NamedTemporaryFile(dir=root, prefix=".state-", delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(json.dumps(state, sort_keys=True, allow_nan=False).encode() + b"\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.replace(path, root / "state.json")
            os.fsync(fd)
        except Exception as exc:
            # Only an intact temporary name proves the old record still applies.
            try:
                path.lstat()
            except OSError:
                raise _Uncertain("state commit unconfirmed") from exc
            raise
    finally:
        with suppress(OSError):
            path.unlink()


@contextmanager
def _locked(root):
    import fcntl

    # Lock the stable directory inode, never the file we atomically replace.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise _Busy from exc
        # A prior rename may have succeeded while its directory sync failed.
        # Confirm that visible record before accepting even a no-op retry.
        os.fsync(fd)
        yield partial(_write, root, fd)
    finally:
        os.close(fd)


def _read(root):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate state field")
        return obj

    try:
        fd = os.open(root / "state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular state file")
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("oversized state file")
    state = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    order = ("previous", "current", "failed", "pending")
    if not isinstance(state, dict) or state.keys() != {*order, "frozen"}:
        raise ValueError("invalid state fields")
    if type(state["frozen"]) is not bool or (state["frozen"] and state["pending"] is None):
        raise ValueError("invalid recovery state")
    current = state["current"]
    if not isinstance(current, dict):
        raise ValueError("missing current release")
    last = 0
    for key in order:
        release = state[key]
        if release is not None:
            validate_manifest(release)
            number = int(release["run_number"])
            if number <= last or any(release[k] != current[k] for k in _DIGESTS):
                raise ValueError("inconsistent release history")
            last = number
    return state


def current(state_dir: Path) -> dict:
    """Return the committed manifest, including while a switch is pending."""
    with _locked(state_dir):
        state = _read(state_dir)
        if state is None:
            raise FileNotFoundError("missing PMEV baseline")
        return state["current"]


def adopt(state_dir: Path, baseline: dict, stack) -> int:
    """Register an already running, verified baseline. Never start services."""
    try:
        with _locked(state_dir) as write:
            if _read(state_dir) is not None:
                return 10
            validate_manifest(baseline)
            stack.verify(baseline)
            write(dict(current=baseline, previous=None, pending=None, failed=None, frozen=False))
            return 0
    except _Uncertain:
        return 30
    except Exception:
        return 10


def _restore(write, state, stack):
    # Block automatic re-entry if this recovery itself fails or is interrupted.
    if not state["frozen"]:
        write(dict(state, frozen=True))
    old = state["current"]
    stack.prepare_recovery(old, state["pending"])
    stack.apply(old)
    stack.verify(old)
    write(dict(state, failed=state["pending"], pending=None, frozen=False))


def recover(state_dir: Path, stack) -> int:
    """Only an administrator can retry a frozen recovery."""
    try:
        with _locked(state_dir) as write:
            state = _read(state_dir)
            if state is None:
                return 10
            if state["pending"] is None:
                stack.verify(state["current"])
            else:
                _restore(write, state, stack)
            return 0
    except _Busy:
        return 10
    except Exception:
        return 30


def deploy(state_dir: Path, candidate: dict, stack) -> int:
    """Finish an interrupted transaction or deploy one release, never both."""
    try:
        with _locked(state_dir) as write:
            state = _read(state_dir)
            if state is None:
                return 10
            if state["frozen"]:
                return 30
            if state["pending"] is not None:
                _restore(write, state, stack)
                return 20

            old = state["current"]
            latest = state["failed"] or old
            # A Docker operation can outlive its client. An interruption while
            # applying must require manual recovery, even on a full disk.
            pending = dict(state, pending=candidate, frozen=True)
            try:
                validate_manifest(candidate)
                if any(candidate[k] != old[k] for k in _DIGESTS):
                    return 10
                if candidate == old and not state["failed"]:
                    stack.verify(old)
                    return 0
                if int(candidate["run_number"]) <= int(latest["run_number"]):
                    return 10
                stack.preflight(old, candidate)
                stack.verify(old)
                write(pending)
            except _Uncertain:
                return 30
            except Exception:
                return 10

            applying = True
            try:
                stack.apply(candidate)
                applying = False
                # Only a completed switch is safe to recover automatically.
                checking = dict(pending, frozen=False)
                write(checking)
                pending = checking
                stack.verify(candidate)
                write(dict(state, current=candidate, previous=old, failed=None))
                return 0
            except _Uncertain:
                return 30
            except Exception as exc:
                if applying and isinstance(exc, TimeoutError):
                    return 30
                _restore(write, pending, stack)
                return 20
    except _Busy:
        return 10
    except Exception:
        return 30
