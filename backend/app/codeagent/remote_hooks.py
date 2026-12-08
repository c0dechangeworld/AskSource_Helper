"""远端沙箱执行面：app 主进程只发 HTTP JSON，不 import codereact 的执行模块。

与 codereact/http_server.py 的端点一一对应。run_code 返回的 RunResult 直接取自
service.run_analysis 的 result 字段，信封仍由 runner 的 on_run 钩子按原始事实生成，
不解析「给模型看的文本」。
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings, get_app_settings

from .tools import CodeAgentHooks

__all__ = ["build_remote_hooks", "health_check"]


def _client(settings: Settings, timeout: float | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=settings.codereact_url.rstrip("/"),
        timeout=timeout if timeout is not None else settings.codereact_timeout_seconds,
        headers={"Authorization": "Bearer " + settings.codereact_token.strip()},
    )


def _post(path: str, payload: dict[str, Any], settings: Settings) -> dict[str, Any]:
    with _client(settings) as client:
        res = client.post(path, json=payload)
        res.raise_for_status()
        data = res.json()
    if not isinstance(data, dict) or data.get("error"):
        raise RuntimeError(str(data.get("error") or "沙箱服务返回格式异常"))
    return data


def health_check(settings: Settings | None = None) -> bool:
    """available() 用：远端没配好就不挂 analyze_data，免得调了只拿回一串报错。"""
    cfg = settings or get_app_settings()
    if not cfg.codereact_url.strip() or not cfg.codereact_token.strip():
        return False
    try:
        with _client(cfg, timeout=2.0) as client:
            return client.get("/health").status_code == 200
    except Exception:
        return False


def build_remote_hooks(session_id: str, settings: Settings | None = None) -> CodeAgentHooks:
    """构造一次任务专用的执行面；rendered 文本经闭包交给 run_code 工具。"""
    cfg = settings or get_app_settings()
    state = {"rendered": ""}

    def _run_code(code: str, timeout_s: int) -> Any:
        data = _post(
            "/run",
            {"code": code, "timeout_s": timeout_s, "session_id": session_id},
            cfg,
        )
        state["rendered"] = str(data.get("rendered") or "")
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("沙箱服务未返回结构化运行结果")
        return result

    def _describe(table: str, keyword: str) -> str:
        data = _post(
            "/describe",
            {"table": table, "keyword": keyword, "session_id": session_id},
            cfg,
        )
        return str(data.get("text") or "")

    def _render(_result: Any) -> str:
        return state["rendered"] or "（沙箱未返回执行结果）"

    return CodeAgentHooks(run_code=_run_code, describe_dataset=_describe, render=_render)
