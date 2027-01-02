"""Local Docker operations for the administrator-provisioned PMEV staging project."""

import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import subprocess
import tarfile
import zlib

from . import health, package


def _run(argv: list[str], env: dict[str, str], *, timeout: int = 30) -> str:
    """Return stdout for local inspection only. Never echo argv or Docker output."""
    try:
        with subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as proc:
            try:
                stdout, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Compose is a CLI plugin. Stop it too before attempting rollback.
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except ProcessLookupError:
                    pass
                raise TimeoutError("Docker command timed out") from None
            # A killed CLI can leave a mutation in progress on the engine.
            # Freeze the transaction before issuing another switch.
            if proc.returncode < 0 or proc.returncode in (124, 129, 130, 137, 143):
                raise TimeoutError("Docker operation completion unconfirmed")
            if proc.returncode:
                raise RuntimeError(f"Docker command failed (exit {proc.returncode})")
            return stdout.decode("utf-8")
    except TimeoutError:
        raise
    except (OSError, ValueError):
        raise RuntimeError("Docker command or response unavailable") from None


def _short_tag(tag: str) -> str:
    tag = tag.removeprefix("docker.io/")
    return tag.removeprefix("library/") if tag.count("/") == 1 else tag


def _read_metadata(path: Path):
    """Scan once, keeping only small JSON objects. Never extract image layers."""
    files, metadata = {}, {}
    budget = 16 << 20
    with gzip.open(path, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = member.name
            part = PurePosixPath(name)
            if (name in files or not name or name != str(part) or part.is_absolute()
                    or ".." in part.parts or "\\" in name or member.size < 0
                    or not (member.isfile() or member.isdir())
                    or tar.offset > 4 << 30 or len(files) >= 4096):
                raise RuntimeError("Invalid Docker archive member or size")
            files[name] = member.size if member.isfile() else None
            if not member.isfile() or member.size > 1 << 20:
                continue
            if not (name.endswith(".json") or name.startswith("blobs/sha256/") or name == "repositories"):
                continue
            with tar.extractfile(member) as data:
                raw = data.read()
            if raw.lstrip()[:1] in (b"{", b"["):
                budget -= len(raw)
                if budget < 0:
                    raise RuntimeError("Excessive Docker metadata")
                metadata[name] = raw
        # tarfile can buffer bytes beyond its first zero block. Consume that
        # buffer and the gzip trailer, requiring at least one more zero block.
        tail = tar.fileobj.read((1 << 20) + 1)
        if not 512 <= len(tail) <= 1 << 20 or any(tail):
            raise RuntimeError("Unexpected data after image tar")
    return files, metadata


def _archive_json(metadata: dict, name: str):
    raw = metadata[name]
    if name not in {"manifest.json", "index.json", "repositories"}:
        digest = name.split("/")[-1].removesuffix(".json")
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError("Image metadata digest mismatch")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=package._unique_object)


