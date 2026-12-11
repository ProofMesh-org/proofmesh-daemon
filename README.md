# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像构建、compose 编排与部署契约。四仓分工里它只负责“怎么把服务跑起来”，不含引擎逻辑、前端源码或成员客户端。

| 仓 | 职责 |
| :--- | :--- |
| [`ProofMesh`](https://github.com/ProofMesh-org/ProofMesh) | Rust Host 控制面 + 独立 Verifier Worker（引擎） |
| [`proofmesh-web`](https://github.com/ProofMesh-org/proofmesh-web) | React 浏览器控制台 |
| [`proofmesh-client`](https://github.com/ProofMesh-org/proofmesh-client) | 成员客户端、MCP 注册、安装器、Worker 制品 |
| **本仓** | 镜像、compose、entrypoint 与部署流程 |

## 现在能跑什么

| 服务 | 状态 | 说明 |
| :--- | :--- | :--- |
| `db` | ✅ | PostgreSQL 16，schema 的单一真相源 |
| `web` | ✅ | Caddy 提供控制台静态资源，并把 `/api`、`/mcp`、`/auth` 反代给 Host |
| `host` | ⛔ **暂停** | 见下 |

### 为什么 host 服务暂时不能启动

计划里的 `DAEMON-2` 假设“单镜像双入口：`daemon-host`（引擎）+ `daemon-web`（Caddy）”。这个假设已经不成立：

- 控制面现在是 Rust 的 **`pm-host` 静态二进制**，不是 Python 服务；
- 而 **schema 迁移的唯一入口仍是 Python 包的 `proofmesh db-init`**——`deploy/proofmesh-host-deploy.sh` 就是在切换 `pm-host` 之前显式跑它；Rust 侧既没有 `pm-migrate`，`pm-host` 启动也不迁移。

所以 host 镜像只能二选一：内嵌一份 Python 只为跑迁移，或等 Rust 自己接迁移入口。已定**等 Rust**（见 [#396](https://github.com/ProofMesh-org/ProofMesh/issues/396)），因此以下条目一并推迟：`DAEMON-2` host 镜像、`DAEMON-6` entrypoint（等库 → 迁移 → 引导）、`DAEMON-10`（升级 = `compose pull && up -d`，前提是容器启动时能自己迁移）。

host 服务的完整定义已经写成 `compose.host.yml`（不并入默认栈，因为它的必填密钥会让 `docker compose config` 直接失败），等镜像能造出来时整块搬进 `compose.yml` 即可。

## 前置未决

1. **Rust 迁移执行入口** —— 阻塞 host 镜像、`DAEMON-6`、`DAEMON-10`。要求：以 `proofmesh/migrations.py` 的顺序与 checksum 为唯一真相源、幂等、advisory lock 串行、漂移即失败、退出码可判。见 [#396](https://github.com/ProofMesh-org/ProofMesh/issues/396)。
2. **首启凭据** —— `DAEMON-6` 原本还要 entrypoint 生成令牌并打印首枚管理员邀请，但 `init-tokens` 已随 Python Host 退役删除。现方案：由运维在 `.env` 提供已有 token（与当前预发部署一致），首启引导另开一条单。
3. **`compose.verifier.yml` 唯一权威**（`DAEMON-5`）—— 需要 engine `deploy/Dockerfile.verifier` 的入口契约定型，否则写出来只是猜。

## 快速开始

```sh
cp .env.example .env          # 至少设置 POSTGRES_PASSWORD
docker compose up -d          # 启动 db + web
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/ | head -5     # 控制台首页
```

`/api/health` 会返回 **502**，因为 host 服务处于暂停状态——这是既定状态，不是配置错误。

外部数据库：设置 `PROOFMESH_DATABASE_URL`，然后只启需要的服务（`docker compose up -d web`）；不另设 overlay 文件。

## 目录结构

```
compose.yml           服务端栈（db + web）
compose.host.yml      host 服务的完整定义（暂停中，单独成文件）
web/Dockerfile        控制台镜像：构建 proofmesh-web 并用 Caddy 托管
.github/workflows/    compose 校验 + 多架构镜像发布（amd64 + arm64）
```

控制台镜像的源码在 `proofmesh-web`，本仓只持有构建配方：

```sh
docker buildx build \
  --file web/Dockerfile \
  --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse --short=12 HEAD)" \
  --build-arg WEB_VERSION="$(node -p "require('../proofmesh-web/package.json").version")" \
  --tag proofmesh-daemon:web-local \
  ../proofmesh-web
```

镜像的 provenance 走 OCI label（web commit、web 版本、daemon 版本），不另存 manifest 文件。

## CI

- **Daemon CI**：两种 compose 形态都必须解析（默认栈只允许 `db` + `web`；`compose.host.yml` 缺密钥必须**拒绝**）；控制台镜像必须能构建，并通过 `/healthz` 200、`/` 200、SPA 深链 200、`/api/health` 502 的行为断言。
- **Console image**：`docker buildx` 同时构建 `linux/amd64` + `linux/arm64` 并推 GHCR，tag 形如 `web-<web commit>` 与 `web-latest`。

## 本仓不包含

- 引擎源码、Rust Host 与 Verifier Worker（在 `ProofMesh`）；
- 控制台源码（在 `proofmesh-web`）；
- 成员客户端与安装器（在 `proofmesh-client`）。

## 尚未完成（S8 剩余）

- `daemon-host` 镜像与 host 服务正文（等迁移入口）；
- entrypoint 的迁移与凭据引导；
- `compose.verifier.yml` 与 `include:` 接线；
- 除 `docker compose pull && docker compose up -d` 之外的升级流程。
