# ProofMesh Daemon

ProofMesh 的**服务端打包与部署**仓：镜像、compose 编排、entrypoint 与升级流程。

## 部署形态

用 Docker Compose 启动 `db`、`host`、`web` 三个服务。可以[从源码构建镜像](#镜像)、[用已有镜像启动完整栈](#使用已有镜像启动完整栈)，也可以单独[预览控制台](#预览控制台)。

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
            │ db    PostgreSQL 18        │
            └───────────────────────────┘
```

- 默认启动 `db`、`host`、`web`。使用现有 PostgreSQL 时请按[外接数据库](#外接数据库)的步骤只启动后两个服务。
- 新安装的本地数据库默认是 PostgreSQL 18。已有 PostgreSQL 16 数据卷请在首次启动前按[数据库版本与旧卷迁移](#数据库版本与旧卷迁移)选择兼容运行或迁移；默认配置会拒绝旧目录，不能把切换 Compose 默认值当作升级。
- **控制台与 Host 同源**：`web` 同时托管静态资源并反代 API，TLS 由前置边缘代理终止。
- **独立验证节点**由用户在自己的设备上安装。默认栈不包含 verifier 或独立验证服务，参见[客户端接入步骤](#独立验证节点)。

## 镜像

在本仓旁准备 [Engine](https://github.com/ProofMesh-org/ProofMesh) 和 [Web](https://github.com/ProofMesh-org/proofmesh-web) 两个源码目录。以下命令使用 `jq` 从 `release-pins.json` 读取与 CI 相同的固定提交，无需手工抄写 SHA。已有检出目录时跳过对应的 clone，先保存自己的改动，再切换到清单中的版本。所有构建命令在 daemon 仓库根目录执行。

```sh
engine_commit="$(jq -er '.engine_commit' release-pins.json)"
web_commit="$(jq -er '.web_commit' release-pins.json)"
git clone --filter=blob:none https://github.com/ProofMesh-org/ProofMesh.git ../ProofMesh
git -C ../ProofMesh fetch origin "$engine_commit"
git -C ../ProofMesh switch --detach "$engine_commit"
git clone --filter=blob:none https://github.com/ProofMesh-org/proofmesh-web.git ../proofmesh-web
git -C ../proofmesh-web fetch origin "$web_commit"
git -C ../proofmesh-web switch --detach "$web_commit"

docker buildx build --load -f host/Dockerfile --build-context daemon=. \
  --build-arg ENGINE_COMMIT="$(git -C ../ProofMesh rev-parse HEAD)" \
  -t proofmesh-daemon:host-local ../ProofMesh
docker buildx build --load -f web/Dockerfile \
  --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse HEAD)" \
  -t proofmesh-daemon:web-local ../proofmesh-web
