"""回传文本的兜底打码：app 进程自己的副本，不 import codereact。

为什么复制而不是复用：沙箱已拆成独立容器（MCP），主进程不再依赖 codereact 包
（见 docs/wms-codereact-scenarios.md §五）。但信封正文的打码规则必须与沙箱侧
一致 —— 同一个结果在子代理眼里和交给用户的信封里不能出现两种口径。因此这里是
有意副本，两边由 tests/test_codereact_parity.py 逐项钉死，改一边忘另一边会被拦下。

只搬 app 真正用到的两个函数：mask_value 属于沙箱侧「把数据交给代码」的出口，
app 侧对应实现是 app/sqlcodeorchestrator/sql/profiler.py，不在这里重复。
"""

from __future__ import annotations

import re

__all__ = ["register_secret", "redact_text"]

# 输出文本兜底：代码里 `print(rows)` 出来的裸数据也要挡住
_PHONE_IN_TEXT = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_LONG_DIGITS = re.compile(r"(?<!\d)(\d{6})\d{6,}(\d{4})(?!\d)")

# 明文密钥黑名单：调用方拿到数据库密码这类值后登记进来，回传文本里一律替换成 ***
_SECRETS: set[str] = set()


def register_secret(value: str | None) -> None:
    """登记一个绝不允许出现在回传文本里的字符串（连接串密码等）。

    只登记长度 >= 6 的值：太短的字符串（如 "123456"）在正常数据里出现率太高，
    全局替换会把报告毁掉，得不偿失。
    """
    text = str(value or "")
    if len(text) >= 6:
        _SECRETS.add(text)


def redact_text(text: str) -> str:
    """对回传文本做兜底打码。

    这是 best-effort：代码可以任意拼字符串，正则挡不住全部泄漏。真正的边界是
    沙箱自身的文件/网络/进程限制（见 codereact/runner.py），不要指望这个函数
    当合规手段。但密钥黑名单（register_secret）是确定性的，命中即替换。
    """
    for secret in _SECRETS:
        if secret in text:
            text = text.replace(secret, "***")
    text = _PHONE_IN_TEXT.sub(r"\1****\2", text)
    text = _LONG_DIGITS.sub(r"\1******\2", text)
    return text
