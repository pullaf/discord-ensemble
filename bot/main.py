"""Orchestrator: one real bot user that conducts N webhook personas.

The bot itself never speaks as a character. For each incoming message it runs,
per enabled persona, the routing + gatekeeper pipeline, an arbiter picks who (if
anyone) replies, and the reply is posted via a channel webhook with that
persona's name/avatar. A loop governor caps persona-to-persona chatter.
"""
from __future__ import annotations

import asyncio
import random
import re
import time
import zlib
from collections import defaultdict

import discord
from discord import app_commands

from .config import cfg
from .flows import FlowRegistry
from .gatekeeper import decide
from . import llm, monitor, store, flows, usermem, webhooks, commands, channels, buffer
from .personas import PersonaRegistry

intents = discord.Intents.default()
intents.message_content = True  # REQUIRED: enable in the Developer Portal too

persona_reg = PersonaRegistry()
flow_regs: dict[str, FlowRegistry] = {}
_commands_synced = False

# Behavioural rules appended to every persona's prompt (multi-char + language).
SHARED_SUFFIX = (
    "You're chatting in a Discord server with multiple people, and sometimes "
    "other characters too. Each incoming message is prefixed with who said it — "
    "use that to know who's talking, and address people by name when natural. "
    "Do NOT prefix your OWN reply with a name or 'Name:' — the system shows your "
    "name automatically; output only your message text. Reply in the SAME "
    "language as the latest message; never switch language on your own. Keep it "
    "short and casual like real chat: no narration, no stage directions, no 'as an AI'."
)


def _strip_name_prefix(text: str, persona_obj, history: list[dict]) -> str:
    """Drop a leading 'Name:' the model copied from the transcript format —
    only when it matches this persona or a real speaker in the history."""
    m = re.match(r"\s*([^\n:]{1,40}):\s+(.*)", text, re.S)
    if not m:
        return text
    names = {persona_obj.name.lower()}
    for turn in history:
        mm = re.match(r"([^\n:]{1,40}):\s", turn.get("content", ""))
        if mm:
            names.add(mm.group(1).strip().lower())
    if m.group(1).strip().lower() in names:
        return m.group(2).lstrip()
    return text


def _reply_quote(source_msg) -> str:
    """A faked 'reply' header (webhooks can't do native replies): a subtext line
    with the author's name linking to their original message."""
    snippet = " ".join((source_msg.content or "").split())[:70]
    name = source_msg.author.display_name
    return f"-# ↪ [{name}]({source_msg.jump_url}): {snippet}\n"

# Per-channel state
_recent_speakers: dict[int, dict[int, float]] = defaultdict(dict)  # human activity
_recent_personas: dict[int, dict[str, float]] = defaultdict(dict)  # persona activity (slug -> ts)
_human_last: dict[int, float] = defaultdict(float)
_persona_chain: dict[int, int] = defaultdict(int)   # consecutive persona turns since a human
_persona_last: dict[int, float] = defaultdict(float)
_locks: dict[int, asyncio.Lock] = {}
_backfilled: set[int] = set()

# Debounce
_buffers: dict[int, list[discord.Message]] = defaultdict(list)
_timers: dict[int, asyncio.Task] = {}


def persona_uid(slug: str) -> int:
    """Stable synthetic 'user id' for a persona, for flow participation."""
    return -(zlib.crc32(slug.encode()) & 0x7FFFFFFF) - 1


def flow_reg(slug: str) -> FlowRegistry:
    reg = flow_regs.get(slug)
    if reg is None:
        reg = FlowRegistry(namespace=slug)
        flow_regs[slug] = reg
        asyncio.create_task(reg.reaper_loop())
    return reg


def _lock(cid: int) -> asyncio.Lock:
    lk = _locks.get(cid)
    if lk is None:
        lk = _locks[cid] = asyncio.Lock()
    return lk


def _active_humans(cid: int) -> int:
    seen = _recent_speakers.get(cid, {})
    cutoff = time.time() - cfg.active_window
    for uid in [u for u, ts in seen.items() if ts < cutoff]:
        del seen[uid]
    return len(seen)


def _other_persona_engaged(cid: int, slug: str) -> bool:
    """Is some persona OTHER than `slug` still active in this channel? Used to
    suppress the solo tier so bystanders don't pounce on an ongoing chat."""
    seen = _recent_personas.get(cid, {})
    cutoff = time.time() - cfg.engaged_window
    for s in [s for s, ts in seen.items() if ts < cutoff]:
        del seen[s]
    return any(s != slug for s in seen)


