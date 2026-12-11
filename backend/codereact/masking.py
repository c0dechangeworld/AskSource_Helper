"""列语义脱敏：沙箱把数据交给代码时给原值，交回模型时按列名打码。

为什么沙箱里给原值：场景 2/3（成本递推、流水对账）拿脱敏后的手机号、账号算不出
正确结果，硬脱敏只会产出一份看起来合理但错误的报告。

因此本模块只在**两个出口**生效：
1. dataset.describe_table 的样例行 —— 与 app 侧 Table Profile 的口径一致；
2. sandbox 回传给模型的文本 —— 对输出文本再过一遍手机号/邮箱/长数字的兜底打码。

规则与 app/sqlcodeorchestrator/sql/profiler.py 保持一致（同样是有意副本）：列名命中即打码，
手机号留前后段、邮箱留域名、地址截到 6 字、人名留首字。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

__all__ = ["mask_value", "as_text", "redact_text"]

MAX_VALUE_LEN = 80

_SECRET_TOKENS = ("password", "passwd", "pwd", "secret", "api_key", "apikey", "token")
_PHONE_TOKENS = ("mobile", "phone", "tel")
_EMAIL_TOKENS = ("email", "mail")
_ADDRESS_TOKENS = ("address", "addr")
_IDENTIFIER_TOKENS = (
    "id_card", "idcard", "cert_no", "certificate_no", "identity_no", "id_no",
    "bank_no", "bank_card", "account_no", "openid", "unionid", "credit_card",
)
_PERSON_COLS = {
    "contacts", "nick", "author", "biller_name", "operator_name", "audit_name",
    "check_name", "debtor_name", "consumer_name", "user_name", "target_name",
    "customer_name", "member_name", "patient_name", "student_name",
    "contact_name", "linkman", "real_name", "full_name",
}
_LONG_TEXT_COLS = {"content", "params", "remark", "remarks", "digest", "description"}
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def as_text(value: Any) -> str:
    """把驱动返回的值转成稳定、可读的字符串"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def mask_value(table: str, column: str, value: Any) -> str:
    """按列语义脱敏/截断：保留格式信息，去掉可识别信息"""
    if value is None:
        return "NULL"
    raw = as_text(value)
    name = column.lower()

    if any(tok in name for tok in _SECRET_TOKENS):
        return "***"
    if any(tok in name for tok in _IDENTIFIER_TOKENS):
        return "***"

    if any(tok in name for tok in _EMAIL_TOKENS) or _EMAIL_RE.fullmatch(raw):
        if "@" in raw:
            local, _, domain = raw.partition("@")
            keep = local[:1] if local else ""
            return "%s***@%s" % (keep, domain)
        return "***"

    if any(tok in name for tok in _PHONE_TOKENS) or re.fullmatch(r"1\d{10}", raw):
        digits = re.sub(r"\D", "", raw)
        if len(digits) >= 7:
            return digits[:3] + "****" + digits[-4:]
        return "***"

    if any(tok in name for tok in _ADDRESS_TOKENS):
        return raw[:6] + "***" if len(raw) > 6 else "***"

    if name in _PERSON_COLS or (table == "sys_user" and name == "name"):
        return raw[:1] + "**"

    if name in _LONG_TEXT_COLS or len(raw) > MAX_VALUE_LEN:
        return raw if len(raw) <= MAX_VALUE_LEN else raw[:MAX_VALUE_LEN] + "…"

    return raw


# 输出文本兜底：代码里 `print(rows)` 出来的裸数据也要挡住
_PHONE_IN_TEXT = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_LONG_DIGITS = re.compile(r"(?<!\d)(\d{6})\d{6,}(\d{4})(?!\d)")

# 明文密钥黑名单：config 在拿到数据库密码后登记进来，回传文本里一律替换成 ***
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
    沙箱自身的文件/网络/进程限制（见 runner.py），不要指望这个函数当合规手段。
    但密钥黑名单（register_secret）是确定性的，命中即替换。
    """
    for secret in _SECRETS:
        if secret in text:
            text = text.replace(secret, "***")
    text = _PHONE_IN_TEXT.sub(r"\1****\2", text)
    text = _LONG_DIGITS.sub(r"\1******\2", text)
    return text
