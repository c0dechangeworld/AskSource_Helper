"""编排运行日志：一次运行一个 JSONL 文件，逐节点记录输入状态、输出更新与收尾状态。

为什么不用标准 logging：state 是嵌套结构（plan / history / 步骤证据 / 产物），
Formatter 会把它压成一行不可解析的字符串。JSONL 一行一个 JSON，
既能 `tail -f run-*.jsonl` 看进度，也能 `jq 'select(.node=="sql")'` 过滤某个节点。

记录什么（event 字段）：
- run_start  入口参数（问题、口径、期望产出）与 run_id / session_id；
- node_start 节点名 + 该节点看到的完整 state；
- node_end   节点名 + 返回的 state 更新 + 耗时；
- node_error 节点抛出的异常（框架内部错误，业务错误走 node_end 的 update）；
- run_end    最终完整 state + stop_reason / replans / 耗时。

写日志绝不能影响回答：目录不可写、磁盘满、序列化失败都只降级为 logger.warning。
一次运行一个文件，天然按运行隔离，不需要跨进程锁。

落在磁盘上的内容是「已脱敏的执行结果 + 用户问题原文」：SQL 行与代码信封在进入
state 前已经过 profiler / redact_text，问题与口径是用户输入，按需求原样留档。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = ["ENV_DIR", "ENV_ENABLED", "DEFAULT_KEEP", "RunJournal", "log_dir", "logging_enabled"]

logger = logging.getLogger(__name__)

# 日志目录与开关：默认写到 backend/var/sqlcodeorchestrator，设为 0/false 关闭
ENV_DIR = "SQLCODE_LOG_DIR"
ENV_ENABLED = "SQLCODE_LOG"
# 目录里最多保留多少个 run 文件（按修改时间淘汰，避免长跑服务把磁盘写满）
DEFAULT_KEEP = 200
_DISABLED_VALUES = {"0", "false", "off", "no"}


def log_dir() -> Path:
    """日志目录：环境变量优先，否则 backend/var/logs/sqlcodeorchestrator。

    与 codereact 的运行日志（backend/var/logs/codereact）同一个 var/logs 根，
    部署时只需挂载一个目录。
    """
    configured = (os.environ.get(ENV_DIR) or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "var" / "logs" / "sqlcodeorchestrator"


def logging_enabled() -> bool:
    """是否落盘；默认开启，显式关掉才跳过（连目录都不建）。"""
    return (os.environ.get(ENV_ENABLED) or "1").strip().lower() not in _DISABLED_VALUES


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _prune(directory: Path, keep: int = DEFAULT_KEEP) -> None:
    """按修改时间保留最近 keep 个 run 文件；清理失败不影响本次运行。"""
    try:
        files = sorted(directory.glob("run-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in files[max(0, keep):]:
        try:
            stale.unlink()
        except OSError:
            continue


class RunJournal:
    """一次编排的追加写日志；任何写入异常都只告警，不向调用方抛。"""

    def __init__(
        self,
        *,
        question: str = "",
        context: str = "",
        deliverable: str = "",
        session_id: str | None = None,
        run_id: str | None = None,
        directory: Path | None = None,
    ) -> None:
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.session_id = session_id
        self.seq = 0
        self._started = time.perf_counter()
        self.path: Path | None = None
        self._handle: Any = None
        self._write_failed = False

        target = directory or log_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
            _prune(target)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.path = target / ("run-%s-%s.jsonl" % (stamp, self.run_id))
            self._handle = self.path.open("a", encoding="utf-8")
        except OSError as exc:
            # 目录/文件建不出来就静默降级：日志是观测，不是业务前置条件
            logger.warning("编排日志不可用（%s）：%s", target, exc)
            self.path = None
            return

        self.start(
            {
                "question": question,
                "context": context,
                "deliverable": deliverable,
            }
        )

    # ------------------------------------------------------------ 写入

    def _emit(self, event: str, fields: dict[str, Any]) -> None:
        if self._handle is None or self._write_failed:
            return
        self.seq += 1
        record = {
            "seq": self.seq,
            "ts": _now(),
            "run_id": self.run_id,
            "session_id": self.session_id,
            "event": event,
        }
        record.update(fields)
        try:
            self._handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._handle.flush()
        except (OSError, TypeError, ValueError) as exc:
            # 序列化失败可能是某条状态里有不可序列化的对象；标记后停止写，避免刷满 stderr
            self._write_failed = True
            logger.warning("编排日志写入失败（run=%s）：%s", self.run_id, exc)

    def _elapsed_ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)

    def start(self, entry: dict[str, Any]) -> None:
        self._emit("run_start", dict(entry))

    def node_start(self, node: str, state: dict[str, Any]) -> None:
        self._emit("node_start", {"node": node, "state": state})

    def node_end(self, node: str, update: dict[str, Any], duration_ms: int) -> None:
        self._emit("node_end", {"node": node, "duration_ms": duration_ms, "update": update})

    def node_error(self, node: str, error: str, duration_ms: int) -> None:
        self._emit("node_error", {"node": node, "duration_ms": duration_ms, "error": error})

    def finish(self, state: dict[str, Any], **summary: Any) -> None:
        self._emit(
            "run_end",
            {"duration_ms": self._elapsed_ms(), "state": state, **summary},
        )

    def fail(self, error: BaseException) -> None:
        """整轮异常终止（图内部错误）时留下现场；业务错误由节点自己写 node_end。"""
        self._emit(
            "run_error",
            {"duration_ms": self._elapsed_ms(), "error": "%s: %s" % (type(error).__name__, error)},
        )

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
