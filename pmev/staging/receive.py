"""Host-installed entry point for the Docker staging project only.

An SSH forced command supplies one header and exactly three data files. Code,
Compose templates, policy, site settings and credentials stay on the host.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sys
import tarfile
import tempfile
from contextlib import contextmanager

from . import package, runtime, transaction

ROOT = Path(__file__).resolve().parents[2]
SITE = Path("/etc/pmev-docker-staging/site.json")
STATE = Path("/var/lib/pmev-docker-staging")
SHARED_LOCK = Path("/opt/proofmesh-staging/.lock")
FILES = package.FILES
MAX_BYTES = package.MAX_BYTES
POSITIVE = r"([1-9][0-9]{0,18})"
COMMAND = re.compile(
    rf"pmev-docker-v1 ([0-9a-f]{{40}}) {POSITIVE} {POSITIVE} {POSITIVE} {POSITIVE} ([0-9a-f]{{64}})"
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unpack(stream, command: str, dest: Path) -> dict:
    """Check the bounded, uncompressed ustar envelope before Docker is called."""
    match = COMMAND.fullmatch(command)
    require(match, "invalid header")
    sha, run, number, attempt, length, digest = match.groups()
    size = int(length)
    require(0 < size <= MAX_BYTES and size % 512 == 0, "invalid length")
    require(shutil.disk_usage(dest).free >= 2 * size + (64 << 20), "insufficient space")
    checksum = hashlib.sha256()
    with tempfile.TemporaryFile(dir=dest) as data:
        remaining = size
        while remaining:
            chunk = stream.read(min(remaining, 1 << 20))
            require(chunk, "short transfer")
            data.write(chunk)
            checksum.update(chunk)
            remaining -= len(chunk)
        require(not stream.read(1) and checksum.hexdigest() == digest, "wrong transfer")
        data.seek(0)
        # Only plain ustar records are part of the protocol. Do not extract
        # directory paths, ownership, permissions or any executable metadata.
        names = set()
        while len(names) < len(FILES):
            raw = data.read(512)
            require(raw[257:263] == b"ustar\0", "not ustar")
            item = tarfile.TarInfo.frombuf(raw, "ascii", "strict")
            name = item.name
            require(item.type == tarfile.REGTYPE and name in FILES and name not in names
                    and 0 < item.size <= FILES[name], "unexpected member")
            with (dest / name).open("xb") as out:
                remaining = item.size
                while remaining:
                    block = data.read(min(remaining, 1 << 20))
                    require(block, "truncated member")
                    out.write(block)
                    remaining -= len(block)
            data.seek((-item.size) % 512, io.SEEK_CUR)
            names.add(name)
        require(size - data.tell() == 1024 and not any(data.read()), "invalid trailer")
    manifest = package.verify(dest)
    require(manifest["source"] == "dev-push"
            and manifest["daemon_commit"] == manifest["tested_checkout"] == sha
            and manifest["run_id"] == run and manifest["run_number"] == number
            and manifest["run_attempt"] == attempt == "1", "release identity mismatch")
    return manifest


def site_settings(site: Path, *, automatic: bool) -> dict:
    meta = site.stat()
    require(meta.st_uid == 0 and not meta.st_mode & 0o022, "site settings must be admin-owned")
    config = json.loads(site.read_text(encoding="utf-8"))
    require(config["environment"] == "staging" and config["hostname"] == socket.gethostname(),
            "wrong host")
    require(not automatic or config["enabled"] is True, "automatic Docker releases disabled")
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", config["project"]), "invalid project")
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    require(re.fullmatch(rf"{label}(?:\.{label})+", config["site_host"]), "invalid staging DNS name")
    for key in ("pmev_dir", "policy_root"):
        path = Path(config[key])
        require(path.is_absolute() and path.is_dir(), "missing site directory")
    return config


@contextmanager
def exclusive(path):
    # Serialize with the existing staging receiver. Never create a new lock
    # in a guessed location if this host has not been prepared.
    with path.open("r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def interrupted(_sig, _frame):
    raise TimeoutError("receive timeout")


def guard_site(config, env):
    """Probe the local site's existing TLS virtual host without public DNS or credentials."""
    domain = config["site_host"]
    def fetch(path, *options):
        return runtime._run([
            "curl", "--disable", "--silent", "--noproxy", "*", "--proto", "=https",
            "--resolve", f"{domain}:443:127.0.0.1", "--max-time", "5", "--max-filesize", "262144",
            "--write-out", "\n%{http_code}", *options, f"https://{domain}{path}",
        ], env, timeout=7).rpartition("\n")

    web, _, web_status = fetch("/release.txt")
    host, _, host_status = fetch("/api/runtime")
    # Anonymous requests must be rejected before any work can be assigned.
    _, _, pmv_status = fetch("/v1/claim", "--request", "POST", "--output", "/dev/null")
    require((web_status, host_status, pmv_status) == ("200", "200", "401"), "site not ready")
    versions = web.strip(), json.loads(host)["commit"]
    require(all(re.fullmatch("[0-9a-f]{40}", rev) for rev in versions), "site version unavailable")
    return versions


