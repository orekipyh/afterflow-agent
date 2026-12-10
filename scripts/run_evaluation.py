import argparse
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
# 做什么：把项目根目录放到脚本解释器的模块搜索路径首位。
# 为什么：直接执行 scripts 下的文件时，Python 默认不会把项目根目录作为 app 包来源。
# 结果：开发者可从项目根目录运行命令，而不需要额外设置 PYTHONPATH。
sys.path.insert(0, str(PROJECT_ROOT))

from app.evaluation import EvaluationRunner, load_cases, write_report  # noqa: E402


def parse_arguments() -> argparse.Namespace:
    """解析离线评测命令行参数。"""

    parser = argparse.ArgumentParser(description="Run AfterFlow offline evaluation.")
    parser.add_argument("--provider", choices=("fake", "llm"), default="fake")
    parser.add_argument("--dataset", default="evaluation/cases.jsonl")
    parser.add_argument("--output", default="artifacts/evaluation-report.json")
    parser.add_argument("--max-cases", type=int)
    arguments = parser.parse_args()
    if arguments.max_cases is not None and arguments.max_cases <= 0:
        parser.error("--max-cases must be a positive integer")
    return arguments


def main() -> int:
    """执行评测，并只在完整报告生成后写入输出文件。"""

    arguments = parse_arguments()
    dataset_path = (PROJECT_ROOT / arguments.dataset).resolve()
    output_path = (PROJECT_ROOT / arguments.output).resolve()
    try:
        cases = load_cases(dataset_path)
        if arguments.max_cases is not None:
            cases = cases[: arguments.max_cases]
        if not cases:
            raise ValueError("Evaluation dataset contains no cases")
        report = EvaluationRunner(provider=arguments.provider).run(cases, dataset_path)
    except (ValueError, OSError) as error:
        print(f"Evaluation failed: {error}", file=sys.stderr)
        return 1

    write_report(report, output_path)
    metrics = report.metrics
    print(f"Dataset cases: {report.total_cases}")
    print(f"Provider: {report.provider}; model: {report.model or 'none'}")
    print(f"Intent accuracy: {metrics.intent_accuracy.rate}")
    print(f"Tool selection accuracy: {metrics.tool_selection_accuracy.rate}")
    print(f"Auto resolution rate: {metrics.auto_resolution_rate.rate}")
    print(f"Handoff accuracy: {metrics.handoff_accuracy.rate}")
    print(f"Overall pass rate: {metrics.overall_pass_rate.rate}")
    print(f"Report: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
