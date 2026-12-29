# 升级已有站点的 Host 路由白名单

重建前，检查部署用的 `.env` 和启动 Compose 的 Shell 环境。旧键 `PROOFMESH_RUST_ROUTES` 已退役，当前 Compose 不再向 Host 传递它。

| 旧键 | PROOFMESH_CAPABILITIES | Compose 传给 Host 的能力 |
| --- | --- | --- |
| `health` | 未设置或空字符串 | `core` |
| `health,admin-control` | 未设置或空字符串 | `core` |
| `health,admin-control` | `health` | `health` |

这会影响原有访问范围。只开放健康探针的站点会额外开放包括 `runtime`、`metrics`、`mcp` 在内的核心路由。原先显式启用的管理路由也可能失效。

1. 按需把旧白名单迁移到 `PROOFMESH_CAPABILITIES`，保留探针所需的 `health`。只需健康探针时显式设置 `PROOFMESH_CAPABILITIES=health`。删除旧键，并检查 Shell 中有无覆盖值。
2. 使用与部署相同的 Compose 参数核对渲染结果。以下命令只输出能力值，避免把含数据库口令的完整配置写入日志。

   ```sh
   docker compose config --format json | jq -er '.services.host.environment.PROOFMESH_CAPABILITIES'
   ```

3. 确认输出符合预期后再按站点的数据库部署方式重建 Host。
