"""Persistent per-strategy stake limits for the independent Paper accounts."""
from __future__ import annotations

import json
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_LIMIT = Decimal("10")
MIN_LIMIT = Decimal("0.01")
MAX_LIMIT = Decimal("100")


def parse_paper_limit(raw: object) -> Decimal:
    if isinstance(raw, (int, float, str, Decimal)) and not isinstance(raw, bool):
        try:
            value = Decimal(str(raw))
            if value.is_finite() and MIN_LIMIT <= value <= MAX_LIMIT and value == value.quantize(MIN_LIMIT):
                return value
        except (InvalidOperation, ValueError):
            pass
    raise ValueError("每笔上限请输入 0.01 至 100 美元，最多两位小数")


def read_paper_limit(path: Path) -> Decimal:
    try:
        with path.open("rb") as stream:
            raw = stream.read(1025)
    except FileNotFoundError:
        return DEFAULT_LIMIT
    if len(raw) > 1024:
        raise ValueError("模拟额度配置过大")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("模拟额度配置无效")
    return parse_paper_limit(data.get("limit_usd"))


def write_paper_limit(path: Path, value: Decimal) -> None:
    content = json.dumps({"limit_usd": float(parse_paper_limit(value))}, allow_nan=False)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".limit-", delete=False) as temp:
        try:
            temp.write(content.encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
            os.chmod(temp.name, 0o644)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
