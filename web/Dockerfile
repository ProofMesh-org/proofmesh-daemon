# syntax=docker/dockerfile:1
#
# ProofMesh console image (plan S8 / DAEMON-2 web half).
#
# The build context is a `proofmesh-web` checkout; this recipe lives in
# `proofmesh-daemon` and is passed with `--file`:
#
#   docker buildx build \
#     --file web/Dockerfile \
#     --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse --short=12 HEAD)" \
#     --build-arg WEB_VERSION="0.0.0-local" \
#     --tag proofmesh-daemon:web-local \
#     ../proofmesh-web
#
# The same recipe publishes linux/amd64 and linux/arm64 from CI (see
# .github/workflows/images.yml).

ARG NODE_VERSION=22

FROM node:${NODE_VERSION}-alpine AS build
WORKDIR /src
# Lockfile first so the dependency layer is reused when only sources change.
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM caddy:2-alpine AS runtime

# Provenance travels in OCI labels instead of a manifest file (DAEMON-8).
ARG DAEMON_VERSION=dev
ARG WEB_VERSION=unknown
ARG WEB_COMMIT=unknown
LABEL org.opencontainers.image.title="ProofMesh console" \
      org.opencontainers.image.description="Static ProofMesh web console served by Caddy, /api reverse-proxied to the Host" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/proofmesh-web" \
      org.opencontainers.image.revision="${WEB_COMMIT}" \
      org.opencontainers.image.version="${WEB_VERSION}" \
      org.proofmesh.daemon.version="${DAEMON_VERSION}"

COPY --from=build /src/dist /srv

# One image serves every deployment: the Host address is configuration, not a
# build input. Override with `-e PROOFMESH_UPSTREAM=…` or a compose env var.
ENV PROOFMESH_UPSTREAM=host:8788

# Console and Host share an origin, so the browser never needs CORS and the
# Host's __Host- cookies keep working. Caddy terminates nothing here (auto_https
# off): TLS belongs to the edge in front of this container.
COPY <<'CADDY' /etc/caddy/Caddyfile
{
	admin off
	auto_https off
}

:8080 {
	encode zstd gzip

	# Compose healthcheck and edge probes.
	respond /healthz 200

	# Everything the Host owns. While the host service is parked this returns
	# 502, which is the documented state, not a misconfiguration.
	@engine path /api/* /mcp /auth/*
	handle @engine {
		reverse_proxy {$PROOFMESH_UPSTREAM}
	}

	# The console is a single-page app: unknown paths render it.
	handle {
		root * /srv
		try_files {path} /index.html
		file_server
	}
}
CADDY

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
	CMD wget -q -O - http://127.0.0.1:8080/healthz >/dev/null || exit 1
