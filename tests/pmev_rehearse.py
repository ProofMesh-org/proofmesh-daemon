"""Disposable GitHub CI only. Exercise real Compose, health and transaction code.

A metadata-only baseline gives distinct image IDs. This checks switching and
volume preservation with the tested binaries, not historical schema upgrades.
"""
import json
import os
import re
import secrets
import socket
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from ipaddress import ip_network
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch


LOCAL_DOCKER = "unix:///var/run/docker.sock"


def inputs(argv: list[str]) -> tuple[Path, Path, str]:
    """Accept only the hosted PMEV job's disposable smoke fixture."""
    env = os.environ
    required = {
        "GITHUB_ACTIONS": "true", "GITHUB_JOB": "pmev", "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64",
    }
    if any(env.get(key) != value for key, value in required.items()):
        raise RuntimeError("rehearsal requires a disposable GitHub-hosted PMEV runner")
    if (env.get("DOCKER_HOST", LOCAL_DOCKER) != LOCAL_DOCKER or env.get("DOCKER_CONTEXT")
            or env.get("COMPOSE_PROJECT_NAME")):
        raise RuntimeError("rehearsal requires local Docker and a fresh project")

    temp = Path(env.get("RUNNER_TEMP", ""))
    sample, artifact = temp / "sample", temp / "pmev-image-artifact"
    if not temp.is_absolute() or temp == temp.parent or argv != [str(sample), str(artifact)]:
        raise RuntimeError("unexpected rehearsal paths")
    dirs = (sample, artifact, sample / "run", sample / "run/config", sample / "tls")
    files = ("compose.yml", "offline.yml", "compose.pmev.yml", "compose.pmev.small.yml",
             "compose.pmev.private.yml", "run/server.env", "run/shadow.env", "run/old-l1-ca.pem",
             "tls/l1.crt", "tls/l1.key")
    if (any(not path.is_dir() or path.resolve() != path for path in dirs)
            or any(not (sample / name).is_file() or (sample / name).is_symlink() for name in files)):
        raise RuntimeError("missing or redirected smoke fixture")
    return sample, artifact, "pmev-drill-" + secrets.token_hex(8)


def fixture(sample, project, home, artifact):
    root = Path.cwd()
    upstream = Path(os.environ["PMEV_SOURCE"])
    expected = {
        "GITHUB_SHA": artifact["tested_checkout"], "GITHUB_RUN_ID": artifact["run_id"],
        "GITHUB_RUN_NUMBER": artifact["run_number"], "GITHUB_RUN_ATTEMPT": artifact["run_attempt"],
        "PMEV_REVISION": artifact["upstream_commit"],
        "PMEV_SERVER_IMAGE": artifact["images"][0]["tag"], "PMEV_WORKER_IMAGE": artifact["images"][1]["tag"],
        "PMEV_SERVER_ID": artifact["images"][0]["id"], "PMEV_WORKER_ID": artifact["images"][1]["id"],
    }
    if any(os.environ.get(key) != value for key, value in expected.items()):
        raise RuntimeError("artifact is from another job")
    if (root != Path(os.environ["GITHUB_WORKSPACE"]) / "daemon" or upstream != root.parent / "upstream"
            or upstream.resolve() != upstream or (sample / ".env").exists()):
        raise RuntimeError("unexpected rehearsal checkout")

    # Only use the synthetic inputs produced by the previous smoke step.
    layers = ("compose.pmev.yml", "compose.pmev.small.yml", "compose.pmev.private.yml")
    for name in ("compose.yml", *layers):
        body = (root / name).read_text(encoding="utf-8")
        if name == "compose.yml":
            body = body.replace("# include: [compose.pmev.yml]", "include: [{path: [" + ", ".join(layers) + "]}]")
        elif name == layers[-1]:
            body += "    internal: true\n"
        if (sample / name).read_text(encoding="utf-8") != body:
            raise RuntimeError("unexpected smoke compose template")
    smoke = (root / "pmev/smoke.sh").read_text(encoding="utf-8")
    for name, marker in (("offline.yml", "YAML"), ("run/server.env", "ENV"), ("run/shadow.env", "ENV")):
        body = (sample / name).read_text(encoding="utf-8")
        if not body or f"/{Path(name).name}\" <<'{marker}'\n{body}{marker}\n" not in smoke:
            raise RuntimeError("unexpected synthetic inputs")

    compose = ["docker", "compose", "--env-file", "/dev/null", "-p", project,
               "-f", str(sample / "compose.yml"), "-f", str(sample / "offline.yml")]
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "PWD": str(root), "HOME": str(home),
        "DOCKER_CONFIG": str(home / ".docker"), "DOCKER_HOST": LOCAL_DOCKER,
        "COMPOSE_DISABLE_ENV_FILE": "1", "PMEV_DIR": str(sample / "run"), "PMEV_SOURCE": str(upstream),
        "PROOFMESH_HOST_IMAGE": "host:offline", "PROOFMESH_WEB_IMAGE": "web:offline",
        "POSTGRES_PASSWORD": "offline", "PMEV_REVISION": artifact["upstream_commit"],
        "PMEV_SERVER_IMAGE": artifact["images"][0]["tag"], "PMEV_WORKER_IMAGE": artifact["images"][1]["tag"],
    }
    return compose, env


