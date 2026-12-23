# 售后工单 Agent Harness

基于 FastAPI、SQLAlchemy、SQLite 和 DeepSeek 的受控售后退款工单项目。

## 启动

```powershell
cd D:\Agent_project\after-sales-agent-harness
.\.venv\Scripts\python.exe -m uvicorn app:app --reload
```

产品页面：

- 登录页：`http://127.0.0.1:8000/login`
- 用户退款申请页：`http://127.0.0.1:8000/`
- 客服审批台：`http://127.0.0.1:8000/admin`
- 开发者接口文档：`http://127.0.0.1:8000/docs`

## 演示账号

- 普通用户：`user1 / user123`
- 客服：`manager / manager123`
- 管理员：`admin / admin123`

登录后使用 JWT Bearer Token 访问接口。普通用户只能查看自己的订单和工单，客服/管理员才能执行批准或驳回；审批人姓名从登录身份自动获取。

## 模型配置

默认 `MODEL_PROVIDER=fake`，使用离线规则模型，不访问网络。

接入 DeepSeek：

1. 复制 `.env.example` 为 `.env`。
2. 将 `DEEPSEEK_API_KEY` 替换成自己的 API Key。
3. 确认：

```text
MODEL_PROVIDER=deepseek
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
```

4. 重启 Uvicorn。

`.env` 已加入 `.gitignore`，不要把 API Key 提交到 GitHub。

DeepSeek 返回的是结构化退款建议；金额阈值、政策编号校验、人工审批、幂等和退款执行仍由后端 Harness 控制。模型超时、限流、非法 JSON 或政策依据无效时会自动转入人工复核。

## 工具调用

DeepSeek 可调用三个只读工具：

- `get_order`：查询当前工单关联订单
- `search_refund_policy`：检索退款政策
- `check_refund_eligibility`：检查退款资格和是否需要人工审批

`execute_refund` 不会暴露给模型，只由后端 Harness 在规则校验或人工审批通过后执行。所有工具调用都会写入工单审计记录。

## Skill 能力

项目提供两个注册 Skill：

- `refund_application`（写操作）：退款申请办理，允许 `get_order`、`search_refund_policy`、`check_refund_eligibility` 三个工具，可执行自动退款或转人工审批/复核。
- `policy_consultation`（只读）：退款政策咨询，只允许 `search_refund_policy`，返回政策原文依据，不创建工单、不修改订单、不退款。

接口：

```text
GET  /api/skills
POST /api/skills/policy-consultation
```

每张工单记录命中 Skill 的 `skill_id` 和 `skill_version`，客服端审计中可查看 Skill 命中记录。

## LangGraph 工作流

`workflow.py` 使用 LangGraph `StateGraph` 编排完整售后流程：

```text
prepare
  -> agent（DeepSeek + 工具调用）
  -> auto_refund / rejected / manual_review
  -> mark_pending -> await_approval（interrupt）
  -> apply_approval（恢复后批准或驳回）
```

- 大额工单在 `await_approval` 节点中断，工单状态保存为 `PENDING_APPROVAL`。
- 已使用、已过期、信息不足或模型异常工单在 `await_manual_review` 节点中断，状态保存为 `MANUAL_REVIEW`。
- 检查点默认保存到 `langgraph_checkpoints.db`，可通过 `LANGGRAPH_CHECKPOINT_DB` 修改。
- 批准或驳回接口通过 `Command(resume=...)` 从检查点恢复。
- 客服通过 `POST /api/tickets/{ticket_id}/manual-resolve` 对人工复核工单执行“复核通过并退款”或“复核拒绝”。
- 同一订单只要有一张工单处理为终态，其余未处理的重复工单会自动变为 `AUTO_CLOSED`，不能再重复审批或复核。
- 服务启动时会自动清理历史上已有终态工单的订单重复工单。
- 服务重启后，重新打开同一个检查点文件即可继续处理待审批工单。
- SQLite 业务库保存订单、工单、退款、审批和审计；LangGraph 检查点只保存流程状态。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

自动化测试固定使用 `FakeModelClient` 和临时 SQLite，不会消耗 DeepSeek Token。
