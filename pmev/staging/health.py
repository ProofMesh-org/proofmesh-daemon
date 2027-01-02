"""Read-only release checks for the private small Init stack, with no job submission.

The pinned server reports pool attachment at startup, not live pool capacity.
Require that evidence plus a stable, live child of this server. Only the isolated
CI smoke test actually exercises a proof and the relay's submission path.
"""
import http.client
import json
import math
import os
import re
import selectors
import signal
import socket
import subprocess
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path, PurePosixPath

PRIMARY = "https://172.30.87.1:18791"
SERVER = "pmev-server"
SHADOW = "pmev-shadow"
PROFILE = dict(workers=1, replay_workers=1, compiler_parallel=1, kernel_threads=1,
               kernel_memory_mb=768, compiler_memory_mb=768)
BINDINGS = {
    SERVER: ["PM_VERIFY_STATE=/var/lib/pmev-server", "PM_VERIFY_BIND=127.0.0.1:19791",
             "PM_VERIFY_CAPABILITY=lean4:l1", "PM_VERIFY_HOLD_QUARANTINE_NOTICES=1",
             "PM_VERIFY_EDGE_BIND=127.0.0.1:19792",
             "PM_VERIFY_EDGE_ENVIRONMENTS=/etc/pmev/config/environments.json",
             "PM_VERIFY_EDGE_PACK_TRUST_ROOT=/etc/pmev/config/pack-trust.json",
             "PM_VERIFY_CENTRAL_REVIEW=/etc/pmev/config/central.json"],
    SHADOW: ["PM_SHADOW_STATE=/var/lib/pmev-shadow", "PM_SHADOW_LANES=L1",
             "PM_SHADOW_L1_BIND=0.0.0.0:18781", "PM_SHADOW_ALLOW_NON_LOOPBACK=1",
             "PM_SHADOW_L1_CANDIDATE_URL=http://127.0.0.1:19791",
             "SSL_CERT_FILE=/etc/pmev/old-l1-ca.pem"],
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _json(data):
    def unique(pairs):
        values = dict(pairs)
        require(len(values) == len(pairs), "duplicate JSON key")
        return values

    return json.loads(data, object_pairs_hook=unique)


def settings(root: Path) -> tuple[str, str]:
    """Read only the public routing fields from the literal entrypoint settings."""
    def read(path):
        require(path.is_file() and path.stat().st_size <= 8 << 20, "invalid PMEV input")
        return path.read_bytes()

    def field(role, key):
        prefix = key.encode() + b"="
        value, = (row[len(prefix):] for row in read(root / role).split(b"\n") if row.startswith(prefix))
        return value.decode("ascii")

    env = field("server.env", "PM_VERIFY_ENVIRONMENT")
    require(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", env)
            and field("shadow.env", "PM_SHADOW_L1_PRIMARY_URL") == PRIMARY, "unexpected PMEV routing")
    central = _json(read(root / "config/central.json"))
    offered = _json(read(root / "config/environments.json"))
    require(set(central) == set(offered) == {env} and isinstance(offered[env], dict),
            "expected a single matching environment")
    cfg = central[env]
    limits = cfg["resources"]
    require(cfg.get("sieve") is None and cfg["preload"] == ["Init"]
            and all(type(limits[k]) is int and limits[k] == v for k, v in PROFILE.items()),
            "expected small Init resources")
    program = cfg["replay"]["program"]
    path = PurePosixPath(program)
    require(program.startswith("/etc/pmev/config/") and program.isprintable()
            and ".." not in path.parts and str(path) == program, "unexpected replay program")
    return env, program


def _run(args, env, deadline, *, logs=False):
    """Bound Docker output before buffering it. The Rust services log to stderr."""
    end = min(deadline, time.monotonic() + (15 if logs else 5))
    data = bytearray()
    partial = b""

    def remaining():
        left = end - time.monotonic()
        require(left > 0, "health command timed out")
        return left

    remaining()
    with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT if logs else subprocess.DEVNULL,
                          start_new_session=True, bufsize=0) as proc:
        try:
            with selectors.DefaultSelector() as reader:
                reader.register(proc.stdout, selectors.EVENT_READ)
                while reader.select(remaining()):
                    chunk = proc.stdout.read(65536)
                    if not chunk and not partial:
                        break
                    if logs:
                        # Keep only evidence, not a long-running service's entire
                        # history. Using --tail would lose the attachment event.
                        lines = (partial + (chunk or b"\n")).split(b"\n")
                        partial = lines.pop()
                        require(len(partial) <= 1 << 20, "oversize log line")
                        for line in lines:
                            if (b" ERROR " in line or b"pmev_server: shutting down" in line
                                    or b"central review is ready" in line
                                    or b"relaying to the previous verifier" in line):
                                data.extend(line + b"\n")
                    else:
                        data.extend(chunk)
                    require(len(data) <= 1 << 20, "health output too large")
                    if not chunk:
                        break
                else:
                    raise RuntimeError("health command timed out")
            require(proc.wait(timeout=remaining()) == 0, "health command failed")
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return data.decode("utf-8")