def _name_addressed(persona, text: str) -> bool:
    return any(re.search(rf"\b{re.escape(n)}\b", text, re.IGNORECASE) is not None
               for n in persona.listen_names())


def _any_addressed(text: str) -> bool:
    return any(_name_addressed(p, text) for p in persona_reg.enabled())


# Phrases that read as "characters, pipe down". Kept fairly explicit to avoid
# false positives; /persona hush is the deterministic fallback.
_HUSH_RE = re.compile(
    r"shut\s*up|shut\s*it|shut the (?:hell|f\w*)\s*up|\bstfu\b|"
    r"stop (?:talking|replying|responding|spamming|chatting)|"
    r"be quiet|quiet down|pipe down|\bshush\b|"
    r"黙って|だまれ|うるさい|静かに",
    re.IGNORECASE,
)


def _is_hush_request(text: str) -> bool:
    return bool(_HUSH_RE.search(text))


async def _resolve_reply(message: discord.Message):
    """Returns (replied_human_id, replied_persona_slug)."""
    ref = message.reference
    if not ref:
        return None, None
    resolved = ref.resolved if isinstance(ref.resolved, discord.Message) else None
    if resolved is None and ref.message_id:
        try:
            resolved = await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None, None
    if resolved is None:
        return None, None
    slug = webhooks.persona_for_message(resolved)
    if slug:
        return None, slug
    return resolved.author.id, None


class CharacterClient(discord.Client):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # Config (durable file) + persistence
        cfg.load_or_seed_file()
        await store.connect()
        persona_reg.load_all()
        channels.load()
        for p in persona_reg.all():
            await flow_reg(p.slug).load_all()
        await usermem.load_all()
        asyncio.create_task(usermem.flush_loop())

        monitor.bind(lambda: _flows_snapshot(), persona_reg,
                 lambda: [(g.id, g.name) for g in client.guilds])
        await monitor.start_dashboard()

        commands.register(self.tree, persona_reg)

        uses_ollama = "ollama" in {cfg.gatekeeper_provider, cfg.brain_provider, cfg.embed_provider}
        if uses_ollama:
            for attempt in range(150):
                try:
                    r = await llm._http.get(f"{cfg.ollama_host}/api/tags", timeout=5.0)
                    if r.status_code == 200:
                        print("[startup] ollama reachable", flush=True)
                        break
                except Exception:
                    pass
                if attempt % 5 == 0:
                    print("[startup] waiting for ollama...", flush=True)
                await asyncio.sleep(2)


client = CharacterClient(intents=intents)


def _flows_snapshot() -> list[dict]:
    out = []
    for reg in flow_regs.values():
        out.extend(reg.snapshot())
    return out


async def _sync_commands(guild: discord.Guild) -> None:
    """Publish the slash commands to one guild (instant, vs. global propagation)."""
    try:
        client.tree.copy_global_to(guild=guild)
        await client.tree.sync(guild=guild)
        print(f"[commands] synced to {guild.id}", flush=True)
    except discord.Forbidden:
        # Bot was invited without the applications.commands scope — re-invite with
        # scope=bot+applications.commands or the commands can't register here.
        print(f"[commands] sync forbidden for {guild.id} — missing "
              f"applications.commands scope? re-invite the bot.", flush=True)
    except discord.HTTPException as e:
        print(f"[commands] sync failed for {guild.id}: {e}", flush=True)


@client.event
async def on_ready():
    global _commands_synced
    print(f"[ready] logged in as {client.user} (id={client.user.id})", flush=True)
    print(f"[config] gatekeeper={cfg.gatekeeper_provider} brain={cfg.brain_provider} "
          f"embed={cfg.embed_provider} · personas={[p.slug for p in persona_reg.enabled()]}",
          flush=True)
    if not _commands_synced:
        _commands_synced = True
        for g in client.guilds:
            await _sync_commands(g)
        print(f"[commands] synced to {len(client.guilds)} guild(s)", flush=True)


@client.event
async def on_guild_join(guild: discord.Guild):
    # Added to a server while already running — on_ready won't fire again, so
    # sync this guild's commands now instead of waiting for a restart.
    print(f"[commands] joined guild {guild.id}; syncing commands", flush=True)
    await _sync_commands(guild)


