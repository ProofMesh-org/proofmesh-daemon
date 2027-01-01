#!/usr/bin/env python3
"""Smoke-test a disposable Linux Compose stack with local Host and Web images."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DATABASE_LAYOUTS = {
    16: ("/var/lib/postgresql/data", "/var/lib/postgresql/data"),
    18: ("/var/lib/postgresql/18/docker", "/var/lib/postgresql"),
}


class SmokeError(Exception):
    """Safe to display without leaking captured output or credentials."""


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def authorization_header(token):
    """Render a bearer header from the token returned by Compose exec."""
    if isinstance(token, bytes):
        token = token.decode("ascii")
    return f"Bearer {token}"


def check_web(port, token):
    def request(method, path, expected=200, bearer=None, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = dict(extra_headers or {})
            if bearer:
                headers["Authorization"] = authorization_header(bearer)
            body_bytes = b"{}" if method == "POST" else None
            if body_bytes is not None and "Content-Type" not in headers:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body_bytes, headers=headers)
            response = conn.getresponse()
            if expected is not None:
                require(response.status == expected,
                        f"{method} {path} expected HTTP {expected}, got {response.status}")
            body = response.read()
            return response.status, response.headers, body
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise SmokeError(f"{method} {path} failed ({type(exc).__name__})") from None
        finally:
            conn.close()

    def check_security_headers(headers, label):
        require(headers.get("X-Content-Type-Options") == "nosniff",
                f"{label} missing X-Content-Type-Options: nosniff")
        require(headers.get("X-Frame-Options") == "DENY",
                f"{label} missing X-Frame-Options: DENY")
        require(headers.get("Referrer-Policy") == "strict-origin-when-cross-origin",
                f"{label} missing Referrer-Policy")
        require(bool(headers.get("Permissions-Policy")),
                f"{label} missing Permissions-Policy")
        csp = headers.get("Content-Security-Policy") or ""
        require("default-src 'self'" in csp and "frame-ancestors 'none'" in csp,
                f"{label} missing expected Content-Security-Policy")
        require(headers.get("Server") is None,
                f"{label} leaked Server header")

    def get_json(path, expected=200, bearer=None):
        _, headers, body = request("GET", path, expected=expected, bearer=bearer)
        check_security_headers(headers, f"GET {path}")
        try:
            payload = json.loads(body)
        except ValueError:
            raise SmokeError(f"GET {path} did not return valid JSON") from None
        require(isinstance(payload, dict), f"{path} did not return a JSON object")
        return payload

    _, healthz_headers, _ = request("GET", "/healthz", expected=200)
    check_security_headers(healthz_headers, "GET /healthz")

    _, join_headers, join_body = request("GET", "/join", expected=200)
    check_security_headers(join_headers, "GET /join")
    require(join_headers.get_content_type() == "text/html" and b"<html" in join_body.lower(),
            "/join did not serve HTML")
    require("no-store" in (join_headers.get("Cache-Control") or "").lower(),
            "/join missing Cache-Control: no-store")

    # Blocked internal/metrics routes and unknown probes must return 404 (not SPA HTML).
    for blocked in (
        "/metrics",
        "/internal",
        "/internal/verifiers/quarantine",
        "/openapi.json",
        "/deep/route",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-authorization-server",
        "/client.pyz",
        "/client-bundle.json",
    ):
        _, blocked_headers, _ = request("GET", blocked, expected=404)
        check_security_headers(blocked_headers, f"GET {blocked}")

    # Default 3-service stack leaves PROOFMESH_VERIFIER_UPSTREAM unset: all /v1/*
    # routes must return JSON 404 (never SPA HTML).
    for method, path in (
        ("POST", "/v1/capacity"),
        ("POST", "/v1/resource-claim"),
        ("POST", "/v1/start"),
        ("POST", "/v1/decline"),
        ("POST", "/v1/claim"),
        ("POST", "/v1/payload"),
        ("POST", "/v1/runner-payload"),
        ("POST", "/v1/renew"),
        ("POST", "/v1/complete"),
        ("POST", "/v1/enroll"),
        ("POST", "/v1/draft/enroll"),
        ("POST", "/v1/draft/plan"),
        ("GET", "/v1/stats"),
    ):
        _, v1_headers, v1_body = request(method, path, expected=404)
        check_security_headers(v1_headers, f"{method} {path}")
        require(v1_headers.get_content_type() == "application/json",
                f"{method} {path} did not return application/json")
        require("no-store" in (v1_headers.get("Cache-Control") or "").lower(),
                f"{method} {path} missing Cache-Control: no-store")
        try:
            v1_payload = json.loads(v1_body)
        except ValueError:
            raise SmokeError(f"{method} {path} returned invalid JSON") from None
        require(v1_payload.get("error") == "verifier_not_configured",
                f"{method} {path} unexpected error payload")

    # /auth/github/account Accept negotiation: HTML GET -> SPA, non-HTML GET & POST -> Host.
    _, acct_html_headers, acct_html_body = request(
        "GET", "/auth/github/account", expected=200,
        extra_headers={"Accept": "text/html,application/xhtml+xml"},
    )
    check_security_headers(acct_html_headers, "GET /auth/github/account (HTML)")
    require(acct_html_headers.get_content_type() == "text/html"
            and b"<html" in acct_html_body.lower(),
            "GET /auth/github/account (Accept: text/html) did not serve SPA HTML")
    require("no-store" in (acct_html_headers.get("Cache-Control") or "").lower(),
            "GET /auth/github/account (HTML) missing Cache-Control: no-store")
    require("accept" in (acct_html_headers.get("Vary") or "").lower(),
            "GET /auth/github/account (HTML) missing Vary: Accept")

    for method, extra_headers in (
        ("GET", {"Accept": "application/json"}),
        ("POST", {"Accept": "application/json"}),
    ):
        _, acct_api_headers, _ = request(
            method, "/auth/github/account", expected=404, extra_headers=extra_headers,
        )
        check_security_headers(acct_api_headers, f"{method} /auth/github/account (API)")
        require(acct_api_headers.get_content_type() != "text/html",
                f"{method} /auth/github/account (API) unexpectedly served HTML")
        require("no-store" in (acct_api_headers.get("Cache-Control") or "").lower(),
                f"{method} /auth/github/account (API) missing Cache-Control: no-store")
        require("accept" in (acct_api_headers.get("Vary") or "").lower(),
                f"{method} /auth/github/account (API) missing Vary: Accept")

    # Root installer redirects must pass through to Host (never serve SPA HTML).
    for installer in ("/install.sh", "/install.ps1"):
        _, inst_headers, _ = request("GET", installer, expected=307)
        check_security_headers(inst_headers, f"GET {installer}")
        require(inst_headers.get("Location") == "/client/v3" + installer,
                f"GET {installer} did not redirect to the Client installer")

    denied = get_json("/api/health", 401)
    require(denied.get("error") == "bearer token required", "unexpected auth error")
    health = get_json("/api/health", bearer=token)
    require(health.get("ok") is True and health.get("api_mode") == "headless" and
            health.get("database_backend") == "postgresql", "unexpected Host health JSON")
    runtime = get_json("/api/runtime", bearer=token)
    require(runtime.get("client_artifacts_hosted") is False,
            "default stack must not advertise unserved client artifacts")
    return runtime


def check_containers(compose, env, project, token, db_major=None):
    """Inspect the running containers, including image defaults and actual mounts."""
    for service in ("host", "web", "db"):
        cid = compose("container ID", "ps", "-q", service).stdout.strip()
        require(re.fullmatch(rb"[0-9a-f]{12,64}", cid), f"expected one {service} container")
        try:
            raw = subprocess.check_output(["docker", "inspect", "--type", "container", cid.decode()],
                                          env=env, stderr=subprocess.PIPE, timeout=15)
            require(token not in raw, f"{service} inspect disclosed the Host token")
            info, = json.loads(raw)
            config = info["Config"]
            host_config = info["HostConfig"]
            mounts = info["Mounts"]
            require(info["State"]["Health"]["Status"] == "healthy", f"{service} unhealthy")
            caps = {str(cap).removeprefix("CAP_") for cap in (host_config.get("CapAdd") or [])}
            if service == "web":
                require(caps == {"NET_BIND_SERVICE"},
                        f"Web must retain only NET_BIND_SERVICE for historical image rollback: {host_config.get('CapAdd')!r}")
            else:
                require(not caps, f"{service} unexpectedly gained capabilities: {host_config.get('CapAdd')!r}")
            require(not any(re.match(r"(PROOFMESH_RUST_HOST_TOKEN|PROOFMESH_TOKEN|"
                                     r"PM_VERIFY_WORKER_TOKEN(_FILE)?|PM_DRAFT_PAT)=", item)
                            for item in config["Env"]), f"{service} unexpected credential variable")
            state = [m for m in mounts if m.get("Name") == project + "_state"
                     or m["Destination"] == "/state"]
            if service == "host":
                require(len(state) == 1 and state[0]["Type"] == "volume" and state[0]["RW"]
                        and state[0]["Name"] == project + "_state" and state[0]["Destination"] == "/state",
                        "invalid Host state mount")
            else:
                require(not state, f"{service} has access to Host state")
            if service == "db" and db_major:
                volume = env.get("PROOFMESH_DB_VOLUME", project + "_db")
                require(len(mounts) == 1 and mounts[0]["Type"] == "volume" and mounts[0]["RW"]
                        and mounts[0]["Name"] == volume
                        and mounts[0]["Destination"] == DATABASE_LAYOUTS[db_major][1],
                        "invalid PostgreSQL data volume mount")
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            raise SmokeError(f"could not inspect {service}") from None


def check_logs(compose, token, db_password, first):
    # Probe traffic carries the bearer, so inspect all three logs afterwards.
    for service in ("host", "web", "db"):
        logs = compose(f"{service} logs", "logs", "--no-color", "--no-log-prefix", service)
        output = logs.stdout + logs.stderr
        # The random hex password is URL-safe and appears verbatim in the DSN.
        require(db_password not in output, f"{service} logs disclosed database credentials")
        expected = int(first and service == "host")
        require(output.count(token) == expected and output.splitlines().count(token) == expected,
                f"unexpected {service} token disclosure count")
        require(output.count("已生成 Host 管理令牌".encode()) == expected,
                f"unexpected {service} first-run notice count")


@contextmanager
def disposable_stack(project, compose):
    """Unwind on the first stop and let the bounded cleanup finish."""
    handlers = {}
    interrupted = None
    cleaning = False
    completed = False

    def request_stop(signum, frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum
            if not cleaning:
                raise SystemExit(128 + signum)

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, request_stop)
        yield
        completed = True
    finally:
        cleaning = True
        try:
            # A second Ctrl-C targets the foreground process group, including
            # Compose unless it has its own session. Keep the existing timeout.
            compose("cleanup", "down", "--volumes", timeout=60, start_new_session=True)
        except SmokeError as exc:
            if completed and interrupted is None:
                raise
            print(f"{project} {exc}", file=sys.stderr)
        finally:
            for sig, previous in handlers.items():
                signal.signal(sig, previous)
    if interrupted is not None:
        # The first stop arrived while cleanup was already in progress.
        raise SystemExit(128 + interrupted)


def main():
    project = "pm-smoke-" + secrets.token_hex(12)
    # Do not inherit external DB URLs, Compose overrides or the operator's .env.
    env = {key: os.environ[key] for key in (
        "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
        "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR",
        "PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE",
        "PROOFMESH_ROLLBACK_WEB_IMAGE",
    ) if key in os.environ}
    for key in ("PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE"):
        require(env.get(key), f"set {key} to a local image tag")
    target_pins = json.loads((ROOT / "release-pins.json").read_text(encoding="utf-8"))
    old_pins = json.loads((ROOT / "tests/fixtures/upgrade-v4.2.1.json").read_text(encoding="utf-8"))
    target_images = {key: env[key] for key in ("PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE")}
    old_images = {
        key: os.environ.get(key.replace("PROOFMESH_", "PROOFMESH_UPGRADE_FROM_"))
        for key in target_images
    }
    upgrade = any(old_images.values())
    require(not upgrade or all(old_images.values()), "set both upgrade baseline images")
    rollback_web_image = env.get("PROOFMESH_ROLLBACK_WEB_IMAGE")
    require(not rollback_web_image or upgrade,
            "set PROOFMESH_ROLLBACK_WEB_IMAGE only with upgrade baseline images")
    expected_schema = os.environ.get("PROOFMESH_EXPECTED_SCHEMA")
    require(not upgrade or (expected_schema and expected_schema.isdigit()
                            and int(expected_schema) > old_pins["schema_version"]),
            "set PROOFMESH_EXPECTED_SCHEMA to the target manifest's highest migration")
    # The HTTP checks target this machine. Never send a test credential to a
    # local port when the published service actually lives on a remote engine.
    try:
        endpoint = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            env=env, stderr=subprocess.PIPE, text=True, timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        raise SmokeError("could not inspect the local Docker context") from None
    require(endpoint.startswith("unix://") and env.get("DOCKER_HOST", "unix://").startswith("unix://"),
            "use a local Docker engine over a Unix socket")
    env.update(POSTGRES_PASSWORD=secrets.token_urlsafe(32),
               PROOFMESH_BIND="127.0.0.1", PROOFMESH_PORT="0")
    base = ["docker", "compose", "--env-file", "/dev/null",
            "-f", str(ROOT / "compose.yml")]
    major = 16 if upgrade else 18

    def compose(label, *args, timeout=15, stdin=None, start_new_session=False, expect_refusal=False):
        files = ["-f", str(ROOT / "compose.pg16.yml")] if major == 16 else []
        try:
            result = subprocess.run([*base, *files, "-p", project, *args], cwd=ROOT, env=env, input=stdin,
                                    capture_output=True, timeout=timeout,
                                    start_new_session=start_new_session)
        except subprocess.TimeoutExpired:
            raise SmokeError(f"{label} timed out after {timeout}s") from None
        except OSError as exc:
            raise SmokeError(f"{label} failed ({type(exc).__name__})") from None
        if expect_refusal:
            require(result.returncode != 0 and b"refusing legacy volume" in result.stderr + result.stdout,
                    "PG18 did not explicitly reject the old PG16 volume")
        else:
            require(result.returncode == 0, f"{label} failed (exit {result.returncode})")
        return result

    def cleanup(*args, **kwargs):
        # After logical restore, down sees only the new database volume.
        try:
            compose(*args, **kwargs)
        finally:
            if env.pop("PROOFMESH_DB_VOLUME", None):
                compose(*args, **kwargs)

    def host(*args, timeout=15):
        return compose(f"host {args[0]}", "exec", "-T", "host", *args, timeout=timeout).stdout

    def web(*args, timeout=15):
        return compose(f"web {args[0]}", "exec", "-T", "web", *args, timeout=timeout).stdout

    def sql(statement):
        return compose("psql", "exec", "-T", "db", "psql", "-XAtq", "-U", "proofmesh",
                       "-d", "proofmesh", "-v", "ON_ERROR_STOP=1", stdin=statement.encode()).stdout

    def check_database():
        expected = f"{major}|{DATABASE_LAYOUTS[major][0]}".encode()
        actual = sql("SELECT current_setting('server_version_num')::int / 10000, "
                     "current_setting('data_directory');").strip()
        require(actual == expected, f"expected PostgreSQL {major} and its native data directory")

    def assert_image_revisions(pins, selected=None):
        # Verify both actual selected images before running them. CI supplies
        # full source SHA labels for both normal and rollback image pairs.
        selected = selected or {key: env[key] for key in
                                ("PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE")}
        for image_key, pin_key in (("PROOFMESH_HOST_IMAGE", "engine_commit"),
                                   ("PROOFMESH_WEB_IMAGE", "web_commit")):
            try:
                revision = subprocess.check_output(
                    ["docker", "image", "inspect", "--format",
                     '{{index .Config.Labels "org.opencontainers.image.revision"}}',
                     selected[image_key]],
                    env=env, stderr=subprocess.PIPE, timeout=15,
                ).decode().strip()
            except (OSError, subprocess.SubprocessError):
                raise SmokeError(f"could not inspect {image_key}") from None
            require(revision == pins[pin_key], f"{image_key} source revision does not match pins")

    def start(phase, pins, previous=None):
        print(f"{project} {phase}", flush=True)
        assert_image_revisions(pins)
        compose("stack startup", "up", "-d", "--pull", "never", "--force-recreate",
                "--wait", "--wait-timeout", "120", timeout=150)
        address, _, port = compose("web port", "port", "web", "8080").stdout.strip().partition(b":")
        require(address == b"127.0.0.1" and port.isdigit() and 0 < int(port) <= 65535,
                "expected a published loopback port")

        require(host("id", "-u").strip() == b"1000", "Host must run as UID 1000")
        require(web("id", "-u").strip() == b"1000", "Web must run as UID 1000")
        modes = host("stat", "-c", "%u:%a", "/state", "/state/host.token")
        require(modes.splitlines() == [b"1000:700", b"1000:600"], "invalid state owner or mode")
        token = host("cat", "/state/host.token").strip()
        require(re.fullmatch(rb"[A-Za-z0-9_-]+", token), "missing or malformed Host token")
        require(previous is None or previous == token, "Host token changed on recreation")
        check_database()
        check_containers(compose, env, project, token, major)
        host("pm-host", "--check-migrations", timeout=30)
        runtime = check_web(int(port), token.decode("ascii"))
        check_logs(compose, token, env["POSTGRES_PASSWORD"].encode(), previous is None)
        require(runtime.get("commit") == pins["engine_commit"], "running Host commit does not match pins")
        if "version" in pins:
            require(runtime.get("version") == pins["version"], "unexpected baseline Host version")
        return token

    def rollback_web_only(host_image, web_image, host_pins, web_pins, token):
        print(f"{project} web-only rollback", flush=True)
        selected = {"PROOFMESH_HOST_IMAGE": host_image, "PROOFMESH_WEB_IMAGE": web_image}
        assert_image_revisions({"engine_commit": host_pins["engine_commit"],
                                "web_commit": web_pins["web_commit"]}, selected)
        env.update(selected)
        compose("web-only rollback", "up", "-d", "--pull", "never", "--force-recreate",
                "--no-deps", "--wait", "web", timeout=120)
        require(host("id", "-u").strip() == b"1000", "Host stopped during Web rollback")
        require(web("id", "-u").strip() == b"1000", "rolled-back Web must run as UID 1000")
        address, _, port = compose("rolled-back Web port", "port", "web", "8080").stdout.strip().partition(b":")
        require(address == b"127.0.0.1" and port.isdigit() and 0 < int(port) <= 65535,
                "expected a published loopback port after Web rollback")
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
        try:
            conn.request("GET", "/healthz")
            response = conn.getresponse()
            response.read()
            require(response.status == 200, "historical Web image failed /healthz after rollback")
            auth_value = authorization_header(token)
            request_headers = dict()
            request_headers["".join(("Author", "ization"))] = auth_value
            conn.request("GET", "/api/health", headers=request_headers)
            response = conn.getresponse()
            response.read()
            require(response.status == 200, "historical Web image failed authenticated Host proxy")
        except (OSError, http.client.HTTPException):
            raise SmokeError("historical Web image failed live rollback checks") from None
        finally:
            conn.close()
        check_containers(compose, env, project, token, major)
        check_logs(compose, token, env["POSTGRES_PASSWORD"].encode(), False)

    def check_persistence():
        require(sql("SELECT marker FROM public._pm_stack_smoke;").strip() == marker.encode(),
                "database marker did not persist")
        if upgrade:
            require(sql(ledger_query) == upgraded_ledger, "migration ledger changed")
            require(sql("SELECT count(*) FROM tasks WHERE task_id='pm-upgrade-smoke' "
                        "AND pause_reason='catalogue_paused' AND merge_mode='single_file';")
                    .strip() == b"1", "migrated task did not persist")

    ledger_query = "SELECT version, name, checksum FROM schema_migrations ORDER BY version;"
    marker = secrets.token_hex(16)
    compose("PostgreSQL image", "pull", "--policy", "missing", "db", timeout=600)
    with disposable_stack(project, cleanup):
        if upgrade:
            # Start the original Host/console pair, not the new binary pointed
            # at an empty database. Stop Host/Web before inserting the fixture
            # so the old background workers cannot mutate it during the test.
            env.update(old_images)
            token = start("v4.2.1 baseline", old_pins)
            require(sql("SELECT max(version) FROM schema_migrations;").strip()
                    == str(old_pins["schema_version"]).encode(),
                    "baseline database did not have the expected old migrations")
            require(sql("SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema='public' AND table_name='tasks' AND column_name='merge_mode');")
                    .strip() == b"f", "baseline unexpectedly has the new schema")
            old_ledger = sql(ledger_query)
            compose("stop old Host and Web", "stop", "host", "web", timeout=60)
            sql("INSERT INTO tasks(task_id,module_name,frozen_statement,imports,backend,tags,dispatch_enabled) "
                "VALUES ('pm-upgrade-smoke','UpgradeSmoke','True','[]','lean',"
                "'[\"goldbach:catalogue-paused\"]',1);")
        else:
            token = start("cold start", target_pins)

        sql("CREATE TABLE public._pm_stack_smoke (marker text);"
            f"INSERT INTO public._pm_stack_smoke VALUES ('{marker}');")

        if upgrade:
            # Keep the same PostgreSQL and state volumes; only switch the
            # two application images. Entrypoint must perform real migration.
            env.update(target_images)
            start("upgrade to pinned release", target_pins, token)
            require(sql("SELECT max(version) FROM schema_migrations;").strip()
                    == expected_schema.encode(), "target migration ledger is incomplete")
            require(sql(f"SELECT version, name, checksum FROM schema_migrations WHERE version <= "
                        f"{old_pins['schema_version']} ORDER BY version;") == old_ledger,
                    "existing migration ledger changed")
            # Migration 0039 removes the legacy tag; 0045 introduces merge_mode.
            # Verify old business data, not just an unrelated marker table.
            preserved = sql("SELECT module_name, frozen_statement, dispatch_enabled, pause_reason, "
                            "tags::jsonb, merge_mode, merged_manifest_json IS NULL FROM tasks "
                            "WHERE task_id='pm-upgrade-smoke';").strip()
            require(preserved == b"UpgradeSmoke|True|0|catalogue_paused|[]|single_file|t",
                    "existing task data was lost or migration transforms did not apply")
            upgraded_ledger = sql(ledger_query)
            if rollback_web_image:
                rollback_web_only(target_images["PROOFMESH_HOST_IMAGE"], rollback_web_image,
                                  target_pins, old_pins, token)
                env.update(target_images)

        start("recreation", target_pins, token)
        check_persistence()
        if upgrade:
            # A one-off container exercises the real guard without a restart loop.
            compose("stop PG16 stack", "stop", "web", "host", "db", timeout=90)
            major = 18
            compose("PostgreSQL 18 image", "pull", "--policy", "missing", "db", timeout=600)
            compose("PG18 old-volume refusal", "run", "--rm", "--no-deps", "-T", "db",
                    timeout=90, expect_refusal=True)
            major = 16
            start("PG16 recovery after PG18 refusal", target_pins, token)
            check_persistence()

            compose("stop writers", "stop", "web", "host", timeout=60)
            archive = compose("PG16 backup", "exec", "-T", "db", "pg_dump", "-Fc",
                              "-U", "proofmesh", "-d", "proofmesh", timeout=120).stdout
            compose("stop PG16", "stop", "db", timeout=60)
            major = 18
            env["PROOFMESH_DB_VOLUME"] = project + "_db_pg18"
            compose("fresh PG18", "up", "-d", "--pull", "never", "--wait", "db", timeout=150)
            check_database()
            compose("PG18 restore", "exec", "-T", "db", "pg_restore", "--exit-on-error",
                    "--single-transaction", "--no-owner", "--no-privileges",
                    "-U", "proofmesh", "-d", "proofmesh", stdin=archive, timeout=120)
            check_persistence()
            start("PG18 restored data", target_pins, token)
            check_persistence()
            start("PG18 recreation", target_pins, token)
            check_persistence()
    print("Full-stack smoke passed.")


if __name__ == "__main__":
    try:
        main()
    except SmokeError as error:
        sys.exit(f"Full-stack smoke failed: {error}")