def _runtime(c, service, project, root, server_id):
    server = service == SERVER
    role = "server" if server else "shadow"
    cfg, host, net = c["Config"], c["HostConfig"], c["NetworkSettings"]
    labels = cfg["Labels"]
    require(labels["com.docker.compose.project"] == project
            and labels["com.docker.compose.service"] == service
            and labels["com.docker.compose.oneoff"].lower() == "false", "unexpected Compose service")
    actual = [v for v in cfg["Env"] if v.startswith(("PM_", "SSL_CERT_FILE=", "TMPDIR="))]
    require(cfg["Cmd"] == [role] and cfg["Entrypoint"] == ["/usr/local/bin/pmev-entrypoint"]
            and sorted(actual) == sorted([*BINDINGS[service], "TMPDIR=/tmp"]), "unexpected PMEV settings")
    caps = {cap.upper().removeprefix("CAP_") for cap in host["CapAdd"]}
    nnp = {"no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"}
    require(host["Privileged"] is False and host["ReadonlyRootfs"] is True
            and set(host["CapDrop"]) == {"ALL"}
            and caps == ({"CHOWN", "SETUID", "SETGID"} if server else {"SETUID", "SETGID"})
            and nnp.intersection(host["SecurityOpt"])
            and (not server or host["CgroupnsMode"] == "private")
            and c["AppArmorProfile"] == "pmev-worker"
            and host["PublishAllPorts"] is False and not host["PortBindings"]
            and not any((net["Ports"] or {}).values()), "unexpected isolation or published port")
    if server:
        bridge = project + "_pmev-l1"
        endpoint = net["Networks"][bridge]
        # The isolated CI bridge is internal and can have no default gateway.
        require(host["NetworkMode"] == bridge and set(net["Networks"]) == {bridge}
                and endpoint["IPAddress"] == "172.30.87.2" and endpoint["IPPrefixLen"] == 29
                and endpoint.get("Gateway") in (None, "", "172.30.87.1")
                and not endpoint.get("GlobalIPv6Address"), "unexpected PMEV bridge")
    else:
        require(host["NetworkMode"] == "container:" + server_id and not net["Networks"],
                "shadow does not share the server network")

    mounts = {m["Destination"]: m for m in c["Mounts"]}
    require(len(mounts) == len(c["Mounts"]), "duplicate PMEV mount")
    for name in (role + ".env", "config" if server else "old-l1-ca.pem"):
        m = mounts.pop("/etc/pmev/" + name)
        require(m["Type"] == "bind" and m["RW"] is False and m["Source"] == (root / name).as_posix(),
                "unexpected PMEV input mount")
    state = mounts.pop("/var/lib/" + service)
    require(state["Type"] == "volume" and state["RW"] is True
            and state["Name"] == f"{project}_{service}-state"
            and all(p == "/tmp" and m["Type"] == "tmpfs" for p, m in mounts.items()),
            "unexpected PMEV volume")


