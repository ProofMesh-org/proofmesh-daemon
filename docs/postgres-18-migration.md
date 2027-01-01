# 数据库版本与旧卷迁移

新安装默认使用 PostgreSQL 18。官方 PG18 镜像的数据目录是 `/var/lib/postgresql/18/docker`，Compose 将卷挂载到 `/var/lib/postgresql`。启动检查会拒绝 PG16 旧目录和无法识别的非空卷。拒绝时不要删除卷、改 `PGDATA` 或换主版本标签重试。

`POSTGRES_VERSION` 已不再用于选择主版本。PG16 数据卷可继续用兼容栈运行，或按下文迁移到新建的 PG18 卷。兼容栈需要 Docker Compose **2.24.4 或更高版本**（使用 `!override`），默认卷名是项目名加 `_db`。两个配置共用 `PROOFMESH_DB_VOLUME`。保留原项目名和 `.env`。如曾自定义卷名，先把 `PROOFMESH_DB_VOLUME` 设为原卷名。用 jq 和 Docker 核实选中的卷已存在，避免卷名拼写错误导致新建空库。每条 PG16 命令都带两个 Compose 文件。

```sh
set -eu
volume="$(docker compose -f compose.yml -f compose.pg16.yml config --format json | jq -er '.volumes.db.name')"
docker volume inspect --format '{{.Name}}' "$volume"
docker compose -f compose.yml -f compose.pg16.yml up -d --wait
docker compose -f compose.yml -f compose.pg16.yml exec -T host pm-host --check-migrations
```

删除旧 `.env` 中的 `POSTGRES_VERSION=16`。不要运行 `docker compose down -v`。

## 手动迁移到 PG18

以下步骤适用于本地 PostgreSQL 16。先让站点进入维护状态，再按顺序执行。备份创建在仓库外的权限受限临时目录中，含 Host 管理令牌的 state 归档同样须保密。执行前请确认备份目录空间充足，并将验证过的备份另存到受保护的持久存储。迁移使用新 PG18 卷，旧 PG16 卷保留不动。

1. 先停掉 Host 和 Web，之后再读取基线和备份。确认 SQL 报告 PG16，并记录迁移账本、任务数量及任务样例。此处同时记录 PG16 容器实际使用的卷名：

```sh
set -eu
dc16() { docker compose -f compose.yml -f compose.pg16.yml "$@"; }
DB_CID="$(dc16 ps -q db)"
HOST_CID="$(dc16 ps -q host)"
test -n "$DB_CID"
test -n "$HOST_CID"
DB_VOLUME="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$DB_CID")"
test -n "$DB_VOLUME"
dc16 stop web host
dc16 exec -T db sh -ec '
  version=$(psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version")
  case "$version" in 16.*) printf "PostgreSQL %s\\n" "$version" ;; *) echo "预期 PG16，实际为 $version" >&2; exit 1 ;; esac
  psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT count(*) AS migration_rows, max(version) AS latest_migration FROM schema_migrations; SELECT count(*) AS tasks FROM tasks; SELECT task_id, module_name FROM tasks ORDER BY task_id LIMIT 20;"
'
BACKUP_DIR="$(mktemp -d /tmp/proofmesh-pg18.XXXXXX)"
chmod 700 "$BACKUP_DIR"
printf '%s\n' "$DB_VOLUME" > "$BACKUP_DIR/pg16-volume.txt"
umask 077
dc16 exec -T db sh -ec 'exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$BACKUP_DIR/database.dump"
dc16 exec -T db pg_restore --list < "$BACKUP_DIR/database.dump" >/dev/null
docker cp "$HOST_CID:/state/." - > "$BACKUP_DIR/state.tar"
tar -tf "$BACKUP_DIR/state.tar" >/dev/null
chmod 600 "$BACKUP_DIR"/*
printf '备份目录：%s\n' "$BACKUP_DIR"
```

2. 保持同一 Bash 会话以复用 `BACKUP_DIR`。若换了终端，将上一步打印的路径赋给它。选择一个从未创建过的 PG18 目标卷名，并确认它不同于旧卷。将该名称写入原 `.env` 的 `PROOFMESH_DB_VOLUME`，保持项目名、数据库用户/库名和 `state` 设置不变。先只启动 PG18 数据库，并确认 SQL 主版本、PGDATA 和真实挂载：

