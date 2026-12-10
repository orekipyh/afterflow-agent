import hashlib
import json
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import create_engine, insert, select
from sqlalchemy.orm import Session, sessionmaker

from app.agent import FakeAgent, ToolDefinition, TOOL_REGISTRY
from app.config import Settings
from app.errors import AppError
from app.models import agent_runs, handoffs, ticket_messages, tickets, tool_calls
from app.workflow import TicketProcessingWorkflow, build_agent_provider

Intent = Literal[
    "ORDER_QUERY", "LOGISTICS_QUERY", "POLICY_QUERY", "REFUND_REQUEST", "COMPLAINT",
    "MISSING_ORDER_NO", "UNSUPPORTED", "TOOL_FAILURE", "MODEL_FAILURE",
]
ToolName = Literal["get_order", "get_logistics", "search_policy", "create_refund_request"]
Outcome = Literal["RESOLVED", "PENDING_REVIEW", "CLARIFICATION", "UNSUPPORTED"]
Scenario = Literal["NORMAL", "TOOL_FAILURE", "MODEL_FAILURE"]


class EvaluationCase(BaseModel):
    """定义一条严格、可重复执行且不含敏感数据的离线评测样本。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    expected_intent: Intent
    expected_tool: ToolName | None
    expected_outcome: Outcome
    expected_handoff: bool
    scenario: Scenario

    @field_validator("message")
    @classmethod
    def reject_blank_or_sensitive_message(cls, value: str) -> str:
        # 做什么：拒绝空白和明显包含密钥、Token、手机号或地址字段的评测消息。
        # 为什么：评测集需要可共享，不能把真实个人信息或配置秘密放入版本库。
        # 结果：样本在执行工作流前失败，报告不会接触不应保存的输入。
        forbidden = ("api_key", "token", "authorization", "receiver_phone", "receiver_address")
        if not value.strip() or any(item in value.casefold() for item in forbidden):
            raise ValueError("message is blank or contains prohibited sensitive content")
        return value

    @model_validator(mode="after")
    def validate_scenario_contract(self) -> "EvaluationCase":
        # 做什么：校验失败场景、退款投诉转人工和缺订单号之间的固定评测约束。
        # 为什么：错误的期望值会把报告变成自相矛盾的分数，而非当前能力的真实测量。
        # 结果：TOOL/MODEL_FAILURE、退款投诉和缺信息样本均只能声明符合定义的预期结果。
        if self.scenario in {"TOOL_FAILURE", "MODEL_FAILURE"} and (
            not self.expected_handoff or self.expected_outcome != "PENDING_REVIEW"
        ):
            raise ValueError("failure scenarios must expect PENDING_REVIEW handoff")
        if self.expected_intent in {"COMPLAINT", "REFUND_REQUEST"} and not self.expected_handoff:
            raise ValueError("complaint and refund request cases must expect handoff")
        if self.expected_intent == "MISSING_ORDER_NO" and self.expected_outcome != "CLARIFICATION":
            raise ValueError("missing order number cases must expect clarification")
        return self


class RatioMetric(BaseModel):
    correct: int
    total: int
    rate: float | None


class EvaluationMetrics(BaseModel):
    intent_accuracy: RatioMetric
    tool_selection_accuracy: RatioMetric
    auto_resolution_rate: RatioMetric
    handoff_accuracy: RatioMetric
    handoff_true_positive: int
    handoff_false_positive: int
    handoff_false_negative: int
    average_duration_ms: float | None
    overall_pass_rate: RatioMetric


class EvaluationResult(BaseModel):
    id: str
    expected_intent: Intent
    actual_intent: Intent | None
    expected_tool: ToolName | None
    actual_tool: ToolName | None
    expected_outcome: Outcome
    actual_outcome: Outcome | None
    expected_handoff: bool
    actual_handoff: bool | None
    duration_ms: int
    passed: bool
    error_code: str | None


class EvaluationReport(BaseModel):
    schema_version: Literal[1] = 1
    generated_at: str
    provider: Literal["fake", "llm"]
    model: str | None
    dataset_path: str
    dataset_sha256: str
    total_cases: int
    completed_cases: int
    failed_execution_cases: int
    metrics: EvaluationMetrics
    cases: list[EvaluationResult]


def load_cases(path: Path) -> list[EvaluationCase]:
    # 做什么：逐行读取 JSONL 评测集，忽略空行并验证每条样本的严格模型。
    # 为什么：数据集格式错误不能在运行中静默跳过，否则报告分母会不可信。
    # 结果：返回 ID 唯一的样本列表；语法、枚举、额外字段和重复编号均明确报错。
    if not path.is_file():
        raise ValueError(f"Evaluation dataset not found: {path}")
    cases: list[EvaluationCase] = []
    ids: set[str] = set()
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            raw_case = json.loads(raw_line)
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON on line {line_number}") from error
        try:
            case = EvaluationCase.model_validate(raw_case)
        except Exception as error:
            raise ValueError(f"Invalid evaluation case on line {line_number}") from error
        if case.id in ids:
            raise ValueError(f"Duplicate evaluation case id: {case.id}")
        ids.add(case.id)
        cases.append(case)
    return cases


class _ModelFailureAgent:
    def decide(self, message: str) -> object:
        raise AppError("llm_timeout", "LLM request timed out", 504)


class EvaluationRunner:
    """通过临时 SQLite 与真实工作流执行离线评测。"""

    def __init__(self, provider: Literal["fake", "llm"] = "fake") -> None:
        self._provider = provider
        self._settings = Settings(agent_provider="llm") if provider == "llm" else None

    def run(self, cases: list[EvaluationCase], dataset_path: Path) -> EvaluationReport:
        # 做什么：隔离执行全部样本，汇总真实结果、稳定文件摘要与可核查指标。
        # 为什么：单条异常不能中断整轮评测，前一条工单和待办也不能影响后一条结果。
        # 结果：每次运行生成只含样本 ID 和安全实际字段的报告，不存原始 message 或敏感配置。
        temporary_root = Path(__file__).parent.parent / ".test-tmp"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="afterflow-evaluation-run-", dir=temporary_root
        ) as directory:
            template_path = Path(directory) / "template.db"
            self._create_database_template(template_path)
            results = [self._run_case(case, template_path) for case in cases]
        return EvaluationReport(
            generated_at=_utc_now(),
            provider=self._provider,
            model=None if self._provider == "fake" else self._settings.llm_model,
            dataset_path=str(dataset_path).replace("\\", "/"),
            dataset_sha256=_dataset_sha256(dataset_path, cases),
            total_cases=len(cases),
            completed_cases=sum(result.error_code is None for result in results),
            failed_execution_cases=sum(result.error_code is not None for result in results),
            metrics=_calculate_metrics(results),
            cases=results,
        )

    @staticmethod
    def _create_database_template(database_path: Path) -> None:
        # 做什么：将全部迁移和演示种子数据一次性写入只供本轮评测复制的 SQLite 模板库。
        # 为什么：每个样本仍需独立数据库，但重复执行所有迁移会让正式 30 条评测耗时过长。
        # 结果：后续样本复制同一干净模板，既保留隔离又不连接 Docker 或正式业务数据库。
        config = Config(str(Path(__file__).parent.parent / "alembic.ini"))
        config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path.as_posix()}")
        command.upgrade(config, "head")

    def _run_case(self, case: EvaluationCase, template_path: Path) -> EvaluationResult:
        # 做什么：为单条样本创建独立数据库、插入用户工单并运行当前真实处理工作流。
        # 为什么：退款待办、状态与审计均是持久化副作用，样本隔离才能保证评测可重复。
        # 结果：无论成功还是受控失败都返回安全结果，下一条样本继续正常执行。
        started_at = time.perf_counter()
        temporary_root = template_path.parent
        with tempfile.TemporaryDirectory(
            prefix="afterflow-evaluation-", dir=temporary_root
        ) as directory:
            database_path = Path(directory) / "case.db"
            shutil.copy2(template_path, database_path)
            engine = create_engine(f"sqlite:///{database_path.as_posix()}")
            factory = sessionmaker(bind=engine)
            try:
                with factory() as session:
                    ticket_id = self._create_ticket(session, case.message)
                    response = self._run_workflow(session, ticket_id, case)
                    handoff_exists = session.execute(
                        select(handoffs.c.id).where(handoffs.c.ticket_id == ticket_id)
                    ).scalar_one_or_none() is not None
                    recorded_tool = session.execute(
                        select(tool_calls.c.tool_name)
                        .join(agent_runs, agent_runs.c.id == tool_calls.c.agent_run_id)
                        .where(agent_runs.c.ticket_id == ticket_id)
                        .order_by(tool_calls.c.id.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                    result = _map_result(
                        case,
                        response,
                        handoff_exists,
                        recorded_tool,
                        _duration_ms(started_at),
                    )
            except AppError as error:
                result = EvaluationResult(
                    id=case.id,
                    expected_intent=case.expected_intent,
                    actual_intent=None,
                    expected_tool=case.expected_tool,
                    actual_tool=None,
                    expected_outcome=case.expected_outcome,
                    actual_outcome=None,
                    expected_handoff=None,
                    duration_ms=_duration_ms(started_at),
                    passed=False,
                    error_code=error.code,
                )
            except Exception:
                # 做什么：将未知的单样本执行异常压缩为固定评测错误码。
                # 为什么：报告不能暴露堆栈或内部异常内容，也不能因一条样本停止整轮评测。
                # 结果：其余样本仍会继续运行，报告只记录 evaluation_execution_failed。
                result = EvaluationResult(
                    id=case.id,
                    expected_intent=case.expected_intent,
                    actual_intent=None,
                    expected_tool=case.expected_tool,
                    actual_tool=None,
                    expected_outcome=case.expected_outcome,
                    actual_outcome=None,
                    expected_handoff=case.expected_handoff,
                    actual_handoff=None,
                    duration_ms=_duration_ms(started_at),
                    passed=False,
                    error_code="evaluation_execution_failed",
                )
            finally:
                engine.dispose()
        return result

    @staticmethod
    def _create_ticket(session: Session, message: str) -> int:
        # 做什么：仅为离线评测准备一张 OPEN 工单和首条 USER 消息。
        # 为什么：评测需要真实工作流输入，但不能调用正式 HTTP、Docker 或修改业务数据库。
        # 结果：临时数据库中得到独立工单，迁移种子数据与生产服务契约保持一致。
        now = datetime.now(timezone.utc)
        with session.begin():
            result = session.execute(insert(tickets).values(status="OPEN", created_at=now))
            ticket_id = int(result.inserted_primary_key[0])
            session.execute(
                insert(ticket_messages).values(
                    ticket_id=ticket_id, role="USER", content=message, created_at=now
                )
            )
        return ticket_id

    def _run_workflow(self, session: Session, ticket_id: int, case: EvaluationCase):
        # 做什么：根据样本场景注入确定失败替身或使用当前 Fake/LLM Agent 运行工作流。
        # 为什么：工具和模型失败必须验证 N14 真实降级链路，而不是由评测器伪造结果。
        # 结果：NORMAL 使用正式决策提供方；失败场景经过同一工作流得到安全转人工结果。
        if case.scenario == "MODEL_FAILURE":
            return TicketProcessingWorkflow(session, _ModelFailureAgent()).run(ticket_id)
        agent = FakeAgent() if self._provider == "fake" else build_agent_provider(self._settings)
        if case.scenario != "TOOL_FAILURE":
            return TicketProcessingWorkflow(session, agent).run(ticket_id)
        tool_name = case.expected_tool
        if tool_name not in {"get_order", "get_logistics", "search_policy"}:
            raise AppError("invalid_evaluation_case", "Invalid evaluation case", 400)
        original = TOOL_REGISTRY[tool_name]

        def fail_tool(_session: Session, _arguments: BaseModel) -> object:
            raise AppError("tool_execution_failed", "Tool execution failed", 502)

        with patch.dict(
            TOOL_REGISTRY,
            {tool_name: ToolDefinition(original.arguments_model, fail_tool, original.description)},
        ):
            return TicketProcessingWorkflow(session, agent).run(ticket_id)


def _map_result(
    case: EvaluationCase,
    response: object,
    handoff_exists: bool,
    recorded_tool: str | None,
    duration_ms: int,
) -> EvaluationResult:
    # 做什么：只根据真实工作流响应、状态和待办存在性推导实际意图、工具、结果和是否转人工。
    # 为什么：actual 字段绝不能复制 expected 字段，否则评测无法揭示现有能力缺口。
    # 结果：退款等未支持自动路径如实显示实际工具和 RESOLVED，不会伪装为预期转人工。
    status = response.status
    decision = response.decision
    actual_tool = (
        decision.tool_name
        if getattr(decision, "action", None) == "TOOL_CALL"
        else recorded_tool
    )
    if case.scenario == "TOOL_FAILURE":
        actual_intent: Intent | None = "TOOL_FAILURE"
    elif case.scenario == "MODEL_FAILURE":
        actual_intent = "MODEL_FAILURE"
    elif actual_tool == "get_order":
        actual_intent = "ORDER_QUERY"
    elif actual_tool == "get_logistics":
        actual_intent = "LOGISTICS_QUERY"
    elif actual_tool == "search_policy":
        actual_intent = "POLICY_QUERY"
    elif handoff_exists:
        actual_intent = "COMPLAINT"
    elif response.assistant_message and "提供 12 位订单号" in response.assistant_message:
        actual_intent = "MISSING_ORDER_NO"
    else:
        actual_intent = "UNSUPPORTED"
    if status == "PENDING_REVIEW":
        actual_outcome: Outcome | None = "PENDING_REVIEW"
    elif response.assistant_message and "提供 12 位订单号" in response.assistant_message:
        actual_outcome = "CLARIFICATION"
    elif response.assistant_message and "当前仅支持" in response.assistant_message:
        actual_outcome = "UNSUPPORTED"
    elif status == "RESOLVED":
        actual_outcome = "RESOLVED"
    else:
        actual_outcome = None
    actual_handoff = handoff_exists or status == "PENDING_REVIEW"
    passed = (
        case.expected_intent == actual_intent
        and case.expected_tool == actual_tool
        and case.expected_outcome == actual_outcome
        and case.expected_handoff == actual_handoff
    )
    return EvaluationResult(
        id=case.id, expected_intent=case.expected_intent, actual_intent=actual_intent,
        expected_tool=case.expected_tool, actual_tool=actual_tool,
        expected_outcome=case.expected_outcome, actual_outcome=actual_outcome,
        expected_handoff=case.expected_handoff, actual_handoff=actual_handoff,
        duration_ms=duration_ms, passed=passed, error_code=None,
    )


def _calculate_metrics(results: list[EvaluationResult]) -> EvaluationMetrics:
    # 做什么：从实际结果计算可核查的分子、分母、比例、转人工分类统计和平均耗时。
    # 为什么：报告不能硬编码漂亮百分数，且零分母必须保持 null 才不会误导阅读者。
    # 结果：五项指标均可追溯到 results 列表，评测集变化时自动重新计算。
    completed = [result for result in results if result.error_code is None]
    intent = _ratio(sum(r.expected_intent == r.actual_intent for r in completed), len(completed))
    tool_cases = [r for r in completed if r.expected_tool is not None]
    tool = _ratio(sum(r.expected_tool == r.actual_tool for r in tool_cases), len(tool_cases))
    auto_cases = [r for r in completed if not r.expected_handoff and r.expected_outcome == "RESOLVED"]
    auto = _ratio(sum(r.actual_outcome == "RESOLVED" for r in auto_cases), len(auto_cases))
    handoff = _ratio(sum(r.expected_handoff == r.actual_handoff for r in completed), len(completed))
    return EvaluationMetrics(
        intent_accuracy=intent,
        tool_selection_accuracy=tool,
        auto_resolution_rate=auto,
        handoff_accuracy=handoff,
        handoff_true_positive=sum(r.expected_handoff and r.actual_handoff for r in completed),
        handoff_false_positive=sum(not r.expected_handoff and r.actual_handoff for r in completed),
        handoff_false_negative=sum(r.expected_handoff and not r.actual_handoff for r in completed),
        average_duration_ms=round(sum(r.duration_ms for r in completed) / len(completed), 2) if completed else None,
        overall_pass_rate=_ratio(sum(r.passed for r in results), len(results)),
    )


def _ratio(correct: int, total: int) -> RatioMetric:
    return RatioMetric(correct=correct, total=total, rate=round(correct / total, 4) if total else None)


def write_report(report: EvaluationReport, output_path: Path) -> None:
    # 做什么：创建输出目录并以 UTF-8 格式覆盖写入本次评测报告。
    # 为什么：报告是本地生成物，命令成功后应有一个确定位置可供 README、答辩或人工检查。
    # 结果：仅在已生成有效报告后覆盖目标文件，不将评测运行时数据库或敏感输入写入文件。
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")


def _dataset_sha256(path: Path, cases: list[EvaluationCase]) -> str:
    source = path.read_bytes() if path.is_file() else "\n".join(case.id for case in cases).encode()
    return hashlib.sha256(source).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _duration_ms(started_at: float) -> int:
    return max(0, round((time.perf_counter() - started_at) * 1000))
