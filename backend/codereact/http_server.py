"""沙箱侧 HTTP JSON 服务：给独立部署的 app 主进程调用。

为什么用标准库 http.server 而不是 FastAPI/uvicorn：沙箱容器只装
``pip install ".[codereact]"``，不该为了三个端点把后端主依赖拖进来。

四个端点（全部要求 ``Authorization: Bearer $CODEREACT_HTTP_TOKEN``）：
- GET  /health     探活，供 app 侧 available() 判断是否挂载 analyze_data
- POST /describe   -> {text}          service.describe_dataset
- POST /run        -> {rendered, result}  service.run_analysis（保留原始 RunResult）
- POST /artifact   -> {text}          service.get_artifact

服务本身不是鉴权边界：它默认只监听 127.0.0.1，由部署侧的网络策略/网关
限制来源；真正执行用户代码的隔离仍来自 sandbox.run_code 的受限子进程。
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import service
from .masking import redact_text

__all__ = ["dispatch", "main"]

logger = logging.getLogger("codereact.http")

MAX_BODY_BYTES = 2 * 1024 * 1024

try:
    MAX_CONCURRENCY = max(1, int(os.getenv("CODEREACT_HTTP_MAX_CONCURRENCY", "4")))
except ValueError:
    MAX_CONCURRENCY = 4
# run 会起子进程，并发上限必须比「来多少请求起多少进程」更保守
_RUN_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENCY)


def _expected_token() -> str:
    return os.getenv("CODEREACT_HTTP_TOKEN", "").strip()


def dispatch(method: str, path: str, payload: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
    """纯函数分发：不碰 socket，便于单测把鉴权与契约钉住。

    约定「任何失败都变成结果里的字段」：业务异常一律返回 200 + error 文本，
    由调用方的修错闭环消费；只有鉴权/方法/路径错误才用 HTTP 状态码。
    """
    expected = _expected_token()
    if not expected or not hmac.compare_digest(str(token or ""), expected):
        return 401, {"error": "未授权：缺少或不匹配 CODEREACT_HTTP_TOKEN"}
    if method == "GET" and path == "/health":
        return 200, {"ok": True}
    if method != "POST":
        return 404, {"error": "未知路径"}
    try:
        if path == "/describe":
            text = service.describe_dataset(
                str(payload.get("table") or ""),
                str(payload.get("keyword") or ""),
                int(payload.get("limit") or 20),
            )
            return 200, {"text": text}
        if path == "/run":
            with _RUN_SLOTS:
                return 200, service.run_analysis(
                    str(payload.get("code") or ""),
                    int(payload.get("timeout_s") or 30),
                    session_id=payload.get("session_id"),
                )
        if path == "/artifact":
            text = service.get_artifact(
                str(payload.get("name") or ""),
                bool(payload.get("include_history") or False),
                session_id=payload.get("session_id"),
            )
            return 200, {"text": text}
    except Exception as exc:  # 不抛穿：调用方工具层靠文本做修错，抛异常会作废整轮回答
        logger.exception("codereact http 请求失败")
        return 200, {"error": redact_text("沙箱服务异常：%s" % exc)}
    return 404, {"error": "未知路径"}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self, method: str) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self._send(413, {"error": "请求体过大"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw or b"{}")
            if not isinstance(payload, dict):
                payload = {}
            auth = self.headers.get("Authorization") or ""
            token = auth[7:].strip() if auth.startswith("Bearer ") else ""
            status, body = dispatch(method, self.path.split("?", 1)[0], payload, token)
            self._send(status, body)
        except Exception as exc:
            logger.exception("请求处理失败")
            self._send(400, {"error": redact_text("请求无效：%s" % exc)})

    def do_GET(self) -> None:  # noqa: N802  http.server 的约定名
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    """入口脚本 ``codereact-http``。没配 token 直接拒绝启动，避免裸奔执行代码。"""
    if not _expected_token():
        raise SystemExit("必须设置 CODEREACT_HTTP_TOKEN，拒绝无鉴权启动")
    host = os.getenv("CODEREACT_HTTP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("CODEREACT_HTTP_PORT", "8765"))
    except ValueError:
        port = 8765
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    server = ThreadingHTTPServer((host, port), _Handler)
    server.daemon_threads = True
    logger.info("codereact HTTP 服务启动：http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
