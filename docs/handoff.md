# EvoHarnessAlert 开发交接文档

> 最后更新：2026-12-01
> 基线：pytest 224 passed / 3 skipped | harness 7/7 PASS
> Python：3.12（uv venv `.venv/`）| Windows 兼容

## 环境准备

```powershell
cd E:\projects_vs\EvoHarnessAlert-智能运维告警平台
$env:UV_CACHE_DIR = ".uv-cache"
$env:HTTPS_PROXY = "http://127.0.0.1:7890"
uv venv .venv --python 3.12
uv pip install --python .venv\Scripts\python.exe --index-url https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt
uv pip install --python .venv\Scripts\python.exe --index-url https://mirrors.aliyun.com/pypi/simple/ --only-binary :all: chromadb

# pytest 需要本地临时目录（sandbox 下系统 temp 权限受限）
New-Item -ItemType Directory -Path "target\pytest-tmp" -Force | Out-Null
$env:TMPDIR = (Resolve-Path "target\pytest-tmp").Path
$env:TEMP = $env:TMPDIR; $env:TMP = $env:TMPDIR

# 验证基线
.venv\Scripts\python.exe -m compileall app scripts tests -q
.venv\Scripts\python.exe -m pytest -q          # 期望 224 passed, 3 skipped
.venv\Scripts\python.exe -m app.harness.runner  # 期望 7/7 PASS
```

## 关键决策（不得回退）

- 接入鉴权所需环境变量（`.env` 与 `docker-compose.yml` 同步）：
  `INGEST_AUTH_MODE=token|hmac|none`（默认 token）、`INGEST_SHARED_SECRET=<长随机串>`、
  `INGEST_HMAC_WINDOW_SECONDS=300`；旧变量 `WEBHOOK_AUTH_TOKEN` 作为密钥别名继续生效
- webhook/prometheus 保持接入鉴权且 **fail closed**：`INGEST_AUTH_MODE` 默认 `token`，未配置 `INGEST_SHARED_SECRET` 时一律 503，禁止回到「未配置就放行」；人工投递只走 `/api/admin/alerts/ingest`
- 一切改动必须能在 Windows 通过测试：不引入 bash/find/grep 子进程，文件 IO 显式 utf-8，路径断言用 `as_posix()` 或 `.replace("\\", "/")`
- 文档与实现保持一致，不宣称未接线的能力
- 口令存储使用 PBKDF2-HMAC-SHA256 + 随机 salt（标准库，零新依赖）
- viewer 种子账号只赋予 `ROLE_VIEWER`，不再给管理员角色

## 待办路线

### 阶段 1：安全加固与权限最小化

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | 口令加盐（PBKDF2）+ viewer 去管理员角色 | ✅ 完成 | security.py + bootstrap.py + test_security.py |
| 2 | webhook/prometheus 接入鉴权（token / hmac，fail closed） | ✅ 完成 | `app/core/ingest_auth.py` + config.py + routes.py |
| 3 | 人工投递接口 `/api/admin/alerts/ingest` | ✅ 完成 | routes.py，仅 ROLE_ADMIN |
| 4 | 敏感字段脱敏增强（银行卡/API Key/AWS Key） | ✅ 完成 | privacy.py + 5 条新测试 |

### 阶段 2：Agent Runtime 完善

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | ContextAgent 记忆压缩与 Redis 回填 | ✅ 完成 | event_driven_runtime.py + harness.py + test_memory.py |
| 2 | SafetyAgent 高风险动作门控 | ✅ 完成 | coordinator.py + test_coordinator_gates.py |
| 3 | AgentRunTrace 结构化输出 | ✅ 完成 | trace.py + report.py + dtos.py + test_agent_services.py |
| 4 | SSE 流式对话入口 `/api/chat/stream` | ✅ 完成 | chat.py + dtos.py + test_agent_services.py |

### 阶段 3：RAG 与知识库增强

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | Chroma 向量检索真实接入 | ✅ 完成 | vector_store.py + test_vector_store.py（13 tests） |
| 2 | BM25 + 向量混合检索 + rerank | ✅ 完成 | knowledge.py + test_knowledge_retrieval.py（14 tests） |
| 3 | Runbook 自动切片入库 | ✅ 完成 | bootstrap.py + knowledge.py + test_runbook_ingest.py（13 tests） |
| 4 | RAG 评测金标数据集冻结 | ✅ 完成 | rag_eval/runner.py + alert_eval_cases_zh.json + test_rag_eval.py（49 tests） |

### 阶段 4：生产化与可观测

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | Docker Compose 集成验收 | ✅ 完成 | Dockerfile HEALTHCHECK + compose Redis healthcheck + harness 套件（8/8 PASS） |
| 2 | SMTP 通知真实发送 | ✅ 完成 | tools.py + test_queue_notifications.py（3 new SMTP tests，共 17 tests） |
| 3 | Prometheus metrics 端点 | ✅ 完成 | routes.py GET /metrics + test_prometheus_metrics.py（9 tests） |
| 4 | 多租户 tenant_id 隔离 | ✅ 完成 | entities tenant_id + alerting 写入 + report 过滤 + DTO tenantId + test_multi_tenant.py（9 tests） |

## 已完成改动记录

### 2026-12-01：Windows 兼容性修复（基线建立）

| 文件 | 改动 | 原因 |
|------|------|------|
| `tests/test_replay_dataset.py` | `read_text(encoding="utf-8")` | Windows 默认 GBK |
| `scripts/check_frontend.py` | 同上 | 同上 |
| `scripts/local_stack.py` | 同上 | 同上 |
| `tests/test_agent_services.py` | `.replace("\\", "/")` 路径断言 | Windows 反斜杠 |
| `app/sandbox/sandbox.py` | `(proc.stdout or "")[-20000:]` ×2 | subprocess 返回 None |
| `app/harness/runner.py` | Sandbox 套件改 Python 跨平台命令 | 无 bash/grep/sleep |
| `app/harness/runner.py` | Skills 路径断言 `.replace("\\", "/")` | Windows 反斜杠 |

### 2026-12-01：阶段1-1 口令加盐 + viewer 权限最小化

| 文件 | 改动 | 说明 |
|------|------|------|
| `app/core/security.py` | `hash_password()` 改为 PBKDF2-HMAC-SHA256 + 16B 随机 salt | 格式 `{salt_hex}${dk_hex}`，100k 迭代 |
| `app/core/security.py` | `verify_password()` 兼容旧版裸 SHA-256 | `$` 分隔符判断新旧格式 |
| `app/core/bootstrap.py` | viewer 种子账号 `ROLE_ADMIN` → `ROLE_VIEWER` | 权限最小化 |
| `tests/test_security.py` | 新增 5 条测试 | 加盐格式、随机性、验证、向后兼容、RBAC |

**验证结果**：pytest 229 passed / 3 skipped | harness 7/7 PASS
**Commit**: `394eea5` → pushed to `origin/master`

## 简历写法参考

每完成一个阶段后更新此节。

### 阶段 1 完成后（预期）

- 将用户口令存储从裸 SHA-256 升级为 PBKDF2-HMAC-SHA256 加盐哈希，消除彩虹表攻击风险，零外部依赖
- 实现 RBAC 权限最小化，viewer 种子账号剥离管理员角色，管理接口增加 ROLE_ADMIN 门控
- 为 Webhook/Prometheus 接入层增加 token / HMAC 签名鉴权（`X-Alert-Token` 或 `Authorization: Bearer`，HMAC 模式带时间戳窗口防重放），密钥未配置时 fail closed（503），防止未授权告警注入