@client.event
async def on_message(message: discord.Message):
    # A message posted by one of our personas (via webhook)?
    if message.webhook_id:
        slug = webhooks.persona_for_message(message)
        if slug is not None:
            await _on_persona_message(message, slug)
        return
    if message.author.bot or message.author.id == client.user.id or not message.content:
        return
    if message.guild is None:
        return  # personas live in guild channels (webhooks); ignore DMs

    cid = message.channel.id
    now = time.time()
    silence = now - _human_last[cid]  # gap before this message (for hush reset)
    _recent_speakers[cid][message.author.id] = now
    _human_last[cid] = now
    _persona_chain[cid] = 0  # a human resets the chain

    # "Shut up" — hush the channel and don't reply to the request itself.
    if _is_hush_request(message.content):
        channels.set_hushed(cid, True)
        if cid in _timers and not _timers[cid].done():
            _timers[cid].cancel()
        _timers.pop(cid, None)
        _buffers.pop(cid, None)
        return

    # A hush lifts when a character is named again (re-summon) or the room has
    # been dead long enough that this is a fresh conversation.
    named = _any_addressed(message.content)
    if channels.is_hushed(cid) and (named or silence >= cfg.hush_reset_silence):
        channels.set_hushed(cid, False)

    _buffers[cid].append(message)

    if named:
        if cid in _timers and not _timers[cid].done():
            _timers[cid].cancel()
        _timers.pop(cid, None)
        batch = _buffers.pop(cid, [])
        if batch:
            await _handle_human_batch(batch)
        return

    if cid in _timers and not _timers[cid].done():
        _timers[cid].cancel()
    _timers[cid] = asyncio.create_task(_flush_after_lull(cid))


async def _flush_after_lull(cid: int):
    try:
        await asyncio.sleep(cfg.debounce_seconds)
    except asyncio.CancelledError:
        return
    batch = _buffers.pop(cid, [])
    _timers.pop(cid, None)
    if batch:
        await _handle_human_batch(batch)


async def _handle_human_batch(batch: list[discord.Message]):
    last = batch[-1]
    channel = last.channel
    cid = channel.id
    author = last.author
    gid = channel.guild.id if channel.guild else 0
    combined = "\n".join(m.content for m in batch)

    reply_human_id, reply_slug = await _resolve_reply(last)
    mentioned_ids = {u.id for u in last.mentions}
    active = _active_humans(cid)
    wild = channels.is_wild(cid) and not channels.is_hushed(cid)

    # Push each message to the shared channel buffer so every persona's brain
    # sees a complete, ordered view of what was actually said in this channel.
    for m in batch:
        await buffer.push(cid, m.author.display_name, m.content)

    candidates = []
    for p in persona_reg.enabled():
        if not p.active_in(gid):
            continue
        reg = flow_reg(p.slug)
        flow, reason = await reg.route(
            channel_id=cid, author_id=author.id, name=author.display_name,
            content=combined, bot_id=client.user.id,
            mentioned_ids=mentioned_ids, reply_to_author_id=reply_human_id,
        )
        flow.add_message(author.id, author.display_name, combined, is_bot=False)
        await usermem.record(p.slug, gid, author.id, author.display_name, combined)
        addressed = _name_addressed(p, combined) or reply_slug == p.slug
        decision = await decide(flow, addressed=addressed, text=combined,
                                match_reason=reason, active_humans=active,
                                keywords=p.keywords, wild=wild,
                                others_engaged=_other_persona_engaged(cid, p.slug))
        monitor.log_event(persona=p.slug, type="decision", author=author.display_name,
                          text=combined[:140], route=reason, tier=decision.tier,
                          respond=decision.respond, detail=decision.detail)
        await flows.persist(flow)
        if decision.respond:
            candidates.append((p, flow, addressed))

    await _dispatch(channel, cid, candidates, human_author=author,
                    source_msg=last, multiuser=active >= 2)


