from __future__ import annotations

import os
import re
from typing import Any


SERVICE_NAME = "Testin.HRResumeAssistant.V2"


def redact(value: Any) -> str:
    text = str(value or "")
    text = re.sub(
        r"https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9-]+",
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=***",
        text,
        flags=re.I,
    )
    text = re.sub(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)", r"\1****\2", text)
    text = re.sub(
        r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b",
        r"\1***\2",
        text,
    )
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1***", text)
    text = re.sub(r"(?i)((?:api[-_ ]?key)\s*[:=]\s*)[^\s,;]+", r"\1***", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "sk-***", text)
    return text


class CredentialStore:
    """Windows Credential Manager via keyring, with legacy environment fallback."""

    def _keyring(self):
        try:
            import keyring
        except ImportError:
            return None
        return keyring

    def get(self, reference: str) -> str:
        reference = str(reference or "").strip()
        if not reference:
            return ""
        keyring = self._keyring()
        if keyring is not None:
            try:
                value = keyring.get_password(SERVICE_NAME, reference)
                if value:
                    return value.strip()
            except Exception:
                pass
        return os.getenv(reference, "").strip()

    def set(self, reference: str, value: str) -> None:
        reference = str(reference or "").strip()
        value = str(value or "").strip()
        if not reference or not value:
            raise ValueError("凭据引用和 Webhook 均不能为空")
        if "qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" not in value:
            raise ValueError("Webhook 地址格式不正确")
        self.set_secret(reference, value)

    def set_secret(self, reference: str, value: str) -> None:
        """Store an opaque secret without persisting or logging its value."""
        reference = str(reference or "").strip()
        value = str(value or "").strip()
        if not reference or not value:
            raise ValueError("凭据引用和凭据值均不能为空")
        keyring = self._keyring()
        if keyring is None:
            raise RuntimeError("未安装 keyring，无法写入 Windows Credential Manager")
        keyring.set_password(SERVICE_NAME, reference, value)
        if self.get(reference) != value:
            raise RuntimeError("凭据写入后校验失败")

    def delete(self, reference: str) -> None:
        keyring = self._keyring()
        if keyring is None:
            return
        try:
            keyring.delete_password(SERVICE_NAME, reference)
        except Exception:
            pass

    def status(self, reference: str) -> dict[str, Any]:
        value = self.get(reference)
        return {
            "reference": reference,
            "configured": bool(value),
            "masked": "已配置（密钥已隐藏）" if value else "未配置",
        }