def inventory(project, docker):
    found = {}
    for kind in ("container", "network", "volume"):
        args = [kind, "ls", "-a", "--format", "{{.Names}}"] if kind == "container" else [
            kind, "ls", "--format", "{{.Name}}"]
        names = {n for n in docker(*args).splitlines() if n.startswith((project + "-", project + "_"))}
        owned = set(docker(*args, "--filter", f"label=com.docker.compose.project={project}").splitlines())
        if names != owned:
            raise RuntimeError(f"ambiguous rehearsal {kind} ownership")
        found[kind] = owned
    return found


def preflight(project, docker):
    if any(inventory(project, docker).values()):
        raise RuntimeError("rehearsal project already in use")
    bridge = ip_network("172.30.87.0/29")
    ids = docker("network", "ls", "-q").split()
    subnets = docker("network", "inspect", "--format",
                     "{{range .IPAM.Config}}{{println .Subnet}}{{end}}", *ids)
    if any(bridge.overlaps(ip_network(cidr, strict=False)) for cidr in subnets.split()):
        raise RuntimeError("rehearsal subnet is already in use")
    # Little-endian IPv4 routes on the hosted amd64 runner.
    for row in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = row.split()
        dest, mask = (socket.inet_ntoa(bytes.fromhex(fields[i])[::-1]) for i in (1, 7))
        if mask != "0.0.0.0" and bridge.overlaps(ip_network((dest, mask), strict=False)):
            raise RuntimeError("rehearsal subnet overlaps a host route")

    # The gateway address only appears once Compose creates the bridge.
    for port in (8791, 18791):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("0.0.0.0", port))


@contextmanager
def isolated_project(compose, project, docker):
    if (not re.fullmatch(r"pmev-drill-[0-9a-f]{16}", project)
            or compose[:6] != ["docker", "compose", "--env-file", "/dev/null", "-p", project]
            or len(compose) != 10 or compose[6::2] != ["-f", "-f"]):
        raise RuntimeError("unexpected rehearsal project")
    preflight(project, docker)
    try:
        yield
    finally:
        # Only remove volumes with this newly generated project's labels.
        owned = inventory(project, docker)
        if any(owned.values()):
            docker(*compose[1:], "down", "--timeout", "20")
            if owned["volume"]:
                docker("volume", "rm", *sorted(owned["volume"]))
            if any(inventory(project, docker).values()):
                raise RuntimeError("rehearsal resources remain")


def rehearsal_manifests(artifact: dict) -> tuple[dict, dict, dict]:
    """Reserve two local tag pairs. Leave room for run #1 and preserve PR identities."""
    number = max(2, int(artifact["run_number"]))
    candidate = deepcopy(artifact)
    candidate["run_number"] = str(number)

    def synthetic(offset, seq):
        release = deepcopy(candidate)
        release.update(run_id=str(int(artifact["run_id"]) + offset), run_number=str(seq), run_attempt="1")
        for image in release["images"]:
            image["tag"] = image["tag"].rsplit("-r", 1)[0] + f"-r{release['run_id']}-1"
        return release

    return synthetic(1, number - 1), candidate, synthetic(2, number + 1)


@contextmanager
def local_image(docker, original, image, baseline):
    """Derive an unstarted metadata-only baseline or alias the tested image for a higher run."""
    tag = image["tag"]
    if docker("image", "ls", "--quiet", tag):
        raise RuntimeError("local rehearsal tag already exists")
    marker = "org.proofmesh.pmev.rehearsal=" + secrets.token_hex(16)
    try:
        if baseline:
            try:
                cid = docker("create", "--pull=never", "--network=none", "--label", marker, original["tag"])
                docker("commit", "--change", "LABEL " + marker, cid, tag)
            finally:
                ids = docker("container", "ls", "-aq", "--no-trunc", "--filter", "label=" + marker)
                if ids:
                    if not re.fullmatch("[0-9a-f]{64}", ids):
                        raise RuntimeError("ambiguous local image source")
                    docker("container", "rm", "-v", ids)
            image["id"] = docker("image", "inspect", "--format", "{{.Id}}", tag)
            if image["id"] == original["id"]:
                raise RuntimeError("baseline image did not change")
        else:
            docker("image", "tag", original["tag"], tag)
        yield
    finally:
        if docker("image", "ls", "--quiet", tag):
            actual, = json.loads(docker("image", "inspect", tag))
            key, value = marker.split("=")
            owned = actual["Config"]["Labels"].get(key) == value if baseline else actual["Id"] == original["id"]
            if not owned:
                raise RuntimeError("rehearsal image owner changed")
            docker("image", "rm", tag)
            if docker("image", "ls", "--quiet", tag):
                raise RuntimeError("rehearsal tag remains")


