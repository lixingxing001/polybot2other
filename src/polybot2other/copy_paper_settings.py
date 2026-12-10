"""模拟跟单设置的本机 API 契约。"""

from __future__ import annotations

from dataclasses import dataclass

from .copy_market import WALLET, address


# API 使用整数微美元，确保浏览器和 SQLite 能精确传递同一金额。
MAX_EXACT_MICRO = (1 << 53) - 1


def validate_principal(principal):
    if type(principal) is not int or not 0 < principal <= MAX_EXACT_MICRO:
        raise ValueError("模拟本金须为正数，最多支持六位小数")


@dataclass(frozen=True)
class PaperSettingsChange:
    leader: str
    revision: int
    enabled: bool | None = None
    principal: int | None = None

    @classmethod
    def parse(cls, body):
        if not isinstance(body, dict) or type(body.get("revision")) is not int or body["revision"] < 0:
            raise ValueError("模拟设置版本无效")
        fields = set(body)
        if fields - {"leader"} == {"revision", "enabled"} and type(body["enabled"]) is bool:
            return cls(address(body.get("leader", WALLET)), body["revision"], enabled=body["enabled"])
        if fields == {"leader", "revision", "principal"}:
            validate_principal(body["principal"])
            return cls(address(body["leader"]), body["revision"], principal=body["principal"])
        raise ValueError("请选择跟单账户，每次修改一项模拟设置")
