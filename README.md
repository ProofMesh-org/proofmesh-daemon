# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。

## 部署形态

服务端栈是一套 Compose 起三个服务（`db` + `host` + `web`），空机器上一条命令完成首启；需要验证算力的节点不在服务端栈里，按 `compose.verifier.yml` 在自己的机器上独立部署。当前可用的入口见[快速开始](#快速开始)。

```
            ┌───────────────────────────┐
   :443 ───▶│ web   Caddy 静态 + 反代     │
            │       /api /mcp /auth      │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ host  pm-host 控制面       │
            │       迁移 + 凭据引导       │
            └────────────┬──────────────┘
                         ▼
            ┌───────────────────────────┐
            │ db    PostgreSQL 16        │
            └───────────────────────────┘
```

- **三服务**：`db`、`host`、`web`。外接数据库时设 `PROOFMESH_DATABASE_URL`，并用 `docker compose up -d host web` 跳过 `db`。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，浏览器不需要 CORS，Host 的 `__Host-` cookie 保持有效；TLS 由前置边缘终止。
- **verifier 不随服务端交付**：服务端栈只跑控制面。需要验证算力的节点在自己的机器上按 `compose.verifier.yml` 独立部署，用管理员发放给自己的令牌接入；该文件是用户端 verifier 的唯一权威定义，`compose.yml` 不 include 它。
- **凭据边界**：见下一节。Host 的 `state` 卷是 Host 私有，永远不挂给任何其它服务。

## 镜像

| 镜像 | 内容 |
| :--- | :--- |
| `daemon-host` | `pm-host` 控制面 + 迁移所需的 Python 运行时 + `worker.pyz` |
| `daemon-web` | Caddy + 控制台静态产物 |
| `verifier:basic` | L1 + 公理审计所需的最小 Lean/Mathlib 环境 |
| `verifier:heavy` | 在 `basic` 之上增加 L2、证书导出与高级档所需的预编译产物 |

- **单镜像双入口**：`daemon-host` 与 `daemon-web` 用同一 tag、不同 `command`，compose 里不出现两份构建。
- **两档 verifier**：由引擎仓的 `deploy/Dockerfile.verifier` 构建，只用于用户端独立部署；本仓的服务端栈不拉取它。
- **多架构**：CI 用 `buildx` 同时构建 `linux/amd64` + `linux/arm64`；`heavy` 的预编译产物**按架构各构建一份**，不交叉复用。
- **provenance 用 OCI label**：镜像 label 记录 engine commit、web commit 与 daemon 版本，不另存 manifest 文件。daemon 使用自有语义版本，与 engine/web/client 的版本解耦。

## 凭据边界

三种凭据，三条路径，互不交叉：

| 凭据 | 谁产生 | 存在哪 | 谁能读 |
| :--- | :--- | :--- | :--- |
| Host 管理令牌 | Host 首启生成，**打印一次** | Host 私有卷 `/state`（0600） | 只有 Host 容器 |
| 成员令牌 | **管理员在 WebUI 发放**（DB 存哈希） | 数据库 | Host 校验时 |
| verifier 令牌 | 同上（管理员发 `verifier` 角色） | **verifier 自己的 secret 文件**，运维落地 | 只有 verifier 容器 |

- **没有成员名册文件**：`tokens.json` 这类全量名册不再存在，也没有任何自动铸造的令牌。Host 只读自己那一份 `host.token`；成员令牌按哈希在数据库里校验。
- **`state` 卷是 Host 私有**：唯一内容是 `host.token`，不挂给 `web`，也不挂给任何独立部署的 verifier。
- **verifier 只有一个只读令牌文件**：`/run/proofmesh/token`，由运维放好、容器只读挂载；它拿不到 Host 令牌，也没有名册可读。

## 首次启动

entrypoint 幂等，不需要额外的 bootstrap 脚本或人工步骤：

1. **等库**：等 `db` 通过健康检查（外接库时等连接成功）；
2. **迁移**：套用待执行的 schema 迁移，已是当前版本则 no-op；
3. **引导**：生成 Host 管理令牌（`/state/host.token`，0600），**首次生成时把令牌与控制台地址一起打印到 stderr 一次**并提示立即保存；已存在则原样保留，重建容器不会让令牌失效；
4. **启动**：交给 `pm-host` 前台运行。

**成员令牌与 verifier 令牌不由本机生成**，而是由管理员在 WebUI 发放；verifier 令牌由运维落到验证节点自己的文件里。控制台地址按下面的顺序取：`PROOFMESH_PUBLIC_URL`（优先）→ `PROOFMESH_ORIGIN` → 由 web 发布的 `PROOFMESH_BIND` + `PROOFMESH_PORT` 推导（`0.0.0.0` / `::` 归一为回环地址，IPv6 加方括号）；端口是范围或由 Docker 临时选择时推导不出，提示在宿主机运行 `docker compose port web 8080` 查看。冷启动后 60 秒内 `/api/health`（携带令牌）与 `/join` 均为 200。上下文目录受权限保护：容器内 `id -u` 为 1000、`host.token` 为 `0600`、状态目录 `0700`，除首启那一次打印外日志不出现令牌内容。`down` / `up` 数据不丢；`down -v` 后重新 bootstrap 成功并重新打印一次。

> 令牌打印到 Host 容器的 stderr，因此也会留在该容器这一次启动的日志里（`docker compose logs host`）。取走后请按你的日志保留策略处理，不要把它贴到聊天、工单或版本库里。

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
- `PROOFMESH_WEB_IMAGE` 默认取 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`；本地构建控制台时改成自己的 tag。
- `PROOFMESH_BIND` / `PROOFMESH_PORT` 决定 `web` 发布到宿主机的地址与端口（默认 `127.0.0.1:8080`），也决定首启提示里的控制台地址。
- 有前置 HTTPS 反代时，用 `PROOFMESH_ORIGIN` 设置公开站点的 origin，例如 `https://proofmesh.example`；若希望首启提示显示与邀请链接不同的地址，再设 `PROOFMESH_PUBLIC_URL`。
- verifier 不在这份配置里：需要验证算力的节点按[用户端 verifier 独立部署](#用户端-verifier-独立部署)在各自机器上起容器。

镜像就绪后，先校验 Compose 配置，再启动。

```sh
cp .env.example .env          # 设置 PROOFMESH_ORIGIN（有边缘反代时）、库密码与 Host 镜像
docker compose config -q
docker compose up -d
```

首次启动时，Host 日志提示管理员接入步骤、控制台地址与 `/state/host.token` 的位置。取一次打印出来的 Host 管理令牌并立即保存，用它进入控制台的 `/admin` 创建团队邀请码；成员与 verifier 令牌都在 WebUI 里发放。默认控制台地址为 `http://127.0.0.1:8080/admin`，通过反代访问时使用公开站点的 `/admin`。

当前 CI 检查 Compose 配置、引导脚本、首启提示与控制台镜像。完整栈冷启动仍按下方标准验收。Host 容器的迁移入口由主仓议题跟进。[ProofMesh #396](https://github.com/ProofMesh-org/ProofMesh/issues/396)

## 用户端 verifier 独立部署

验证节点不在服务端栈里，单独部署：

1. 管理员在 WebUI 发放一个 `verifier` 角色的令牌（明文只显示一次，数据库只存哈希）；
2. 运维把令牌写成本机文件——`0600`，且属主必须是容器内跑 Worker 的 UID（verifier 镜像内为 `1000`）：

   ```sh
   install -d -m 0700 /etc/proofmesh
   ( umask 077; printf '%s\n' '<发放到的令牌>' > /etc/proofmesh/verifier.token )
   chown 1000:1000 /etc/proofmesh/verifier.token && chmod 0600 /etc/proofmesh/verifier.token
   ```

3. 起容器：

   ```sh
   PROOFMESH_URL=https://proofmesh.example \
   PROOFMESH_VERIFIER_IMAGE=<verifier 镜像> \
   PROOFMESH_VERIFIER_TOKEN_FILE=/etc/proofmesh/verifier.token \
   docker compose -f compose.verifier.yml up -d
   ```

`compose.verifier.yml` 只挂那一个令牌文件（`/run/proofmesh/token`，只读），不引用 Host 的任何卷；令牌文件缺失时由 docker 直接报错，不会静默降级。

## 升级与回滚

```sh
docker compose pull && docker compose up -d
```

## 成员客户端制品

`install.sh` / `client.pyz` **不烘进镜像**：以目录挂载提供，并通过 `--client-artifacts-dir` 指给 Host。制品版本由 host 与 client 的发布节奏决定。

## healthcheck

健康检查内联在 compose 里，带 Bearer 调用 `/api/health`：该端点在开启凭据后需要鉴权，且**不受 drain 门限影响**——排空中的 Host 仍会响应健康检查，编排器据此区分“正在排空”与“已经不可用”。令牌由同一容器的 `/state/host.token` 读取，不跨容器。

## 目录结构

```
compose.yml            服务端栈：db + host + web（不交付 verifier）
compose.verifier.yml   用户端 verifier 唯一定义（独立部署，只读自己的令牌文件）
web/Dockerfile         daemon-web：构建控制台并用 Caddy 托管
host/Dockerfile        daemon-host：pm-host + 迁移运行时 + worker.pyz
host/entrypoint.sh     daemon-host 入口：等库 → 迁移 → 引导 → 启动
host/bootstrap.py      首启生成 Host 管理令牌，并把令牌与控制台地址打印一次
tests/                 首启提示、bootstrap 文件权限与 compose 环境透传的回归测试
.github/workflows/     compose 校验、多架构镜像发布、两档 verifier 构建
```

## 验收标准

1. 空机器填写 `.env` 并准备镜像后运行 `docker compose up -d` → 60 秒内 `/api/health` 200（带令牌）、`/join` 200；
2. 容器内 `id -u`=1000、`host.token` 为 `0600`、状态目录 `0700`、日志不含令牌内容（首启那一次打印除外）；
3. `down` / `up` 数据不丢；`down -v` 后重新 bootstrap 成功，`host.token` 重新生成并打印一次（同时给出控制台地址）；
4. `docker compose config --services` 恰为 `db host web`：服务端栈不起 verifier，也不挂任何 verifier 令牌；
5. `compose.verifier.yml` 可独立渲染并起容器，容器内只有 `/run/proofmesh/token` 一个只读挂载，看不到 `host.token`；缺令牌文件时启动失败而不是静默降级；
6. 用户端 verifier 独立部署后，`/api/verifiers` 出现一条普通节点记录，字段与远程节点一致；basic 节点只报 `L1` / `AXIOMS`，heavy 节点额外通过 `L2` 与 `CERTIFICATE` 探针；
7. amd64 与 arm64 镜像均可拉起并通过同一套冒烟。