class Stage(NamedTuple):
    containers: dict[str, str]
    images: tuple[str, str]
    fixtures: tuple[str, str]
    network: str


def inspect_stage(project: str, manifest: dict, docker, previous: Stage | None = None) -> Stage:
    """Observe baseline, candidate, rollback and retry independently of Stack."""
    label = "com.docker.compose."
    ids = docker("ps", "-aq", "--no-trunc", "--filter", f"label={label}project={project}").split()
    if len(set(ids)) != 4 or len(ids) != 4 or not all(re.fullmatch("[0-9a-f]{64}", i) for i in ids):
        raise RuntimeError("unexpected rehearsal project inventory")
    services = {}
    for row in json.loads(docker("container", "inspect", *ids)):
        labels = row["Config"]["Labels"]
        name = labels.get(label + "service")
        if (labels.get(label + "project") != project or name in services or row["Id"] not in ids
                or labels.get(label + "oneoff", "").lower() == "true"
                or row["State"]["Status"] != "running" or row["RestartCount"] != 0):
            raise RuntimeError("unexpected or unstable rehearsal container")
        services[name] = row
    if (set(services) != {"pmev-server", "pmev-shadow", "primary", "listener"}
            or {c["Id"] for c in services.values()} != set(ids)):
        raise RuntimeError("rehearsal service set changed")

    # Both services run the server image. The worker is checked without starting it.
    server, worker = manifest["images"]
    images = tuple(docker("image", "inspect", "--format", "{{.Id}}", item["tag"]).strip()
                   for item in (server, worker))
    if images != (server["id"], worker["id"]) or images[0] == images[1]:
        raise RuntimeError("rehearsal image tags changed")
    center, shadow = services["pmev-server"], services["pmev-shadow"]
    for row, role in ((center, "server"), (shadow, "shadow")):
        tag = row["Config"]["Image"].removeprefix("docker.io/").removeprefix("library/")
        if (row["Image"] != images[0] or tag != server["tag"]
                or row["Config"]["Cmd"] != [role]):
            raise RuntimeError("rehearsal service runs an unexpected release")
        service = "pmev-" + role
        state = "/var/lib/" + service
        mounts = [m for m in row["Mounts"] if m["Type"] == "volume" or m["Destination"] == state]
        if (len(mounts) != 1 or mounts[0]["Type"] != "volume" or mounts[0]["RW"] is not True
                or mounts[0]["Destination"] != state or mounts[0]["Name"] != f"{project}_{service}-state"):
            raise RuntimeError("rehearsal state volume changed")

    bridge = project + "_pmev-l1"
    network, = json.loads(docker("network", "inspect", bridge))
    links = center["NetworkSettings"]["Networks"]
    if (set(links) != {bridge} or links[bridge]["IPAddress"] != "172.30.87.2"
            or links[bridge]["NetworkID"] != network["Id"] or network["Internal"] is not True
            or network["Labels"].get(label + "project") != project
            or set(network["Containers"]) != {center["Id"]}
            or shadow["HostConfig"]["NetworkMode"] != "container:" + center["Id"]):
        raise RuntimeError("rehearsal bridge or shadow network owner changed")
    containers = {"pmev-server": center["Id"], "pmev-shadow": shadow["Id"]}
    namespaces = {docker("exec", cid, "readlink", "/proc/self/ns/net").strip()
                  for cid in containers.values()}
    if len(namespaces) != 1 or not re.fullmatch(r"net:\[[0-9]+\]", namespaces.pop()):
        raise RuntimeError("rehearsal services do not share a live network namespace")

    fixtures = services["primary"]["Id"], services["listener"]["Id"]
    if previous:
        if (set(containers.values()).intersection(previous.containers.values())
                or set(images).intersection(previous.images)):
            raise RuntimeError("incomplete rehearsal release transition")
        if fixtures != previous.fixtures or network["Id"] != previous.network:
            raise RuntimeError("rehearsal fixtures or bridge were recreated")
    return Stage(containers, images, fixtures, network["Id"])


def volume_markers(docker, containers, project, phase):
    # Both directories belong to uid 1000. A candidate writes additional state
    # which must survive restoration and the subsequent successful upgrade.
    script = r"""
        set -euC
        cd "/var/lib/$1"
        for generation in baseline candidate; do
            marker=".pmev-drill-$generation"
            expected="$2:$1:$generation"
            if [ "$3" = "$generation" ]; then printf '%s' "$expected" > "$marker"; fi
            test -f "$marker" && test ! -L "$marker" || exit 1
            test "$(cat "$marker")" = "$expected"
            if [ "$3" = baseline ]; then break; fi
        done
    """
    for service, cid in containers.items():
        docker("exec", "--user", "1000:1000", cid, "sh", "-c", script, "verify", service, project, phase)


