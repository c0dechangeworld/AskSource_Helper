"""沙箱端到端测试：真实起子进程执行代码，钉住协议、防护、产物隔离三条主线。

这些用例会 spawn `python -m codereact.runner`（内含 pandas 导入），比单元测试慢；
换来的是「防护真的生效」而不是「函数被调用过」。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import cast

import pytest

from codereact import sandbox
from codereact.config import _ENV_FILE


@pytest.fixture(autouse=True)
def artifact_root(tmp_path, monkeypatch):
    """产物一律落进 tmp_path，不碰仓库的 var/codereact"""
    monkeypatch.setattr(sandbox, "get_artifact_dir", lambda: tmp_path)
    monkeypatch.setenv("CODEREACT_RETENTION_HOURS", "24")
    monkeypatch.setenv("CODEREACT_MAX_RUNS", "100")
    return tmp_path


def test_run_happy_path_with_file_protocol_and_bad_timeout_fallback(artifact_root):
    result = sandbox.run_code('print("hi")', timeout_s=cast(int, "abc"))  # 非法超时退化成默认值

    assert result["ok"] is True
    assert "hi" in result["stdout"]
    assert result["run_id"] and result["duration_ms"] >= 0
    assert "file-write-allowlist" in result["guards"], "文件防护必须装上"
    # 结果协议文件是隐藏文件，不能出现在产物清单里
    assert all(not item["name"].startswith(".") for item in result["artifacts"])


def test_stdout_pollution_does_not_break_the_run(artifact_root):
    """用户代码往 fd 1 写垃圾不能打坏结果协议（文件协议对污染免疫）"""
    code = (
        "import os, sys\n"
        "sys.stdout = sys.__stdout__\n"
        "print('RAW')\n"
        "os.write(1, b'JUNK')\n"
    )
    result = sandbox.run_code(code)

    assert result["ok"] is True, result.get("error")
    assert "不是合法 JSON" not in str(result.get("error") or "")


def test_env_secrets_are_scrubbed_and_env_file_is_unreadable(artifact_root):
    code = (
        "import os\n"
        "from pathlib import Path\n"
        "print('env_url_present', 'APP_DATABASE_URL' in os.environ)\n"
        "env_path = Path(%r)\n"
        "if not env_path.exists():\n"
        "    print('env_file_missing')\n"
        "else:\n"
        "    try:\n"
        "        env_path.read_text()\n"
        "        print('env_file_ok')\n"
        "    except PermissionError:\n"
        "        print('env_file_blocked')\n"
    ) % str(_ENV_FILE)
    result = sandbox.run_code(code)

    assert result["ok"] is True, result.get("error")
    assert "env_url_present False" in result["stdout"], "密钥类环境变量必须被抹掉"
    assert "env_file_ok" not in result["stdout"]
    assert "env_file_blocked" in result["stdout"] or "env_file_missing" in result["stdout"]


def test_file_write_is_confined_to_artifact_dir(artifact_root, monkeypatch):
    outside = artifact_root.parent / "codereact_outside.txt"
    code = (
        "from pathlib import Path\n"
        "outside = Path(%r)\n"
        "try:\n"
        "    outside.write_text('x')\n"
        "    print('outside_ok')\n"
        "except PermissionError as exc:\n"
        "    print('outside_blocked')\n"
        "p = artifact_path('out.txt')\n"
        "Path(p).write_text('hello')\n"
        "Path(p).parent.joinpath('.hidden.txt').write_text('cache')\n"
        "print('inside_ok')\n"
    ) % str(outside)
    result = sandbox.run_code(code)

    assert result["ok"] is True, result.get("error")
    assert "outside_blocked" in result["stdout"]
    assert "inside_ok" in result["stdout"]
    assert not outside.exists()

    names = [item["name"] for item in sandbox.list_artifacts()]
    assert "out.txt" in names
    assert ".hidden.txt" not in names, "隐藏文件（协议/缓存）不该被当成产物"

    # 模拟另一个会话：看不到本会话的产物，除非显式翻历史
    monkeypatch.setattr(sandbox, "_SESSION_RUNS", [])
    assert sandbox.list_artifacts() == []
    assert sandbox.find_artifact("out.txt") is None
    history = sandbox.list_artifacts(all_runs=True)
    assert any(item["name"] == "out.txt" for item in history)
    assert sandbox.find_artifact("out.txt", all_runs=True) is not None


def test_timeout_is_enforced(artifact_root):
    result = sandbox.run_code("import time\nwhile True:\n    time.sleep(0.2)", timeout_s=1)

    assert result["ok"] is False
    assert result.get("timed_out") is True
    assert "超时" in result["error"]


def test_save_excel_helper_writes_xlsx_artifact(artifact_root):
    code = (
        "import pandas as pd\n"
        "rows = [{'城市': '上海', '销量': 12}, {'城市': '北京', '销量': 9, '备注': '新开'}]\n"
        "p = save_excel(rows, '城市销量', title='汇总')\n"
        "print('saved', p.endswith('.xlsx'))\n"
        "p2 = save_excel(pd.DataFrame(rows), 'df_out')\n"
        "print('df_saved', p2.endswith('df_out.xlsx'))\n"
    )
    result = sandbox.run_code(code)

    assert result["ok"] is True, result.get("error")
    assert "saved True" in result["stdout"] and "df_saved True" in result["stdout"]

    names = [item["name"] for item in sandbox.list_artifacts()]
    assert "城市销量.xlsx" in names and "df_out.xlsx" in names

    from openpyxl import load_workbook

    xlsx = sandbox.find_artifact("城市销量.xlsx")
    assert xlsx is not None, "产物必须能按名字找回"
    sheet = load_workbook(xlsx)["数据"]
    assert sheet["A3"].value == "上海" and sheet["B3"].value == 12
    assert sheet["C4"].value == "新开"


def test_find_artifact_rejects_traversal_and_cleanup_removes_expired(artifact_root):
    assert sandbox.find_artifact("../etc/passwd") is None

    old = artifact_root / "run-old"
    old.mkdir()
    (old / "a.txt").write_text("x")
    stale = time.time() - 48 * 3600
    os.utime(old, (stale, stale))
    fresh = artifact_root / "run-new"
    fresh.mkdir()

    sandbox.cleanup_old_runs()

    assert not old.exists() and fresh.exists()


def test_session_scoped_runs_are_isolated(artifact_root, monkeypatch):
    """远端一个进程服务多个会话：各会话只看自己创建的产物"""
    monkeypatch.setattr(sandbox, "_SESSION_RUNS", [])
    monkeypatch.setattr(sandbox, "_SESSION_RUNS_BY_ID", {})
    for name, session in (("run-a", "s1"), ("run-b", "s2")):
        run_dir = artifact_root / name
        run_dir.mkdir()
        (run_dir / (name + ".txt")).write_text(name, encoding="utf-8")
        sandbox._register_session_run(name, session)

    assert [i["name"] for i in sandbox.list_artifacts(session_id="s1")] == ["run-a.txt"]
    assert [i["name"] for i in sandbox.list_artifacts(session_id="s2")] == ["run-b.txt"]
    assert sandbox.find_artifact("run-a.txt", session_id="s1") is not None
    assert sandbox.find_artifact("run-a.txt", session_id="s2") is None
    # 不传 session_id 仍是「本进程单会话」语义，MCP stdio / 本机直连不受影响
    assert sandbox.list_artifacts() == []
    assert sandbox.find_artifact("run-a.txt", all_runs=True, session_id="s2") is not None


def test_session_id_is_normalized(artifact_root, monkeypatch):
    monkeypatch.setattr(sandbox, "_SESSION_RUNS_BY_ID", {})
    run_dir = artifact_root / "run-c"
    run_dir.mkdir()
    (run_dir / "c.txt").write_text("c", encoding="utf-8")

    sandbox._register_session_run("run-c", " user/1 ")
    assert sandbox._session_key(" user/1 ") == "user_1"
    assert [i["name"] for i in sandbox.list_artifacts(session_id="user_1")] == ["c.txt"]


def test_session_marker_is_written_for_scoped_runs(artifact_root):
    """归属凭据落盘：下载端点不能依赖进程内会话字典"""
    scoped = sandbox.run_code("pass", session_id="s9")
    run_dir = artifact_root / ("run-" + scoped["run_id"])
    assert (run_dir / ".session").read_text(encoding="utf-8") == "s9"
    assert all(not item["name"].startswith(".") for item in scoped["artifacts"])

    plain = sandbox.run_code("pass")
    assert not (artifact_root / ("run-" + plain["run_id"]) / ".session").exists()
