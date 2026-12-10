import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_require_app_name(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # 做什么：移除 APP_NAME 环境变量，并指定一个不存在的 .env 文件。
    # 为什么：需要模拟“没有提供必填配置”的真实启动场景。
    # 结果：创建 Settings 时抛出 ValidationError，避免服务带着错误配置运行。
    monkeypatch.delenv("APP_NAME", raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=tmp_path / "missing.env")


@pytest.mark.parametrize("value", ["0", "4", "not-a-number"])
def test_settings_reject_invalid_tool_max_attempts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    value: str,
) -> None:
    # 做什么：分别提供过小、过大和非整数的工具重试次数配置。
    # 为什么：重试上限必须在启动时固定为一到三，不能在运行中出现无限或无效执行次数。
    # 结果：错误配置创建 Settings 时抛出 ValidationError。
    monkeypatch.setenv("APP_NAME", "AfterFlow Test")
    monkeypatch.setenv("TOOL_MAX_ATTEMPTS", value)

    with pytest.raises(ValidationError):
        Settings(_env_file=tmp_path / "missing.env")
