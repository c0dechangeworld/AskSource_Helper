"""图运行期上下文契约。

`ModelAgent.stream()` 把 context 传给 `astream_events(context=...)`，它同时被两处消费：

- 中间件：`request.runtime.context` 读 thinking / tool_names 决定换不换深度模型；
- 工具：`ToolRuntime.context` 读 code_model / code_session_id 交给编排器与代码代理。

两边都按这个 TypedDict 标注，才不会被推成 `Any` 或 `None`（传 `context_schema=dict`
时 Pyright 解析不到重载，中间件里的 runtime.context 会退化成 Any）。
键必须写字面量：TypedDict 不支持变量键，字符串与 CODE_*_CONTEXT_KEY 常量保持一致。
"""

from __future__ import annotations

from typing import Any, TypedDict

# 编排器专用模型键：与 code_model 分开，编排器可默认走快速档而不影响代码代理
ORCHESTRATOR_MODEL_CONTEXT_KEY = "orchestrator_model"


class ChatRuntimeContext(TypedDict, total=False):
    """一次对话轮的图上下文；字段都可缺省，缺省按「不开深度、不限工具」处理。"""

    thinking: bool
    tool_names: list[str] | None
    hitl_tools: list[str] | None
    code_model: Any
    orchestrator_model: Any
    code_session_id: str
