import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from app.database import get_database_session
from app.errors import AppError
from app.models import agent_runs, tickets, tool_calls

router = APIRouter(prefix="/api/v1/tickets", tags=["audit"])

AuditRunStatus = Literal["RUNNING", "SUCCEEDED", "HANDOFF", "FAILED"]
AuditFlowType = Literal["N11_AUTO_PROCESS", "N12_REFUND_CREATE", "N12_REFUND_REVIEW"]
ToolCallStatus = Literal["SUCCEEDED", "FAILED"]


class ToolCallTrace(BaseModel):
    """定义追踪接口中一条已脱敏工具调用证据。"""

    id: int
    tool_name: str
    arguments_summary: str
    result_summary: str | None
    status: str
    duration_ms: int | None
    created_at: str


class AgentRunTrace(BaseModel):
    """定义追踪接口中一条工单处理运行记录。"""

    id: int
    flow_type: str
    status: str
    decision_action: str | None
    decision_tool_name: str | None
    decision_summary: str | None
    result_summary: str | None
    final_ticket_status: str | None
    duration_ms: int | None
    started_at: str
    finished_at: str | None
    tool_calls: list[ToolCallTrace]


class TicketTraceResponse(BaseModel):
    """定义一个工单的完整可回放审计追踪响应。"""

    ticket_id: int
    runs: list[AgentRunTrace]


def format_utc_datetime(value: datetime | None) -> str | None:
    # 做什么：将审计时间转换为统一带 Z 后缀的 UTC 文本。
    # 为什么：SQLite 与 MySQL 的时区保留行为不同，追踪 API 不能让客户端处理差异。
    # 结果：所有追踪时间字段为 UTC ISO 8601 格式，空完成时间保持 null。
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def safe_json_summary(payload: dict[str, object]) -> str:
    # 做什么：将调用方明确筛选过的安全字段编码为紧凑 JSON 摘要。
    # 为什么：审计字段可读但不能存原始对象，调用处必须只传允许保存的最小信息。
    # 结果：摘要不含空格且保留中文，便于稳定展示并控制在数据库长度范围内。
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))[:1000]


