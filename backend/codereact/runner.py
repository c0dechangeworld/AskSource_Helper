"""沙箱子进程入口：接收 JSON 载荷 → 执行模型写的代码 → 回传 JSON 结果。

这个文件只该被 sandbox.spawn 拉起（`python -m codereact.runner`），
不要 import 进 server 进程 —— 那里的 stdout 是 MCP 的 JSON-RPC 帧。

**这是"软沙箱"，不是安全边界。** 纯 Python 拦不住 `os._exit`、C 扩展里的 syscall、
或者把数据编码进异常信息。真正的隔离依赖外层容器（无网 / 只读挂载 / 独立 uid），
本文件负责的是：默认情况下让代码走不到网络与子进程、读不到密钥文件、只能写产物目录、
限制资源，以及把「用户代码的输出」和「协议层的结果」彻底分开（结果走文件协议，
用户代码往 fd 1 写什么都打不坏它）。
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import date, datetime, time as dt_time
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any

from . import RESULT_FILENAME

# 用户代码的 stdout 上限：回传给模型的文本有成本，几万行 print 会永久留在上下文里
STDOUT_LIMIT = 8000
# 结构化结果（emit 出来的东西）上限
RESULT_LIMIT = 12000


class _CappedBuffer(StringIO):
    """超过上限就停止累积，但仍计入"被截断"标记"""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit
        self.truncated = False

    def write(self, s: str) -> int:  # type: ignore[override]
        remaining = self._limit - self.tell()
        if remaining <= 0:
            self.truncated = True
            return len(s)
        if len(s) > remaining:
            super().write(s[:remaining])
            self.truncated = True
            return len(s)
        return super().write(s)


def _install_file_guards(artifact_dir: Path) -> list[str]:
    """文件访问限制：读侧禁掉密钥类文件，写侧只允许落在本次产物目录。

    为什么读侧是黑名单而不是全禁：pandas / matplotlib 运行期会读自己的数据文件，
    全禁会把库一起废掉；软沙箱的重点是「密钥不外泄、产物不乱写」。
    黑名单目标是 basename 命中的 .env* / 私钥 / 云凭据，以及 ~/.ssh 这类目录。
    import 机制走 io.open_code，不在 patch 范围内，装库不受影响。
    """
    import builtins
    import io

    root = artifact_dir.resolve()
    denied_dirs = [Path(d).expanduser().resolve() for d in _DENIED_READ_DIRS]

    def _resolved(path: Any) -> Path:
        return Path(os.fspath(path)).expanduser().resolve()

    def _deny_read(path: Any) -> None:
        target = _resolved(path)
        if target.name in _DENIED_READ_NAMES or target.name.startswith(".env"):
            raise PermissionError("沙箱内禁止读取该文件（疑似密钥）：%s" % target.name)
        for base in denied_dirs:
            if target == base or base in target.parents:
                raise PermissionError("沙箱内禁止读取该目录下的文件：%s" % base)

    def _deny_write(path: Any) -> None:
        target = _resolved(path)
        if not (target == root or root in target.parents):
            raise PermissionError("沙箱内只允许写入产物目录，禁止写：%s" % target)

    def _check(path: Any, write: bool) -> None:
        if isinstance(path, int):  # 已打开的 fd 不重复检查
            return
        _deny_write(path) if write else _deny_read(path)

    def _is_write_mode(mode: str) -> bool:
        return any(ch in mode for ch in "wax+")

    original_open = builtins.open
    original_io_open = io.open
    original_os_open = os.open

    def _guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        _check(file, _is_write_mode(mode))
        return original_open(file, mode, *args, **kwargs)

    def _guarded_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        _check(file, _is_write_mode(mode))
        return original_io_open(file, mode, *args, **kwargs)

    def _guarded_os_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> Any:
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        _check(path, bool(flags & write_flags))
        return original_os_open(path, flags, mode, **kwargs)

    def _guarded_mutate(func: Any) -> Any:
        """os.remove / rename / makedirs 这类改文件系统的入口：目标必须在产物目录内"""

        def wrapper(target: Any, *args: Any, **kwargs: Any) -> Any:
            _deny_write(target)
            for extra in args:
                if isinstance(extra, (str, os.PathLike)):  # rename/replace 的目标路径
                    _deny_write(extra)
            return func(target, *args, **kwargs)

        return wrapper

    try:
        builtins.open = _guarded_open  # type: ignore[assignment]
        io.open = _guarded_io_open  # type: ignore[assignment]
        os.open = _guarded_os_open  # type: ignore[assignment]
        for name in ("remove", "unlink", "rmdir", "mkdir", "makedirs", "truncate", "rename", "replace"):
            if hasattr(os, name):
                setattr(os, name, _guarded_mutate(getattr(os, name)))
        return ["file-read-denylist", "file-write-allowlist"]
    except Exception:
        return []


# 读侧黑名单：basename 命中即拒
_DENIED_READ_NAMES = frozenset(
    {".netrc", ".git-credentials", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials"}
)
_DENIED_READ_DIRS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.docker", "~/.config/gcloud")


def _install_guards(artifact_dir: Path) -> list[str]:
    """装默认防护；返回生效的条目，便于在结果里如实声明「哪些没生效」。

    只 patch 运行期入口（而不是维护 import 黑/白名单）：`import` 受 sys.modules
    缓存影响，先加载过的模块再也拦不住，而函数级替换没有这个漏洞。

    网络不是一个孤零零的开关，而是**目的地址白名单**：只允许连目标库那一个
    host:port。全禁会把 q() 一起打死（pymysql 走的也是 socket.connect），
    而「只放行这一个」既保住了取数，也挡住了把数据外传。
    """
    import os
    import socket
    import subprocess

    applied: list[str] = []

    def blocked(*_: Any, **__: Any) -> Any:
        raise PermissionError("沙箱内禁止创建子进程与访问外部网络")

    # 允许的目的地：目标库（拿不到配置时就是空集，等于全禁）
    allowed: tuple[str, int] | None = None
    try:
        from codereact.config import get_database_config

        cfg = get_database_config()
        allowed = (cfg.host, int(cfg.port))
    except Exception:
        allowed = None

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def _is_allowed(address: Any) -> bool:
        if allowed is None:
            return False
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = str(address[0]), int(address[1])
            # 配置里写 localhost 时驱动可能解析成 127.0.0.1，两种都放行
            hosts = {allowed[0]}
            if allowed[0] in ("localhost", "127.0.0.1", "::1"):
                hosts |= {"localhost", "127.0.0.1", "::1"}
            return port == allowed[1] and host in hosts
        return False

    def guarded_connect(self: Any, address: Any) -> Any:
        if _is_allowed(address):
            return original_connect(self, address)
        raise PermissionError("沙箱内只允许连接目标数据库，禁止访问 %r" % (address,))

    def guarded_connect_ex(self: Any, address: Any) -> Any:
        if _is_allowed(address):
            return original_connect_ex(self, address)
        raise PermissionError("沙箱内只允许连接目标数据库，禁止访问 %r" % (address,))

    original_create_connection = socket.create_connection

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_allowed(address):
            raise PermissionError("沙箱内只允许连接目标数据库，禁止访问 %r" % (address,))
        return original_create_connection(address, *args, **kwargs)

    try:
        socket.socket.connect = guarded_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
        socket.create_connection = guarded_create_connection  # type: ignore[assignment]
        applied.append("network-allowlist")
    except Exception:
        pass

    # 起进程 / 执行外部命令
    try:
        for name in ("system", "popen", "fork", "forkpty", "execv", "execve", "execvp", "spawnv"):
            if hasattr(os, name):
                setattr(os, name, blocked)
        subprocess.Popen = blocked  # type: ignore[assignment]
        applied.append("subprocess")
    except Exception:
        pass

    # importlib.reload(os) 会把上面封掉的函数整套还原（实测会），一并堵上
    def blocked_reload(*_: Any, **__: Any) -> Any:
        raise PermissionError("沙箱内禁止 importlib.reload（它会还原被封禁的函数）")

    try:
        import importlib

        importlib.reload = blocked_reload  # type: ignore[assignment]
        applied.append("import-reload")
    except Exception:
        pass

    applied.extend(_install_file_guards(artifact_dir))
    return applied


def _json_default(value: Any) -> Any:
    """把驱动/库返回的类型转成 JSON 可序列化的形式"""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _build_namespace(artifact_dir: Path) -> dict[str, Any]:
    """给用户代码准备好的命名空间：取数、聚合、落产物各一个口子。"""
    from codereact import dataset

    stats: dict[str, Any] = {}
    sql_log: list[dict[str, Any]] = []

    def q(sql: str, limit: int = dataset.DEFAULT_ROW_LIMIT) -> list[dict[str, Any]]:
        """执行只读 SQL，返回 list[dict]（原值，不脱敏）"""
        rows = dataset.fetch_rows(sql, limit)
        sql_log.append({"sql": sql, "rows": len(rows)})
        return rows

    def df(sql: str, limit: int = dataset.DEFAULT_ROW_LIMIT) -> Any:
        """执行只读 SQL，直接返回 pandas DataFrame"""
        import pandas as pd

        rows = q(sql, limit)
        return pd.DataFrame(rows)

    def tables(keyword: str | None = None, limit: int = 120) -> list[dict[str, Any]]:
        return dataset.list_tables(keyword, limit)

    def describe(table: str) -> dict[str, Any]:
        return dataset.describe_table(table)

    def emit(key: str, value: Any) -> None:
        """把结构化结论放进结果（比 print 更适合给模型读）"""
        stats[str(key)] = value

    def artifact_path(name: str) -> str:
        """为本次运行分配一个产物路径；写完文件后由 sandbox 自动发现"""
        filename = Path(str(name)).name
        if not filename or filename in (".", ".."):
            raise ValueError("产物文件名不合法")
        target = artifact_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    def save_excel(rows: Any, name: str, sheet: str = "数据", title: str = "") -> str:
        """把表格数据写成 .xlsx 产物，返回文件路径。

        rows 支持 list[dict] / list[list] / {"columns": [...], "rows": [...]} / DataFrame。
        写盘规范与主 agent 的 excel_export 工具一致（有意副本 + parity 测试锁死，
        见 codereact/excelio.py 顶部说明）；落盘走 artifact_path，只写进本次产物目录。
        多 sheet / 图表直接用 openpyxl / matplotlib 自己写。
        """
        from codereact.excelio import write_excel

        data = rows.to_dict("records") if hasattr(rows, "to_dict") and hasattr(rows, "columns") else rows
        filename = str(name or "").strip()
        if not filename or filename.startswith(".") or filename in (".", ".."):
            raise ValueError("产物文件名不合法（不能为空、不能以点开头）")
        if not filename.lower().endswith(".xlsx"):
            filename += ".xlsx"
        path = write_excel(
            data,
            artifact_path(filename),
            sheet_name=sheet or "数据",
            title=(title or "").strip() or None,
        )
        return str(path)

    return {
        "q": q,
        "df": df,
        "tables": tables,
        "describe": describe,
        "emit": emit,
        "artifact_path": artifact_path,
        "save_excel": save_excel,
        "ARTIFACT_DIR": str(artifact_dir),
        "__stats__": stats,
        "__sql_log__": sql_log,
    }


def _summarize_error(exc: BaseException) -> str:
    """异常只留类型 + 消息 + 最后一帧，完整 traceback 太吵且会撑爆上下文"""
    lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
    tail = "".join(lines[-3:]).strip()
    return tail[-2000:]


def _warm_config_and_scrub_env() -> None:
    """先把连接配置读进缓存，再删掉密钥类环境变量。

    双保险：配置缓存（config.get_database_config 带 lru_cache）保证删掉环境变量后
    q() 仍能连库；删环境变量是为了让 `os.environ` 里再也翻不出密码 ——
    数据还会经 masking 的密钥黑名单兜底，但能少一条泄漏路径就少一条。
    """
    try:
        from codereact.config import get_database_config

        get_database_config()
    except Exception:
        pass
    for key in list(os.environ):
        if key.startswith(("CODEREACT_", "TEXTTOSQL_")) or key == "APP_DATABASE_URL":
            os.environ.pop(key, None)


def main() -> int:
    # 子进程通常由 sandbox 带着环境变量拉起；直接 `python -m codereact.runner` 调试时
    # 从 codereact/.env 补齐（已存在的变量不覆盖）。
    from .config import load_env

    load_env()

    payload = json.loads(sys.stdin.read() or "{}")
    code = str(payload.get("code") or "")
    artifact_dir = Path(str(payload.get("artifact_dir") or "."))

    _warm_config_and_scrub_env()
    started = time.perf_counter()
    namespace = _build_namespace(artifact_dir)
    stats: dict[str, Any] = namespace["__stats__"]
    sql_log: list[dict[str, Any]] = namespace["__sql_log__"]

    buffer = _CappedBuffer(STDOUT_LIMIT)
    result: dict[str, Any] = {
        "ok": True,
        "stdout": "",
        "stdout_truncated": False,
        "result": stats,
        "sql_calls": 0,
        "error": "",
        "guards": [],
    }

    # 先加载重型库再装防护：装完之后 pandas 内部的 subprocess 引用会被拦，
    # 但那时它已经初始化完了，不会因为「没装成」而整体不可用。
    try:
        import pandas  # noqa: F401
        import openpyxl  # noqa: F401
    except Exception:
        pass
    result["guards"] = _install_guards(artifact_dir)

    old_stdout = sys.stdout
    try:
        sys.stdout = buffer
        exec(compile(code, "<analysis>", "exec"), namespace)
    except SystemExit as exc:
        result["ok"] = False
        result["error"] = "代码试图退出进程（SystemExit: %s）" % exc
    except BaseException as exc:  # noqa: BLE001 —— 子进程里任何异常都必须转成结果
        result["ok"] = False
        result["error"] = _summarize_error(exc)
    finally:
        sys.stdout = old_stdout

    text = buffer.getvalue()
    if buffer.truncated:
        text += "\n…（输出超过 %d 字符，已截断）" % STDOUT_LIMIT

    result["stdout"] = text
    result["stdout_truncated"] = buffer.truncated
    result["sql_calls"] = len(sql_log)
    result["duration_ms"] = int((time.perf_counter() - started) * 1000)

    # 结构化结果过大时整体降级成字符串，避免模型看到半个 JSON
    encoded = json.dumps(stats, ensure_ascii=False, default=_json_default)
    if len(encoded) > RESULT_LIMIT:
        result["result"] = {"_truncated": "结构化结果超过 %d 字符，请减少 emit 的体量" % RESULT_LIMIT}
    else:
        result["result"] = stats

    # 结果走文件协议而不是 stdout：用户代码可以往 fd 1 写垃圾（sys.stdout 换回原对象、
    # os.write(1, ...)，实测都会打坏 JSON），文件协议对这类污染免疫。
    payload_out = json.dumps(result, ensure_ascii=False, default=_json_default)
    try:
        (artifact_dir / RESULT_FILENAME).write_text(payload_out, encoding="utf-8")
    except OSError:
        # 产物目录写不进去（磁盘满等）时退回 stdout，sandbox 两种协议都认
        sys.stdout.write(payload_out)
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