def _resources(run, service, c):
    mib, cpus, pids = (2048, 2, 512) if service == SERVER else (256, 1, 64)
    memory = mib << 20
    limits = dict(Memory=memory, MemorySwap=memory, NanoCpus=cpus * 10**9, PidsLimit=pids)
    require(all(c["HostConfig"][k] == v for k, v in limits.items()), "unexpected PMEV limits")
    # The center moves its process into a delegated cgroup. Read the namespace root.
    fields = ("memory.max", "memory.swap.max", "pids.max", "cpu.max", "memory.events")
    lines = run(["docker", "exec", c["Id"], "cat", *("/sys/fs/cgroup/" + f for f in fields)]).splitlines()
    quota, period = map(int, lines[3].split())
    events = dict(line.split() for line in lines[4:])
    require(lines[:3] == [str(memory), "0", str(pids)] and period > 0 and quota == cpus * period
            and len(events) == len(lines[4:]) and events.get("oom_group_kill", "0") == "0"
            and events.get("oom") == events.get("oom_kill") == "0", "PMEV cgroup limits or OOM")


def _container(run, compose, service, image, seen):
    cid, = run([*compose, "ps", "--all", "-q", service]).split()
    require(re.fullmatch(r"[0-9a-f]{64}", cid), "unexpected PMEV container ID")
    item, = _json(run(["docker", "inspect", "--type", "container", cid]))
    state = item["State"]
    require(item["Id"] == cid and item["Image"] == image, "wrong running image")
    require(state["Status"] == "running" and state["Running"] is True
            and all(state[k] is False for k in ("Paused", "Restarting", "Dead", "OOMKilled"))
            and state["Health"]["Status"] in ("starting", "healthy"), "PMEV container unhealthy")
    start = state["StartedAt"]
    identity = cid, start, item["RestartCount"], state["Pid"]
    timestamp = datetime.fromisoformat(start)
    require(timestamp.tzinfo is not None and timestamp.year > 1 and state["Pid"] > 0
            and item["RestartCount"] >= 0 and seen.setdefault(service, identity) == identity,
            "PMEV container replaced or restarted")
    return item


def ready(logs, environment, started):
    """Match pinned tracing events from one boot. Empty environment denotes the relay."""
    target = "central_setup" if environment else "shadow"
    message = (f"central review is ready environment={environment}" if environment else
               "relaying to the previous verifier lane=L1 address=0.0.0.0:18781")
    found = False
    for line in logs.splitlines():
        # Docker supplies its own timestamp in addition to the tracing timestamp.
        stamp, _, text = line.partition(" ")
        event = re.fullmatch(r"\S+ +(INFO|ERROR) pmev_server(?:::(central_setup|central_review|shadow))?: (.*)", text)
        if not event or datetime.fromisoformat(stamp) < started:
            continue
        level, module, detail = event.groups()
        require(module or detail != "shutting down", "PMEV server is stopping")
        if level == "ERROR" and (found or not detail.startswith("a central kernel does not start")):
            raise RuntimeError("PMEV review or shadow journal failed")
        if (level, module, detail) == ("INFO", target, message):
            found = True
    return found


def _replay(run, server, program):
    # Docker top reports host PIDs. A standalone docker exec smoke test is not
    # a child of this pmev-server and must not satisfy the readiness check.
    rows = run(["docker", "top", server["Id"], "-eo", "pid,ppid,stat,args", "-ww"]).splitlines()
    parent = str(server["State"]["Pid"])
    children = []
    for row in rows[1:]:
        pid, ppid, state, args = row.split(None, 3)
        if ppid == parent and state[0] in "RS" and args == f"{program} Init":
            children.append(pid)
    return children[0] if len(children) == 1 else None


def _healthy(body):
    require(len(body) <= 4096 and _json(body).get("ok") is True, "invalid PMEV health response")


