# syntax=docker/dockerfile:1
# 从本仓库根目录执行，主上下文为 Engine，daemon 指向本仓库。
# docker buildx build --load -f host/Dockerfile --build-context daemon=. \
#   --build-arg ENGINE_COMMIT="$(git -C ../ProofMesh rev-parse HEAD)" \
#   -t proofmesh-daemon:host-local ../ProofMesh

ARG RUST_IMAGE=rust:1.95-slim-bookworm@sha256:d7482085ff5b415f84dba5647ae71606650bdef00db7aeb69f4b3d170c3e4082
ARG PYTHON_IMAGE=python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

FROM ${RUST_IMAGE} AS control-plane
WORKDIR /src/rust
# Cargo 需要完整的工作区成员。pm-data 编译时嵌入 schema_bundle.json
# 以及 Engine 根目录下的迁移 SQL 与 verifier 契约，保留 include_str! 的相对路径。
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/crates ./crates
COPY rust/tools ./tools
COPY proofmesh/schema/sql /src/proofmesh/schema/sql
COPY contracts /src/contracts
ARG ENGINE_COMMIT=unknown
ARG CARGO_BUILD_JOBS=4
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked \
    PROOFMESH_BUILD_COMMIT="$ENGINE_COMMIT" cargo build --locked --release -p pm-host

FROM ${PYTHON_IMAGE} AS runtime
ARG ENGINE_COMMIT=unknown
ARG DAEMON_VERSION=dev
LABEL org.opencontainers.image.title="ProofMesh Host" \
      org.opencontainers.image.description="ProofMesh Rust control plane with native PostgreSQL migrations" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/ProofMesh" \
      org.opencontainers.image.revision="${ENGINE_COMMIT}" \
      org.proofmesh.daemon.version="${DAEMON_VERSION}"

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin proofmesh && \
    install -d -m 0700 -o proofmesh -g proofmesh /state && \
    install -d -m 0755 /opt/proofmesh/host
COPY --from=control-plane /src/rust/target/release/pm-host /usr/local/bin/pm-host
COPY --from=daemon --chmod=0755 host/entrypoint.sh /usr/local/bin/proofmesh-host-entrypoint
COPY --from=daemon --chmod=0644 host/start.py host/bootstrap.py host/healthcheck.py /opt/proofmesh/host/

ENV PROOFMESH_STATE_DIR=/state RUST_LOG=info
USER 1000:1000
WORKDIR /opt/proofmesh
EXPOSE 8788
HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=5 \
    CMD ["python", "/opt/proofmesh/host/healthcheck.py"]
ENTRYPOINT ["/usr/local/bin/proofmesh-host-entrypoint"]
