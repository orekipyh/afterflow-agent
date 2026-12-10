# AfterFlow Agent 架构

```mermaid
flowchart TD
    Browser[用户浏览器 Vite 前端] --> API[FastAPI API :18001]
    API --> Interfaces[工单、退款、人工待办、审计接口]
    API --> Workflow[LangGraph 工作流]
    Workflow --> Triage[TriageService]
    Triage -->|高风险或自动化失败| Handoff[HandoffService 人工待办]
    Workflow --> Agent[FakeAgent 或 LLMAgent 仅输出 AgentDecision]
    Agent --> Gateway[ToolGateway 白名单与参数校验]
    Gateway --> Order[OrderService]
    Gateway --> Logistics[LogisticsService]
    Gateway --> Policy[PolicyService]
    Gateway --> Refund[RefundService 仅创建待审核申请]
    Order --> MySQL[(MySQL)]
    Logistics --> MySQL
    Refund --> MySQL
    Handoff --> MySQL
    Interfaces --> MySQL
    Audit[审计追踪 agent_runs / tool_calls] --> MySQL
    Reviewer[人工审批接口 REVIEWER_API_TOKEN] --> Refund
    Redis[Redis Compose 本地依赖，当前未用于核心工作流]
```

## 安全边界说明

- 模型只能输出受 Pydantic 约束的 `AgentDecision`，不能直接访问数据库。
- Agent 只能通过 ToolGateway 调用登记的白名单工具；业务数据只能经 Service 层访问。
- 写操作不因工具重试而重复执行，高风险请求和自动化最终失败都会进入 `PENDING_REVIEW`。
- 退款审批只能通过携带 `REVIEWER_API_TOKEN` 的人工审批接口完成。
- 审计不保存思维链、模型 Key、审核 Token 或敏感原文。
