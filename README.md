# SAI 线索初判服务（ClawHunt #2558）

会员空间平台 · Stage v AI 辅助工具 · 招商 AI 模块。实现线索初判的**手动触发、CRM 事件自动触发、
评分卡算分、L1 复核队列、业务员改等级确认与 CRM 回写**。

- 技术栈：Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16（测试可用 SQLite）
- 依赖的其它工单一律用桩：S2-CRM（事件 + 回写）、S2-IAM（角色/数据范围）、S5-GW（模型网关）
- 只用虚构测试数据，不出现客户名称，不引入任何向境外发送数据的第三方 SDK

## 1. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/sai/leads/{lead_id}/assess` | 手动触发初判（不受每日自动上限约束） |
| POST | `/api/sai/events/crm` | CRM 事件订阅入口：`lead.created`、`lead.enriched.accepted` |
| GET | `/api/sai/leads/{lead_id}/assessment` | AI 维度等级与证据、程序分数与分档、评分卡版本、复核状态、配额状态、版本历史 |
| POST | `/api/sai/leads/{lead_id}/assessment/{task_id}/confirm` | 业务员确认：可改任一维度 level（必须填原因，≤100 字），生成 `source=human_edit` 新版本并回写 CRM |
| POST | `/api/sai/tasks/{task_id}/run` | 失败任务重跑（成功任务幂等返回） |
| GET | `/api/sai/scorecard` | 当前评分卡（维度/权重/等级点位/分档） |
| GET | `/healthz` | 探活 |

请求头：`X-Org-Id`（租户/数据范围）、`X-Actor`（操作人，落 created_by / reviewed_by）。

## 2. 运行

```bash
python -m pip install -r requirements.txt
# 建表（生产：PostgreSQL 16）
export DATABASE_URL='postgresql+psycopg://user:pass@127.0.0.1:5432/sai'
python -m alembic upgrade head
# 起服务
export SAI_ASSESS_DAILY_LIMIT=300
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

本地无 PG 时可用 `DATABASE_URL=sqlite+pysqlite:///./sai.db`，并设置 `SAI_AUTO_CREATE=1` 让应用自行建表
（仅本地演示，生产以 alembic 为准）。

演示数据：`python -c "from app.seed import ...; ..."` 见第 6 节。

## 3. 测试

```bash
python -m pytest                    # 45 用例，SQLite 文件库，不依赖 Docker/云账号
DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:5432/sai2558' \
  python scripts/pg_live_check.py   # 真 PostgreSQL 16：alembic 建表 + 并发配额 + 幂等 + 回写
```

证据：`evidence/tests.txt`（pytest 全量输出）、`evidence/pg-live.txt`（真库校验输出）。

四条验收对应的具名用例：

| 验收原文 | 用例 |
| --- | --- |
| 模拟 lead.created 事件后 1 分钟内生成 lead_assess 任务（集成测试，使用 FakeLLM） | `tests/test_ac1_event_trigger.py::test_lead_created_event_creates_task_within_one_minute` |
| 修改维度 level 但不填原因返回 422；填写后新版本 source=human_edit，分数按新等级重算 | `tests/test_ac2_human_edit.py::test_confirm_without_reason_returns_422`、`::test_confirm_with_reason_creates_human_edit_version` |
| 当日自动触发次数达到上限后，新事件不再入队，并记录 limit_reached 日志 | `tests/test_ac3_daily_limit.py::test_daily_limit_blocks_new_events_and_logs` |
| 确认后 CRM 桩收到 ai_grade、ai_score 两个字段的更新 | `tests/test_ac4_writeback.py::test_crm_stub_receives_ai_grade_and_ai_score` |

## 4. 事件与写回字段（对接点）

**事件（CRM → SAI）** `POST /api/sai/events/crm`

```json
{
  "event_id": "crm-evt-8f2c...",
  "event_type": "lead.created",
  "org_id": "11111111-1111-4111-8111-111111111111",
  "site_id": "22222222-2222-4222-8222-222222222222",
  "lead_id": "…",
  "occurred_at": "2026-12-04T06:30:00+00:00",
  "lead_snapshot": {"company_name": "…", "industry": "…", "owner_id": null},
  "enrichment": {"provider": "工商信息补全", "accepted": true}
}
```

