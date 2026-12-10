# AfterFlow Agent

AfterFlow Agent 是面向电商售后的受控 Agent 工单平台。低风险的订单、物流和政策咨询可自动处理；退款、投诉和自动化失败会安全转人工；全过程保留可回放审计记录。

项目退款是本地数据库中的模拟退款，不连接微信、支付宝、银行卡或其他真实支付系统。

## 核心能力

- 模拟订单与脱敏查询、物流轨迹和确定性售后政策检索。
- 工单创建、消息追加、状态机和 Vite 用户端。
- 投诉风险、退款申请和自动化失败安全转人工。
- 人工审核后的模拟退款闭环。
- ToolGateway 白名单、结构化 AgentDecision、FakeAgent 与可选 OpenAI 兼容 LLM。
- 审计追踪、创建工单幂等控制、有限重试与安全降级。

## 技术栈

FastAPI、SQLAlchemy Core、Alembic、MySQL、Redis、LangGraph、Pydantic、Docker Compose、React、Vite、TypeScript 与 pytest。Redis 已在 Compose 中提供，但当前未承担核心业务缓存或队列流程。

## 系统架构

详见 [docs/architecture.md](docs/architecture.md)。用户前端调用 FastAPI；工作流先分诊，再由 Agent 申请 ToolGateway 白名单工具，最后通过 Service 层访问业务数据。高风险场景不会交由 Agent 直接处理。

## 前置条件

- Git、Docker Desktop，且 Docker Engine 已启动。
- Python 3.12 或更高版本。
- Node.js LTS 与 npm，用于运行 Vite 前端。
- Docker 第一次拉取镜像需要网络；已有镜像时可不加 `--build` 日常启动。

## 快速启动后端

```powershell
Set-Location D:\CODE_PROJECT\afterflow-agent
Copy-Item .env.example .env
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://127.0.0.1:18001/health
```

API 地址为 `http://127.0.0.1:18001`。首次启动会执行 Alembic 迁移，并初始化演示订单 `202511150001`、物流轨迹和本地政策数据。

## 快速启动前端

```powershell
Set-Location D:\CODE_PROJECT\afterflow-agent\frontend
npm ci
$env:VITE_API_PROXY_TARGET = "http://127.0.0.1:18001"
npm run dev
```

用户前端地址：`http://127.0.0.1:5173/`。Swagger 仅用于 API 调试：`http://127.0.0.1:18001/docs`。

## 配置说明

`.env` 不提交 Git。推荐本地演示使用 `AGENT_PROVIDER=fake`。真实模型需要设置 `LLM_BASE_URL`、`LLM_API_KEY` 与 `LLM_MODEL`；`REVIEWER_API_TOKEN` 仅供本地人工审批接口校验，不能提交或输出。

## 演示流程

所有演示都会创建新工单，数据保留在本地 Docker 命名卷中。

```powershell
.\scripts\smoke.ps1
.\scripts\demo-logistics.ps1
.\scripts\demo-refund.ps1
.\scripts\demo-complaint.ps1
```

- 物流演示自动查询 `get_logistics` 并解决工单。
- 退款演示创建待审核申请，再由本地人工 Token 审批并完成模拟退款。
- 投诉演示直接转人工，展示 `COMPLAINT_RISK`、`HIGH` 待办与 HANDOFF 审计。

四个脚本均支持 `-ApiBaseUrl http://127.0.0.1:18001`。

## 自动化测试与离线评测

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\run_evaluation.py --provider fake
```

离线评测报告位于 `artifacts/evaluation-report.json`，指标来自真实运行结果。意图准确率衡量问题识别；工具选择准确率衡量工具选择；自动解决率衡量低风险处理；转人工准确率衡量风险保护；整体通过率要求样本所有预期同时满足。FakeAgent 分数不等于真实 LLM 分数，当前退款自动处置缺口也会如实显示。

## 项目结构

- `app/`：API、业务服务、工作流、安全边界与审计。
- `alembic/`：数据库迁移及演示种子数据。
- `frontend/`：React/Vite 用户端。
- `scripts/`：启动、演示、冒烟和评测脚本。
- `evaluation/`：离线评测样本与说明。
- `tests/`：后端自动化测试。
- `docs/`：架构文档。

## 常见问题

- 找不到 Docker 命令：重新打开 PowerShell，确认 Docker Desktop CLI 已加入 PATH。
- Docker Engine 未启动：启动 Docker Desktop，等待 Engine Running。
- 端口 18001、3307、6379 或 5173 被占用：用 `docker compose ps` 或 `netstat` 排查。
- `npm ci` 报 EPERM：停止 `npm run dev` 的 Node 进程，并关闭占用 `node_modules` 的编辑器或资源管理器窗口后重试。
- Docker Hub 拉取失败：检查网络或代理；已有镜像时使用 `docker compose up -d`。
- 真实模型不可用：使用 `AGENT_PROVIDER=fake` 完成离线演示。