async def _on_persona_message(message: discord.Message, slug: str):
    """One of our personas spoke (webhook). Feed it to the OTHERS and maybe let
    them react, under the loop governor."""
    channel = message.channel
    cid = channel.id
    gid = channel.guild.id if channel.guild else 0
    content = message.content
    speaker = persona_reg.get(slug)
    speaker_name = speaker.name if speaker else slug
    author_pid = persona_uid(slug)
    now = time.time()

    may_react = (_persona_chain[cid] < cfg.max_persona_chain
                 and (now - _human_last[cid]) < cfg.persona_react_window)
    active = _active_humans(cid)
    wild = channels.is_wild(cid) and not channels.is_hushed(cid)

    candidates = []
    for p in persona_reg.enabled():
        if p.slug == slug:
            continue
        if not p.active_in(gid):
            continue
        reg = flow_reg(p.slug)
        flow, reason = await reg.route(
            channel_id=cid, author_id=author_pid, name=speaker_name,
            content=content, bot_id=client.user.id, mentioned_ids=set(),
            reply_to_author_id=None,
        )
        flow.add_message(author_pid, speaker_name, content, is_bot=False)
        await flows.persist(flow)
        if not may_react:
            continue
        addressed = _name_addressed(p, content)
        decision = await decide(flow, addressed=addressed, text=content,
                                match_reason=reason, active_humans=active,
                                keywords=p.keywords, wild=wild,
                                others_engaged=_other_persona_engaged(cid, p.slug))
        monitor.log_event(persona=p.slug, type="decision", author=speaker_name,
                          text=content[:140], route=reason, tier=decision.tier,
                          respond=decision.respond, detail=decision.detail)
        if decision.respond:
            candidates.append((p, flow, addressed))

    if candidates and (now - _persona_last[cid]) >= cfg.persona_reply_cooldown:
        await _dispatch(channel, cid, candidates, human_author=None)


async def _dispatch(channel, cid: int, candidates: list, human_author,
                    source_msg=None, multiuser=False):
    if not candidates:
        return
    addressed = [c for c in candidates if c[2]]
    chosen = (addressed or candidates)[:cfg.max_personas_per_msg]
    async with _lock(cid):
        for persona_obj, flow, _addr in chosen:
            await _do_reply(channel, cid, persona_obj, flow, human_author,
                            source_msg=source_msg, multiuser=multiuser)


async def _do_reply(channel, cid: int, persona_obj, flow, human_author,
                    source_msg=None, multiuser=False):
    gid = channel.guild.id if channel.guild else 0
    memory = usermem.facts_block(persona_obj.slug, gid, human_author.id) if human_author else ""
    system = f"{persona_obj.prompt}\n\n{SHARED_SUFFIX}"
    # Use the shared channel buffer for context: every persona sees the same
    # real channel history (humans + all other persona replies), not a private
    # per-character silo that misses what others have already said.
    brain_history = await buffer.build_brain_history(cid, persona_obj.slug)
    try:
        reply = await llm.brain_reply(system, brain_history, memory=memory)
    except Exception as e:  # noqa: BLE001
        print(f"[dispatch] brain error: {e}", flush=True)
        return
    if not reply:
        return
    reply = _strip_name_prefix(reply, persona_obj, brain_history)

    # Faked reply (webhooks can't do native replies) — sparingly, in group chats.
    if source_msg is not None and multiuser and random.random() < cfg.reply_quote_chance:
        reply = _reply_quote(source_msg) + reply

    delay = min(len(reply) / cfg.chars_per_second, cfg.max_typing_delay) * random.uniform(0.8, 1.2)
    await asyncio.sleep(delay)

    sent = await webhooks.send_as(channel, persona_obj, reply)
    if sent is None:
        monitor.log_event(persona=persona_obj.slug, type="decision", author="(system)",
                          text="webhook send failed — needs Manage Webhooks", route="-",
                          tier="dropped", respond=False, detail="no webhook")
        return

    # Push the reply into the shared buffer so other personas and future replies
    # in this channel can see what was just said.
    await buffer.push(cid, persona_obj.name, reply, is_persona=True, persona_slug=persona_obj.slug)

    flow.add_message(persona_uid(persona_obj.slug), persona_obj.name, reply, is_bot=True)
    flow.bot_last_spoke = time.time()
    await flows.persist(flow)
    _persona_last[cid] = time.time()
    _recent_personas[cid][persona_obj.slug] = time.time()
    _persona_chain[cid] += 1
    monitor.log_event(persona=persona_obj.slug, type="reply", flow=flow.flow_id, reply=reply)


def main():
    if not cfg.discord_token:
        raise SystemExit("DISCORD_TOKEN is not set (see .env.example)")
    try:
        client.run(cfg.discord_token, log_handler=None)
    finally:
        asyncio.run(llm.aclose())


if __name__ == "__main__":
    main()