- `event_id` 由 CRM 生成且全局唯一，SAI 据此幂等（`crm_events.event_id` 唯一）；
- 字段映射版本 **v1**：事件契约字段固定为 `event_id / event_type / org_id / site_id / lead_id /
  occurred_at / lead_snapshot / enrichment`，加字段走 v2 并在 `crm_events.payload` 里保留原文；
- 替换点：把 `app/crm_stub.py::CrmEventPublisher` 换成真实事件总线客户端（订阅 `lead.created`、
  `lead.enriched.accepted` 两个主题），服务层与接口无需改动；
- `lead.created` → 新建线索初判；`lead.enriched.accepted`（企业信息补全被采纳）→ 再跑一次；
- 未分配线索的复核人取招商主管（`SAI_DUTY_MANAGER_ID`），已分配则取线索负责人 `leads.owner_id`；
- 事件桩代码：`app/crm_stub.py::CrmEventPublisher`。

**回写（SAI → CRM）** 只写两个字段：`ai_grade`（A/B/C/D）、`ai_score`（0-100 整数）。
`writeback_logs.request_id = wb:{task_id}:{output_id}` 唯一，重复确认不会写两次；
CRM 不可用时按 `SAI_WRITEBACK_MAX_ATTEMPTS`（默认 3）重试，仍失败则整个确认事务回滚并返回 502，
可原样重试。对接点：`app/crm_stub.py::CrmStub.writeback`（换成真实 HTTP 调用即可）。

**模型网关（S5-GW）**：`app/llm.py::LeadAssessorLlm` 协议（入参线索快照 + 评分卡维度，出参维度等级与证据）。
本单按验收要求交付确定性 `FakeLLM`，接入真实网关时实现同一协议。

## 5. 配置（只从环境变量读取）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | 内存 SQLite | 数据库连接串 |
| `SAI_ASSESS_DAILY_LIMIT` | `300` | 每个 org 每日**自动**触发上限（手动不计数） |
| `SAI_SCORECARD_VERSION` | `SAI-LEAD-V1` | 评分卡版本，写入每条输出 |
| `SAI_DUTY_MANAGER_ID` / `SAI_DUTY_MANAGER_ROLE` | 固定用户 / 招商主管 | 线索未分配时的复核人 |
| `SAI_REVIEW_QUEUE` | `sai_review_l1` | L1 复核队列名 |
| `SAI_LLM_MODE` | `fake` | 模型客户端模式 |
| `SAI_LLM_TIMEOUT_SECONDS` | `8.0` | 模型调用超时 |
| `SAI_WRITEBACK_MAX_ATTEMPTS` | `3` | CRM 回写重试次数 |
| `SAI_AUTO_CREATE` | 未设置 | 置 `1` 时启动建表（仅本地演示） |

## 6. 手工过一遍

```bash
export DATABASE_URL='sqlite+pysqlite:///./sai.db' SAI_AUTO_CREATE=1 SAI_ASSESS_DAILY_LIMIT=3
python -m uvicorn app.main:app --port 8080 &
python - <<'PY'
import json, urllib.request
BASE='http://127.0.0.1:8080'
def call(method, path, body=None):
    req=urllib.request.Request(BASE+path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json','X-Org-Id':'11111111-1111-4111-8111-111111111111','X-Actor':'demo'})
    return json.load(urllib.request.urlopen(req))
print(json.dumps(call('GET','/healthz'), ensure_ascii=False))
PY
```

（线索数据用 `app/seed.py` 的虚构样本：`python -c "from app.db import ..."` 见测试夹具 `tests/conftest.py`。）

## 7. 目录

```
app/            config / db / models / scorecard / llm / crm_stub / iam_stub / service / main；api/routes.py
migrations/     alembic env.py 与版本（0001 建 7 张业务表）
tests/          conftest + 四条验收各具名用例 + 流程/评分卡单元测试
scripts/        pg_live_check.py（真 PostgreSQL 16 实机校验）
evidence/       tests.txt（pytest 输出）、pg-live.txt（实机校验输出）
```

数据表：`leads`、`crm_events`、`assess_tasks`、`assess_outputs`、`writeback_logs`、`ops_logs`、`assess_quota`，
统一含 `id/org_id/site_id/created_at/created_by/updated_at/deleted_at`，金额以「分」存整数。
