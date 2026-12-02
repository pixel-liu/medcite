from datetime import datetime, timedelta, timezone
from typing import Literal

from langchain.tools import tool


@tool
def add_numbers(a: int, b: int) -> int:
    """计算两个整数的和。需要整数加法时调用此工具。"""
    return a + b


@tool
def get_current_time(
    timezone_name: Literal["Asia/Shanghai", "UTC"] = "Asia/Shanghai",
) -> str:
    """查询当前日期和时间，返回带时区偏移的 ISO 8601 字符串。

    Args:
        timezone_name: Asia/Shanghai 表示北京时间（默认），UTC 表示协调世界时。
    """
    offset_hours = 8 if timezone_name == "Asia/Shanghai" else 0
    target_timezone = timezone(timedelta(hours=offset_hours))
    return datetime.now(target_timezone).isoformat(timespec="seconds")


# 后续增加工具：定义带类型标注和说明的 @tool 函数，并加入这里。
TOOLS = [add_numbers, get_current_time]