def _primary(deadline):
    # Direct loopback only. HTTPConnection does not use proxies or follow redirects.
    left = min(3, deadline - time.monotonic())
    require(left > 0, "legacy PMV check timed out")
    conn = http.client.HTTPConnection("127.0.0.1", 8791, timeout=left)
    end = time.monotonic() + left
    try:
        conn.request("GET", "/healthz", headers={"Connection": "close"})
        # Socket timeouts alone reset after each byte. Bound the entire response.
        sock = conn.sock

        def expire():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(end - time.monotonic(), expire)
        timer.start()
        try:
            with conn.getresponse() as response:
                require(response.status == 200, "legacy PMV unhealthy")
                body = response.read(4097)
                require(not response.length and time.monotonic() < end, "legacy PMV incomplete")
                _healthy(body)
        finally:
            timer.cancel()
    finally:
        conn.close()


def _probe(run, cid, url, *, challenge=False):
    args = ["docker", "exec", cid, "curl", "--disable", "--silent", "--noproxy", "*",
            "--no-location", "--max-time", "3", "--max-filesize", "4096", "--write-out", "\n%{http_code}"]
    if url.startswith(PRIMARY):
        args.extend(["--cacert", "/etc/pmev/old-l1-ca.pem"])
    if challenge:
        args.extend(["-X", "POST", "--output", "/dev/null"])
    body, sep, status = run([*args, url]).rpartition("\n")
    require(sep and status == ("401" if challenge else "200"), "unexpected PMEV probe status")
    if not challenge:
        _healthy(body)


def sample(compose, env, manifest, server_only, deadline, seen):
    def run(args, *, logs=False):
        return _run(args, env, deadline, logs=logs)

    project = compose[compose.index("-p") + 1]
    root = Path(env["PMEV_DIR"])
    image = manifest["images"][0]["id"]
    require(root.is_absolute() and project and re.fullmatch(r"sha256:[0-9a-f]{64}", image),
            "invalid health inputs")
    environment, program = settings(root)
    # During recovery first let Compose recreate both prior containers, even if
    # the old endpoint is down. A full verification still cannot pass without it.
    if not server_only:
        _primary(deadline)
    services = (SERVER,) if server_only else (SERVER, SHADOW)
    containers = {s: _container(run, compose, s, image, seen) for s in services}
    server = containers[SERVER]
    for service, c in containers.items():
        _runtime(c, service, project, root, server["Id"])
        _resources(run, service, c)
        start = c["State"]["StartedAt"]
        logs = run(["docker", "logs", "--timestamps", "--since", start, c["Id"]], logs=True)
        attached = ready(logs, environment if service == SERVER else "", datetime.fromisoformat(start))
        if not attached or c["State"]["Health"]["Status"] == "starting":
            return None

    _probe(run, server["Id"], "http://127.0.0.1:19791/healthz")
    if not server_only:
        relay = containers[SHADOW]["Id"]
        _probe(run, relay, "http://127.0.0.1:18781/healthz")
        _probe(run, relay, PRIMARY + "/healthz")
        _probe(run, relay, PRIMARY + "/v1/status", challenge=True)
    child = _replay(run, server, program)
    for service in services:
        current = _container(run, compose, service, image, seen)
        require(current["State"]["Health"]["Status"] == "healthy", "PMEV health changed")
    return child


def check(compose: list[str], env: dict[str, str], manifest: dict, *,
          server_only=False, timeout=180) -> None:
    """Use the same bounded checks for the installed, candidate and restored release."""
    try:
        require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
                "invalid health timeout")
        deadline = time.monotonic() + timeout
        seen, previous, count = {}, None, 0
        while time.monotonic() < deadline:
            current = sample(compose, env, manifest, server_only, deadline, seen)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            # The official pool recycles processes. Never extend the overall budget.
            count = 0 if current is None else (count + 1 if current == previous else 1)
            if count == 3:
                return
            previous = current
            time.sleep(min(5, left))
    except (OSError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError,
            ValueError, RecursionError, subprocess.SubprocessError, http.client.HTTPException):
        # Never include site paths, raw logs, credentials or response bodies.
        raise RuntimeError("unavailable or malformed PMEV health evidence") from None
    raise RuntimeError("PMEV health check timed out")