class AuditService:
    """封装工单流程审计运行和工具证据的唯一读写入口。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def start_run(self, ticket_id: int, flow_type: AuditFlowType) -> int:
        # 做什么：为已开始的业务流程创建 RUNNING 审计记录并返回运行编号。
        # 为什么：后续决策、工具与最终状态都需附着同一运行记录才能按一次处理回放。
        # 结果：调用方获得 agent_run_id，可在成功、转人工或失败时完成该记录。
        result = self._session.execute(
            insert(agent_runs).values(
                ticket_id=ticket_id,
                flow_type=flow_type,
                status="RUNNING",
                started_at=datetime.now(timezone.utc),
            )
        )
        return int(result.inserted_primary_key[0])

    def finish_run(
        self,
        run_id: int,
        status: AuditRunStatus,
        decision_action: str | None,
        decision_tool_name: str | None,
        decision_summary: str | None,
        result_summary: str | None,
        final_ticket_status: str | None,
        duration_ms: int,
    ) -> None:
        # 做什么：写入一次流程的受控决策、结果、最终工单状态和耗时。
        # 为什么：审计要表达发生了什么，但不能通过原始模型或用户内容泄露敏感信息。
        # 结果：RUNNING 记录变为终态并拥有可解释、长度受限的安全摘要。
        finished_at = datetime.now(timezone.utc)
        self._session.execute(
            update(agent_runs)
            .where(agent_runs.c.id == run_id)
            .values(
                status=status,
                decision_action=decision_action,
                decision_tool_name=decision_tool_name,
                decision_summary=decision_summary,
                result_summary=result_summary,
                final_ticket_status=final_ticket_status,
                duration_ms=duration_ms,
                finished_at=finished_at,
            )
        )

    def record_tool_call(
        self,
        run_id: int,
        tool_name: str,
        arguments_summary: str,
        result_summary: str | None,
        status: ToolCallStatus,
        duration_ms: int,
    ) -> int:
        # 做什么：保存一次 Gateway 工具调用的脱敏输入、结果、状态和耗时。
        # 为什么：工具层是 Agent 与业务服务之间的安全边界，审计必须保留实际执行证据。
        # 结果：调用方可在追踪中查看工具名称和安全摘要，而无法获得原始敏感数据。
        result = self._session.execute(
            insert(tool_calls).values(
                agent_run_id=run_id,
                tool_name=tool_name,
                arguments_summary=arguments_summary[:1000],
                result_summary=result_summary[:1000] if result_summary else None,
                status=status,
                duration_ms=duration_ms,
                created_at=datetime.now(timezone.utc),
            )
        )
        return int(result.inserted_primary_key[0])

    def get_ticket_trace(self, ticket_id: int) -> TicketTraceResponse:
        # 做什么：按运行和工具调用发生时间顺序读取一个工单的完整审计记录。
        # 为什么：存在但未处理的工单应返回空 runs，未知工单则必须返回明确业务错误。
        # 结果：追踪 API 得到稳定嵌套结构，所有时间均为 UTC 且不读取敏感业务字段。
        if self._session.execute(select(tickets.c.id).where(tickets.c.id == ticket_id)).scalar_one_or_none() is None:
            raise AppError("ticket_not_found", "Ticket not found", 404)
        runs = self._session.execute(
            select(agent_runs)
            .where(agent_runs.c.ticket_id == ticket_id)
            .order_by(agent_runs.c.started_at, agent_runs.c.id)
        ).mappings().all()
        return TicketTraceResponse(
            ticket_id=ticket_id,
            runs=[self._to_run_trace(run) for run in runs],
        )

    def _to_run_trace(self, run: dict[str, object]) -> AgentRunTrace:
        # 做什么：将一条运行记录及其有序工具调用转换为公开追踪模型。
        # 为什么：路由不应自行查询多个审计表或处理 UTC 格式，读规则必须集中在服务层。
        # 结果：每个运行的 tool_calls 都按 created_at、id 升序返回。
        calls = self._session.execute(
            select(tool_calls)
            .where(tool_calls.c.agent_run_id == run["id"])
            .order_by(tool_calls.c.created_at, tool_calls.c.id)
        ).mappings().all()
        return AgentRunTrace(
            id=int(run["id"]),
            flow_type=str(run["flow_type"]),
            status=str(run["status"]),
            decision_action=run["decision_action"],
            decision_tool_name=run["decision_tool_name"],
            decision_summary=run["decision_summary"],
            result_summary=run["result_summary"],
            final_ticket_status=run["final_ticket_status"],
            duration_ms=run["duration_ms"],
            started_at=format_utc_datetime(run["started_at"]) or "",
            finished_at=format_utc_datetime(run["finished_at"]),
            tool_calls=[
                ToolCallTrace(
                    id=int(call["id"]),
                    tool_name=str(call["tool_name"]),
                    arguments_summary=str(call["arguments_summary"]),
                    result_summary=call["result_summary"],
                    status=str(call["status"]),
                    duration_ms=call["duration_ms"],
                    created_at=format_utc_datetime(call["created_at"]) or "",
                )
                for call in calls
            ],
        )


@router.get("/{ticket_id}/trace", response_model=TicketTraceResponse)
def get_ticket_trace(
    ticket_id: int,
    session: Session = Depends(get_database_session),
) -> TicketTraceResponse:
    # 做什么：提供工单处理过程的只读审计追踪接口。
    # 为什么：客服和开发者需要回放受控处理证据，但路由不能直接操作审计表。
    # 结果：存在工单返回有序运行记录；未知工单返回统一 ticket_not_found 错误。
    return AuditService(session).get_ticket_trace(ticket_id)
