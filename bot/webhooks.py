"""Webhook layer: post messages as personas (one webhook per persona/channel).

A persona's avatar can come from a pasted image (bytes stored locally at
data/personas/avatars/<slug>) or from a URL we fetch once. Since a pasted image
has no public URL Discord could fetch, the avatar is applied to the persona's
own webhook (Discord stores it) rather than via a per-message avatar_url.

We also keep a bounded map of recent webhook message_id -> persona slug so the
orchestrator knows which persona posted a given message.
"""
from __future__ import annotations

import os
from collections import OrderedDict

import discord
import httpx

from .config import cfg

_webhooks: dict[tuple[int, str], discord.Webhook] = {}   # (channel_id, slug) -> Webhook
_applied: dict[tuple[int, str], str] = {}                # (channel_id, slug) -> avatar marker
_msg_persona: "OrderedDict[int, str]" = OrderedDict()    # message_id -> slug
_MAX_MAP = 2000
_http = httpx.AsyncClient(timeout=20.0)


def avatars_dir() -> str:
    return os.path.join(cfg.personas_dir, "avatars")


def avatar_path(slug: str) -> str:
    return os.path.join(avatars_dir(), slug)


def has_local_avatar(slug: str) -> bool:
    return os.path.exists(avatar_path(slug))


def save_avatar_bytes(slug: str, data: bytes) -> None:
    os.makedirs(avatars_dir(), exist_ok=True)
    with open(avatar_path(slug), "wb") as fh:
        fh.write(data)


def _remember(message_id: int, slug: str):
    _msg_persona[message_id] = slug
    while len(_msg_persona) > _MAX_MAP:
        _msg_persona.popitem(last=False)


def persona_for_message(message: discord.Message) -> str | None:
    return _msg_persona.get(message.id)


def _target(channel):
    if isinstance(channel, discord.Thread):
        return channel.parent, channel
    return channel, None


def _wh_name(slug: str) -> str:
    return f"{cfg.webhook_name}-{slug}"[:80]


def _avatar_marker(persona) -> str:
    p = avatar_path(persona.slug)
    if os.path.exists(p):
        return f"file:{int(os.path.getmtime(p))}"
    return f"url:{persona.avatar_url}"


async def _avatar_bytes(persona) -> bytes | None:
    p = avatar_path(persona.slug)
    if os.path.exists(p):
        try:
            with open(p, "rb") as fh:
                return fh.read()
        except OSError:
            return None
    if persona.avatar_url and persona.avatar_url.startswith("http"):
        try:
            r = await _http.get(persona.avatar_url)
            r.raise_for_status()
            return r.content
        except Exception:  # noqa: BLE001
            return None
    return None


async def _get(channel, persona):
    wh_channel, thread = _target(channel)
    if wh_channel is None:
        return None, None
    key = (wh_channel.id, persona.slug)
    wh = _webhooks.get(key)
    try:
        if wh is None:
            existing = await wh_channel.webhooks()
            wh = discord.utils.get(existing, name=_wh_name(persona.slug))
            if wh is None:
                wh = await wh_channel.create_webhook(
                    name=_wh_name(persona.slug), avatar=await _avatar_bytes(persona))
                _applied[key] = _avatar_marker(persona)
            _webhooks[key] = wh
        # keep the avatar in sync if it changed
        marker = _avatar_marker(persona)
        if _applied.get(key) != marker:
            await wh.edit(avatar=await _avatar_bytes(persona))
            _applied[key] = marker
        return wh, thread
    except discord.Forbidden:
        print(f"[webhooks] missing Manage Webhooks in {wh_channel.id}", flush=True)
        return None, None
    except discord.HTTPException as e:
        print(f"[webhooks] error: {e}", flush=True)
        return wh, thread  # may still be usable for sending


async def send_as(channel, persona, content: str) -> discord.Message | None:
    wh, thread = await _get(channel, persona)
    if wh is None:
        return None
    kwargs = {"content": content, "username": persona.name, "wait": True,
              "allowed_mentions": discord.AllowedMentions.none()}
    if thread is not None:
        kwargs["thread"] = thread
    try:
        msg = await wh.send(**kwargs)
        _remember(msg.id, persona.slug)
        return msg
    except discord.HTTPException as e:
        print(f"[webhooks] send failed: {e}", flush=True)
        return None