```

两个 Dockerfile 和 Compose 默认使用固定的多架构基础镜像摘要。更新摘要时需同时核对 AMD64 和 ARM64。Compose 默认固定 PostgreSQL 18 镜像摘要；`.env` 中的 `POSTGRES_VERSION` 已不再支持，删除旧的 `POSTGRES_VERSION=16` 设置。运行 PostgreSQL 16 必须使用 PG16 Compose overlay，不能通过改镜像版本变量切换已有数据目录。

Host 的主构建上下文为 Engine，命名上下文 `daemon` 提供入口和探针。Rust 编译时嵌入 PostgreSQL 迁移清单。运行镜像保留 Python 标准库用于启动、引导和健康检查。验证节点由参与者单独安装。

Daemon CI 在原生 AMD64 和 ARM64 运行器上构建配套镜像，执行[完整栈测试](#完整栈测试)及 v4.2.1 已有 PostgreSQL 16 数据卷的迁移回归，不推送镜像。Console image 工作流单独发布控制台镜像。

### 固定控制台镜像

每次发布的标签为 `web-<Web 完整提交>-daemon-<Daemon 完整提交>-r<run_id>-<run_attempt>`。即使 Web 源码相同，也能区分打包配置变更和同一提交的重新发布。`web-latest` 和 `web-<Web 短提交>` 仍可用，后续发布可能更新这两个别名。

部署前从该次工作流的 `web-image-<run_attempt>` 制品中保存 `web-image.json`，其中记录了两个提交、Web 版本、发布标签、各架构摘要和多架构索引摘要。将 `image` 字段的完整值写入 `.env` 的 `PROOFMESH_WEB_IMAGE`，也可直接复制工作流摘要中的 `PROOFMESH_WEB_IMAGE=ghcr.io/proofmesh-org/proofmesh-daemon@sha256:…` 一行。该引用适用于 AMD64 和 ARM64。先确认制品中的 `web_commit` 等于本仓 `release-pins.json` 的 `web_commit`，并选择同一清单中的 Engine 镜像；完整栈不应使用随发布移动的 `web-latest`。回退控制台时恢复上一次保存的引用，再按[更新服务端镜像](#更新服务端镜像)的步骤更新 Web 服务。

## 凭据边界

- **Host 管理令牌**保存在 `/state/host.token`（`0600`），状态目录权限为 `0700`。Compose 仅将 `state` 卷挂给 Host。宿主机管理员和拥有 Docker 管理权限的人员仍可读取卷或容器日志。
- **成员令牌**由站点的账号和设备授权流程管理。引导脚本不生成成员名册或验证节点凭据。
- **独立验证节点凭据**由 Client 安装器管理，与 Host 管理令牌分开保存。不要将 Host 管理令牌或 GitHub PAT 填入验证节点配置，也不要将验证节点凭据写入本仓的 `.env`。

## 首次启动

入口脚本用 `exec` 交给 `host/start.py`，通过环境变量传入数据库连接串，执行 `pm-host --migrate`，成功后运行 `bootstrap.py`，最后以 `exec` 启动 `pm-host`。显式停止时，迁移进程或运行中的 Host 收到 SIGTERM，Compose 最多等待 30 秒。只有连接失败（退出码 3）会重试。`PROOFMESH_DB_WAIT_SECONDS` 默认 60 秒，设为 0 只尝试一次。该时间限制重试窗口，已开始的迁移会继续执行。检测到迁移记录不一致（退出码 2）或其他错误时，本次启动在引导前停止。升级已有数据库前请先备份。

> 首次生成的 Host 管理令牌会随控制台地址提示以明文写入 stderr 一次，容器日志可能长期保留该值。请立即安全保存令牌，限制日志访问和保留时间，勿粘贴到聊天或工单。疑似泄露时立即撤销并轮换。保留原 `state` 卷和有效令牌文件时，重启不会再次打印令牌。

请使用 Host 运行用户拥有的私有 Linux 状态卷，使用不含符号链接和 `..` 的绝对路径，确保其父目录可信，文件系统支持目录加锁和同步。有效的 `host.token` 必须由该用户拥有、只含一行非空可打印 ASCII 文本（首尾不能有空白，含可选换行最多 8192 字节），且是没有其他硬链接的普通文件。启动时会收紧权限，遇到无效文件或符号链接会停止。请核实卷和属主，必要时从可信备份恢复原文件。若写入完成后首启提示丢失，请由管理员从受保护的状态卷取回，勿删除文件重新生成。

控制台地址优先取 `PROOFMESH_PUBLIC_URL`，其次取 `PROOFMESH_ORIGIN`，最后根据 `PROOFMESH_BIND` 和 `PROOFMESH_PORT` 推导。对于端口范围或动态端口，请在宿主机运行 `docker compose port web 8080` 查看实际映射。

## 数据库版本与旧卷迁移

新安装的本地数据库默认使用 PG18。已有 PG16 卷请在首次启动默认配置前选择兼容运行或迁移；PG16 兼容配置 需要 Docker Compose 2.24.4 或更高版本，并且每条命令都要带 `-f compose.yml -f compose.pg16.yml`。两个配置共用 `PROOFMESH_DB_VOLUME`；迁移时给 PG18 设一个新卷名，保留相同项目和 `state` 卷。外接数据库仍只启动 `host`、`web`，不切换本地卷。详见[数据库迁移手册](docs/postgres-18-migration.md)。

## 快速开始

### 预览控制台

将控制台仓库检出到本仓旁的 `../proofmesh-web`，然后在本仓根目录构建并启动镜像。[控制台源码](https://github.com/ProofMesh-org/proofmesh-web)

```sh
docker buildx build --load --file web/Dockerfile --tag proofmesh-daemon:web-local ../proofmesh-web
docker run --rm -p 127.0.0.1:8080:8080 proofmesh-daemon:web-local
```

在浏览器打开 `http://127.0.0.1:8080/` 即可查看控制台。要接通 API，在 `docker run` 中加上 `-e PROOFMESH_UPSTREAM=host:8788`，并将 `host:8788` 换成容器能访问的 Host 地址与端口。具备 GHCR 包读取权限的部署者也可以使用 Console image 工作流发布的 `ghcr.io/proofmesh-org/proofmesh-daemon:web-latest`。

### 使用已有镜像启动完整栈

