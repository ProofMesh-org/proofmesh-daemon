# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。四仓分工里它只负责“怎么把服务跑起来”，不含引擎逻辑、前端源码或成员客户端。

| 仓 | 职责 |
| :--- | :--- |
| [`ProofMesh`](https://github.com/ProofMesh-org/ProofMesh) | Rust Host 控制面 + 独立 Verifier Worker（引擎） |
| [`proofmesh-web`](https://github.com/ProofMesh-org/proofmesh-web) | React 浏览器控制台 |
| [`proofmesh-client`](https://github.com/ProofMesh-org/proofmesh-client) | 成员客户端、MCP 注册、安装器、Worker 制品 |
| **本仓** | 镜像、compose、entrypoint 与部署流程 |

> 本文档描述 S8（`DAEMON-1..12`）的目标形态；条目的落地顺序与依赖见大版本计划。

## 部署形态

一套 compose 起三个服务，空机器上一条命令完成首启：

```
            ┌───────────────────────────┐
   :443 ───▶│ web   Caddy 静态 + 反代     │
            │       /api /mcp /auth      │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ host  pm-host 控制面       │
            │       迁移 + 令牌引导       │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ db    PostgreSQL 16        │
            └───────────────────────────┘
```

- **三服务**：`db`、`host`、`web`。外接数据库时设 `PROOFMESH_DATABASE_URL` 并让 `db` 走关闭的 profile，不另设 overlay 文件。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，浏览器不需要 CORS，Host 的 `__Host-` cookie 保持有效；TLS 由前置边缘终止。
- **verifier 段默认开启**：服务端一键栈起来即是一个可用的验证池；`profiles` 只用于外接库与可选项。
- **verifier 定义唯一权威**：`compose.verifier.yml` 是唯一的用户端 verifier 定义，服务端 compose 通过 `include:` 引用同一份文件——两种用法下该文件的 `sha256` 完全一致。

## 镜像

| 镜像 | 内容 |
| :--- | :--- |
| `daemon-host` | `pm-host` 控制面 + 迁移所需的 Python 运行时 + `worker.pyz` |
| `daemon-web` | Caddy + 控制台静态产物 |
| `verifier:basic` | L1 + 公理审计所需的最小 Lean/Mathlib 环境 |
| `verifier:heavy` | 在 `basic` 之上增加 L2、证书导出与高级档所需的预编译产物 |

- **单镜像双入口**：`daemon-host` 与 `daemon-web` 用同一 tag、不同 `command`，compose 里不出现两份构建。
- **两档 verifier**：复用引擎 `deploy/Dockerfile.verifier` 的 `heavy` stage，`basic` 只带 L1 所需产物。
- **多架构**：CI 用 `buildx` 同时构建 `linux/amd64` + `linux/arm64`；`heavy` 的预编译产物**按架构各构建一份**，不交叉复用。
- **provenance 用 OCI label**：镜像 label 记录 engine commit、web commit 与 daemon 版本，不另存 manifest 文件。daemon 使用自有语义版本，与 engine/web/client 的版本解耦。

## 首次启动

entrypoint 幂等，不需要额外的 bootstrap 脚本或人工步骤：

1. **等库**：等 `db` 通过健康检查（外接库时等连接成功）；
2. **迁移**：套用待执行的 schema 迁移，已是当前版本则 no-op；
3. **引导**：生成 Host 令牌与首个管理员邀请，写入受权限保护的状态目录；
4. **启动**：交给 `pm-host` 前台运行。

冷启动后 60 秒内 `/api/health`（携带令牌）与 `/join` 均为 200。上下文目录受权限保护：容器内 `id -u` 为 1000、密钥文件 `0600`、状态目录 `0700`，日志不出现令牌。`down` / `up` 数据不丢；`down -v` 后重新 bootstrap 成功。

## 快速开始

```sh
cp .env.example .env          # 设置 PROOFMESH_DOMAIN（有边缘反代时）与库密码
docker compose up -d
```

首启后入口打印首个管理员邀请链接，用它给团队开号；后续由 Host 生成邀请码，不再需要接触容器。

## 升级与回滚

```sh
docker compose pull && docker compose up -d
```

- 迁移在 entrypoint 内完成，升级不额外执行脚本；
- 回滚：把 `.env` 里的镜像 tag 钉回上一个版本，再 `up -d`；
- 不提供 `upgrade.sh`，也不给 `host_upgrade.py` 加容器模式。

## 成员客户端制品

`install.sh` / `client.pyz` **不烘进镜像**：以卷挂载提供，并通过 `--client-artifacts-dir` 指给 Host。制品版本由 host 与 client 的发布节奏决定，因此跟着卷走、不跟着镜像走。

## healthcheck

健康检查内联在 compose 里，带 Bearer 调用 `/api/health`：该端点在开启凭据后需要鉴权，且**不受 drain 门限影响**——排空中的 Host 仍会响应健康检查，编排器据此区分“正在排空”与“已经不可用”。

## 目录结构

```
compose.yml            服务端栈：db + host + web
compose.verifier.yml   verifier 唯一定义（服务端与用户端 include 同一份）
web/Dockerfile         daemon-web：构建控制台并用 Caddy 托管
host/Dockerfile        daemon-host：pm-host + 迁移运行时 + worker.pyz
host/entrypoint.sh     daemon-host 入口：等库 → 迁移 → 引导 → 启动
.github/workflows/     compose 校验、多架构镜像发布、两档 verifier 构建
```

## 验收标准

1. 空机器 `cp .env.example .env && docker compose up -d` → 60 秒内 `/api/health` 200（带令牌）、`/join` 200；
2. 容器内 `id -u`=1000、secrets `0600`、状态目录 `0700`、日志不含令牌；
3. `down` / `up` 数据不丢；`down -v` 后重新 bootstrap 成功；
4. verifier 段起来后，`/api/verifiers` 出现一条普通节点记录，字段与远程节点一致；
5. basic 节点只报 `L1` / `AXIOMS`；heavy 节点额外通过 `L2` 与 `CERTIFICATE` 探针；
6. `sha256(compose.verifier.yml)` 在“服务端一键栈”与“用户独立部署”两种用法下一致；
7. amd64 与 arm64 镜像均可拉起并通过同一套冒烟。

## 本仓不包含

- 引擎源码、Rust Host 与 Verifier Worker（在 `ProofMesh`）；
- 控制台源码（在 `proofmesh-web`）；
- 成员客户端与安装器（在 `proofmesh-client`）。
