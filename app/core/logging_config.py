"""Cấu hình logging có cấu trúc (Phase 02C).

- Mặc định: log text thường (tương thích journalctl/systemd trên VPS nhỏ).
- ``LOG_JSON=true``: mỗi dòng là JSON (dễ thu thập/parse), **không** chứa traceback
  đầy đủ, token, header Authorization hay dữ liệu cá nhân.
- Không cấu hình ở đây sẽ ghi log level WARNING trở lên (mặc định Python).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    """Formatter JSON tối giản, an toàn dữ liệu nhạy cảm."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None)
        if request_id:
            payload["request_id"] = request_id
        if record.exc_info:
            # Chỉ ghi TÊN exception — không ghi message/SQL/traceback.
            exc_type = record.exc_info[0]
            payload["exception_type"] = getattr(exc_type, "__name__", "Exception")
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(*, level: str = "INFO", json_logs: bool = False) -> None:
    """Cấu hình root logger một lần cho tiến trình API."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))

    # Tránh gắn handler trùng khi import lại (uvicorn --reload).
    for handler in list(root.handlers):
        if getattr(handler, "_stockmate_handler", False):
            root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler._stockmate_handler = True  # type: ignore[attr-defined]
    if json_logs:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(levelname)s [%(name)s] %(message)s")
        )
    root.addHandler(handler)


__all__ = ["JsonFormatter", "configure_logging"]
