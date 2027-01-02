"""Create and verify PMEV CI artifacts without invoking Docker.

The delivery directory contains exactly two checksummed files and SHA256SUMS.
The image loader separately checks Docker's archive format before importing.
"""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path


MAX_BYTES = 512 << 20
FILES = {"manifest.json": 16 << 10, "SHA256SUMS": 1024, "pmev-images.tar.gz": MAX_BYTES}


def _source_path(root: Path, name: str) -> Path:
    path = root
    for part in Path(name).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("symlink in PMEV digest inputs")
    return path


def _source_digest(roots: dict[str, Path]) -> str:
    """Hash sorted relative POSIX names, NUL and fixed-size raw file digests."""
    digest = hashlib.sha256()
    for name, root in sorted(roots.items()):
        path = _source_path(root, name)
        if not path.is_file():
            raise ValueError("missing or non-regular PMEV digest input")
        digest.update(name.encode("utf-8") + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def runtime_digest(daemon_root: Path, upstream: Path) -> str:
    return _source_digest({
        "compose.pmev.yml": daemon_root,
        "compose.pmev.small.yml": daemon_root,
        "compose.pmev.private.yml": daemon_root,
        "deploy/docker/worker-seccomp.json": upstream,
        "deploy/docker/pmev-worker.apparmor": upstream,
    })


def compatibility_digest(upstream: Path) -> str:
    """Include inline Rust DDL and nested SQL, even outside numbered migrations."""
    store = "crates/pmev-store/src"
    names = {
        f"{store}/schema.sql",
        f"{store}/db/migrations.rs",
        "crates/pmev-server/src/shadow/journal.rs",
    }
    pending = [_source_path(upstream, store)]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_symlink():
                raise ValueError("symlink in PMEV store sources")
            if path.is_dir():
                pending.append(path)
            elif path.suffix.lower() in {".sql", ".rs"}:
                names.add(path.relative_to(upstream).as_posix())
    return _source_digest(dict.fromkeys(names, upstream))


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def parse_manifest(data: bytes) -> dict:
    """Validate a CI manifest. A PR head may differ from its tested merge commit."""
    if not isinstance(data, bytes):
        raise ValueError("expected manifest bytes")
    try:
        manifest = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid PMEV manifest JSON") from None

    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: dict) -> None:
    """Validate the same metadata when re-reading a deployment record."""
    formats = {
        r"[0-9a-f]{40}": ("daemon_commit", "tested_checkout", "upstream_commit"),
        r"[1-9][0-9]{0,18}": ("run_id", "run_number", "run_attempt"),
        r"[0-9a-f]{64}": ("runtime_digest", "compatibility_digest", "archive_sha256"),
    }
    fields = {"schema_version", "platform", "images", "source"}.union(*formats.values())
    if not isinstance(manifest, dict) or manifest.keys() != fields:
        raise ValueError("invalid PMEV manifest fields")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("unsupported PMEV manifest version")
    if manifest["platform"] != "linux/amd64":
        raise ValueError("unsupported PMEV platform")
    for pattern, names in formats.items():
        for name in names:
            value = manifest[name]
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"invalid PMEV manifest field {name}")

    if manifest["source"] not in ("ci-only", "dev-push"):
        raise ValueError("invalid PMEV build source")
    if manifest["source"] == "dev-push" and manifest["daemon_commit"] != manifest["tested_checkout"]:
        raise ValueError("dev push and checkout differ")

    suffix = f"{manifest['upstream_commit']}-r{manifest['run_id']}-{manifest['run_attempt']}"
    tags = (f"proofmesh-daemon:pmev-server-{suffix}", f"proofmesh-local/pmev-worker:{suffix}")
    images = manifest["images"]
    if not isinstance(images, list) or len(images) != len(tags):
        raise ValueError("expected PMEV server and worker images")
    for image, tag in zip(images, tags):
        if not isinstance(image, dict) or image.keys() != {"tag", "id"}:
            raise ValueError("invalid PMEV image fields")
        if image["tag"] != tag:
            raise ValueError("unexpected PMEV image tag")
        if not isinstance(image["id"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image["id"]):
            raise ValueError("invalid PMEV image ID")
    if images[0]["id"] == images[1]["id"]:
        raise ValueError("PMEV image IDs must differ")


def archive_digest(archive: Path) -> str:
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checksum_bytes(data: bytes, digest: str) -> bytes:
    return (
        f"{digest}  pmev-images.tar.gz\n"
        f"{hashlib.sha256(data).hexdigest()}  manifest.json\n"
    ).encode("ascii")


def verify(directory: Path) -> dict:
    """Check a private, unpacked CI artifact before loading either image."""
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError("expected a PMEV artifact directory")
        if {p.name for p in directory.iterdir()} != FILES.keys():
            raise ValueError("unexpected PMEV artifact contents")

        # send.sh uses ustar with --blocking-factor=1. Three headers and
        # two trailer blocks are in addition to the padded file contents.
        blocks = 5
        for name, limit in FILES.items():
            info = (directory / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"expected a single-link regular file for {name}")
            if not 0 < info.st_size <= limit:
                raise ValueError(f"invalid size for {name}")
            blocks += (info.st_size + 511) // 512
        if blocks * 512 > MAX_BYTES:
            raise ValueError("PMEV artifact exceeds transport limit")

        data = (directory / "manifest.json").read_bytes()
        manifest = parse_manifest(data)
        sums = (directory / "SHA256SUMS").read_bytes()
        archive = directory / "pmev-images.tar.gz"
        digest = archive_digest(archive)
    except OSError:
        raise ValueError("cannot read PMEV artifact") from None

    if digest != manifest["archive_sha256"]:
        raise ValueError("PMEV archive digest mismatch")
    expected = checksum_bytes(data, digest)
    if sorted(sums.splitlines(keepends=True)) != sorted(expected.splitlines(keepends=True)):
        raise ValueError("invalid PMEV SHA256SUMS")
    return manifest


def create(directory: Path) -> dict:
    """Finish a fresh CI staging directory containing only the saved images."""
    archive = directory / "pmev-images.tar.gz"
    if directory.is_symlink() or list(directory.iterdir()) != [archive]:
        raise ValueError("expected a fresh PMEV staging directory")
    info = archive.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_BYTES:
        raise ValueError("invalid PMEV archive")

    env = os.environ
    upstream = Path(env["PMEV_SOURCE"])
    if env["TESTED_CHECKOUT"] != env["GITHUB_SHA"]:
        raise ValueError("PMEV checkout differs from CI")
    if env["GITHUB_EVENT_NAME"] != "pull_request" and env["SOURCE_SHA"] != env["TESTED_CHECKOUT"]:
        raise ValueError("PMEV push source and checkout differ")
    dev_push = (
        env["GITHUB_EVENT_NAME"] == "push"
        and env.get("GITHUB_REPOSITORY") == "ProofMesh-org/proofmesh-daemon"
        and env.get("GITHUB_REF") == "refs/heads/dev"
        and env.get("GITHUB_REF_PROTECTED") == "true"
    )
    manifest = {
        "schema_version": 1,
        "source": "dev-push" if dev_push else "ci-only",
        "daemon_commit": env["SOURCE_SHA"],
        "tested_checkout": env["TESTED_CHECKOUT"],
        "upstream_commit": env["PMEV_REVISION"],
        "platform": "linux/amd64",
        "run_id": env["GITHUB_RUN_ID"],
        "run_number": env["GITHUB_RUN_NUMBER"],
        "run_attempt": env["GITHUB_RUN_ATTEMPT"],
        "images": [
            {"tag": env[f"PMEV_{role}_IMAGE"], "id": env[f"PMEV_{role}_ID"]}
            for role in ("SERVER", "WORKER")
        ],
        "runtime_digest": runtime_digest(Path.cwd(), upstream),
        "compatibility_digest": compatibility_digest(upstream),
        "archive_sha256": archive_digest(archive),
    }
    data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    validate_manifest(manifest)
    with (directory / "manifest.json").open("xb") as output:
        output.write(data)
    with (directory / "SHA256SUMS").open("xb") as output:
        output.write(checksum_bytes(data, manifest["archive_sha256"]))
    return verify(directory)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or verify a PMEV image artifact")
    parser.add_argument("action", choices=("create", "verify"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        operation = create if args.action == "create" else verify
        manifest = operation(args.directory)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"PMEV artifact {args.action} failed ({type(exc).__name__})") from None
    print(json.dumps(manifest, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
