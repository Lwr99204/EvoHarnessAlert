# EvoHarnessAlert 开发交接文档

> 最后更新：2026-12-02
> 基线：pytest 418 passed / 3 skipped | harness 8/8 套件 PASS
> 分支：`main` = 原 `origin/master`(11f57fd) + 鉴权移植 + XSS 修复 + chromadb 兼容 + 主链路接线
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
.venv\Scripts\python.exe -m pytest -q          # 期望 418 passed, 3 skipped
.venv\Scripts\python.exe -m app.harness.runner  # 期望 8/8 PASS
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
- 主链路研判默认走自主 Agent 协作（`AGENT_RUNTIME_MODE=autonomous`）：RAG 证据只来自真实检索，
  轨迹里出现的知识条目必须是 `KnowledgeService.retrieve()` 实际召回的结果；`rules` 模式仅用于排障基线
- 安全门控必须作用于模型**生成的内容**，不能只审模板文案；被拦下的内容不得写进值班摘要
- Redis 不可用时记忆层必须熔断降级（connect_timeout 0.5s + 30s 熔断窗口），不允许把接入耗时拖到秒级
- 结构变更不引 Alembic：新列写进 `app/core/schema_migrations.py:MODIFICATIONS`，只追加不改历史；启动时对老库补列，重复执行无副作用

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
| 4 | 多租户 tenant_id 隔离 | ✅ 完成 | 账号绑定租户 + 查询按身份收敛 + 越权 403/404（见阶段 5 第 4 项） |

### 阶段 5：把「声称的能力」接到主链路上（2026-12-02 评审发现）

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | 自主 Agent 接线（Context/Response/Safety 跑在 webhook 链路上） | ✅ 完成 | `AlertIngestService._collaborate()` + `run_autonomous_turn()` + `test_autonomous_wiring.py` |
| 2 | RAG 真实进入证据链（不再由 `KnowledgeAgent 完成` 假装） | ✅ 完成 | `alerting.py` 证据合并 + `handling_steps()` 按真实召回标记 |
| 3 | 安全门控作用于模型生成内容 | ✅ 完成 | `coordinator.review_agent_output()` 抽为纯函数，两条链路共用 |
| 4 | 租户真隔离（身份绑定租户 + 越权拒绝） | ✅ 完成 | `UserAccount.tenant_id` + `app/core/tenancy.py`；默认只看本租户，管理员显式 `?tenant_id=<租户>`/`*` 跨租户；读接口登录即可、写接口仍限管理员且跨租户按 404；历史 `viewer` 管理员角色由数据修复收回 |
| 5 | `tenant_id` 迁移（老库升级补列） | ✅ 完成 | `app/core/schema_migrations.py` 幂等 DDL，启动时补列 + 补索引；用旧数据卷实测通过 |
| 6 | Checkpoint 断点续跑（README §21） | ✅ 完成 | `runtime_checkpoints` + `snapshot.py` + `checkpoint.py`；每轮落盘、崩溃自动重试续跑、`DONE/FAILED` 不重放；新增 `GET/DELETE /api/admin/checkpoints`、`POST /api/admin/alerts/{id}/reassess` |
| 7 | 对话链路 RAG（`EventDrivenAgentRuntimeService`） | ✅ 完成 | 仅 ALERT+MEDIUM/HIGH 触发；召回进 system 证据/ContextAgent 产物/轨迹/SSE；异常降级不阻断 |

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

### 2026-12-02：可验收化（CI / 指标鉴权 / 备份 / 验收清单）

CI 从 `unittest discover`（收集 0 例）改为 `pytest -q`；`/metrics` 新增 `METRICS_TOKEN` 校验（配置后要求 `X-Metrics-Token` 或 Bearer，未配置时启动告警）；新增 `deploy/env.sample`、`scripts/backup_mysql.sh`（容器内 gzip，Windows 无需 gzip）、`scripts/restore_mysql.sh`（恢复到临时库做演练）、`docs/acceptance.md`（30 分钟验收清单）。

### 2026-12-02：真模型接入（阿里云百炼兼容网关）

提交 `9418948`、`fe328b7`。接 qwen3.8-max 时暴露并修掉 4 个 bug：

1. `accepted_artifact` 为 `safety_review` 时没有 `messages`，提示词静默回落模板 → 回落 `response_proposal`；
2. SafetyAgent 拿“提示方案”当最终答案要求止血建议，导致 27 轮空转后误标降级 → 提示方案跳过该检查；
3. `rounds` 记的是事件条数 → 改记真实轮次；
4. 模型调用超时硬编码 60 秒，推理型模型必然超时 → 新增 `AI_TIMEOUT_SECONDS`（默认 180）。

默认值同时调整：`ai_max_tokens=1024`、`ai_timeout_seconds=180`、compose 兜底模型 `deepseek-v4-flash-0731`（全链路 6.4s）；
`AI_PROVIDER=mock` 时启动日志与 `GET /api/agent/status.warning` 显式告警，避免误以为已接真模型。

### 2026-12-02：分支合流（以 master 为基线 + 移植 main 的鉴权修复）

