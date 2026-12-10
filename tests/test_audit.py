from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.database import get_database_session
from app.main import app


@pytest.fixture
def audit_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[TestClient, None, None]:
    """提供带审核 Token 与完整迁移的隔离审计接口测试环境。"""
    monkeypatch.setenv("REVIEWER_API_TOKEN", "audit-reviewer-token")
    get_settings.cache_clear()
    database_path = tmp_path / "audit.db"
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
        yield client
    app.dependency_overrides.clear()
    get_settings.cache_clear()
    engine.dispose()


def _create_ticket(client: TestClient, message: str) -> int:
    response = client.post("/api/v1/tickets", json={"message": message})
    assert response.status_code == 201
    return response.json()["id"]


def test_trace_records_logistics_tool_execution_without_sensitive_order_fields(
    audit_client: TestClient,
) -> None:
    # 做什么：自动处理物流工单后读取该工单的审计追踪。
    # 为什么：追踪应证明 N11 经 Gateway 调用物流工具，同时不能保存订单收货敏感字段或原始用户消息。
    # 结果：运行记录为成功的 get_logistics 调用，工具摘要只保留订单号与最新物流状态。
    ticket_id = _create_ticket(audit_client, "订单 202511150001 到哪里了")

    processed = audit_client.post(f"/api/v1/tickets/{ticket_id}/process")
    response = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert processed.status_code == 200
    assert response.status_code == 200
    run = response.json()["runs"][0]
    assert run["flow_type"] == "N11_AUTO_PROCESS"
    assert run["status"] == "SUCCEEDED"
    assert run["decision_action"] == "TOOL_CALL"
    assert run["decision_tool_name"] == "get_logistics"
    assert run["final_ticket_status"] == "RESOLVED"
    assert run["tool_calls"][0]["tool_name"] == "get_logistics"
    assert "派送中" in run["tool_calls"][0]["result_summary"]
    serialized = response.text
    assert "13812341234" not in serialized
    assert "北京市朝阳区望京路88号" not in serialized
    assert "订单 202511150001 到哪里了" not in serialized


@pytest.mark.parametrize(
    ("message", "expected_status", "expected_action"),
    [
        ("帮我查物流", "SUCCEEDED", None),
        ("我要投诉，你们欺骗消费者", "HANDOFF", "HANDOFF"),
    ],
)
def test_trace_records_safe_no_tool_terminal_paths(
    audit_client: TestClient,
    message: str,
    expected_status: str,
    expected_action: str | None,
) -> None:
    # 做什么：处理缺订单号与投诉两条无需调用工具的分支，再读取审计记录。
    # 为什么：审计需要证明高风险和信息不全均在 Agent、Gateway 前安全结束。
    # 结果：两条记录没有工具证据，且状态分别反映成功追问或人工转交。
    ticket_id = _create_ticket(audit_client, message)

    processed = audit_client.post(f"/api/v1/tickets/{ticket_id}/process")
    response = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert processed.status_code == 200
    assert response.status_code == 200
    run = response.json()["runs"][0]
    assert run["status"] == expected_status
    assert run["decision_action"] == expected_action
    assert run["tool_calls"] == []


@pytest.mark.parametrize(
    ("message", "tool_name"),
    [
        ("查询订单 202511150001", "get_order"),
        ("退货运费由谁承担", "search_policy"),
    ],
)
def test_trace_records_order_and_policy_tool_paths(
    audit_client: TestClient,
    message: str,
    tool_name: str,
) -> None:
    # 做什么：分别自动处理订单与政策咨询，再读取其审计工具证据。
    # 为什么：三种 N11 只读工具都必须留痕，政策路径尤其不能保存完整用户查询原文。
    # 结果：trace 记录实际工具名，且政策参数摘要仅含是否提供和查询长度。
    ticket_id = _create_ticket(audit_client, message)

    processed = audit_client.post(f"/api/v1/tickets/{ticket_id}/process")
    response = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert processed.status_code == 200
    call = response.json()["runs"][0]["tool_calls"][0]
    assert call["tool_name"] == tool_name
    if tool_name == "search_policy":
        assert "query_provided" in call["arguments_summary"]
        assert message not in call["arguments_summary"]


