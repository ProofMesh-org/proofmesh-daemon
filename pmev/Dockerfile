# syntax=docker/dockerfile:1.7

# `build-image.sh` supplies the exact verifier git archive as the default
# context, and the daemon checkout as the named `daemon` context.
FROM rust:1-trixie@sha256:6b610a3d7898d4531aee71ec90b7ac072f128c323e5719af8ff8a97fd1fbe663 AS pmev-build
WORKDIR /src
COPY . .
ARG PMEV_REVISION=97289e40be681a65684522691770319feed0cd66
RUN test "$(cat UPSTREAM_REVISION)" = "$PMEV_REVISION"
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,target=/usr/local/cargo/git,sharing=locked \
    cargo build --locked --release -p pmev-server --features reqwest/rustls-tls-native-roots --bin pmev-server --bin pmev-shadow && \
    strip target/release/pmev-server target/release/pmev-shadow

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS runtime
ARG PMEV_REVISION=97289e40be681a65684522691770319feed0cd66
LABEL org.opencontainers.image.title="ProofMesh PMEV server and shadow relay" \
      org.opencontainers.image.description="Pinned ProofMesh Edge Verifier candidate center and shadow relay" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/ProofMesh-Edge-Verifier" \
      org.opencontainers.image.revision="${PMEV_REVISION}" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates util-linux curl && \
    rm -rf /var/lib/apt/lists/* && \
    printf 'pmev:x:1000:1000:ProofMesh PMEV:/home/pmev:/usr/sbin/nologin\n' >> /etc/passwd && \
    printf 'pmev:x:1000:\n' >> /etc/group && \
    install -d -m 0700 -o 1000 -g 1000 /home/pmev /var/lib/pmev-server /var/lib/pmev-shadow && \
    install -d -m 0755 /etc/pmev

COPY LICENSE-ProofMesh-Verifier /usr/share/doc/pmev/copyright
COPY --from=pmev-build /src/target/release/pmev-server /usr/local/bin/pmev-server
COPY --from=pmev-build /src/target/release/pmev-shadow /usr/local/bin/pmev-shadow
COPY --from=daemon pmev/entrypoint.sh /usr/local/bin/pmev-entrypoint
RUN chmod 0755 /usr/local/bin/pmev-server /usr/local/bin/pmev-shadow /usr/local/bin/pmev-entrypoint

ENV HOME=/home/pmev MALLOC_ARENA_MAX=2
WORKDIR /
EXPOSE 19791 19792 18781
ENTRYPOINT ["/usr/local/bin/pmev-entrypoint"]
CMD ["server"]