以下步骤使用栈内的 PostgreSQL 18，适用于新安装。已有 PG16 数据卷请先读[数据库版本与旧卷迁移](#数据库版本与旧卷迁移)。首次配置时运行 `(umask 077 && cp .env.example .env)`，然后在本机填写镜像与数据库配置。

- `POSTGRES_PASSWORD` 设置本地数据库的口令。默认连接串直接引用用户名、口令和库名，请使用 URL 安全字符，口令可用 `openssl rand -hex 32` 生成。
- `PROOFMESH_HOST_IMAGE` 指向 Host 镜像，本地示例使用 `proofmesh-daemon:host-local`。
- `PROOFMESH_WEB_IMAGE` 必填。本地示例使用 `proofmesh-daemon:web-local`；远程镜像填写上文经核对的多架构摘要。
- `PROOFMESH_BIND` / `PROOFMESH_PORT` 决定 `web` 发布到宿主机的地址与端口（默认 `127.0.0.1:8080`），也决定首启提示里的控制台地址。
- 有前置 HTTPS 反代时，用 `PROOFMESH_ORIGIN` 设置公开站点的 origin，例如 `https://proofmesh.example`；若希望首启提示显示与邀请链接不同的地址，再设 `PROOFMESH_PUBLIC_URL`。
- verifier 不在这份配置里：需要验证算力的节点按[独立验证节点](#独立验证节点)在各自机器上部署。

### 镜像来源检查

本地构建跳过拉取。远程镜像先运行 `docker compose pull host web`。使用以下命令核对两张镜像的来源提交，失败时停止部署。只提取镜像名，避免打印含口令的完整配置。升级时也执行此检查。

```sh
(
  set -eu
  docker compose config -q
  for service in host web; do
    image="$(docker compose config --format json | jq -er --arg name "$service" '.services[$name].image')"
    revision="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")"
    case "$service" in
      host) pin=engine_commit ;;
      web) pin=web_commit ;;
    esac
    expected="$(jq -er --arg pin "$pin" '.[$pin]' release-pins.json)"
    test "$revision" = "$expected" || { echo "$service 镜像来源不匹配" >&2; exit 1; }
  done
)
```

使用栈内数据库时，检查通过后运行 `docker compose up -d --wait`。使用外部数据库时只执行[外接数据库](#外接数据库)中的启动命令。

管理页面默认位于 `http://127.0.0.1:8080/admin`。通过 HTTPS 反代访问时使用公开站点的 `/admin`。

升级已有站点时，请先[迁移 Host 路由白名单](docs/compose-capabilities.md)。新键缺失或留空时，Compose 会使用 `core`，可能扩大原有访问范围。

**管理已有成员令牌**需要显式启用 `admin-control`，默认关闭。Engine 4 的 `/api/admin/tokens` 支持查询，相关子路由可撤销令牌或调整信任状态。启用该路由组不会提供成员令牌签发功能。请先限制管理接口的访问范围，再按以下步骤启用。

1. 在 `.env` 中设置 `PROOFMESH_CAPABILITIES=core,admin-control`（默认值为 `core`）。首次设置可参考 `.env.example`。
2. 若原值为 `none`，请用所需的完整能力列表替换它。`none` 只能单独使用。保留健康检查所需的 `health`（包含在 `core` 中）。
3. 使用下方对应数据库的更新命令重建 Host 容器。详见 [Engine 路由配置](https://github.com/ProofMesh-org/ProofMesh/blob/main/docs/HOST_CONFIG_REFERENCE.md)。

### 外接数据库

在 `.env` 设置 `PROOFMESH_DATABASE_URL`，指向已就绪的外部 PostgreSQL。Compose 会先校验整份文件，仍需为本地 `POSTGRES_PASSWORD` 填写独立口令，勿复用外部数据库密码。

```sh
docker compose config -q && docker compose up -d --wait --no-deps host web
```

`host` 默认依赖 `db`。省略 `--no-deps` 会同时启动本地数据库。上述命令不会停止已运行的本地数据库，也不会把本地数据复制到外部数据库。Host 启动时仍会对连接串指向的数据库执行 schema 迁移。

## 独立验证节点

- **站点维护者**按 [ProofMesh-Verifier 部署说明](https://github.com/ProofMesh-org/ProofMesh-Verifier/blob/main/deploy/README.md)单独部署 `pm-verifier-server`。三服务栈不提供队列或 Worker。Web 默认对 `/v1/*` 返回 JSON 404。启用时，先配置 HTTPS 边缘代理，再把 `PROOFMESH_VERIFIER_UPSTREAM` 指向 Web 可达的 Worker 监听地址（例如私有网络中的 `verifier:8792`）。禁止代理内部监听端口 `8791` 或 `/internal/*`。
- **版本匹配**以 [release-pins.json](release-pins.json) 的 `verifier_commit` 为准。当前 Web 仅代理 12 条 Worker POST 路由（包括 `/v1/enroll` 和兼容的 `/v1/draft/enroll`），请求体上限 64 KiB。上游较新版本增加的 `/v1/dispatch-ack` 不在本版白名单内。升级独立服务或参与端前先核对所需路由。
- **参与者**在自己的设备上按 [Client 的独立验证节点指南](https://github.com/ProofMesh-org/proofmesh-client#独立验证节点)安装、授权并自检。默认只接草稿，正式 L1 还需要站点授权。Client 安装器维护本机 Compose 和个人凭据，不通过明文环境变量传凭据，而是通过文件挂载传递令牌（`PM_VERIFY_WORKER_TOKEN_FILE=/run/secrets/draft_pat`：优先以只读文件 secret 直接绑定 Mode A，不可读时改用外部命名卷 `<project>_pm_draft_pat` Mode B，卷内权限 `0400`）。Docker 管理员仍可访问该文件。自动更新、固定版本和[参与端回滚](https://github.com/ProofMesh-org/proofmesh-client/blob/main/docs/COMPATIBILITY.md#成员侧与-verifier-回滚)由 Client 管理，与服务端升级分开。

### 从旧版独立 verifier 升级

在更新或移除旧检出目录前，先进入该目录，沿用原 Compose 项目名、环境文件和 `PROOFMESH_VERIFIER_IMAGE` 设置，仅停止旧的独立服务。

```sh
docker compose -f compose.verifier.yml stop verifier
```

将旧 `verifier.token` 移到 Git 工作树之外并限制读取权限。已跟踪的文件还需从 Git 索引移除。若令牌曾提交或疑似泄露，立即撤销并轮换，再清理历史副本。确认旧节点已停止后，按上方客户端步骤接入，勿复用旧令牌。

## 更新服务端镜像

1. 记录当前 Daemon 提交、Compose 项目名、环境文件、数据库版本和实际使用的 Host/Web 镜像摘要。保留旧镜像；本地构建时先给旧镜像打独立标签，避免覆盖唯一副本。先[迁移路由白名单](docs/compose-capabilities.md)，核对 `PROOFMESH_CAPABILITIES`。
2. 暂停外部写入，用原配置执行 `docker compose stop web host`，等待 Host 排空。备份同一时间点的数据库（含迁移记录和业务数据）和私有 `state` 卷，验证可以恢复。外接数据库也需备份。保留原项目名和卷，禁止用 `down -v` 清理生产部署。
3. 切换到目标 Daemon 版本及匹配的镜像配置，执行[镜像来源检查](#镜像来源检查)。本地构建跳过拉取。更新应用时保持当前数据库主版本。升级数据库请另行执行[旧卷迁移](docs/postgres-18-migration.md)。
4. 根据数据库位置只选一组命令。入口会自动迁移，健康检查和迁移核对均通过后再恢复流量。

栈内 PG18 使用下列命令。继续使用 PG16 时，请改用[兼容配置](docs/postgres-18-migration.md)中的命令。

```sh
docker compose up -d --wait &&
  docker compose exec -T host pm-host --check-migrations
```

外接数据库：

```sh
docker compose up -d --wait --no-deps host web &&
  docker compose exec -T host pm-host --check-migrations
```

### 回滚

- 只回退控制台时，确认旧 Web 与当前 Host 兼容，恢复其已核对的摘要，执行 `docker compose up -d --wait --no-deps web`。这不会回退 Host 或数据库。
- 当前 Compose 的 Web 服务保留 `cap_drop: [ALL]`，并额外保留 `cap_add: [NET_BIND_SERVICE]`。这是旧版 Web 镜像的兼容配置。PR #25 之前构建的 Caddy 仍可能带有 `cap_net_bind_service=ep`，而旧镜像没有执行 `setcap -r`，所以不能删除该 `cap_add` 或用一个删除它的 Web-only override。CI 会从 `tests/fixtures/web.Dockerfile.pre25` 构建真实的 pre-#25 镜像，核实该文件能力，并在当前 Compose 下执行同一条 `docker compose up -d --wait --no-deps web` 回退路径。
- 整栈回滚时，保持停写，停止 Web 和 Host。若迁移已开始或状态不明，先保存故障现场，恢复升级前配套的数据库与 `state` 备份（保留 UID 1000 和权限），避免直接让旧 Host 连接新 schema。恢复备份会丢失备份后的写入，需先核对并安排补录。恢复旧 Daemon、环境文件和配套镜像，再按上方对应数据库的命令启动。核对迁移、原令牌、业务数据和控制台后再放行流量。迁移漂移（退出码 2）需核实原因，勿手改迁移记录或删除令牌。

## 成员客户端制品

默认的 Web 镜像只提供控制台，不包含成员客户端安装包，因而 `PROOFMESH_RUST_CLIENT_ARTIFACTS` 默认为 `false`。要在同一站点分发客户端，请先在边缘代理配置安装包、清单与校验文件的静态路由，核实返回的是对应制品，再设为 `true`。

## 健康检查

Host 的探针在容器内从 `/state/host.token` 读取管理令牌，仅接受 `PROOFMESH_RUST_BIND` 的回环或通配地址与有效端口（默认 `127.0.0.1:8788`，`0.0.0.0` 映射至 `127.0.0.1`，`::` 映射至 `::1`）并请求 `/api/health`。仅 HTTP 200 视为健康。探针不跟随重定向，令牌不会出现在命令行。Compose 需要镜像内的 `python` 和 `/opt/proofmesh/host/healthcheck.py`，使用旧版或自备镜像前请核实。Web 的 `/healthz` 由 Caddy 直接响应，单独检查该路径无法确认上游 API 是否可用。

## 目录结构

```
compose.yml            服务端栈：db + host + web（不含独立验证服务）
release-pins.json      上游 Engine / Web / Verifier / Client 固定 40 位提交清单
web/Dockerfile         daemon-web：构建控制台并用 Caddy 托管
host/Dockerfile        编译原生 pm-host，打包非 root 运行环境
host/entrypoint.sh     设置私有 umask 并启动 start.py
host/start.py          执行原生迁移、引导凭据并启动 pm-host
host/healthcheck.py    在容器内检查需要认证的 Host 健康接口
host/bootstrap.py      首启生成 Host 管理令牌，并把令牌与控制台地址打印一次
tests/                 迁移、凭据权限、健康检查及完整栈测试
.github/workflows/     运行测试，构建两种镜像并单独发布控制台镜像
```

## 快速测试

在 Linux 上准备 Python 3.11+、Bash、jq、Docker Compose v2 和 Caddy（使用 Web 基础镜像中的版本）。无需构建 Host 或启动 Docker 引擎。缺少 Compose 或 Caddy 时对应测试会跳过，CI 强制提供两者。

```sh
python3 -m unittest discover -s tests -v
```

## 完整栈测试

在 Linux 上准备好本地 Docker 引擎、两个本地镜像、Docker Compose v2 和 Python 3.11 或更高版本后，从本仓根目录运行。

```sh
PROOFMESH_HOST_IMAGE=proofmesh-daemon:host-local \
PROOFMESH_WEB_IMAGE=proofmesh-daemon:web-local \
python3 tests/smoke_stack.py
```

脚本为测试生成随机项目名和数据库口令，只在本机回环地址发布临时端口。它忽略部署用的 `.env` 及外接数据库连接串，按需拉取固定摘要的 PostgreSQL 18 镜像。先从空卷启动，再保留卷重建三个容器。两轮都会检查 Host 的 UID 与文件权限、`pm-host --check-migrations`、控制台 `/join` 和 `/healthz`、经 Web 代理的 `/api/health` 未认证 401 和认证 200。HTTP 检查后核对三服务日志、容器配置与真实挂载。重建后验证数据库标记和管理令牌不变，首启提示不重复。

CI 额外构建 `tests/fixtures/upgrade-v4.2.1.json` 固定的旧版 Host/Web 镜像，并给测试传入 `PROOFMESH_UPGRADE_FROM_HOST_IMAGE`、`PROOFMESH_UPGRADE_FROM_WEB_IMAGE` 和从目标 Engine 迁移清单得出的 `PROOFMESH_EXPECTED_SCHEMA`。测试先启动旧版栈，再保留原 PG16 与 state 卷切换到清单中的目标镜像，核对迁移版本、真实任务记录、原有令牌及目标 `/api/runtime` 的提交，再重建一次确认幂等。两种架构还会验证 PG18 拒绝原卷、PG16 恢复运行，并将停写后的逻辑备份还原到新 PG18 卷。重建后核对实际数据目录、挂载卷、迁移账本、任务、持久标记与令牌。

开始创建栈后，无论检查成功、失败，还是收到 `SIGINT` 或 `SIGTERM`，脚本都会尝试对本轮随机生成的 `pm-smoke-…` 项目执行 `docker compose down --volumes`，每次最多等待 60 秒。若清理失败或进程被 `SIGKILL` 强制终止，请根据日志中的项目名核对残留资源。请勿对保存真实数据的部署运行 `docker compose down -v`。
