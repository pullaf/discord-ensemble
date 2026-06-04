"""Optional Redis-backed persistence.

Two things survive a reboot when REDIS_URL is set:
  - active conversation flows (with a TTL = engagement timeout, so stale ones
    expire on their own instead of resurrecting)
  - live-tuned config overrides from the dashboard

Everything degrades gracefully: if Redis is unset or unreachable, the bot runs
exactly as before (in-memory only). All calls are best-effort and never raise.
"""
from __future__ import annotations

import json
from typing import Optional

from .config import cfg

_redis = None


async def connect():
    global _redis
    if not cfg.redis_url:
        print("[store] no REDIS_URL set; state is in-memory only", flush=True)
        return None
    try:
        import redis.asyncio as redis

        _redis = redis.from_url(cfg.redis_url, decode_responses=True)
        await _redis.ping()
        print(f"[store] redis connected: {cfg.redis_url}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[store] redis unavailable ({e}); state is in-memory only", flush=True)
        _redis = None
    return _redis


def available() -> bool:
    return _redis is not None


async def set_json(key: str, value, ex: Optional[int] = None) -> None:
    if _redis is None:
        return
    try:
        await _redis.set(key, json.dumps(value), ex=ex)
    except Exception:  # noqa: BLE001
        pass


async def get_json(key: str):
    if _redis is None:
        return None
    try:
        raw = await _redis.get(key)
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None


async def delete(key: str) -> None:
    if _redis is None:
        return
    try:
        await _redis.delete(key)
    except Exception:  # noqa: BLE001
        pass


async def keys(match: str) -> list[str]:
    if _redis is None:
        return []
    out: list[str] = []
    try:
        async for k in _redis.scan_iter(match=match):
            out.append(k)
    except Exception:  # noqa: BLE001
        pass
    return out