`main` 与 `origin/master` 无共同祖先（家里重开仓库导致），最终取 master 为基线，
旧历史保留在分支 `archive/main-pre-merge`(11e6771)。

| Commit | 改动 |
|--------|------|
| `5573575` | 接入鉴权统一为 fail closed：`app/core/ingest_auth.py`（token/hmac，密钥缺失 503）、删掉 `security.py` 的 fail-open 实现、`tests/conftest.py` 默认关闭鉴权、`test_security.py` 三条契约改写 |
| `d50521b` | `app/static/admin.js` 全量 HTML 转义（存储型 XSS），投递改走 `/api/admin/alerts/ingest` |
| `21af767` | `test_vector_store.py` 加 `requires_chroma` 跳过、`requirements.txt` 放宽 chromadb 版本（Windows/py3.12 无 0.5.23 依赖 wheel） |
| `3e4732c` | 主链路接入自主 Agent 协作，RAG 证据与安全门控生效（见阶段 5） |
| `af46450` | 老库启动自动补 `tenant_id` 列（幂等 DDL，不引 Alembic） |
| `95a4f81` | 租户真隔离：账号绑定租户，读按身份收敛、写越权 403/404 |
| `2c7f856` | README 补多租户与权限说明 |
| `c28dc74` | checkpoint 断点续跑 + 崩溃自动重试 + 管理端重研判入口 |
| `d89b84f` | 对话链路 RAG 接线（`chat_rag_enabled` 开关，6 个用例） |
| `9418948` | 真模型接入可用性：`AI_TIMEOUT_SECONDS` 可配、提示词回落到候选方案、SafetyAgent 不再审"提示方案"、`rounds` 改真实轮次 |
| `7150067` | 模型选型实测表，默认切 `deepseek-v4-flash-0731`；mock 模式启动告警 |
| `c94d777` | 可验收化：CI 真跑 pytest、`/metrics` 抓取令牌、`deploy/env.sample`、备份/恢复脚本、`docs/acceptance.md` |
| 本条 | 控制台协作轨迹可视化 + 真流式对话：SSE 真增量、状态事件、空流兜底、任务详情「协作记录」结构化 |

### 2026-12-02：主链路接线的实现要点

- `_collaborate()` 失败一律降级为规则研判并写入 `collaboration.error`，绝不阻断告警落库；
- 协作 prompt 先过 `PrivacySanitizer`，否则手机号/密钥会随 prompt 外发；
- `agent_runtime_mode=rules` 可整段关闭协作，用于对照排查；
- Redis 熔断把单次研判从 22s 降到 0.6s（首次）/0.004s（熔断后），全套测试从 371s 降到 11s。

### 2026-12-02（当天下班前）：控制台可视化 + 真流式对话

- `app/services/ai.py` 新增 `_openai_stream_chat()`：直连 `/chat/completions` 的 `stream=true`，只透出 `delta.content`（丢弃 `reasoning_content`），流式失败自动回退非流式；
- `app/services/chat.py`：先发 `status` 事件（多 Agent 研判需 10~20s），研判用 `asyncio.to_thread` 跑、不阻塞事件循环；一个 token 都没吐时先非流式补一次、再退回规则候选，前端永不空白；
- 推理型模型把预算全花在思考上会导致正文为空，`_chat_completion` 预算阶梯改为 3 档（base → 2× → 3×，上限 6144），默认 `AI_MAX_TOKENS` 提升到 4096；
- 控制台新增「AI 对话」视图（SSE 流式气泡 + 意图/级别/知识来源 chips），告警详情「协作记录」tab 改为结构化渲染（轮次/任务/产物/安全审查/知识块/模型输出/原始 JSON）；
- 新增 `tests/test_chat_stream_fallback.py`（2 例：空流补全、补全失败回落规则候选）。

**已知遗留**（回家继续从这里开始）：

1. 首 token 仍要 20~35s —— 时间花在流式开始前的多 Agent 研判上，`status` 事件只是缓解感知；想更快可让对话链路跳过协作（`agent_runtime_mode=rules` 仅用于对照）或把研判与流式改成并行（先流式规则稿，再用模型改写）。
2. `scripts/check_frontend.py` 尚未在本轮改动后复跑（需先 `python -m http.server 8091 -d app/static`）。
3. 浏览器端 `target/verify_console.py`（Playwright）已能验证协作 tab；流式采样偶发把「整段渲染」当首 token，测量口径待收敛。
4. 昨天的 `c94d777` 与本条需一起推送（本机代理 7890 关闭时要走直连或恢复代理）。

## 简历写法参考

每完成一个阶段后更新此节。

### 阶段 1 完成后（预期）

- 将用户口令存储从裸 SHA-256 升级为 PBKDF2-HMAC-SHA256 加盐哈希，消除彩虹表攻击风险，零外部依赖
- 实现 RBAC 权限最小化，viewer 种子账号剥离管理员角色，管理接口增加 ROLE_ADMIN 门控
- 为 Webhook/Prometheus 接入层增加 token / HMAC 签名鉴权（`X-Alert-Token` 或 `Authorization: Bearer`，HMAC 模式带时间戳窗口防重放），密钥未配置时 fail closed（503），防止未授权告警注入
