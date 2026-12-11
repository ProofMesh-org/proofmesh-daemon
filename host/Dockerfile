# syntax=docker/dockerfile:1
#
# daemon-host 镜像（计划 S8 / DAEMON-2 host 半）。
#
# 构建上下文是 **ProofMesh 引擎仓**；本仓的 entrypoint 与 bootstrap 通过 buildx
# 命名上下文 `daemon` 传入：
#
#   docker buildx build \
#     --file host/Dockerfile \
#     --build-context daemon=. \
#     --build-arg ENGINE_COMMIT="$(git -C ../ProofMesh rev-parse --short=12 HEAD)" \
#     --tag proofmesh-daemon:host-local \
#     ../ProofMesh
#
# 镜像里三件东西缺一不可：pm-host 控制面、跑迁移的 Python 运行时（schema 的唯一
# 真相源在 proofmesh/migrations.py）、随镜像发布的 worker.pyz。

ARG RUST_VERSION=1.83
ARG PYTHON_VERSION=3.11

# --------------------------------------------------------------------------
# 1) 控制面二进制
# --------------------------------------------------------------------------
FROM rust:${RUST_VERSION}-bookworm AS control-plane
WORKDIR /src
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/crates ./crates
RUN cargo build --release --locked -p pm-host

# --------------------------------------------------------------------------
# 2) Worker 制品（镜像自带一份，供 /api/verifiers 的本地节点使用）
# --------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS worker-bundle
WORKDIR /src
COPY scripts/build_worker.py ./scripts/build_worker.py
COPY proofmesh ./proofmesh
RUN python scripts/build_worker.py --out /out/worker

# --------------------------------------------------------------------------
# 3) 运行时
# --------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

ARG ENGINE_COMMIT=unknown
ARG DAEMON_VERSION=dev
LABEL org.opencontainers.image.title="ProofMesh Host" \
      org.opencontainers.image.description="ProofMesh Rust control plane with its migration runtime and worker bundle" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/ProofMesh" \
      org.opencontainers.image.revision="${ENGINE_COMMIT}" \
      org.proofmesh.daemon.version="${DAEMON_VERSION}"

# 迁移运行时需要 psycopg 3；版本跟随引擎仓的 pyproject.toml。
RUN pip install --no-cache-dir "psycopg[binary]>=3.1" && \
    useradd --uid 1000 --create-home --shell /usr/sbin/nologin proofmesh

COPY --from=control-plane /src/target/release/pm-host /usr/local/bin/pm-host
COPY --from=worker-bundle /out/worker /opt/proofmesh/worker
COPY proofmesh /opt/proofmesh/proofmesh
COPY --from=daemon host/entrypoint.sh /usr/local/bin/proofmesh-host-entrypoint
COPY --from=daemon host/bootstrap.py /opt/proofmesh/host/bootstrap.py

RUN chmod 0755 /usr/local/bin/pm-host /usr/local/bin/proofmesh-host-entrypoint && \
    chmod 0644 /opt/proofmesh/host/bootstrap.py && \
    mkdir -p /state /artifacts && chown proofmesh:proofmesh /state && chmod 0700 /state

ENV PYTHONPATH=/opt/proofmesh \
    PROOFMESH_STATE_DIR=/state \
    RUST_LOG=info

USER proofmesh
WORKDIR /opt/proofmesh
EXPOSE 8788

HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=5 \
	CMD wget -q -O /dev/null --header="Authorization: Bearer $(cat /state/host.token)" \
	    http://127.0.0.1:8788/api/health || exit 1

ENTRYPOINT ["/usr/local/bin/proofmesh-host-entrypoint"]