def test_trace_records_refund_create_and_approval_without_reason_or_token(
    audit_client: TestClient,
) -> None:
    # 做什么：提交退款申请并由授权人工批准，再查询同一工单完整审计轨迹。
    # 为什么：退款创建与审核都应可回放，但审计绝不能泄露退款理由原文、审核备注或审核 Token。
    # 结果：创建记录为 HANDOFF，审核记录为 REFUNDED 成功，敏感文本不出现在响应中。
    ticket_id = _create_ticket(audit_client, "我要退款")
    reason = "用户完整退款理由不得进入审计"
    note = "人工审核备注不得进入审计"
    refund = audit_client.post(
        f"/api/v1/tickets/{ticket_id}/refund-requests",
        json={"order_no": "202511150001", "reason": reason},
    )
    reviewed = audit_client.post(
        f"/api/v1/refund-requests/{refund.json()['id']}/review",
        headers={"X-Reviewer-Token": "audit-reviewer-token"},
        json={"decision": "APPROVE", "reviewer_note": note},
    )
    response = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert refund.status_code == 201
    assert reviewed.status_code == 200
    assert response.status_code == 200
    runs = response.json()["runs"]
    assert [run["flow_type"] for run in runs] == ["N12_REFUND_CREATE", "N12_REFUND_REVIEW"]
    assert runs[0]["status"] == "HANDOFF"
    assert runs[0]["decision_tool_name"] == "create_refund_request"
    assert runs[1]["status"] == "SUCCEEDED"
    assert "REFUNDED" in runs[1]["result_summary"]
    assert reason not in response.text
    assert note not in response.text
    assert "audit-reviewer-token" not in response.text


def test_refund_create_trace_records_safe_tool_evidence_but_duplicate_does_not(
    audit_client: TestClient,
) -> None:
    # 做什么：首次和重复提交同一工单退款申请后，读取两条创建运行的工具调用证据。
    # 为什么：只有首次申请真正创建退款，重复提交只能保留运行级审计，不能伪造工具执行记录。
    # 结果：首次运行有一条脱敏 create_refund_request 证据；重复运行没有 tool_calls。
    ticket_id = _create_ticket(audit_client, "我要退款")
    reason = "完整退款理由不得写入工具审计"
    first = audit_client.post(
        f"/api/v1/tickets/{ticket_id}/refund-requests",
        json={"order_no": "202511150001", "reason": reason},
    )
    second = audit_client.post(
        f"/api/v1/tickets/{ticket_id}/refund-requests",
        json={"order_no": "202511150001", "reason": "重复申请理由"},
    )
    trace = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert first.status_code == 201
    assert second.status_code == 200
    create_runs = [
        run for run in trace.json()["runs"] if run["flow_type"] == "N12_REFUND_CREATE"
    ]
    initial_call = create_runs[0]["tool_calls"]
    assert len(initial_call) == 1
    assert initial_call[0]["tool_name"] == "create_refund_request"
    assert initial_call[0]["status"] == "SUCCEEDED"
    assert initial_call[0]["arguments_summary"] == (
        '{"order_no":"202511150001","reason_provided":true}'
    )
    assert reason not in initial_call[0]["arguments_summary"]
    assert '"refund_request_id":1' in initial_call[0]["result_summary"]
    assert '"status":"PENDING_REVIEW"' in initial_call[0]["result_summary"]
    assert initial_call[0]["duration_ms"] >= 0
    assert create_runs[1]["tool_calls"] == []
    assert reason not in trace.text
    assert "REVIEWER_API_TOKEN" not in trace.text
    assert "LLM_API_KEY" not in trace.text


def test_trace_records_refund_rejection_without_reviewer_note(audit_client: TestClient) -> None:
    # 做什么：创建退款申请并人工拒绝，再读取最终审计运行摘要。
    # 为什么：拒绝原因可面向用户保存，但审计追踪不能复制 reviewer_note 原文。
    # 结果：审核运行记录为 REJECTED，响应中没有拒绝备注原文。
    ticket_id = _create_ticket(audit_client, "我要退款")
    refund = audit_client.post(
        f"/api/v1/tickets/{ticket_id}/refund-requests",
        json={"order_no": "202511150001", "reason": "退款"},
    )
    note = "该拒绝备注不得进入审计"
    reviewed = audit_client.post(
        f"/api/v1/refund-requests/{refund.json()['id']}/review",
        headers={"X-Reviewer-Token": "audit-reviewer-token"},
        json={"decision": "REJECT", "reviewer_note": note},
    )
    response = audit_client.get(f"/api/v1/tickets/{ticket_id}/trace")

    assert reviewed.status_code == 200
    review_run = response.json()["runs"][-1]
    assert "REJECTED" in review_run["result_summary"]
    assert note not in response.text


def test_trace_returns_ticket_not_found_for_unknown_ticket(audit_client: TestClient) -> None:
    # 做什么：读取不存在工单的审计追踪。
    # 为什么：追踪接口必须沿用工单资源的统一不存在错误，而不是返回误导性的空记录。
    # 结果：响应为 ticket_not_found 和 HTTP 404。
    response = audit_client.get("/api/v1/tickets/999/trace")

    assert response.status_code == 404
    assert response.json()["code"] == "ticket_not_found"
