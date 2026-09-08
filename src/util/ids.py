"""ID 生成（T-006 配套）。"""

from __future__ import annotations

import time
import uuid


def new_id() -> str:
    """工程/记录主键：uuid4 hex（短、无连字符，路径安全）。"""

    return uuid.uuid4().hex


def new_asr_request_id() -> str:
    """⚠️ ASR 的 task_id = 客户端自生成的 X-Api-Request-Id（submit 响应体为空 {}）。

    这个值必须落库：它既是查询句柄，也是「不重复付费」的凭证（TC-010）。
    """

    return str(uuid.uuid4())


def utc_ts_ms() -> int:
    return int(time.time() * 1000)


def now_sec() -> int:
    """DB 时间戳统一用秒级 int（可读、可比、无时区歧义）。"""

    return int(time.time())


def object_key(project_id: str, ext: str = "wav") -> str:
    """TOS 中转对象键：transit/<project_id>/<utc_ts>.<ext>（《03》§3.2）。"""

    return f"transit/{project_id}/{utc_ts_ms()}.{ext}"
