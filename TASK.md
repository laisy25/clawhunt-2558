# ClawHunt #2558

**任务标题**：【S5-SAI-014】会员空间平台 · 线索初判接口、新线索自动触发与业务员确认

交付要求以平台任务描述与验收标准为准；运行与测试方法见 README.md。

## 验收标准

1. 模拟 lead.created 事件后 1 分钟内生成 lead_assess 任务（集成测试，使用 FakeLLM）
2. 修改维度 level 但不填原因返回 422；填写后新版本 source=human_edit，分数按新等级重算
3. 当日自动触发次数达到上限后，新事件不再入队，并记录 limit_reached 日志
4. 确认后 CRM 桩收到 ai_grade、ai_score 两个字段的更新

## 本单范围

- POST /api/sai/leads/{lead_id}/assess 手动触发
- 订阅 CRM 事件 lead.created / lead.enriched.accepted（事件桩）
- 程序算分进 L1 复核队列（线索负责人；未分配为招商主管）
- GET /api/sai/leads/{lead_id}/assessment
- POST /api/sai/leads/{lead_id}/assessment/{task_id}/confirm（改等级必须填原因 ≤100 字，重算并生成 human_edit 版本）
- 确认后回写 CRM 字段 ai_grade、ai_score，记 sai_writeback_log（本仓 writeback_logs）
- SAI_ASSESS_DAILY_LIMIT 控制每 org 每日自动触发上限（默认 300），超出只允许手动触发
