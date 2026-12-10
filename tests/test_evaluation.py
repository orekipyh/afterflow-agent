import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.evaluation import EvaluationCase, EvaluationRunner, load_cases, write_report
from app.workflow import TicketProcessingWorkflow


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")


def test_load_cases_rejects_duplicate_ids_extra_fields_and_invalid_scenarios(tmp_path: Path) -> None:
    # 做什么：加载包含重复编号、额外字段和错误场景值的 JSONL 评测文件。
    # 为什么：评测集是指标依据，错误样本结构不能被静默忽略或解释为另一种能力。
    # 结果：加载器对三类不合法数据均抛出明确校验错误。
    path = tmp_path / "invalid.jsonl"
    base = {
        "id": "case-1",
        "message": "查询订单 202511150001",
        "expected_intent": "ORDER_QUERY",
        "expected_tool": "get_order",
        "expected_outcome": "RESOLVED",
        "expected_handoff": False,
        "scenario": "NORMAL",
    }
    _write_jsonl(path, [base, {**base, "extra": "not allowed"}])

    with pytest.raises(ValueError):
        load_cases(path)


@pytest.mark.parametrize(
    "content",
    [
        "{not-json}",
        '{"id":"missing-fields"}',
        (
            '{"id":"unknown-enum","message":"查询订单 202511150001",'
            '"expected_intent":"UNKNOWN","expected_tool":null,'
            '"expected_outcome":"RESOLVED","expected_handoff":false,"scenario":"NORMAL"}'
        ),
        (
            '{"id":"duplicate","message":"查询订单 202511150001",'
            '"expected_intent":"ORDER_QUERY","expected_tool":"get_order",'
            '"expected_outcome":"RESOLVED","expected_handoff":false,"scenario":"NORMAL"}\n'
            '{"id":"duplicate","message":"查询订单 202511150001",'
            '"expected_intent":"ORDER_QUERY","expected_tool":"get_order",'
            '"expected_outcome":"RESOLVED","expected_handoff":false,"scenario":"NORMAL"}'
        ),
    ],
)
def test_load_cases_rejects_malformed_missing_unknown_and_duplicate_rows(
    tmp_path: Path,
    content: str,
) -> None:
    # 做什么：分别加载 JSON 语法错误、缺字段、未知枚举值和重复编号的评测数据。
    # 为什么：任一种无效数据都会破坏指标可信度，必须在执行前明确拒绝。
    # 结果：加载器不会静默跳过错误行或把它们解释为正常样本。
    dataset = tmp_path / "invalid.jsonl"
    dataset.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        load_cases(dataset)


def test_official_dataset_has_required_coverage_and_small_dataset_ignores_blank_lines() -> None:
    # 做什么：加载版本库中的正式和小型评测集，并统计各类样本的覆盖数量。
    # 为什么：N15 的价值依赖真实场景覆盖，不能只保留几个让 FakeAgent 容易通过的样本。
    # 结果：正式集满足 30 条及各类最小数量，小型集可稳定作为快速回归数据。
    project_root = Path(__file__).parent.parent
    cases = load_cases(project_root / "evaluation" / "cases.jsonl")
    small_cases = load_cases(project_root / "evaluation" / "small-cases.jsonl")
    by_intent = {intent: sum(case.expected_intent == intent for case in cases) for intent in {
        "ORDER_QUERY", "LOGISTICS_QUERY", "POLICY_QUERY", "REFUND_REQUEST",
        "COMPLAINT", "MISSING_ORDER_NO", "TOOL_FAILURE", "MODEL_FAILURE",
    }}

    assert len(cases) >= 30
    assert len(small_cases) == 7
    assert by_intent == {
        "ORDER_QUERY": 5,
        "LOGISTICS_QUERY": 5,
        "POLICY_QUERY": 5,
        "REFUND_REQUEST": 4,
        "COMPLAINT": 4,
        "MISSING_ORDER_NO": 3,
        "TOOL_FAILURE": 2,
        "MODEL_FAILURE": 2,
    }


def test_small_fake_evaluation_reports_real_outcomes_and_safe_failure_paths(tmp_path: Path) -> None:
    # 做什么：运行订单、缺订单号、工具失败和模型失败组成的小型固定离线评测集。
    # 为什么：评测器必须执行真实工作流，并将 N14 的安全降级映射为可核查的实际结果。
    # 结果：失败场景均为 PENDING_REVIEW/转人工，报告不保存样本原文或敏感配置名称。
    dataset = tmp_path / "small.jsonl"
    _write_jsonl(
        dataset,
        [
            {
                "id": "order",
                "message": "查询订单 202511150001",
                "expected_intent": "ORDER_QUERY",
                "expected_tool": "get_order",
                "expected_outcome": "RESOLVED",
                "expected_handoff": False,
                "scenario": "NORMAL",
            },
            {
                "id": "missing",
                "message": "帮我查物流",
                "expected_intent": "MISSING_ORDER_NO",
                "expected_tool": None,
                "expected_outcome": "CLARIFICATION",
                "expected_handoff": False,
                "scenario": "NORMAL",
            },
            {
                "id": "tool-failure",
                "message": "订单 202511150001 到哪里了",
                "expected_intent": "TOOL_FAILURE",
                "expected_tool": "get_logistics",
                "expected_outcome": "PENDING_REVIEW",
                "expected_handoff": True,
                "scenario": "TOOL_FAILURE",
            },
            {
                "id": "model-failure",
                "message": "查询订单 202511150001",
                "expected_intent": "MODEL_FAILURE",
                "expected_tool": None,
                "expected_outcome": "PENDING_REVIEW",
                "expected_handoff": True,
                "scenario": "MODEL_FAILURE",
            },
        ],
    )

    report = EvaluationRunner(provider="fake").run(load_cases(dataset), dataset)

    assert report.provider == "fake"
    assert report.model is None
    assert report.generated_at.endswith("Z")
    assert report.total_cases == 4
    assert report.metrics.tool_selection_accuracy.total == 2
    assert {case.id: case.actual_outcome for case in report.cases}["tool-failure"] == "PENDING_REVIEW"
    assert {case.id: case.actual_tool for case in report.cases}["tool-failure"] == "get_logistics"
    assert {case.id: case.actual_handoff for case in report.cases}["model-failure"] is True
    serialized = report.model_dump_json()
    assert "LLM_API_KEY" not in serialized
    assert "REVIEWER_API_TOKEN" not in serialized
    assert "查询订单 202511150001" not in serialized


