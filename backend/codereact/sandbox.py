"""子进程执行器：把模型写的代码放到一个受限进程里跑，再把结果收回来。

为什么必须是独立进程（而不是线程 / 协程）：
- 线程无法被强杀，一个死循环会把整个 MCP server 拖住；协程更是连超时都拦不住
  同步阻塞代码；
- `os._exit` / C 扩展崩溃只会带走子进程；
- 资源限制（CPU、内存、文件大小）只能按进程设置。

隔离强度：**软沙箱**。这里做了 CPU/内存/文件大小上限、默认禁网禁子进程、
断开会话（start_new_session）以便超时能整组杀掉。真实生产请再套一层容器
（无网络、只读根文件系统、独立 uid、cgroup），本模块挡不住刻意逃逸。
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import RESULT_FILENAME
from .config import get_artifact_dir

__all__ = [
    "run_code",
    "list_artifacts",
    "find_artifact",
    "cleanup_old_runs",
    "RunResult",
    "BACKEND_ROOT",
]

# 单次运行的上限：超时上限 120 秒（再长就不该在一次对话里做）
MAX_TIMEOUT_SECONDS = 120
# 内存上限（字节）：默认 2GB —— 低于这个值 pandas 导入都可能失败
DEFAULT_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
# 单个产物文件的上限（字节）
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
# 父进程最多保留多少 stderr（子进程写多少都只留尾部，防止 communicate 缓冲被打爆）
MAX_STDERR_CHARS = 8000
# run 目录默认保留时长（小时）与数量上限；产物要留久请自行拷走或调大
DEFAULT_RETENTION_HOURS = 24.0
DEFAULT_MAX_RUNS = 100

# 后端根目录：子进程要靠它把 codereact 包 import 进来
BACKEND_ROOT = Path(__file__).resolve().parent.parent


class RunResult(dict):
    """运行结果（dict 子类，便于直接 json 序列化与按 key 取用）"""

    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))


def _apply_limits(cpu_seconds: int, memory_bytes: int) -> None:
    """在子进程里设置资源上限；任一项不被内核支持就跳过（macOS 上 RLIMIT_AS 常被限制）"""
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_ARTIFACT_BYTES, MAX_ARTIFACT_BYTES))
    except Exception:
        pass


def _child_env(artifact_dir: Path) -> dict[str, str]:
    """子进程环境：只留必要项，避免把 LLM 密钥之类的变量带进可执行代码的世界"""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    # 数据库连接相关配置要带过去（只读账号；LLM/搜索密钥不带）
    for key in os.environ:
        if key.startswith(("CODEREACT_", "TEXTTOSQL_")) or key == "APP_DATABASE_URL":
            env[key] = os.environ[key]
    existing = os.environ.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(BACKEND_ROOT) + (os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # matplotlib 之类没有显示设备，统一用无头后端；字体缓存也只准写进产物目录
    # （沙箱的写侧是产物目录白名单，写 ~/.cache 会被拦）
    env["MPLBACKEND"] = "Agg"
    env["MPLCONFIGDIR"] = str(artifact_dir / ".mplconfig")
    env["CODEREACT_ARTIFACT_DIR"] = str(artifact_dir)
    return env


def _scan_artifacts(run_dir: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not run_dir.exists():
        return items
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(run_dir)
        if any(part.startswith(".") for part in rel.parts):
            # 隐藏文件不当产物：结果协议文件（.run_result.json）、matplotlib 字体缓存等
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {
                "name": str(path.relative_to(run_dir)),
                "size_bytes": stat.st_size,
                "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            }
        )
    return items


def run_code(
    code: str,
    timeout_s: int = 30,
    *,
    session_id: str | None = None,
) -> RunResult:
    """执行一段代码并收集结果；任何失败都变成结果里的字段，绝不抛异常。

    不抛异常是硬要求：调用链上连着 MCP 与 ReAct 图，抛出去会作废整轮回答
    （与 app/sqlcodeorchestrator/sql/tools.py 顶部那条约定是同一条规矩）。

    session_id：远端服务按会话隔离产物视图；不传时沿用「本进程 = 一个会话」。
    """
    try:
        timeout = max(1, min(int(timeout_s), MAX_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        timeout = 30
    cleanup_old_runs()
    run_id = uuid.uuid4().hex[:12]
    artifact_dir = get_artifact_dir() / ("run-" + run_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    # 归属元数据落盘：进程内会话字典重启即失效、多 worker 也不共享，
    # 下载端点需要一份不依赖进程状态的凭据来做会话归属校验。
    # 隐藏文件不会被 _scan_artifacts 当成产物，也不会进模型上下文。
    session_key = _session_key(session_id)
    if session_key:
        try:
            (artifact_dir / ".session").write_text(session_key, encoding="utf-8")
        except OSError:
            pass  # 写不上就当无归属凭据，下载端点会拒绝；不让一次落盘失败打断执行
    # 登记目录名而不是 run_id：_run_dirs 拿它拼路径，两者必须同一个口径
    _register_session_run(artifact_dir.name, session_id)

    # run_id 只由父进程持有：子进程只需要代码与产物目录，回传结果里也不带它
    payload = json.dumps({"code": code, "artifact_dir": str(artifact_dir)})
    command = [sys.executable, "-m", "codereact.runner"]
    started = time.perf_counter()

    def _preexec() -> None:  # 在子进程 fork 之后、exec 之前执行
        _apply_limits(timeout + 5, DEFAULT_MEMORY_BYTES)

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err_file:

        def _stderr_tail() -> str:
            """stderr 走临时文件而不是 PIPE：子进程往 stderr 灌多少都不会撑爆父进程内存"""
            try:
                err_file.seek(0)
                return err_file.read()[-MAX_STDERR_CHARS:]
            except OSError:
                return ""

        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err_file,
                text=True,
                cwd=str(artifact_dir),
                env=_child_env(artifact_dir),
                start_new_session=True,
                preexec_fn=_preexec,
            )
        except Exception as exc:
            return RunResult(
                ok=False,
                error="无法启动沙箱子进程：%s" % exc,
                stdout="",
                result={},
                artifacts=[],
                run_id=run_id,
                duration_ms=0,
            )

        try:
            stdout, _ = proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            # start_new_session=True 时 pgid == pid，整组杀掉，避免用户代码起的东西残留
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            return RunResult(
                ok=False,
                error="执行超时（超过 %d 秒），请缩小数据范围或减少计算量" % timeout,
                stdout="",
                result={},
                artifacts=_scan_artifacts(artifact_dir),
                run_id=run_id,
                duration_ms=int((time.perf_counter() - started) * 1000),
                timed_out=True,
            )

        duration_ms = int((time.perf_counter() - started) * 1000)
        parsed = _load_result(artifact_dir, stdout or "")
        if not parsed:
            return RunResult(
                ok=False,
                error="沙箱没有返回结果（退出码 %s）\n%s" % (proc.returncode, _stderr_tail()),
                stdout="",
                result={},
                artifacts=_scan_artifacts(artifact_dir),
                run_id=run_id,
                duration_ms=duration_ms,
            )

        parsed.setdefault("ok", False)
        parsed["artifacts"] = _scan_artifacts(artifact_dir)
        parsed["run_id"] = run_id
        parsed["duration_ms"] = parsed.get("duration_ms") or duration_ms
        if parsed.get("ok") is False:
            tail = _stderr_tail().strip()
            if tail:
                parsed["stderr"] = tail
        return RunResult(**parsed)


def _load_result(artifact_dir: Path, stdout: str) -> dict[str, Any]:
    """按文件协议读结果（首选），读不到再退回解析 stdout（兼容旧协议）。

    优先文件协议的原因见 __init__.RESULT_FILENAME：用户代码可以往 fd 1 写垃圾，
    stdout 一旦被污染，整次运行就只能报「不是合法 JSON」，而文件协议不受影响。
    """
    for source in ("file", "stdout"):
        raw = ""
        if source == "file":
            try:
                raw = (artifact_dir / RESULT_FILENAME).read_text(encoding="utf-8")
            except OSError:
                continue
        else:
            raw = stdout
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


# 本进程内创建过的 run 目录名，新的在后。分两组：
# - _SESSION_RUNS：不传 session_id 的调用（stdio 外部客户端），沿用原来
#   「一个进程 = 一个会话」的语义，既有测试也靠这个变量模拟换会话；
# - _SESSION_RUNS_BY_ID：远端服务按 session_id 分组，一个进程服务多个用户时
#   各会话只看得到自己创建的产物，不会串到别的对话。
# run 目录本身仍是全局唯一的 run-<hex>，不需要改路径结构。
_SESSION_LOCK = threading.Lock()
_SESSION_RUNS: list[str] = []
_SESSION_RUNS_BY_ID: dict[str, list[str]] = {}
_SESSION_ID_MAX_LEN = 128


def _session_key(session_id: str | None) -> str:
    """把客户端给的会话标识规范成安全的字典键（不用于拼路径，仍防一手注入）。"""
    key = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (session_id or "").strip())
    return key[:_SESSION_ID_MAX_LEN]


def _register_session_run(run_id: str, session_id: str | None = None) -> None:
    key = _session_key(session_id)
    with _SESSION_LOCK:
        if key:
            _SESSION_RUNS_BY_ID.setdefault(key, []).append(run_id)
        else:
            _SESSION_RUNS.append(run_id)


def _run_dirs(all_runs: bool, session_id: str | None = None) -> list[Path]:
    root = get_artifact_dir()
    if not root.exists():
        return []
    if all_runs:
        names = sorted((p.name for p in root.iterdir() if p.is_dir()), reverse=True)
    else:
        key = _session_key(session_id)
        with _SESSION_LOCK:
            runs = _SESSION_RUNS_BY_ID.get(key, []) if key else _SESSION_RUNS
            names = list(reversed(runs))
    return [root / name for name in names if (root / name).is_dir()]


def cleanup_old_runs() -> None:
    """机会式清理：超龄或超额的 run 目录直接删掉（每次 run_code 顺手做一次）。

    删除是刻意的：产物要留久请自行拷走，或调大 CODEREACT_RETENTION_HOURS /
    CODEREACT_MAX_RUNS（保留时长 <= 0 表示不限时长，只按数量上限删）。
    """
    root = get_artifact_dir()
    if not root.exists():
        return
    try:
        retention_hours = float(os.getenv("CODEREACT_RETENTION_HOURS", "") or DEFAULT_RETENTION_HOURS)
    except ValueError:
        retention_hours = DEFAULT_RETENTION_HOURS
    try:
        max_runs = int(os.getenv("CODEREACT_MAX_RUNS", "") or DEFAULT_MAX_RUNS)
    except ValueError:
        max_runs = DEFAULT_MAX_RUNS

    # run-<hex> 名字不按时间有序，按 mtime 排序后从最老的开始删
    runs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
    cutoff = time.time() - retention_hours * 3600 if retention_hours > 0 else None
    while runs and (len(runs) > max_runs or (cutoff is not None and runs[0].stat().st_mtime < cutoff)):
        shutil.rmtree(runs.pop(0), ignore_errors=True)


def list_artifacts(
    *, all_runs: bool = False, session_id: str | None = None
) -> list[dict[str, Any]]:
    """本次会话的产物清单（新的在前）；all_runs=True 才翻历史 run。

    默认只看本会话创建的 run：产物目录是全局共享目录，默认全量列出等于把
    上一个会话（可能是别的用户）的文件暴露给现在的模型。
    session_id 不传时是「本进程单会话」（stdio 外部客户端）；容器里的 HTTP 服务
    必须由调用方传，否则所有用户会话会共用同一份清单。
    """
    items: list[dict[str, Any]] = []
    for run_dir in _run_dirs(all_runs, session_id):
        for item in _scan_artifacts(run_dir):
            items.append({"run_id": run_dir.name, **item})
    return items


def find_artifact(
    name: str, *, all_runs: bool = False, session_id: str | None = None
) -> Path | None:
    """按文件名找产物，从最新一次运行往回找；默认只搜本会话的 run（同 list_artifacts）"""
    filename = Path(str(name)).name
    if not filename or filename in (".", ".."):
        return None
    for run_dir in _run_dirs(all_runs, session_id):
        for path in run_dir.rglob(filename):
            rel = path.relative_to(run_dir)
            if path.is_file() and not any(part.startswith(".") for part in rel.parts):
                return path
    return None