```sh
set -eu
DB_VOLUME="$(cat "$BACKUP_DIR/pg16-volume.txt")"
PG18_VOLUME=proofmesh_db_pg18
test "$PG18_VOLUME" != "$DB_VOLUME"
if docker volume inspect "$PG18_VOLUME" >/dev/null 2>&1; then
  echo "目标卷已存在，换一个新名字：$PG18_VOLUME" >&2
  exit 1
fi
# 将 PROOFMESH_DB_VOLUME=proofmesh_db_pg18 写入 .env，再继续。
unset PROOFMESH_DB_VOLUME
test "$(docker compose config --format json | jq -er '.volumes.db.name')" = "$PG18_VOLUME"
docker compose up -d --wait db
PG18_CID="$(docker compose ps -q db)"
test -n "$PG18_CID"
ACTUAL_VOLUME="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Name}}{{end}}{{end}}' "$PG18_CID")"
test "$ACTUAL_VOLUME" = "$PG18_VOLUME"
docker compose exec -T db sh -ec '
  version=$(psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version")
  case "$version" in 18.*) printf "PostgreSQL %s\\n" "$version" ;; *) echo "预期 PG18，实际为 $version" >&2; exit 1 ;; esac
  psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW data_directory"
'
```

3. 只向这个刚初始化的空 PG18 数据库还原，再由 Host 执行 schema 迁移。`pg_dump` 不包含集群级角色或表空间。此命令以目标 `POSTGRES_USER` 恢复对象，不保留源对象所有者和 ACL。若应用依赖自定义角色或授权，先在 PG18 建立兼容角色并按本地策略重设权限。扩展须安装 PG18 兼容版本。遇到不兼容时停止，不要复制 PGDATA。

```sh
set -eu
docker compose exec -T db sh -ec \
  'exec pg_restore --exit-on-error --single-transaction --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < "$BACKUP_DIR/database.dump"
docker compose up -d --wait host web
docker compose exec -T host pm-host --check-migrations
docker compose exec -T db sh -ec \
  'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_version; SELECT count(*) AS migration_rows, max(version) AS latest_migration FROM schema_migrations; SELECT count(*) AS tasks FROM tasks; SELECT task_id, module_name FROM tasks ORDER BY task_id LIMIT 20;"'
```

SQL 应报告 PG18，`pm-host --check-migrations` 应成功，任务数量和样例应与停写前一致。新 Host 可能会在 `schema_migrations` 追加记录，确认其最新版本和校验结果即可。保留两份数据库卷和备份，完成应用验收后再恢复流量。

## 回退到 PG16

PG18 开始接收写入后，切回迁移前的 PG16 卷会丢失这些新写入。从旧备份还原也会丢失备份之后的更改。先停写并安排核对、补录。将 `.env` 中的 `PROOFMESH_DB_VOLUME` 恢复为 `pg16-volume.txt` 记录的原卷名，再用 PG16 兼容配置 启动：

```sh
set -eu
docker compose stop web host
printf '将 PROOFMESH_DB_VOLUME 设回：%s\n' "$(cat "$BACKUP_DIR/pg16-volume.txt")"
# 将上行打印的原卷名写回 .env。
unset PROOFMESH_DB_VOLUME
test "$(docker compose config --format json | jq -er '.volumes.db.name')" = "$(cat "$BACKUP_DIR/pg16-volume.txt")"
docker volume inspect --format '{{.Name}}' "$(cat "$BACKUP_DIR/pg16-volume.txt")"
docker compose -f compose.yml -f compose.pg16.yml up -d --wait
docker compose -f compose.yml -f compose.pg16.yml exec -T host pm-host --check-migrations
```

如原 PG16 卷已损坏或被改动，只把已验证的 PG16 备份恢复到单独的 PG16 卷。不要让 PG16 镜像打开 PG18 的 `/18/docker` 目录。若同时回退 Host，也恢复与旧 schema 匹配的 Host/Web 镜像和配置。不要删除任何数据库卷。

## 外接数据库

使用 `PROOFMESH_DATABASE_URL` 的部署保持外接数据库不变，只启动 Host 和 Web。本地 `db` 服务会被跳过，Host 仍会对外部库执行 schema 迁移：

```sh
docker compose config -q && docker compose up -d --wait --no-deps host web
```
