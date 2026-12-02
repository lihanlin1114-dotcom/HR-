from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from .ai_prompts import REDACTION_VERSION


MAX_AI_INPUT_CHARS = 40_000

SENSITIVE_LINE_PATTERN = re.compile(
    r"(?:性别|年龄|出生|生日|民族|婚姻|政治面貌|身份证|证件号|联系方式|联系电话|手机|电话|邮箱|"
    r"电子邮件|微信|QQ|住址|地址|现居|所在地|户籍|籍贯|期望薪资|当前薪资|目前薪资|月薪|年薪|"
    r"男女|男士|女士|男性|女性)",
    flags=re.I,
)
PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
ID_PATTERN = re.compile(r"(?<![0-9A-Za-z])\d{17}[0-9Xx](?![0-9A-Za-z])")
ACCOUNT_PATTERN = re.compile(r"(?:微信|wechat|QQ)\s*[:：]?\s*[A-Za-z0-9_-]{5,}", re.I)
URL_PATTERN = re.compile(r"https?://\S+", re.I)


class RedactionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RedactedResume:
    text: str
    sha256: str
    version: str
    line_count: int


def _known_sensitive_values(fields: dict[str, Any] | None) -> list[str]:
    source = fields or {}
    keys = {
        "name",
        "gender",
        "age",
        "expected_salary",
        "current_salary",
        "current_location",
        "候选人姓名",
        "性别",
        "年龄",
    }
    values: list[str] = []
    for key in keys:
        value = str(source.get(key) or "").strip()
        if len(value) >= 2 and value not in {"待确认", "未知", "无"}:
            values.append(value)
    return sorted(set(values), key=len, reverse=True)


def _mask_inline(text: str, values: list[str]) -> str:
    result = PHONE_PATTERN.sub("[手机号已脱敏]", text)
    result = EMAIL_PATTERN.sub("[邮箱已脱敏]", result)
    result = ID_PATTERN.sub("[证件号已脱敏]", result)
    result = ACCOUNT_PATTERN.sub("[账号已脱敏]", result)
    result = URL_PATTERN.sub("[链接已脱敏]", result)
    for value in values:
        result = result.replace(value, "[已脱敏]")
    return re.sub(r"\s+", " ", result).strip()


def residual_sensitive_matches(text: str) -> list[str]:
    found: list[str] = []
    for label, pattern in (
        ("受保护字段", SENSITIVE_LINE_PATTERN),
        ("手机号", PHONE_PATTERN),
        ("邮箱", EMAIL_PATTERN),
        ("证件号", ID_PATTERN),
        ("账号", ACCOUNT_PATTERN),
    ):
        if pattern.search(text):
            found.append(label)
    return found


def redact_resume_text(
    raw_text: str,
    fields: dict[str, Any] | None = None,
    *,
    max_chars: int = MAX_AI_INPUT_CHARS,
) -> RedactedResume:
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    values = _known_sensitive_values(fields)
    output: list[str] = []
    for index, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if SENSITIVE_LINE_PATTERN.search(line):
            continue
        line = _mask_inline(line, values)
        if line:
            output.append(f"L{index:04d}: {line}")
    redacted = "\n".join(output)
    if len(redacted) > max_chars:
        raise RedactionError("input_too_long", f"脱敏简历超过 {max_chars} 字符，未发送云端")
    if len(redacted) < 80:
        raise RedactionError("insufficient_text", "脱敏后可评估文本不足，未发送云端")
    residual = residual_sensitive_matches(redacted)
    if residual:
        raise RedactionError("redaction_residual", f"脱敏校验仍发现：{'、'.join(residual)}")
    digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
    return RedactedResume(redacted, digest, REDACTION_VERSION, len(output))