class SiteStack(runtime.Stack):
    """Use only the operator's local controls. Check the existing site before and after."""

    def __init__(self, dc, env, config, folder=None):
        super().__init__(dc, env)
        self.config = config
        self.folder = folder
        self.versions = None

    def verify(self, manifest):
        super().verify(manifest)
        versions = guard_site(self.config, self.env)
        require(self.versions in (None, versions), "unrelated service changed during release")
        self.versions = versions

    def preflight(self, current, candidate):
        if self.folder is not None:
            runtime.load_images(self.folder, candidate, self.env)
        super().preflight(current, candidate)


def run(args):
    require(os.geteuid() == 0, "host administrator required")
    config = site_settings(SITE, automatic=args.adopt is None and not args.recover)
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PMEV_DIR": config["pmev_dir"],
           "PMEV_SOURCE": config["policy_root"], "DOCKER_HOST": "unix:///var/run/docker.sock"}
    dc = ["docker", "compose", "--env-file", "/dev/null", "-p", config["project"]]
    for layer in ("compose.pmev.yml", "compose.pmev.small.yml", "compose.pmev.private.yml"):
        dc.extend(["-f", str(ROOT / layer)])
    stack = SiteStack(dc, env, config)
    with tempfile.TemporaryDirectory(dir=STATE) as temp:
        if args.adopt:
            folder = args.adopt.resolve(strict=True)
            manifest = package.verify(folder)
            require(manifest["source"] == "dev-push", "not a protected dev build")
        elif not args.recover:
            folder = Path(temp)
            signal.signal(signal.SIGALRM, interrupted)
            signal.alarm(300)
            try:
                manifest = unpack(sys.stdin.buffer, os.environ.get("SSH_ORIGINAL_COMMAND", ""), folder)
            finally:
                signal.alarm(0)
        # Once all input has arrived a disconnected SSH client must not leave
        # the project half-updated. Do not write to its pipes until commit.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        with exclusive(SHARED_LOCK):
            approved = package.runtime_digest(ROOT, Path(env["PMEV_SOURCE"]))
            if not args.adopt:
                baseline = transaction.current(STATE)
                require(baseline["runtime_digest"] == approved, "baseline runtime mismatch")
            if args.recover:
                return transaction.recover(STATE, stack)
            require(manifest["runtime_digest"] == approved,
                    "installed Compose or policy differs from the tested version")
            if args.adopt:
                stack.preflight(manifest, manifest)
                return transaction.adopt(STATE, manifest, stack)
            return transaction.deploy(STATE, manifest, SiteStack(dc, env, config, folder))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--adopt", type=Path, help="register an already running, verified local baseline")
    mode.add_argument("--recover", action="store_true", help="retry recovery locally under the deployment lock")
    args = parser.parse_args()
    try:
        code = run(args)
    except Exception as exc:
        # Never return site data or command output over SSH.
        print(f"Docker staging stopped ({type(exc).__name__}). Check local state.", file=sys.stderr)
        return 10
    confirmation = "Docker staging verified"
    if not code and not (args.adopt or args.recover):
        confirmation += " " + os.environ["SSH_ORIGINAL_COMMAND"].rsplit(" ", 1)[-1]
    print({0: confirmation, 10: "Docker staging refused",
           20: "Release failed, prior version verified", 30: "Recovery unconfirmed, operator required"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