def exercise(transaction, state, stack, releases, observe):
    old, failed, retry = releases
    result = transaction.adopt(state, old, stack)
    if result != 0:
        raise RuntimeError(f"baseline adoption returned {result}")
    observe("baseline", old)
    verified = []
    verify = stack.verify

    def inject(manifest):
        verify(manifest)
        if manifest == failed:
            observe("candidate", failed)
            # The observer stops only this project's candidate relay. The real
            # readiness check must now reject it, or the drill fails.
            try:
                verify(manifest)
            except RuntimeError as exc:
                if str(exc) == "PMEV container unhealthy":
                    verified.append(failed)
                    print("Readiness rejected the stopped relay. Expecting rollback.", flush=True)
                raise
            raise AssertionError("readiness accepted the stopped relay")
        verified.append(manifest)

    with patch.object(stack, "verify", inject):
        result = transaction.deploy(state, failed, stack)
    if result != 20 or verified != [old, failed, old] or transaction.current(state) != old:
        raise RuntimeError(f"unexpected recovery result {result}, completed checks {len(verified)}/3")
    observe("rollback", old)
    # An unrelated preflight failure also returns 10. A known failed release
    # must be rejected from the journal before inspecting the deployment.
    with patch.object(stack, "preflight", wraps=stack.preflight) as preflight_call:
        result = transaction.deploy(state, failed, stack)
    if result != 10 or preflight_call.called:
        raise RuntimeError(f"failed release replay returned {result}")
    result = transaction.deploy(state, retry, stack)
    if result != 0 or transaction.current(state) != retry:
        raise RuntimeError(f"higher release not committed, deployment returned {result}")
    observe("success", retry)


def trace_failure(name, method):
    """Transaction returns a status, so record the failed phase without command output."""
    def run(*args):
        try:
            return method(*args)
        except Exception as exc:
            print(f"PMEV {name} failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            raise
    return run


def main(argv):
    sample, directory, project = inputs(argv)
    from pmev.staging import package, runtime, transaction

    artifact = package.verify(directory)
    with tempfile.TemporaryDirectory(dir=sample.parent, prefix=project) as tmp, ExitStack() as cleanup:
        home = Path(tmp)
        compose, env = fixture(sample, project, home, artifact)
        upstream = Path(env["PMEV_SOURCE"])
        if (package.runtime_digest(Path.cwd(), upstream) != artifact["runtime_digest"]
                or package.compatibility_digest(upstream) != artifact["compatibility_digest"]):
            raise RuntimeError("rehearsal policy or compatibility inputs changed")
        stack = runtime.Stack(compose, env)
        for name in ("preflight", "verify", "apply", "prepare_recovery"):
            cleanup.enter_context(patch.object(stack, name, trace_failure(name, getattr(stack, name))))
        state = home / "state"
        state.mkdir(mode=0o700)

        def docker(*args):
            return runtime._run(["docker", *args], env, timeout=120).strip()

        print(f"Checking reloaded PMEV bundle for {project}", flush=True)
        runtime.load_images(directory, artifact, env)
        old, failed, retry = rehearsal_manifests(artifact)
        for source, baseline, alias in zip(artifact["images"], old["images"], retry["images"], strict=True):
            cleanup.enter_context(local_image(docker, source, baseline, True))
            cleanup.enter_context(local_image(docker, source, alias, False))
        cleanup.enter_context(isolated_project(compose, project, docker))
        runtime._run([*compose, "up", "-d", "--no-build", "--pull", "never", "--wait",
                      "--wait-timeout", "180", "pmev-server", "primary", "listener", "pmev-shadow"],
                     stack._env(old), timeout=240)
        previous = None

        def observe(phase, manifest):
            nonlocal previous
            previous = inspect_stage(project, manifest, docker, previous)
            volume_markers(docker, previous.containers, project, phase)
            print(f"{phase} verified both services, private bridge and volumes {previous.images}", flush=True)
            if phase == "candidate":
                relay = previous.containers["pmev-shadow"]
                docker("container", "stop", "--timeout", "20", relay)
                status = docker("container", "inspect", "--format", "{{.State.Status}}", relay)
                if status != "exited":
                    raise RuntimeError("failed to stop the rehearsal relay")
                print("Stopped the candidate relay in the disposable project.", flush=True)

        exercise(transaction, state, stack, (old, failed, retry), observe)
    print("PMEV rollback and subsequent upgrade verified on a synthetic baseline")


if __name__ == "__main__":
    main(sys.argv[1:])
