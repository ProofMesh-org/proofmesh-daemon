# 独立预发 Nginx 网关

仅供 proofmesh-staging-01 的管理员使用。与业务 Compose、PMEV 分项目。宿主机网络让 Nginx 能访问现有回环上游，镜像按 digest 固定。禁止把站点树、回退目录、证书或环境文件提交到 Git。

## 安装前

在仓库根执行 gateway/check。需要 Linux、Docker Compose v2、Bash、GNU coreutils、patch、jq、curl、nft、systemd 和已有 Certbot webroot。核对专用 Docker 网桥为 172.30.87.1/29、relay 为 .2，且本机两个 nginx 服务可正常启动。只允许已有受控预发入口。操作期间暂停并发发布并持有 /opt/proofmesh-staging/.lock。

以下仅用于首次安装。在已迁移主机上改用新建的临时目录运行 prepare，再逐文件 cmp，禁止覆盖运行树。DOMAIN 为证书对应的预发域名，BRIDGE 为实际 br- 加十二位十六进制 ID。以 root 设置 umask 077。

```bash
set -eu
umask 077
test "$(hostname)" = proofmesh-staging-01
gateway/prepare "$DOMAIN" "$BRIDGE" /opt/proofmesh-edge
cmp pmev/old-l1.nginx.conf /etc/nginx/pmev/old-l1.nginx.conf
cd /opt/proofmesh-edge
cmp private.conf /etc/nginx/pmev/private.conf
cmp filter.nft /etc/nginx/pmev/filter.nft
cmp pmev-private-l1.service /etc/systemd/system/pmev-private-l1.service
mkdir rollback
cp -a /etc/systemd/system/pmev-private-l1.service /opt/proofmesh-staging/receive.py /etc/letsencrypt/renewal-hooks/deploy/proofmesh rollback/
mv rollback/proofmesh rollback/renew
sha256sum rollback/* > rollback.sha256
patch --fuzz=0 -s -o receive.next rollback/receive.py receiver.patch
docker pull "$(docker compose config --images public)"
./render
```

render 固定使用 /opt/proofmesh-edge，**只在首次空目录运行**。事先审核 /etc/nginx 下所有输入，特别是 conf.d/*.conf，确认只含本站规则。要求站点 default、proofmesh-web、pm-relay、render 列出的五个 snippet 和 Compose 中所有挂载源已存在。证书及密钥单独只读挂载。检查 trial 的所有 listen 只绑定回环，任何新增监听都先停止迁移。

```bash
trial() { EDGE_CONFIG=trial EDGE_PORT=18443 docker compose -p edge-check --profile l1 "$@"; }
trial run --rm --no-deps public -t
trial run --rm --no-deps private -t
trial up -d --wait public private
./routes > baseline
./routes 18443 > candidate
diff -u baseline candidate
trial down
```

发现差异先停止试运行项目并排查。对照既有异常，状态相同不证明每条业务成功。确认 80/webroot 和私有 TLS，再分步切换，每步失败立即回退。

1. systemctl disable --now nginx 后执行 docker compose up -d --wait public。核对 ./routes 与 baseline 和 HTTP challenge。
2. 停止 pmev-private-l1，安装 private-override.conf 到 /etc/systemd/system/pmev-private-l1.service.d/edge.conf，daemon-reload 后 enable --now pmev-private-l1。核对 nft 表、桥地址及 relay TLS。公共入口由 Docker unless-stopped 拉起，私有入口由原 unit 等待 Docker、检查网桥并加载过滤规则。不要直接启动 live private 或对现役项目执行 down。网桥重建后重审过滤和启动条件。
3. install -m 700 renew /etc/letsencrypt/renewal-hooks/deploy/proofmesh 后运行 certbot renew --cert-name "$DOMAIN" --dry-run --run-deploy-hooks。确认原接收端未变化、补丁只增加 ci-check，按原属主和模式原子替换 /opt/proofmesh-staging/receive.py 为 receive.next。切勿将站点写权限授予 CI。

## CI 和回退

现有 dispatch 的 host/web/verifier/adapter 强制命令保留。receiver.patch 在 Compose 等待成功后、发布记录提交前执行 ci-check，失败走原接收端镜像回退。Host/Web 校验 TLS 和提交号，Verifier 检查匿名 claim 401，Adapter 仅验证入口可达，保留原直连检查。更新 receiver 时重新检查补丁上下文和异常回退。仓库 CI 只检查模板。自动发布业务时执行网关检查，**不会自动安装网关**。全新主机仍需站点配置、原接收端、证书、系统服务、签名下载文件及回环上游。

回退前持有同一锁，确认续期钩子、原接收端补丁及 drop-in 未发生后续修改。检查 sha256sum -c rollback.sha256 和宿主 nginx -t，运行 ./rollback.sh，再核对 systemctl is-active nginx pmev-private-l1、./routes 和 relay TLS。若中断在安装 drop-in 之前且私有服务已停止，另行 systemctl start pmev-private-l1。保留业务卷和所有原始文件。
