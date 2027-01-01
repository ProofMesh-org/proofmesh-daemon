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

见 [PMEV Docker](../.github/workflows/pmev.yml)。仅在一次性 Linux runner 上运行。上游测试工具生成签名 Init 库，真实内核挂接后向影子入口提交一条固定请求。旧 PMV 是只签失败结果的 HTTP 夹具，候选必须实际收单。站方 Worker 单独执行离线 benchmark。无外部任务、正式签发、真实 Host 回调或公网包下载验收。
