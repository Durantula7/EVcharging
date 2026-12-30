"""Public error text shared by the live query steps and result cards."""
from __future__ import annotations

import re
from typing import Any


def display_error(raw: Any, code: str = "") -> str:
    """Keep business validation details, never echo driver exceptions into a result."""
    message = str(raw or "").strip()
    # Already-translated, user-safe source messages (no driver internals) pass through.
    if message.startswith(("Hive ", "HiveServer2 ", "MySQL 只读数据源不可用", "HBase ")) and not re.search(
        r"Traceback|password\s*[:=]|://", message, re.I
    ):
        return message
    if code == "TIMEOUT" or "TimeoutError" in message:
        return "查询超时，请稍后重试。"
    if code == "SQL_EXECUTION_ERROR":
        errno = re.search(r"(?:errno\s*=|错误码)\s*(\d{1,6})", message, re.I)
        detail = f"（错误码 {errno[1]}）" if errno else ""
        return f"SQL 执行失败{detail}，未返回结果。"
    if re.search(r"Traceback|\b\w+(?:Error|Exception)\b|Access denied|password\s*[:=]|://", message, re.I):
        return "数据源当前不可用，请稍后重试。"
    return message
