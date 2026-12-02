# 验收清单（30 分钟走完）

> 目标：别人拿到这个仓库，不看我解释也能确认「它真的能跑、能防、能恢复」。
> 每条都写清命令和期望结果；失败就停在这一步。

前置：Windows 用 Git Bash / MSYS，或 Linux/macOS 原生 bash。所有命令在仓库根目录执行。

## 0. 准备

```bash
cp deploy/env.sample .env         # 然后编辑 .env：至少填 INGEST_SHARED_SECRET
docker compose up -d --build      # 首次构建 3-5 分钟
docker compose ps                 # 期望 app/mysql/redis 三行 State=Up，mysql/redis 带 (healthy)
```

把密钥记到变量里，后续命令都用它：

```bash
export INGEST_SHARED_SECRET="$(grep '^INGEST_SHARED_SECRET=' .env | cut -d= -f2-)"
export BASE=http://127.0.0.1:8080
```

## 1. 静态质量

```bash
python -m pytest -q                          # 期望 415 passed 左右，0 failed
python -m app.harness.runner                 # 期望 8 个套件全 PASS
python -m compileall app tests -q            # 期望无输出
```

## 2. 进程与健康

```bash
curl -s $BASE/actuator/health                # {"status":"UP","service":"EvoHarnessAlert"}
curl -s -o /dev/null -w '%{http_code}\n' $BASE/   # 200（控制台首页）
```

## 3. 接入鉴权（fail closed）

```bash
# 不带 token：401
curl -s -o /dev/null -w '%{http_code}\n' -X POST $BASE/api/alerts/webhook \
  -H 'Content-Type: application/json' -d '{"title":"x","description":"y","severity":"P3"}'

# 带错 token：401；带对 token：200
curl -s -o /dev/null -w '%{http_code}\n' -X POST $BASE/api/alerts/webhook \
  -H 'Content-Type: application/json' -H 'X-Alert-Token: wrong' \
  -d '{"title":"x","description":"y","severity":"P3"}'
```

期望：第一次 `401`；第二次 `401`。

若把 `.env` 里 `INGEST_SHARED_SECRET=` 留空重启，则期望是 `503`（不是放行）。

## 4. 告警全链路

```bash
curl -s -X POST $BASE/api/alerts/webhook \
  -H 'Content-Type: application/json' -H "X-Alert-Token: $INGEST_SHARED_SECRET" \
  -d '{"title":"支付服务 P1：连接池耗尽","description":"payment-api p99 4.1s，连接池 100/100 占满，偶发 504。","severity":"P1","alertType":"performance","source":"prometheus"}'
```

期望返回 `alertId` / `incidentId` / `queuedJobs`（含 `LEDGER_WRITE`、`INCIDENT_UPSERT`）。

```bash
curl -s -u admin:admin123 "$BASE/api/admin/agent-traces" | head -c 400
curl -s -u admin:admin123 "$BASE/api/admin/checkpoints"
```

期望：轨迹里能看到 `ContextAgent`/`ResponseAgent`/`SafetyAgent` 的步骤、证据条数、`collaboration.rounds`；
checkpoints 里对应 `alert:<id>` 的记录状态为 `DONE`（真模型模式下 `modelStatus=SUCCESS`，mock 模式下为模板文案）。

## 5. 多租户隔离

```bash
# viewer 只能看 default 租户
curl -s -o /dev/null -w '%{http_code}\n' -u viewer:viewer123 "$BASE/api/admin/alerts?tenant_id=other"
# 期望 403
curl -s -o /dev/null -w '%{http_code}\n' -u admin:admin123 "$BASE/api/admin/alerts?tenant_id=*"
# 期望 200
```

## 6. 指标端点

```bash
curl -s $BASE/metrics | head -5          # 未配 METRICS_TOKEN 时 200
# 配了 METRICS_TOKEN 后：
curl -s -o /dev/null -w '%{http_code}\n' $BASE/metrics                                    # 401
curl -s -o /dev/null -w '%{http_code}\n' -H "X-Metrics-Token: $METRICS_TOKEN" $BASE/metrics # 200
```

## 7. 备份与恢复演练

```bash
bash scripts/backup_mysql.sh 3            # 生成 backups/evoharness_alert-*.sql.gz
bash scripts/restore_mysql.sh            # 恢复到 evoharness_alert_restore 并打印三张表行数
```

期望：备份非空（几十 KB 起）；恢复后 `alert_events`/`incidents`/`agent_run_traces` 行数与现网一致。
演练完清理：

```bash
docker compose exec -T mysql mysql -uroot -proot \
  -e "DROP DATABASE IF EXISTS evoharness_alert_restore;"
```

## 8. 收尾

```bash
docker compose logs --tail=30 app | grep -i "mock\|error"   # 确认没有意外报错；mock 模式会有显式提醒
docker compose down        # 数据在 named volume 里，不会丢
```

## 失败时怎么定位

| 现象 | 先看 |
| --- | --- |
| webhook 503 | `.env` 里 `INGEST_SHARED_SECRET` 是否为空、`INGEST_AUTH_MODE` 是否被改成 none |
| 研判走了模板文案 | `docker compose logs app \| grep mock`；或 `GET /api/agent/status` 的 `warning` 字段 |
| 轨迹里 modelStatus=FALLBACK | 网关不可达/模型名错/`AI_TIMEOUT_SECONDS` 太小，看轨迹 `error` 字段 |
| 老库升级报列不存在 | `schema_migrations` 会在启动时补列，看启动日志 `对已存在的库执行了 N 条结构补丁` |
