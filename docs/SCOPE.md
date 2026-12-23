# 售后工单 Agent Harness

## 项目定位

Java 后端基础 + Python Agent 后端方向的个人实战项目。

接收本地生活团购退款诉求，通过受控工作流查询订单、检索政策、判断并处理退款。

## 核心原则

- LLM 只负责抽取诉求和生成结构化建议。
- 退款资格、金额阈值、幂等和人工审批由后端代码控制。
- 高风险或证据不足的工单必须转人工。
- 相同幂等键重复请求只能产生一笔退款。
- 每次状态变化和工具调用都要记录审计信息。

## 最低范围

只处理本地生活团购退款，不接真实支付系统。

状态机：

RECEIVED -> COLLECTING -> DECIDING -> EXECUTING -> COMPLETED

异常分支：

DECIDING -> PENDING_APPROVAL -> EXECUTING
DECIDING -> REJECTED
DECIDING -> MANUAL_REVIEW
EXECUTING -> FAILED

## 验收标准

1. 订单有效、政策允许、金额 <= 50 元：自动退款并返回政策依据。
2. 金额 > 50 元、政策依据不足或工具失败：转人工。
3. 相同幂等键重复提交只能退款一次。
4. 可以查询工单状态、处理结果和审计记录。
5. 至少准备 20 条评测工单，统计成功率、错误自动退款率、正确转人工率和 P95 延迟。

## 不做

多 Agent、微服务、Kubernetes、真实支付、复杂前端、向量数据库。








- app/domain.py：放 TicketStatus 枚举、请求模型、工单模型、退款记录等 Pydantic 模型。
- app/agent.py：放 AgentModelClient 抽象和 FakeModelClient，暂时不接真实大模型。
- app/store.py：先用内存保存工单、退款记录和幂等键，后面再换数据库。
- app/service.py：核心业务，实现工单状态流转、审批判断、幂等和审计。
- app/main.py：FastAPI 应用入口，定义 POST /api/tickets、GET /api/tickets/{id} 等接口。
- tests/test_ticket_flow.py：测试自动退款、转人工和幂等场景。
- requirements.txt：项目依赖。
- .gitignore：排除虚拟环境、缓存和密钥。
- README.md：项目最终介绍、启动方式和演示说明，第一版可以从简。