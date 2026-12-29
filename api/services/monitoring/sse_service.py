import json
from typing import Any, Optional

from fastapi.encoders import jsonable_encoder


def format_sse(
    data: Any,
    event: str = "message",
    event_id: Optional[str] = None,
) -> str:
    payload = json.dumps(
        jsonable_encoder(data),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    message = []
    if event_id is not None:
        message.append(f"id: {event_id}")
    message.extend((f"event: {event}", f"data: {payload}", "", ""))
    return "\n".join(message)


def get_new_log_lines(previous: list[str], current: list[str]) -> list[str]:
    if not current:
        return []
    previous_lines = set(previous)
    return [line for line in current if line not in previous_lines]
