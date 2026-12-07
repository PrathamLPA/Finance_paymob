"""Tell one agent's open Bitrix tab to show the admission popup.

The app's hidden frame (one per browser) keeps a stream open to us. When that agent
saves new courses on a lead, the server puts a message on their stream and the frame
opens the popup. Nothing here calls Bitrix, so it costs no Bitrix REST quota.

The streams live in this process's memory: the API runs as one process. When nobody
is listening for that agent, the Generate Payment Link popup is kept here for a few
minutes and sent when their browser connects again. A restart forgets it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from typing import Any

_queues: dict[int, set[asyncio.Queue]] = defaultdict(set)
MAX_STREAMS_PER_USER = 6

HOLD_SECONDS = 5 * 60
# agent -> lead -> (give up at, message)
_held: dict[int, dict[int, tuple[float, dict[str, Any]]]] = {}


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


def encode(message: dict[str, Any]) -> str:
    return json.dumps(message, separators=(",", ":"))


def hold(user_id: int, message: dict[str, Any]) -> None:
    """Keep a popup for an agent whose browser is not connected right now."""
    _held.setdefault(int(user_id), {})[int(message["lead_id"])] = (
        time.monotonic() + HOLD_SECONDS,
        message,
    )


def held(user_id: int) -> list[dict[str, Any]]:
    """The agent's kept popups that have not expired."""
    kept = _held.get(int(user_id))
    if not kept:
        return []
    now = time.monotonic()
    for lead_id in [lead for lead, (until, _) in kept.items() if until <= now]:
        del kept[lead_id]
    if not kept:
        _held.pop(int(user_id), None)
        return []
    return [message for _, message in kept.values()]


def take_held(user_id: int, message: dict[str, Any]) -> bool:
    """Claim a kept popup. False when it is gone or was replaced by a newer one."""
    kept = _held.get(int(user_id), {})
    item = kept.get(int(message["lead_id"]))
    if item is None or item[1]["id"] != message["id"]:
        return False
    del kept[int(message["lead_id"])]
    if not kept:
        _held.pop(int(user_id), None)
    return True


def drop_held(lead_id: int) -> None:
    """A newer prompt for this lead replaces whatever was kept for anyone."""
    for user_id in list(_held):
        _held[user_id].pop(int(lead_id), None)
        if not _held[user_id]:
            del _held[user_id]


def publish(user_id: int, message: dict[str, Any]) -> int:
    """Send to every open stream of that agent. Returns how many received it."""
    delivered = 0
    payload = encode(message)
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
    _held.clear()
