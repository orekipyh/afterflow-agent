from collections.abc import Generator
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from fastapi import Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.agent import ToolCallDecision, ToolDefinition, ToolGateway
from app.database import get_database_session
from app.errors import AppError
from app.main import app
from app.models import handoffs, idempotency_keys, ticket_messages, tickets
from app.tickets import CreateTicketRequest, create_ticket
from app.workflow import TicketProcessingWorkflow


@pytest.fixture
def resilience_client(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session]], None, None]:
    """提供已执行全部迁移的幂等与自动降级测试环境。"""
    database_path = tmp_path / "resilience.db"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    session_factory = sessionmaker(bind=engine)

    def override_database_session() -> Generator[Session, None, None]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_database_session] = override_database_session
    with TestClient(app) as client:
        yield client, session_factory
    app.dependency_overrides.clear()
    engine.dispose()


def test_ticket_creation_reuses_same_idempotency_key_and_rejects_conflicts(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    # 做什么：使用同一 Key 重复创建相同工单，再提交内容不同的冲突请求。
    # 为什么：网络重试不能重复写入工单，复用 Key 修改请求内容必须被明确拒绝。
    # 结果：相同请求返回同一工单和 200；冲突请求返回 idempotency_key_conflict，数据库只留一条数据。
    client, session_factory = resilience_client
    headers = {"Idempotency-Key": "create-ticket-key"}
    first = client.post("/api/v1/tickets", headers=headers, json={"message": "订单还没到"})
    second = client.post("/api/v1/tickets", headers=headers, json={"message": "订单还没到"})
    conflict = client.post("/api/v1/tickets", headers=headers, json={"message": "我要退款"})

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_key_conflict"
    with session_factory() as session:
        assert len(session.execute(select(tickets)).all()) == 1
        assert len(session.execute(select(ticket_messages)).all()) == 1
        assert len(session.execute(select(idempotency_keys)).all()) == 1


def test_concurrent_ticket_creation_with_same_key_keeps_one_ticket(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    # 做什么：从两个独立数据库会话并发使用相同幂等 Key 创建同一工单。
    # 为什么：进程内预查询无法保证并发正确性，必须由唯一约束确保最终只有一张工单。
    # 结果：两个调用都复用同一工单编号，数据库只保存一条工单、消息和幂等记录。
    _, session_factory = resilience_client

    def create_once() -> tuple[int, int]:
        with session_factory() as session:
            response = Response()
            result = create_ticket(
                CreateTicketRequest(message="订单还没到"),
                session=session,
                response=response,
                idempotency_key="concurrent-create-key",
            )
            return result.id, response.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: create_once(), range(2)))

    assert {ticket_id for ticket_id, _status_code in results} == {1}
    assert all(status_code == 200 for _ticket_id, status_code in results)
    with session_factory() as session:
        assert len(session.execute(select(tickets)).all()) == 1
        assert len(session.execute(select(ticket_messages)).all()) == 1
        assert len(session.execute(select(idempotency_keys)).all()) == 1


@pytest.mark.parametrize(
    ("message", "tool_name", "arguments"),
    [
        ("查询订单 202511150001", "get_order", {"order_no": "202511150001"}),
        ("订单 202511150001 到哪里了", "get_logistics", {"order_no": "202511150001"}),
        ("退货运费由谁承担", "search_policy", {"query": "退货运费由谁承担"}),
    ],
)
def test_read_only_tool_retries_then_resolves_ticket(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
    message: str,
    tool_name: str,
    arguments: dict[str, str],
) -> None:
    # 做什么：让物流工具前两次临时失败、第三次返回真实物流结果。
    # 为什么：短暂工具异常不应直接转人工，允许的只读工具应在同步请求内有限重试。
    # 结果：工具执行三次后工单 RESOLVED，审计证据记录成功调用。
    client, session_factory = resilience_client
    ticket = client.post("/api/v1/tickets", json={"message": message}).json()
    from app.agent import TOOL_REGISTRY

    original = TOOL_REGISTRY[tool_name]
    attempts = 0

    def flaky_executor(session: Session, arguments: object):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise AppError("tool_execution_failed", "Tool execution failed", 502)
        return original.executor(session, arguments)  # type: ignore[arg-type]

    with patch.dict(
        TOOL_REGISTRY,
        {tool_name: ToolDefinition(original.arguments_model, flaky_executor, original.description)},
    ):
        with session_factory() as session:
            result = TicketProcessingWorkflow(session, _ToolAgent(tool_name, arguments)).run(ticket["id"])

    assert attempts == 3
    assert result.status == "RESOLVED"


