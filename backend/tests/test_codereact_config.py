"""codereact 配置：自己的 .env 加载与「进程环境优先」的优先级。"""

from __future__ import annotations

import os

from codereact import config


def test_env_file_defaults_to_codereact_dir():
    """默认读 codereact/.env，不再蹭主服务的 app/.env"""
    assert config._ENV_FILE.parent == config._BACKEND_ROOT / "codereact"
    assert config._ENV_FILE.name == ".env"


def test_load_env_fills_missing_and_keeps_process_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释行\nCODEREACT_TOKEN=from-file\nCODEREACT_MCP_PORT=9000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEREACT_TOKEN", "from-process")
    monkeypatch.delenv("CODEREACT_MCP_PORT", raising=False)

    values = config.load_env(env_file)

    assert values["CODEREACT_MCP_PORT"] == "9000"
    # 已经存在的真实环境变量（容器注入）不被文件覆盖
    assert os.environ["CODEREACT_TOKEN"] == "from-process"
    assert os.environ["CODEREACT_MCP_PORT"] == "9000"


def test_load_env_can_override_when_explicitly_asked(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("CODEREACT_TOKEN=from-file\n", encoding="utf-8")
    monkeypatch.setenv("CODEREACT_TOKEN", "from-process")

    config.load_env(env_file, override=True)

    assert os.environ["CODEREACT_TOKEN"] == "from-file"


def test_setting_reads_file_without_load_env_and_env_wins(tmp_path, monkeypatch):
    """配置解析不依赖「入口先 load_env」这个时序：文件值直接可用，进程环境优先"""
    env_file = tmp_path / ".env"
    env_file.write_text("CODEREACT_DATABASE_URL=from-file\n", encoding="utf-8")
    monkeypatch.setattr(config, "_ENV_FILE", env_file)
    monkeypatch.delenv("CODEREACT_DATABASE_URL", raising=False)

    assert config._setting("CODEREACT_DATABASE_URL") == "from-file"

    monkeypatch.setenv("CODEREACT_DATABASE_URL", "from-process")
    assert config._setting("CODEREACT_DATABASE_URL") == "from-process"