def _oci_blob(files, descriptor):
    digest = descriptor["digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or "data" in descriptor:
        raise RuntimeError("invalid OCI descriptor")
    path = "blobs/sha256/" + digest[7:]
    if type(descriptor["size"]) is not int or descriptor["size"] != files[path]:
        raise RuntimeError("invalid OCI blob size")
    return path


def _check_oci(files: dict, metadata: dict, expected: dict[str, str]) -> dict[str, str]:
    """Resolve expected image IDs to config digests for the manifest.json check."""
    if "index.json" not in files:
        if "oci-layout" in files:
            raise RuntimeError("missing OCI index")
        return expected

    index = _archive_json(metadata, "index.json")
    if index["schemaVersion"] != 2 or len(index["manifests"]) != len(expected):
        raise RuntimeError("unexpected OCI index")
    image_name = "io.containerd.image.name"
    ref_name = "org.opencontainers.image.ref.name"
    configs = {}
    for root in index["manifests"]:
        annotations = root["annotations"]
        ref = annotations.get(ref_name)
        tag = _short_tag(annotations.get(image_name, ref))
        if tag not in expected or tag in configs:
            raise RuntimeError("unexpected OCI tag")
        if ref is not None and ref != tag.rsplit(":", 1)[-1] and _short_tag(ref) != tag:
            raise RuntimeError("inconsistent OCI tag")

        # A containerd export may wrap the single image manifest in an index.
        desc = root
        for depth in range(2):
            platform = desc.get("platform")
            if platform is not None and (platform.get("os"), platform.get("architecture")) != ("linux", "amd64"):
                raise RuntimeError("unexpected OCI platform")
            doc = _archive_json(metadata, _oci_blob(files, desc))
            kind = desc["mediaType"]
            if doc["schemaVersion"] != 2 or doc.get("mediaType", kind) != kind:
                raise RuntimeError("unexpected OCI document")
            if kind in ("application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json"):
                break
            if depth or kind not in ("application/vnd.oci.image.index.v1+json",
                                      "application/vnd.docker.distribution.manifest.list.v2+json"):
                raise RuntimeError("unexpected OCI descriptor type")
            if len(doc["manifests"]) != 1:
                raise RuntimeError("unexpected OCI manifest count")
            desc = doc["manifests"][0]
            if {image_name, ref_name} & desc.get("annotations", {}).keys():
                raise RuntimeError("unexpected nested OCI tag")

        for layer in doc["layers"]:
            _oci_blob(files, layer)
        _oci_blob(files, doc["config"])
        config = doc["config"]["digest"]
        if expected[tag] not in (root["digest"], desc["digest"], config):
            raise RuntimeError("OCI image ID mismatch")
        configs[tag] = config
    return configs


def _check_archive(archive: Path, manifest: dict) -> None:
    """Check both views of docker save before Docker can assign any names."""
    expected = {image["tag"]: image["id"] for image in manifest["images"]}
    try:
        files, metadata = _read_metadata(archive)
        configs = _check_oci(files, metadata, expected)
        if "repositories" in files:
            repos = _archive_json(metadata, "repositories")
            tags = [_short_tag(f"{repo}:{tag}") for repo, refs in repos.items() for tag in refs]
            if sorted(tags) != sorted(expected):
                raise RuntimeError("Unexpected legacy Docker tag")
        if "manifest.json" in files:
            paths = {}
            for row in _archive_json(metadata, "manifest.json"):
                [name] = row["RepoTags"]
                tag = _short_tag(name)
                if (tag in paths or tag not in configs or not isinstance(row["Layers"], list)
                        or any(files.get(p) is None for p in row["Layers"])):
                    raise RuntimeError("Unexpected Docker image tag or layer")
                paths[tag] = row["Config"]
        elif "index.json" in files and "oci-layout" in files:
            paths = {tag: "blobs/sha256/" + value[7:] for tag, value in configs.items()}
        else:
            raise RuntimeError("Missing Docker image manifest")
        for tag, value in configs.items():
            digest = value[7:]
            if paths[tag] not in (digest + ".json", "blobs/sha256/" + digest):
                raise RuntimeError("Unexpected Docker image ID")
            config = _archive_json(metadata, paths[tag])
            if ((config["os"], config["architecture"]) != ("linux", "amd64")
                    or config["config"]["Labels"]["org.opencontainers.image.revision"]
                    != manifest["upstream_commit"]):
                raise RuntimeError("Unexpected image platform or revision")
    except (OSError, EOFError, tarfile.TarError, zlib.error, KeyError, ValueError,
            TypeError, AttributeError, RecursionError):
        raise RuntimeError("Invalid Docker image archive") from None


def _check_images(manifest: dict, env: dict[str, str]) -> None:
    """Check the exact two local references without pulling or running them."""
    server, worker = manifest["images"]
    raw = _run(["docker", "image", "inspect", server["tag"], worker["tag"]], env)
    try:
        inspected = json.loads(raw)
        if not isinstance(inspected, list):
            raise ValueError
        for expected, actual in zip((server, worker), inspected, strict=True):
            # An identical image may already have a tag from an earlier run.
            # Only the incoming archive is restricted to exactly two tags.
            tags = actual["RepoTags"]
            if (
                actual["Id"] != expected["id"]
                or (actual["Os"], actual["Architecture"]) != ("linux", "amd64")
                or not isinstance(tags, list)
                or expected["tag"] not in map(_short_tag, tags)
                or actual["Config"]["Labels"]["org.opencontainers.image.revision"]
                != manifest["upstream_commit"]
            ):
                raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError("PMEV image identity or platform mismatch") from None


def load_images(directory: Path, manifest: dict, env: dict[str, str]) -> None:
    """Import verified images under the caller's host deployment lock."""
    if package.verify(directory) != manifest:
        raise RuntimeError("PMEV artifact manifest changed")
    archive = directory / "pmev-images.tar.gz"
    _check_archive(archive, manifest)

    missing = False
    for image in manifest["images"]:
        # Only a successful empty listing means absent. An inspect failure
        # could also mean the daemon is unavailable and must never allow load.
        ids = _run(["docker", "image", "ls", "--no-trunc", "--quiet",
                    "--filter", f"reference={image['tag']}"], env).splitlines()
        if not ids:
            missing = True
        elif ids != [image["id"]]:
            raise RuntimeError("PMEV image tag already has a different ID")
    if missing:
        _run(["docker", "image", "load", "--input", str(archive)], env, timeout=300)
    _check_images(manifest, env)


def _check_state_volumes(
    project: str, config: dict, containers: dict[str, dict], env: dict[str, str],
) -> None:
    """Check both existing state volumes even when recovery has removed a container."""
    names = {s: f"{project}_{s}-state" for s in ("pmev-server", "pmev-shadow")}
    raw = _run(["docker", "volume", "inspect", *names.values()], env)
    try:
        inspected = json.loads(raw)
        volumes = {v["Name"]: v for v in inspected}
        if len(inspected) != len(names) or volumes.keys() != set(names.values()):
            raise RuntimeError("missing or unexpected PMEV state volume")
        for service, name in names.items():
            key, target = f"{service}-state", f"/var/lib/{service}"
            spec = config["volumes"][key]
            volume = volumes[name]
            labels = volume.get("Labels") or {}
            if (spec["name"] != name or spec.get("external") or spec.get("driver_opts")
                    or spec.get("driver", "local") != "local"
                    or volume["Driver"] != "local" or volume.get("Options")
                    or labels.get("com.docker.compose.project") != project
                    or labels.get("com.docker.compose.volume") != key):
                raise RuntimeError("PMEV state volume ownership or driver mismatch")
            mounts = config["services"][service]["volumes"]
            declared = [m for m in mounts if m["type"] == "volume"
                        or m["target"] == target or m["target"].startswith(target + "/")]
            if (len(declared) != 1 or declared[0]["type"] != "volume"
                    or declared[0]["source"] != key or declared[0]["target"] != target
                    or declared[0].get("read_only", False) is not False
                    or (declared[0].get("volume") or {}).get("subpath")):
                raise RuntimeError("unexpected PMEV state volume declaration")
            if service in containers:
                actual = [m for m in containers[service]["Mounts"] if m["Type"] == "volume"
                          or m["Destination"] == target or m["Destination"].startswith(target + "/")]
                if (len(actual) != 1 or actual[0]["Type"] != "volume"
                        or actual[0]["Name"] != name or actual[0]["Destination"] != target
                        or actual[0]["RW"] is not True):
                    raise RuntimeError("unexpected PMEV state volume mount")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise RuntimeError("invalid PMEV state volume metadata") from None


def _check_network(project: str, config: dict, containers: dict, env: dict) -> None:
    """Only the shadow may depend on the server's network namespace."""
    bridge = f"{project}_pmev-l1"
    network = config["networks"]["pmev-l1"]
    services = config["services"]
    [live] = json.loads(_run(["docker", "network", "inspect", bridge], env))
    [subnet] = live["IPAM"]["Config"]
    endpoints = set(live["Containers"] or {})
    server = containers.get("pmev-server")
    if (network["name"] != bridge or network.get("external")
            or network["driver"] != "bridge" or live["Driver"] != "bridge"
            or live["Name"] != bridge
            or live["Internal"] is not network.get("internal", False)
            or endpoints - ({server["Id"]} if server else set())
            or live["Labels"]["com.docker.compose.project"] != project
            or live["Labels"]["com.docker.compose.network"] != "pmev-l1"
            or subnet["Subnet"] != "172.30.87.0/29" or subnet["Gateway"] != "172.30.87.1"
            or set(services["pmev-server"]["networks"]) != {"pmev-l1"}
            or services["pmev-shadow"]["network_mode"] != "service:pmev-server"):
        raise RuntimeError("Unexpected PMEV bridge")
    if not server:
        if containers:
            raise RuntimeError("Shadow has no known network owner")
        return  # Recovery may find both containers already removed.
    shadow = containers.get("pmev-shadow")
    attached = server["NetworkSettings"]["Networks"] or {}
    if (server["State"]["Running"] and not server["State"].get("Restarting")) or endpoints:
        if (endpoints != {server["Id"]} or set(attached) != {bridge}
                or attached[bridge]["NetworkID"] != live["Id"]
                or attached[bridge]["IPAddress"] != "172.30.87.2"):
            raise RuntimeError("Unexpected PMEV server network")
    elif server["HostConfig"]["NetworkMode"] != bridge:
        raise RuntimeError("Unexpected PMEV server network")
    if shadow and (shadow["HostConfig"]["NetworkMode"] != "container:" + server["Id"]
                   or shadow["NetworkSettings"]["Networks"]):
        raise RuntimeError("Unexpected PMEV shadow network")

    # Project filters miss one-off containers outside the stack. Request only
    # IDs and network modes, including those of stopped dependants.
    owners = {c["Id"] for c in containers.values()}
    names = {c["Name"].lstrip("/") for c in containers.values()}
    ids = _run(["docker", "container", "ls", "-aq", "--no-trunc"], env).splitlines()
    if not owners.issubset(ids) or not all(re.fullmatch(r"[0-9a-f]{64}", cid) for cid in ids):
        raise RuntimeError("Incomplete Docker inventory")
    fmt = "{{.Id}} {{.HostConfig.NetworkMode}}"
    rows = _run(["docker", "container", "inspect", "--format", fmt, *ids], env)
    modes = dict(row.split(" ", 1) for row in rows.splitlines())
    if modes.keys() != set(ids):
        raise RuntimeError("Docker inventory changed")
    for cid, mode in modes.items():
        if cid not in owners and mode.startswith("container:"):
            target = mode.removeprefix("container:").lstrip("/")
            if target in names or any(owner.startswith(target) for owner in owners):
                raise RuntimeError("Another container shares the PMEV network namespace")


class Stack:
    def __init__(self, compose: list[str], env: dict[str, str]):
        self.compose = compose.copy()
        self.env = env.copy()

    def _env(self, manifest: dict) -> dict[str, str]:
        server, worker = manifest["images"]
        return {
            **self.env,
            "PMEV_SERVER_IMAGE": server["tag"],
            "PMEV_WORKER_IMAGE": worker["tag"],
            "PMEV_REVISION": manifest["upstream_commit"],
        }

    def verify(self, manifest: dict) -> None:
        health.check(self.compose, self._env(manifest), manifest)

    def preflight(self, current: dict, candidate: dict) -> None:
        self._inspect(current, candidate, recovering=False)

    def prepare_recovery(self, current: dict, pending: dict) -> None:
        self._inspect(current, pending, recovering=True)

    def _inspect(self, current: dict, candidate: dict, *, recovering: bool) -> None:
        """Recovery can find a stopped or missing service, never foreign state."""
        try:
            if self.compose.count("-p") != 1:
                raise RuntimeError("Explicit Compose project required")
            project = self.compose[self.compose.index("-p") + 1]
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
                raise RuntimeError("Invalid Compose project")
            roles = {"pmev-server": "server", "pmev-shadow": "shadow"}

            def model(manifest):
                env = self._env(manifest)
                _check_images(manifest, env)
                config = json.loads(_run([*self.compose, "config", "--format", "json"], env))
                if config["name"] != project:
                    raise RuntimeError("Unexpected Compose project")
                for name, role in roles.items():
                    service = config["services"][name]
                    if (_short_tag(service["image"]) != env["PMEV_SERVER_IMAGE"]
                            or service["command"] != [role]
                            or service["pull_policy"] != "never" or "build" in service):
                        raise RuntimeError("Unexpected PMEV service definition")
                return config, env

            config, env = model(current)
            if not recovering:
                model(candidate)
            allowed = [current["images"][0]]
            if recovering:
                allowed.append(candidate["images"][0])
            ids = _run([*self.compose, "ps", "--all", "--quiet", *roles], env).split()
            if (len(ids) > 2 or len(set(ids)) != len(ids) or (not recovering and len(ids) != 2)
                    or not all(re.fullmatch(r"[0-9a-f]{64}", cid) for cid in ids)):
                raise RuntimeError("Unexpected number of PMEV containers")
            rows = json.loads(_run(["docker", "container", "inspect", *ids], env)) if ids else []
            containers = {}
            for row in rows:
                labels = row["Config"]["Labels"]
                name = labels["com.docker.compose.service"]
                identity = {"tag": _short_tag(row["Config"]["Image"]), "id": row["Image"]}
                if (name not in roles or name in containers or row["Id"] not in ids
                        or labels["com.docker.compose.project"] != project
                        or labels["com.docker.compose.oneoff"].lower() != "false"
                        or (not recovering and row["State"]["Running"] is not True)
                        or row["Config"]["Cmd"] != [roles[name]] or identity not in allowed):
                    raise RuntimeError("Unexpected PMEV container")
                containers[name] = row
            if {row["Id"] for row in rows} != set(ids) or len(containers) != len(ids):
                raise RuntimeError("Incomplete PMEV inventory")
            _check_state_volumes(project, config, containers, env)
            _check_network(project, config, containers, env)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise RuntimeError("Invalid PMEV preflight metadata") from None

    def apply(self, manifest: dict) -> None:
        """Converge on either release, including after an interrupted switch."""
        env = self._env(manifest)

        # Release the shared network namespace first. Explicit stop/rm also
        # handles a previous run that already removed one or both services.
        # Keep both named volumes and the project bridge throughout.
        for service, grace in (("pmev-shadow", 60), ("pmev-server", 960)):
            _run([*self.compose, "stop", "--timeout", str(grace), service],
                 env, timeout=grace + 60)
            _run([*self.compose, "rm", "--force", service], env, timeout=60)

        up = [*self.compose, "up", "-d", "--no-deps", "--no-build",
              "--pull", "never", "--force-recreate", "--wait", "--wait-timeout", "180"]
        _run([*up, "pmev-server"], env, timeout=240)
        health.check(self.compose, env, manifest, server_only=True)
        _run([*up, "pmev-shadow"], env, timeout=240)
