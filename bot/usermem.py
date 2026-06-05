"""Durable per-user memory (LLM-summarized facts), scoped per (persona, server).

Stored as JSON files under data/memory/<persona>/<guild>/<user>.json — durable,
inspectable, and migrated by copying the folder. A cheap model periodically
distills each user's recent messages into a few bullet facts, injected into that
persona's prompt. An in-memory cache mirrors the files for fast sync lookups.

Housekeeping (flush_loop): consolidates idle buffers, and FORGETS a profile a
persona hasn't interacted with for memory_retention_days (each interaction
renews last_seen). Distinct from flows, which are ephemeral and live in Redis.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

from .config import cfg
from . import llm, store

# (persona_slug, guild_id, user_id) -> record dict
_cache: dict[tuple[str, int, int], dict] = {}
_summarizing: set[tuple[str, int, int]] = set()


def _path(slug: str, gid: int, uid: int) -> str:
    return os.path.join(cfg.memory_dir, slug, str(gid), f"{uid}.json")


def _blank(name: str) -> dict:
    return {"name": name, "facts": "", "buffer": [], "count": 0, "last_seen": 0.0}


def _load(slug: str, gid: int, uid: int) -> dict | None:
    hit = _cache.get((slug, gid, uid))
    if hit is not None:
        return hit
    path = _path(slug, gid, uid)
    if os.path.exists(path):
        try:
            with open(path) as fh:
                rec = json.load(fh)
            _cache[(slug, gid, uid)] = rec
            return rec
        except (OSError, ValueError):
            return None
    return None


def _save(slug: str, gid: int, uid: int, rec: dict) -> None:
    _cache[(slug, gid, uid)] = rec
    path = _path(slug, gid, uid)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(rec, fh, indent=2)
    except OSError as e:
        print(f"[usermem] save failed: {e}", flush=True)


def forget(slug: str, gid: int, uid: int) -> bool:
    _cache.pop((slug, gid, uid), None)
    try:
        os.remove(_path(slug, gid, uid))
    except OSError:
        pass
    return True


def facts_block(slug: str, gid: int, uid: int) -> str:
    """Prompt fragment: what this persona remembers about the user (cache-only)."""
    if not cfg.memory_enabled:
        return ""
    rec = _cache.get((slug, gid, uid))
    if not rec or not rec.get("facts"):
        return ""
    return f"What you remember about {rec['name']} from past chats:\n{rec['facts']}"


async def record(slug: str, gid: int, uid: int, name: str, text: str) -> None:
    if not cfg.memory_enabled:
        return
    rec = _load(slug, gid, uid) or _blank(name)
    rec["name"] = name
    rec["last_seen"] = time.time()
    rec["buffer"] = (rec.get("buffer", []) + [text])[-cfg.memory_buffer:]
    rec["count"] = rec.get("count", 0) + 1
    _save(slug, gid, uid, rec)
    if rec["count"] >= cfg.memory_every and (slug, gid, uid) not in _summarizing:
        asyncio.create_task(_summarize(slug, gid, uid))


async def _summarize(slug: str, gid: int, uid: int) -> None:
    _summarizing.add((slug, gid, uid))
    try:
        rec = _load(slug, gid, uid)
        if not rec or not rec.get("buffer"):
            return
        facts = await llm.memory_summarize(rec["name"], rec.get("facts", ""), rec["buffer"])
        # Only overwrite when we got something — an empty result means "nothing
        # durable here", so keep the existing profile rather than wiping it on a
        # blip. Either way, consume the buffer so noise isn't re-summarized forever.
        if facts:
            rec["facts"] = facts
        rec["buffer"] = []
        rec["count"] = 0
        _save(slug, gid, uid, rec)
        print(f"[usermem] {slug} refreshed memory for {rec['name']}"
              f"{'' if facts else ' (nothing durable)'}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[usermem] summarize failed: {e}", flush=True)
    finally:
        _summarizing.discard((slug, gid, uid))


async def flush_loop():
    """Consolidate idle buffers, and forget profiles past the retention window."""
    if not cfg.memory_enabled:
        return
    while True:
        await asyncio.sleep(60)
        try:
            now = time.time()
            retain = cfg.memory_retention_days * 86400
            for key, rec in list(_cache.items()):
                idle = now - rec.get("last_seen", 0)
                if retain > 0 and idle > retain:
                    forget(*key)
                    print(f"[usermem] forgot {rec.get('name')} ({key[0]}) — idle {int(idle/86400)}d", flush=True)
                    continue
                if (rec.get("count", 0) > 0 and rec.get("buffer")
                        and idle > cfg.memory_idle_flush and key not in _summarizing):
                    await _summarize(*key)
        except Exception as e:  # noqa: BLE001
            print(f"[usermem] flush loop error: {e}", flush=True)


def snapshot() -> list[dict]:
    out = []
    for (slug, gid, uid), rec in _cache.items():
        out.append({
            # IDs as strings: Discord snowflakes exceed JS's safe-integer range,
            # so emitting them as JSON numbers would round them in the browser
            # (and break the forget button, which round-trips them back).
            "persona": slug, "guild": str(gid), "user": str(uid),
            "name": rec.get("name", "?"), "facts": rec.get("facts", ""),
            "pending": rec.get("count", 0), "last_seen": int(rec.get("last_seen", 0)),
        })
    return out


async def load_all() -> int:
    """Warm the cache from disk on boot (or migrate from Redis on first run)."""
    base = cfg.memory_dir
    n = 0
    for slug in (os.listdir(base) if os.path.isdir(base) else []):
        sdir = os.path.join(base, slug)
        if not os.path.isdir(sdir):
            continue
        for gid in os.listdir(sdir):
            gdir = os.path.join(sdir, gid)
            if not os.path.isdir(gdir):
                continue
            for fn in os.listdir(gdir):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(gdir, fn)) as fh:
                        rec = json.load(fh)
                    uid = int(fn[:-5])
                    _cache[(slug, int(gid), uid)] = rec
                    n += 1
                except (OSError, ValueError):
                    pass
    if n:
        print(f"[usermem] loaded {n} profile(s) from disk", flush=True)
        return n
    return await _migrate_from_redis()


async def _migrate_from_redis() -> int:
    """One-time: pull old Redis-stored memory (user:slug:gid:uid) into files."""
    m = 0
    for key in await store.keys("user:*"):
        rec = await store.get_json(key)
        parts = key.split(":")
        if not rec or len(parts) != 4:
            continue
        _, slug, gid, uid = parts
        try:
            _save(slug, int(gid), int(uid), rec)
            m += 1
        except ValueError:
            pass
    if m:
        print(f"[usermem] migrated {m} profile(s) from redis -> files", flush=True)
    return m
