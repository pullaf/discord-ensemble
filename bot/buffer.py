"""Shared channel buffer — the single source of truth for what was said.

Every human message and every persona reply is appended here in order.
When a persona's brain is called, it draws its conversation context from
this shared history instead of a private per-character silo, so every
character sees the same reality: who said what, who already answered,
what's actually being discussed right now.

Redis-backed via store.lpush_trim/lrange (atomic push + trim + TTL in one
pipeline round-trip). Falls back to an in-memory deque when Redis is off
— same degradation contract as the rest of the store.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict, deque
from typing import Optional

from . import store
from .config import cfg

# In-memory fallback: newest entry at index 0 (mirrors Redis LPUSH order).
_mem: dict[int, deque] = defaultdict(deque)

_KEY = "chbuf:{cid}"
_TTL = 3600  # rolling 1-hour window; extended on every push


async def push(
    cid: int,
    author: str,
    content: str,
    is_persona: bool = False,
    persona_slug: Optional[str] = None,
) -> None:
    """Append one message to the channel buffer (newest-first in storage)."""
    raw = json.dumps({
        "ts": time.time(),
        "author": author,
        "content": content,
        "is_persona": is_persona,
        "persona_slug": persona_slug,
    }, ensure_ascii=False)
    if store.available():
        await store.lpush_trim(_KEY.format(cid=cid), raw, cfg.channel_buffer_size, _TTL)
    else:
        q = _mem[cid]
        q.appendleft(raw)
        while len(q) > cfg.channel_buffer_size:
            q.pop()


async def get(cid: int) -> list[dict]:
    """Return messages in chronological order (oldest first)."""
    if store.available():
        raw = await store.lrange(_KEY.format(cid=cid), 0, cfg.channel_buffer_size - 1)
        return [json.loads(x) for x in reversed(raw)]
    items = list(_mem[cid])[:cfg.channel_buffer_size]
    return [json.loads(x) for x in reversed(items)]


async def build_brain_history(cid: int, persona_slug: str) -> list[dict]:
    """Build a [{role, content}] list for llm.brain_reply from the channel buffer.

    This persona's own past replies become "assistant" turns so the model
    maintains conversational continuity. Everything else — humans and other
    personas — becomes a "user" turn prefixed with the speaker's name, so
    the brain can track who said what in a multi-party channel.
    """
    history: list[dict] = []
    for msg in await get(cid):
        if msg["is_persona"] and msg.get("persona_slug") == persona_slug:
            history.append({"role": "assistant", "content": msg["content"]})
        else:
            history.append({"role": "user", "content": f"{msg['author']}: {msg['content']}"})
    return history
