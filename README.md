# ProofMesh daemon

Server-side packaging and deployment for ProofMesh, per the big-version plan's
**S8 / DAEMON-1..12**. Four-repo split: `ProofMesh` (engine: Rust control plane +
Verifier Worker), `proofmesh-web` (console), `proofmesh-client` (member client and
installer), and this repository (images and compose).

## What runs today

| Service | State | Why |
| :--- | :--- | :--- |
| `db` | ✅ | PostgreSQL 16, the single schema source of truth |
| `web` | ✅ | Caddy serving the built console and reverse-proxying `/api`, `/mcp`, `/auth` |
| `host` | ⛔ **parked** | See below |

### Why the host service is parked

`DAEMON-2` assumed one image with two entry points, `daemon-host` (the Engine) and
`daemon-web` (Caddy). That assumption no longer holds: the control plane is now the
Rust `pm-host` binary, and **the only schema-migration entry point is
`proofmesh db-init` from the Python package** (`deploy/proofmesh-host-deploy.sh`
in the engine repository runs it before switching `pm-host`; there is no
`pm-migrate` binary and `pm-host` does not migrate on startup).

So a host image cannot be finished honestly yet: it either has to embed a Python
runtime purely to run migrations, or wait for the Rust Host to own that entry point.
That decision was taken as **wait for Rust**, which also defers `DAEMON-6`
(entrypoint: wait for the database → migrate → bootstrap credentials) and
`DAEMON-10` (upgrade = `compose pull && up -d`, which needs in-container migration).

The `host` service block is present under `profiles: ["host"]` so the shape is
reviewable, but it cannot start: `PROOFMESH_HOST_IMAGE` has no published image yet.
`web` proxies `/api` to `host:8788` and returns **502** until that service exists.
The console itself (`/`) works.

## Requirements still open

1. **Rust migration entry point** — `pm-host --migrate` or a `pm-migrate` binary
   that runs the ordered schema migrations without Python. Blocks `host` image,
   `DAEMON-6`, `DAEMON-10`.
2. **First-start credentials** — `DAEMON-6` also asked the entrypoint to generate a
   token and print the first admin invite; the Python `init-tokens` command was
   removed with the Python Host retirement. Deferred: this stack expects an
   existing token in `.env` (same as the current staging deployment).
3. **Verifier compose authority** (`DAEMON-5`) — `compose.verifier.yml` has to be
   the single definition used both here (`include:`) and by user deployments. It is
   not written yet because the verifier image entry contract (`DAEMON-3`, engine
   `deploy/Dockerfile.verifier`) is still being settled; writing it now would
   encode a guess.

## Quick start

```sh
cp .env.example .env          # then set POSTGRES_PASSWORD (and PROOFMESH_DOMAIN
                              # when a reverse proxy terminates TLS in front)
docker compose up -d          # starts db + web
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/ | head -5     # the console
```

`/api/health` returns `502` until the host service can run — that is the parked
part, not a bug.

## Layout

```
compose.yml            server-side stack (db + web, host parked)
web/Dockerfile         console image: builds proofmesh-web, serves it behind Caddy
.github/workflows/     multi-arch image publishing (amd64 + arm64)
```

The console image is built from a `proofmesh-web` checkout; this repository only
owns the build recipe:

```sh
docker buildx build \
  --file web/Dockerfile \
  --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse --short=12 HEAD)" \
  --build-arg WEB_VERSION="$(node -p "require('../proofmesh-web/package.json').version")" \
  --tag proofmesh-daemon:web-local \
  ../proofmesh-web
```

## Not done here (deliberately)

- `daemon-host` image and the host service body.
- Entrypoint bootstrap (migration + credentials).
- `compose.verifier.yml` and the `include:` wiring.
- Upgrade procedure beyond `docker compose pull && docker compose up -d`.
