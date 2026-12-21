# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。

## 部署形态

本仓的部署目标是用 Docker Compose 启动 `db`、`host`、`web` 三个服务。当前可单独[预览控制台](#预览控制台)。启动完整栈需要自行提供兼容的 Host 镜像，详见[镜像](#镜像)。

```
            ┌───────────────────────────┐
边缘代理 ──▶│ web   Caddy 静态 + 反代     │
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

- 默认启动 `db`、`host`、`web`。使用现有 PostgreSQL 时请按[外接数据库](#外接数据库)的步骤只启动后两个服务。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，TLS 由前置边缘代理终止。
- **独立验证节点**由用户在自己的设备上安装。默认栈不包含 verifier 或独立草稿服务，参见[客户端接入步骤](#独立验证节点verifier)。

## 镜像

`web/Dockerfile` 和 `host/Dockerfile` 分别构建控制台与 Host。Console image 工作流发布 `linux/amd64` 和 `linux/arm64` 的控制台镜像。

**Host 构建尚未适配 Engine 的 `dev` 分支。** 本仓默认使用 Rust 1.83，依赖旧的 `scripts/build_worker.py` 和 Python 迁移入口。当前 Engine 需要 Rust 1.88 或更高版本、`tools` 目录和原生 `pm-host --migrate`，已移除旧打包脚本。

Daemon CI 检查 Compose 配置、凭据引导和控制台镜像。首启提示测试会模拟数据库等待、迁移和 Host 进程。`host-image` 作业仅在仓库变量 `PROOFMESH_BUILD_HOST_IMAGE=true` 时执行，目前跳过。CI 通过不能证明完整栈可启动。

## 凭据边界

- **Host 管理令牌**保存在 `/state/host.token`（`0600`），状态目录权限为 `0700`。Compose 仅将 `state` 卷挂给 Host。宿主机管理员和拥有 Docker 管理权限的人员仍可读取卷或容器日志。
- **成员令牌**由管理员在控制台发放。引导脚本不生成成员名册或验证节点凭据。
- **草稿服务个人凭据**由 Client v3 安装器管理，与 Host 管理令牌分开保存。不要将 Host 管理令牌或 GitHub PAT 填入验证节点配置，也不要将草稿凭据写入本仓的 `.env`。

## 首次启动

使用兼容镜像时，入口脚本等待数据库可连接，执行迁移，运行 `bootstrap.py`，最后启动 `pm-host`。

> 首次生成的 Host 管理令牌会随控制台地址提示以明文写入 stderr 一次，容器日志可能长期保留该值。请立即安全保存令牌，限制日志访问和保留时间，勿粘贴到聊天或工单。疑似泄露时立即撤销并轮换。保留原 `state` 卷和有效令牌文件时，重启不会再次打印令牌。

请使用 Host 运行用户拥有的私有 Linux 状态卷，确保其父目录可信，文件系统支持目录加锁和同步。有效的 `host.token` 必须由该用户拥有、只含一行非空可打印文本，且是没有其他硬链接的普通文件。启动时会收紧权限，遇到无效文件或符号链接会停止。请核实卷和属主，必要时从可信备份恢复原文件。若写入完成后首启提示丢失，请由管理员从受保护的状态卷取回，勿删除文件重新生成。

控制台地址优先取 `PROOFMESH_PUBLIC_URL`，其次取 `PROOFMESH_ORIGIN`，最后根据 `PROOFMESH_BIND` 和 `PROOFMESH_PORT` 推导。对于端口范围或动态端口，请在宿主机运行 `docker compose port web 8080` 查看实际映射。

## 快速开始

### 预览控制台

将控制台仓库检出到本仓旁的 `../proofmesh-web`，然后在本仓根目录构建并启动镜像。[控制台源码](https://github.com/ProofMesh-org/proofmesh-web)

```sh
docker buildx build --load --file web/Dockerfile --tag proofmesh-daemon:web-local ../proofmesh-web
docker run --rm -p 127.0.0.1:8080:8080 proofmesh-daemon:web-local
```

在浏览器打开 `http://127.0.0.1:8080/` 即可查看控制台。要接通 API，在 `docker run` 中加上 `-e PROOFMESH_UPSTREAM=host:8788`，并将 `host:8788` 换成容器能访问的 Host 地址与端口。具备 GHCR 包读取权限的部署者也可以使用 Console image 工作流发布的 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`。

### 使用已有镜像启动完整栈

以下步骤使用栈内的 PostgreSQL 16。首次配置时运行 `cp .env.example .env`，然后在本机填写镜像与数据库配置。

- `POSTGRES_PASSWORD` 设置本地数据库的口令。
- `PROOFMESH_HOST_IMAGE` 指向可运行的 `daemon-host` 镜像。
- `PROOFMESH_WEB_IMAGE` 默认取 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`；本地构建控制台时改成自己的 tag。
- `PROOFMESH_BIND` / `PROOFMESH_PORT` 决定 `web` 发布到宿主机的地址与端口（默认 `127.0.0.1:8080`），也决定首启提示里的控制台地址。
- 有前置 HTTPS 反代时，用 `PROOFMESH_ORIGIN` 设置公开站点的 origin，例如 `https://proofmesh.example`；若希望首启提示显示与邀请链接不同的地址，再设 `PROOFMESH_PUBLIC_URL`。
- verifier 不在这份配置里：需要验证算力的节点按[独立验证节点](#独立验证节点verifier)在各自机器上部署。

镜像就绪后，先校验 Compose 配置，再启动。

```sh
docker compose config -q
docker compose up -d
```

管理页面默认位于 `http://127.0.0.1:8080/admin`。通过 HTTPS 反代访问时使用公开站点的 `/admin`。

**发放成员令牌需要管理接口。** 当前 Engine 的 `/api/admin/tokens` 要求显式启用 `admin-control`，本仓默认配置未启用。请先限制管理接口的访问范围，再按以下步骤启用。

1. 在 `.env` 的 `PROOFMESH_RUST_ROUTES` 列表中追加 `admin-control`，保留原有路由。首次设置可参考 `.env.example`。若镜像已设置更高优先级的 `PROOFMESH_CAPABILITIES`，请修改该列表。
2. 若原值为 `none`，请用所需的完整列表替换它。`none` 只能单独使用。保留健康检查所需的 `health`。
3. 使用下方对应数据库的更新命令重建 Host 容器。详见 [Engine 路由配置](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/HOST_CONFIG_REFERENCE.md)。

### 外接数据库

在 `.env` 设置 `PROOFMESH_DATABASE_URL`，指向已就绪的外部 PostgreSQL。Compose 会先校验整份文件，仍需为本地 `POSTGRES_PASSWORD` 填写独立口令，勿复用外部数据库密码。

```sh
docker compose config -q
docker compose up -d --no-deps host web
```

`host` 默认依赖 `db`。省略 `--no-deps` 会同时启动本地数据库。上述命令不会停止已运行的本地数据库，也不会把本地数据复制到外部数据库。Host 启动时仍会对连接串指向的数据库执行 schema 迁移。

## 独立验证节点（verifier）

1. 确认目标 v3 HTTPS 站点已启用 GitHub 设备授权、账号绑定与激活流程，并已部署独立草稿服务。仅启动本仓的三服务栈无法提供完整接入条件。
2. 在自己的设备上按[官方客户端说明](https://github.com/ProofMesh-org/proofmesh-client#独立验证节点verifier)运行安装器，选择菜单 **4**，按提示完成授权、账号绑定与激活。安装器管理草稿服务个人凭据与本机 Compose 配置。
3. 等待安装器完成 Lean 自检。普通志愿者以 `draft_verifier` 身份参与草稿验证，自检通过不会授予可信签署权限。

已安装 v3 Python 包时，也可运行 `python -m proofmesh_client login --url "$PROOFMESH_URL" --install verifier`，其中 `PROOFMESH_URL` 为目标 HTTPS 站点。安装器通过容器环境变量传入个人凭据，拥有 Docker 管理权限的人可见。请限制对 Docker 和渲染后配置的访问。

环境要求见客户端[兼容矩阵](https://github.com/ProofMesh-org/proofmesh-client/blob/main/docs/COMPATIBILITY.md)。维护者可参考 Engine 的 [deploy/verifier 模板](https://github.com/ProofMesh-org/ProofMesh/tree/dev/deploy/verifier)。不同版本的 `PM_VERIFY_LEAN_MEMORY_MB` 默认值可能不同，请以所用安装器内置的模板为准。

### 从旧版独立 verifier 升级

在更新或移除旧检出目录前，先进入该目录，沿用原 Compose 项目名、环境文件和 `PROOFMESH_VERIFIER_IMAGE` 设置，仅停止旧的独立服务。

```sh
docker compose -f compose.verifier.yml stop verifier
```

将旧 `verifier.token` 移到 Git 工作树之外并限制读取权限。已跟踪的文件还需从 Git 索引移除。若令牌曾提交或疑似泄露，立即撤销并轮换，再清理历史副本。确认旧节点已停止后，按上方客户端步骤接入，勿复用旧令牌。

## 更新服务端镜像

使用栈内数据库时更新全部服务。

```sh
docker compose pull && docker compose up -d
```

外接数据库时只更新 Host 和控制台，继续跳过本地依赖。

```sh
docker compose pull host web
docker compose up -d --no-deps host web
```

## 成员客户端制品

Compose 将 `artifacts` 卷只读挂到 Host 的 `/artifacts`，并设置 `PROOFMESH_CLIENT_ARTIFACTS_DIR`。当前 Engine 的 `dev` 分支未读取该路径。挂载空卷不会提供客户端安装包。使用自备镜像时，请单独确认安装包与校验文件可从站点下载。

## 健康检查

Host 容器从 `/state/host.token` 读取令牌，通过 `wget` 带 Bearer 凭据请求本机 `/api/health`。自备 Host 镜像需包含 `wget`。Web 容器单独检查 `/healthz`，该路径由 Caddy 直接响应，无法判断上游 API 是否可用。

## 目录结构

```
compose.yml            服务端栈：db + host + web（不含独立草稿服务）
web/Dockerfile         daemon-web：构建控制台并用 Caddy 托管
host/Dockerfile        daemon-host：pm-host + 迁移运行时 + worker.pyz
host/entrypoint.sh     daemon-host 入口：等库 → 迁移 → 引导 → 启动
host/bootstrap.py      首启生成 Host 管理令牌，并把令牌与控制台地址打印一次
tests/                 首启提示、令牌权限与 compose 环境透传的回归测试
.github/workflows/     compose/bootstrap 校验、控制台镜像构建与发布
```

## 完整栈验收目标（尚未端到端验证）

1. 空机器填写 `.env` 并准备可用镜像后运行 `docker compose up -d` → 60 秒内 `/api/health` 200（带令牌）、`/join` 200；
2. 容器内 `id -u`=1000、`host.token` 为 `0600`、状态目录 `0700`、首启日志含一次明文令牌，之后启动不再输出；
3. `down` / `up` 数据不丢；仅在可丢弃的测试环境执行 `down -v`（会删除数据库和凭据等项目卷），再次启动时应生成新令牌并显示首启提示；
4. `docker compose config --services` 恰为 `db host web`；缺 `POSTGRES_PASSWORD` 时 `docker compose config -q` 必须失败；
5. 控制台镜像与 host 镜像的多架构产物均可拉起，并通过同一套冒烟。
