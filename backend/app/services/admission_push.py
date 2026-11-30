"""Tell one agent's open Bitrix tab to show the admission popup.

The app's hidden frame (one per browser) keeps a stream open to us. When that agent
saves new courses on a lead, the server puts a message on their stream and the frame
opens the popup. Nothing here calls Bitrix, so it costs no Bitrix REST quota.

The streams live in this process's memory: the API runs as one process. When nobody
is listening for that agent, the caller falls back to a Bitrix notification.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

_queues: dict[int, set[asyncio.Queue]] = defaultdict(set)
MAX_STREAMS_PER_USER = 6


def subscribe(user_id: int) -> asyncio.Queue | None:
    streams = _queues[int(user_id)]
    if len(streams) >= MAX_STREAMS_PER_USER:
        return None
    queue: asyncio.Queue = asyncio.Queue(maxsize=20)
    streams.add(queue)
    return queue


def unsubscribe(user_id: int, queue: asyncio.Queue) -> None:
    streams = _queues.get(int(user_id))
    if streams is None:
        return
    streams.discard(queue)
    if not streams:
        _queues.pop(int(user_id), None)


def listening(user_id: int) -> bool:
    return bool(_queues.get(int(user_id)))


def publish(user_id: int, message: dict[str, Any]) -> int:
    """Send to every open stream of that agent. Returns how many received it."""
    delivered = 0
    payload = json.dumps(message, separators=(",", ":"))
    for queue in list(_queues.get(int(user_id), ())):
        try:
            queue.put_nowait(payload)
            delivered += 1
        except asyncio.QueueFull:
            continue
    return delivered


def stats() -> dict[str, int]:
    return {
        "agents_listening": len(_queues),
        "streams": sum(len(v) for v in _queues.values()),
    }


def reset() -> None:
    _queues.clear()
