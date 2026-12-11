# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。

## 部署形态

S8 目标是一套 Compose 启动服务端和本机 verifier。当前可用的入口见[快速开始](#快速开始)。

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

- **三服务**：`db`、`host`、`web`。外接数据库时设 `PROOFMESH_DATABASE_URL` 并让 `db` 走关闭的 profile。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，浏览器不需要 CORS，Host 的 `__Host-` cookie 保持有效；TLS 由前置边缘终止。
- **verifier 段默认开启**：服务端一键栈起来即是一个可用的验证池。
- **verifier 定义唯一权威**：`compose.verifier.yml` 是唯一的用户端 verifier 定义，服务端 compose 通过 `include:` 引用同一份文件。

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
3. **引导**：生成 Host 令牌与本机 verifier 令牌，写入受权限保护的状态目录；
4. **启动**：交给 `pm-host` 前台运行。

冷启动的目标是 60 秒内 `/api/health`（携带令牌）和 `/join` 均返回 200。状态目录的权限与重启行为见[验收标准](#验收标准)。

## 快速开始

### 预览控制台

将控制台仓库检出到本仓旁的 `../proofmesh-web`，然后在本仓根目录构建并启动镜像。[控制台源码](https://github.com/ProofMesh-org/proofmesh-web)

```sh
docker buildx build --load --file web/Dockerfile --tag proofmesh-daemon:web-local ../proofmesh-web
docker run --rm -p 127.0.0.1:8080:8080 proofmesh-daemon:web-local
```

在浏览器打开 `http://127.0.0.1:8080/` 即可查看控制台。要接通 API，在 `docker run` 中加上 `-e PROOFMESH_UPSTREAM=host:8788`，并将 `host:8788` 换成容器能访问的 Host 地址与端口。具备 GHCR 包读取权限的部署者也可以使用 Console image 工作流发布的 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`。

### 使用已有镜像启动完整栈

以下步骤使用栈内的 PostgreSQL 16。先将 `.env.example` 复制为 `.env`，然后在本机填写镜像与数据库配置。

- `POSTGRES_PASSWORD` 设置本地数据库的口令。
- `PROOFMESH_HOST_IMAGE` 指向可运行的 `daemon-host` 镜像。
- `PROOFMESH_VERIFIER_IMAGE` 指向与 `PROOFMESH_IMAGE_TIER` 相符的 verifier 镜像。
- 有前置 HTTPS 反代时，用 `PROOFMESH_ORIGIN` 设置公开站点的 origin，例如 `https://proofmesh.example`。

镜像就绪后，先校验 Compose 配置，再启动。

```sh
docker compose config -q
docker compose up -d
```

首次启动时，Host 日志提示管理员接入步骤和 `/state/host.token` 的位置。使用 Host 令牌进入控制台的 `/admin` 创建团队邀请码。默认控制台地址为 `http://127.0.0.1:8080/admin`，通过反代访问时使用公开站点的 `/admin`。

当前 CI 检查 Compose 配置、引导脚本和控制台镜像。完整栈冷启动仍按下方标准验收。Host 容器的迁移入口由主仓议题跟进。[ProofMesh #396](https://github.com/ProofMesh-org/ProofMesh/issues/396)

## 升级与回滚

```sh
docker compose pull && docker compose up -d
```

## 成员客户端制品

`install.sh` / `client.pyz` **不烘进镜像**：以目录挂载提供，并通过 `--client-artifacts-dir` 指给 Host。制品版本由 host 与 client 的发布节奏决定。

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

1. 空机器填写 `.env` 并准备镜像后运行 `docker compose up -d` → 60 秒内 `/api/health` 200（带令牌）、`/join` 200；
2. 容器内 `id -u`=1000、secrets `0600`、状态目录 `0700`、日志不含令牌；
3. `down` / `up` 数据不丢；`down -v` 后重新 bootstrap 成功；
4. verifier 段起来后，`/api/verifiers` 出现一条普通节点记录，字段与远程节点一致；
5. basic 节点只报 `L1` / `AXIOMS`；heavy 节点额外通过 `L2` 与 `CERTIFICATE` 探针；
6. amd64 与 arm64 镜像均可拉起并通过同一套冒烟。