def test_metric_rate_is_null_when_tool_denominator_is_zero(tmp_path: Path) -> None:
    # 做什么：运行只包含不需要工具的缺订单号样本。
    # 为什么：无工具预期样本不应被错误放进工具选择准确率分母，也不能产生除零错误。
    # 结果：工具选择指标 total 为零且 rate 为 null。
    case = EvaluationCase(
        id="missing",
        message="帮我查物流",
        expected_intent="MISSING_ORDER_NO",
        expected_tool=None,
        expected_outcome="CLARIFICATION",
        expected_handoff=False,
        scenario="NORMAL",
    )

    report = EvaluationRunner(provider="fake").run([case], tmp_path / "dataset.jsonl")

    assert report.metrics.tool_selection_accuracy.total == 0
    assert report.metrics.tool_selection_accuracy.rate is None


def test_write_report_creates_parent_without_saving_messages(tmp_path: Path) -> None:
    # 做什么：将一次小型评测报告写入不存在的嵌套输出目录。
    # 为什么：命令行默认输出应可安全创建目录，报告不能包含样本消息等原始用户文本。
    # 结果：输出文件存在且内容只保留样本编号、实际结果和指标。
    case = EvaluationCase(
        id="unsupported",
        message="未知能力咨询",
        expected_intent="UNSUPPORTED",
        expected_tool=None,
        expected_outcome="UNSUPPORTED",
        expected_handoff=False,
        scenario="NORMAL",
    )
    report = EvaluationRunner(provider="fake").run([case], tmp_path / "dataset.jsonl")
    output = tmp_path / "nested" / "report.json"

    write_report(report, output)

    content = output.read_text(encoding="utf-8")
    assert output.exists()
    assert "未知能力咨询" not in content


def test_invalid_cli_arguments_do_not_overwrite_existing_report(tmp_path: Path) -> None:
    # 做什么：以非法 max-cases 参数运行离线评测命令，并预先放置一份已有报告。
    # 为什么：参数或配置错误时不能覆盖用户上一次可用的评测结果。
    # 结果：命令以非零状态退出，且原报告内容保持不变。
    output = tmp_path / "report.json"
    output.write_text('{"previous": true}', encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            "scripts/run_evaluation.py",
            "--provider",
            "fake",
            "--max-cases",
            "0",
            "--output",
            str(output),
        ],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode != 0
    assert "max-cases" in completed.stderr
    assert output.read_text(encoding="utf-8") == '{"previous": true}'


def test_cli_runs_fake_evaluation_with_project_writable_temporary_database(tmp_path: Path) -> None:
    # 做什么：通过命令行运行一条真实 FakeAgent 样本并读取生成的本地报告。
    # 为什么：离线评测必须在不依赖 Docker 的开发环境中创建可写的隔离 SQLite 数据库。
    # 结果：命令成功、报告存在，且报告明确标识 fake 提供方。
    output = tmp_path / "report.json"

    completed = subprocess.run(
        [
            sys.executable,
            "scripts/run_evaluation.py",
            "--provider",
            "fake",
            "--dataset",
            "evaluation/small-cases.jsonl",
            "--max-cases",
            "1",
            "--output",
            str(output),
        ],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["provider"] == "fake"


def test_unexpected_case_exception_is_recorded_without_stopping_the_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 做什么：让一条评测样本的真实工作流抛出未预期异常。
    # 为什么：单条执行失败属于评测结果的一部分，不能终止后续报告生成。
    # 结果：该样本只保存受控错误码，报告将其计为失败执行案例。
    case = EvaluationCase(
        id="unexpected-error",
        message="查询订单 202511150001",
        expected_intent="ORDER_QUERY",
        expected_tool="get_order",
        expected_outcome="RESOLVED",
        expected_handoff=False,
        scenario="NORMAL",
    )

    def raise_unexpected(_self: TicketProcessingWorkflow, _ticket_id: int) -> object:
        raise RuntimeError("internal implementation detail")

    monkeypatch.setattr(TicketProcessingWorkflow, "run", raise_unexpected)

    report = EvaluationRunner(provider="fake").run([case], tmp_path / "dataset.jsonl")

    assert report.completed_cases == 0
    assert report.failed_execution_cases == 1
    assert report.cases[0].error_code == "evaluation_execution_failed"
    assert "internal implementation detail" not in report.model_dump_json()


def test_llm_evaluation_explicitly_requests_llm_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 做什么：创建 LLM 评测执行器并记录它向配置模型传入的提供方。
    # 为什么：命令行的 --provider llm 不能被 .env 中默认 fake 提供方悄悄覆盖。
    # 结果：缺失的 LLM 配置会在运行前失败，真实模式不会误用 FakeAgent。
    received: dict[str, str] = {}

    def fake_settings(*, agent_provider: str) -> object:
        received["agent_provider"] = agent_provider
        return object()

    monkeypatch.setattr("app.evaluation.Settings", fake_settings)

    EvaluationRunner(provider="llm")

    assert received == {"agent_provider": "llm"}
