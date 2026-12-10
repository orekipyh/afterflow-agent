from pathlib import Path


PROJECT_ROOT = Path(__file__).parent.parent


def test_demo_scripts_exist_and_reference_current_api_contract() -> None:
    # 做什么：读取四个本地演示脚本并检查其使用的关键接口与默认端口。
    # 为什么：交付脚本不经过 Python 类型系统，静态契约测试能防止文档与 API 漂移。
    # 结果：用户复制 README 命令后会命中当前服务地址和实际存在的路由。
    scripts = {
        "smoke.ps1": ["http://127.0.0.1:18001", "/health", "/api/v1/orders/202511150001", "/api/v1/policies/search"],
        "demo-logistics.ps1": ["/process", "/trace", "202511150001"],
        "demo-refund.ps1": ["/refund-requests", "X-Reviewer-Token", "REVIEWER_API_TOKEN"],
        "demo-complaint.ps1": ["/internal/tickets/", "/handoffs", "/trace"],
    }
    for script_name, expected_fragments in scripts.items():
        content = (PROJECT_ROOT / "scripts" / script_name).read_text(encoding="utf-8")
        for fragment in expected_fragments:
            assert fragment in content


def test_delivery_docs_match_compose_port_and_do_not_embed_secrets() -> None:
    # 做什么：检查交付文档和配置模板中的端口、前端地址与秘密占位符。
    # 为什么：陌生开发者依赖这些文件启动项目，过期端口或真实密钥会导致无法运行或泄露。
    # 结果：README、Compose 与配置模板对外说明一致，所有密钥均保持安全占位。
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    environment = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "http://127.0.0.1:18001" in readme
    assert "http://127.0.0.1:5173/" in readme
    assert '"18001:8000"' in compose
    assert "AGENT_PROVIDER=fake" in environment
    assert "TOOL_MAX_ATTEMPTS=3" in environment
    assert "replace_with_local_reviewer_token" in environment
    assert "LLM_API_KEY=" in environment
