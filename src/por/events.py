"""Server-Sent Events wire formatting."""

import json


def frame(event: str, payload: dict, cursor: int | None = None) -> str:
    identifier = f"id: {cursor}\n" if cursor is not None else ""
    data = json.dumps(payload, ensure_ascii=False)
    return f"{identifier}event: {event}\ndata: {data}\n\n"
