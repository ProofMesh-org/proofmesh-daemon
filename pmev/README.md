# Staging 上的 PMEV

**Prod 不变。** 继续使用原 compose.yml 和独立 PMV。不要加载覆盖层，不动旧矿机、Host 密钥、旧 systemd 接收端或数据库。

**Staging** 在现有项目取消 compose.yml 顶部 include 行的注释，引入 compose.pmev.yml，只指定新服务。中心、影子 relay 和站方节点各有独立卷，不读 Host 私有卷。候选 L1 和 Edge 只在共享网络命名空间的 127.0.0.1:19791、19792 监听。relay 的 18781 供内部网络使用。没有宿主机端口映射、管理端口或自动切流。

## 启动前

- Linux amd64、rootful Docker Engine 28+、runc、Compose、私有可写 cgroup v2、Landlock、非特权 user namespace、AppArmor 4。由运维预先核准并加载[上游策略](https://github.com/ProofMesh-org/ProofMesh-Edge-Verifier/tree/97289e40be681a65684522691770319feed0cd66/deploy/docker)。不挂宿主机 cgroup 树或 Docker socket。缺少隔离能力时停止。
- Worker 的 8 GiB 不能高于物理总量一半、可用量六成中较小者。另为中心留出 Lean 常驻回放池、编译并发和数据库空间。Init 样例不代表 Mathlib 容量。按实际库调整中心资源和 central.json，保持容器内存和 memswap 上限相同。
- 取干净的上游源码，构建与 seccomp 文件均使用同一版本。在 Daemon 根目录操作。

```bash
export PMEV_SOURCE="$PWD/../ProofMesh-Edge-Verifier"
test "$(git -C "$PMEV_SOURCE" rev-parse HEAD)" = 97289e40be681a65684522691770319feed0cd66
bash pmev/build-image.sh "$PMEV_SOURCE"
export PMEV_DIR=/srv/proofmesh-staging/pmev
docker compose version
docker compose build operator-local
```

准备独立只读输入，禁止使用测试密钥。使用站方 HTTPS Host 和旧 PMV 地址。上游只允许 HTTPS 或字面回环 HTTP。若旧 PMV 只有容器内 HTTP，先提供可信 HTTPS 入口，再接 relay，不可指向 relay 自身。

- 按同目录 server.env.example 和 shadow.env.example 在 `$PMEV_DIR` 下填写 server.env 与 shadow.env。凭据文件（包括 operator/token）由 root 所有且只允许 root 读取，配置和工具链应允许容器 UID 1000 读取，使用每项至少 32 字节的独立随机凭据，保留旧 PMV 的现用令牌和密钥。
- `$PMEV_DIR/config/` 放 environments.json、pack-trust.json、central.json 及其引用的 Lean、导出器、回放器、签名清单和库。配置内绝对路径以容器的 `/etc/pmev/config/` 为根。使用 Lean 4.36.0 编译上游 tools/kproof-export，按[中心说明](https://github.com/ProofMesh-org/ProofMesh-Edge-Verifier/blob/97289e40be681a65684522691770319feed0cd66/docs/SERVER.md)核对原生文件、摘要和可信公钥。使用已有签名包 HTTPS 地址。
- `$PMEV_DIR/operator/token` 是站方独立节点的专用令牌。`operator/lean-4.36.0/` 放完整工具链和站方 config.json。server_url 指向 `http://127.0.0.1:19792`，toolchains 中的 `leanprover/lean4:v4.36.0` 指向 `/tools/lean-4.36.0`，使用与中心一致的包信任根。不要运行公网试点初始化。保留首次验收，不配置正式派单、自更新或 P2P。

## 分步启动与撤回

```bash
docker compose config --services
docker compose up -d --wait --no-build pmev-server
docker compose logs pmev-server
# 确认所有目标环境本次启动出现 central review is ready 后继续
docker compose up -d --wait --no-build pmev-shadow operator-local
```

/healthz 只说明服务可用。终审异步挂接，未挂接时不做验证流量测试。relay 的健康检查依赖旧 PMV。只有在另行批准的受控 L1 联调中才把测试请求交给 relay，使用旧提交令牌，Host 只认旧签名。比对日志留在独立影子卷。停止时先让测试入口回到旧 PMV，再执行 `docker compose stop operator-local pmev-shadow pmev-server`，保留卷。中心重建时同步重建共享其网络的两个容器。

## 隔离验收

见 [PMEV Docker](../.github/workflows/ci.yml)。仅在一次性 Linux runner 上运行。上游测试工具生成签名 Init 库，真实内核挂接后向影子入口提交一条固定请求。旧 PMV 是只签失败结果的 HTTP 夹具，候选必须实际收单。站方 Worker 单独执行离线 benchmark。无外部任务、正式签发、真实 Host 回调或公网包下载验收。

## 8 GiB 共机预发，仅限 Init 小样

把主文件中注释的 include 换成下行，保持 prod 和默认资源不变。Compose 在同一个 include 内按顺序合并两个文件。

```yaml
include: [{path: [compose.pmev.yml, compose.pmev.small.yml]}]
```

中心 2048 MiB、影子 256 MiB、离线试算 1024 MiB，合计硬上限 3328 MiB，均禁用 swap。只配置一个环境，官方单内核、预载 Init，central.json 中该环境的 resources 使用下列值，其余校验项保留。

```json
{"workers":1,"replay_workers":1,"compiler_parallel":1,"kernel_threads":1,"kernel_memory_mb":768,"compiler_memory_mb":768}
```

先在别处构建镜像和工具链，核对目标盘空间和现役服务峰值，预留系统及数据库增长空间。按上文准备中心与旧 PMV 的配置。站方节点只做离线试算，不挂载 token。在工具链 config.json 设 slots=1、lean_threads=1、cache_max_gb=1、disk_reserve_gb=3。

```bash
docker compose config --services
docker compose up -d --no-build --wait pmev-server
docker compose logs pmev-server  # 确认本次启动的目标环境 central review is ready
docker compose up -d --no-build --wait pmev-shadow
docker compose run --rm --no-deps operator-local
```

验收时记录现役服务健康、内存、磁盘余量，查看容器 memory.peak、memory.events 和各进程 RSS。若出现 OOM、明显回收压力或现役服务退化，按上文撤回。只在旧 PMV 仍为权威时做受控双跑。该预算不覆盖 Mathlib、持续负载或正式派单。

固定版 Worker 的 start 至少需要 7168 MiB 有效内存，max_memory_mb 只限制任务，不能降低启动门槛。不要在这台共机上为通过门槛放宽限额。CI 会停掉隔离中心和影子后，在断网的独立容器验证 7168 MiB 启动与正常退出。真实领单仍需资源合适的独立节点、站方身份、可信包和首次验收。

## Staging 私有旧 PMV 入口

旧 PMV 继续监听宿主 127.0.0.1:8791，保留公网 Nginx、Host 和旧矿机的原路由。检查宿主路由、网桥和监听端口，确认 172.30.87.0/29、18791 无冲突。小机部署将主文件的 include 换成这一行：

```yaml
include: [{path: [compose.pmev.yml, compose.pmev.small.yml, compose.pmev.private.yml]}]
```

- 仅 pmev-server 加入专用桥，固定 172.30.87.2。relay 和试算容器沿用 `network_mode: service:pmev-server`，不另设 networks、extra_hosts 或 DNS。原 default 网桥不接入。Host 与签名包仍用原 HTTPS 域名，保留正常出站解析。私有桥上的 18781 只供受控联调，不改 Host 上游。
- 由站方为网关 IP 单独签发 TLS 服务端证书，SAN 必须含 `IP:172.30.87.1`，用途 serverAuth。宿主 Nginx 使用 `/etc/nginx/pmev/l1.crt`（证书链）和 `l1.key`（私钥）。签发私钥不放在部署目录。只把专用 CA 的 PEM 公钥证书放到 `$PMEV_DIR/old-l1-ca.pem`，仅 relay 挂载。shadow.env 设置 `PM_SHADOW_L1_PRIMARY_URL=https://172.30.87.1:18791`，沿用旧提交令牌与旧回执密钥。不要用公网域名证书代替 IP 证书。
- 用已验证镜像执行 `docker compose config --services` 和 `docker compose up -d --no-build --wait pmev-server`。先确认本轮挂接，在宿主用 `ip addr` 确认网关已存在。将 [独立 listener](old-l1.nginx.conf) 加入 Nginx 的 http 配置，核对没有其它地址的 18791 监听，执行 `nginx -t` 后再平滑重载。用 `ss -ltn` 确认只绑定 172.30.87.1:18791，宿主防火墙应仅允许该桥上 .2 来访，公网不放行。重启时须确保 Docker 网桥先于此 listener 就绪。
- 启动 `docker compose up -d --no-build --wait pmev-shadow`，执行下列检查。应先得到旧 PMV 健康响应，再得到 401。另确认原站点、签名包与所有现役容器健康。经单独授权再对隔离样例检查唯一旧回执，不自动接管流量。

```bash
docker compose exec -T pmev-shadow curl -fsS --cacert /etc/pmev/old-l1-ca.pem https://172.30.87.1:18791/healthz
docker compose exec -T pmev-shadow curl -sS -o /dev/null -w '%{http_code}\n' --cacert /etc/pmev/old-l1-ca.pem -X POST https://172.30.87.1:18791/v1/status
```

撤回时先停影子，移除私有 listener 并测试重载，再停中心。不要对原项目执行 down。若网段冲突，须同步更改网关、静态 IP、证书 SAN、Nginx 绑定与来源、旧端 URL，并重新验证。

## 导入已验收镜像

选择对应提交且 CI 全绿的 Daemon CI 运行，下载 `pmev-docker-images-<run_id>-<attempt>`（保留 7 天）。仅含 linux/amd64 服务端和站方 Worker 两个镜像、版本清单与校验值，不是生产发布。对照作业日志的 SHA256 和 manifest.json 中的 Daemon 提交、测试 checkout、上游版本及镜像 ID。仅在确认没有同名待保留镜像后导入。不要在小机执行前文的本地构建步骤。

```bash
# 在已解压的 artifact 目录执行
set -euo pipefail
sha256sum -c SHA256SUMS
cat manifest.json
docker load -i pmev-images.tar.gz
while read -r tag id; do
  test "$(docker image inspect -f '{{.Id}}' "$tag")" = "$id"
done < <(jq -r '.images[] | [.tag,.id] | @tsv' manifest.json)
```

镜像不含工具链、站方密钥和状态。仍需同版上游 deploy/docker 的 seccomp 与 AppArmor 文件，按上文设置 PMEV_SOURCE。部署只用 `--no-build`，不要在验收后再重新构建同名镜像。