def test_tool_exhaustion_degrades_to_handoff_and_records_safe_audit(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    # 做什么：让允许重试的物流工具连续失败，并读取工单、待办、消息和审计结果。
    # 为什么：自动处理无法完成时不能停在 PROCESSING，必须完整转人工且记录安全失败原因。
    # 结果：三次失败后工单 PENDING_REVIEW，有一个 AUTOMATION_FAILED 待办和固定助手消息。
    client, session_factory = resilience_client
    ticket = client.post("/api/v1/tickets", json={"message": "订单 202511150001 到哪里了"}).json()
    from app.agent import TOOL_REGISTRY

    original = TOOL_REGISTRY["get_logistics"]
    attempts = 0

    def always_fail(session: Session, arguments: object):
        nonlocal attempts
        attempts += 1
        raise AppError("tool_execution_failed", "internal detail must not be audited", 502)

    with patch.dict(
        TOOL_REGISTRY,
        {"get_logistics": ToolDefinition(original.arguments_model, always_fail, original.description)},
    ):
        with session_factory() as session:
            result = TicketProcessingWorkflow(
                session,
                _ToolAgent("get_logistics", {"order_no": "202511150001"}),
            ).run(ticket["id"])

    assert attempts == 3
    assert result.status == "PENDING_REVIEW"
    assert result.assistant_message == "当前无法自动完成处理，已转交人工客服，请稍后查看处理进度。"
    trace_response = client.get(f"/api/v1/tickets/{ticket['id']}/trace")
    trace = trace_response.json()
    run = trace["runs"][0]
    assert run["status"] == "HANDOFF"
    assert '"failure_stage":"TOOL"' in run["result_summary"]
    assert '"attempt_count":3' in run["result_summary"]
    assert run["tool_calls"][0]["status"] == "FAILED"
    assert '"attempt_count":3' in run["tool_calls"][0]["result_summary"]
    assert "internal detail must not be audited" not in trace_response.text
    with session_factory() as session:
        handoff = session.execute(
            select(handoffs.c.reason_code, handoffs.c.priority, handoffs.c.status)
            .where(handoffs.c.ticket_id == ticket["id"])
        ).one()
        messages = session.execute(
            select(ticket_messages.c.content).where(ticket_messages.c.ticket_id == ticket["id"])
        ).scalars().all()

    assert handoff == ("AUTOMATION_FAILED", "NORMAL", "PENDING")
    assert messages[-1] == "当前无法自动完成处理，已转交人工客服，请稍后查看处理进度。"


def test_model_failure_degrades_to_handoff_without_error_text(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    # 做什么：让模型决策提供方抛出受控超时错误，再检查降级结果和审计摘要。
    # 为什么：模型不可用不应导致用户工单丢失或服务返回未处理异常。
    # 结果：工单转人工，审计只保存 llm_timeout 和 MODEL 阶段，不包含异常原文。
    client, session_factory = resilience_client
    ticket = client.post("/api/v1/tickets", json={"message": "查询订单 202511150001"}).json()
    with session_factory() as session:
        result = TicketProcessingWorkflow(session, _UnavailableAgent()).run(ticket["id"])

    assert result.status == "PENDING_REVIEW"
    trace_response = client.get(f"/api/v1/tickets/{ticket['id']}/trace")
    run = trace_response.json()["runs"][0]
    assert run["status"] == "HANDOFF"
    assert '"failure_stage":"MODEL"' in run["result_summary"]
    assert '"error_code":"llm_timeout"' in run["result_summary"]
    assert "upstream diagnostic" not in trace_response.text


def test_refund_creation_tool_failure_is_not_retried(
    resilience_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    # 做什么：让写入型退款创建工具立即抛出临时执行错误，并统计执行次数。
    # 为什么：N14 仅允许只读工具重试，重放退款创建可能产生重复业务副作用。
    # 结果：Gateway 只执行一次并抛出原受控错误，不会自动再次调用写操作工具。
    _, session_factory = resilience_client
    from app.agent import TOOL_REGISTRY

    original = TOOL_REGISTRY["create_refund_request"]
    attempts = 0

    def fail_once(session: Session, arguments: object):
        nonlocal attempts
        attempts += 1
        raise AppError("tool_execution_failed", "Tool execution failed", 502)

    with patch.dict(
        TOOL_REGISTRY,
        {
            "create_refund_request": ToolDefinition(
                original.arguments_model,
                fail_once,
                original.description,
            )
        },
    ):
        with session_factory() as session:
            with pytest.raises(AppError) as error:
                ToolGateway(session).execute(
                    ToolCallDecision(
                        action="TOOL_CALL",
                        tool_name="create_refund_request",
                        arguments={
                            "ticket_id": 1,
                            "order_no": "202511150001",
                            "reason": "退款",
                        },
                    )
                )

    assert error.value.code == "tool_execution_failed"
    assert attempts == 1


class _ToolAgent:
    def __init__(self, tool_name: str, arguments: dict[str, str]) -> None:
        self._tool_name = tool_name
        self._arguments = arguments

    def decide(self, message: str) -> dict[str, object]:
        return {
            "action": "TOOL_CALL",
            "tool_name": self._tool_name,
            "arguments": self._arguments,
        }


class _UnavailableAgent:
    def decide(self, message: str) -> dict[str, object]:
        raise AppError("llm_timeout", "upstream diagnostic must not be audited", 504)
