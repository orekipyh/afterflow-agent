# 离线评测集

每行 JSONL 是一条独立工单样本，字段包括稳定的 `id`、不含敏感信息的 `message`、预期意图、预期工具、预期处理结果、是否预期转人工和执行场景。

`cases.jsonl` 是至少 30 条的正式评测集；`small-cases.jsonl` 用于快速自动化测试。`NORMAL` 运行当前工作流，`TOOL_FAILURE` 注入确定的只读工具失败，`MODEL_FAILURE` 注入确定的模型失败，用于验证 N14 的安全转人工。

指标由实际工作流结果计算：意图准确率、工具选择准确率、自动解决率、转人工准确率和整体通过率。退款请求等当前尚未进入 N11 自动退款流程的能力缺口会如实显示为未通过，而不会伪造成功结果。

```powershell
.\.venv\Scripts\python.exe scripts\run_evaluation.py --provider fake
```
