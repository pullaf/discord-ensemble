"""Per-channel 'wild' allowlist.

Default behaviour everywhere is mention-only: a persona replies only when one of
its names/nicknames is used, or someone replies to one of its messages. Channels
explicitly flipped to 'wild' (via /persona wild) get the full gatekeeper
behaviour — ambient chatter, solo eagerness, keyword interest, etc.

Stored as a plain JSON list of channel IDs so it's durable and inspectable,
in the same spirit as the persona files.
"""
from __future__ import annotations

import json
import os

from .config import cfg

_wild: set[int] = set()

# Ephemeral (not persisted): channels temporarily hushed because a user told the
# characters to pipe down. A hush is meant to be short-lived, so it lives only in
# memory and clears on its own (re-summon or a dead-channel reset; see main.py).
_hushed: set[int] = set()


def load() -> int:
    _wild.clear()
    path = cfg.wild_channels_file
    if os.path.exists(path):
        try:
            with open(path) as fh:
                _wild.update(int(c) for c in json.load(fh))
        except (OSError, ValueError, TypeError) as e:
            print(f"[channels] could not read {path} ({e}); starting empty", flush=True)
    print(f"[channels] {len(_wild)} wild channel(s) loaded", flush=True)
    return len(_wild)


def _save() -> bool:
    path = cfg.wild_channels_file
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as fh:
            json.dump(sorted(_wild), fh)
        return True
    except OSError as e:
        print(f"[channels] save to {path} failed: {e}", flush=True)
        return False


def is_wild(cid: int) -> bool:
    return cid in _wild


def set_wild(cid: int, on: bool) -> bool:
    """Add/remove a channel from the wild set. Returns True if it changed."""
    changed = (cid in _wild) != on
    if on:
        _wild.add(cid)
    else:
        _wild.discard(cid)
    if changed:
        _save()
    return changed


def is_hushed(cid: int) -> bool:
    return cid in _hushed


def set_hushed(cid: int, on: bool) -> None:
    if on:
        _hushed.add(cid)
    else:
        _hushed.discard(cid)
