"""运行标识生成。"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone


def new_run_id(request: str) -> str:
    """用 UTC 时间和请求摘要构造运行目录标识。"""

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    short_hash = hashlib.sha1(request.encode("utf-8")).hexdigest()[:8]
    return f"RUN_{timestamp}_{short_hash}"
