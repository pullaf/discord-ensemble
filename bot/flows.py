"""Flow registry: the bot can juggle several independent conversation threads
per channel, isolate topics, and pull people into / drop people from a thread.

A "Flow" is one conversational circle: a set of participants, a rolling topic
embedding, and the message history fed to the brain. A channel holds many flows.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

from .config import cfg
from . import llm, store


@dataclass
class Flow:
    flow_id: str
    channel_id: int = 0
    ns: str = ""  # persona slug this flow belongs to
    participants: dict[int, float] = field(default_factory=dict)  # user_id -> last_seen ts
    history: list[dict] = field(default_factory=list)     # [{role, content, author_id, name}]
    topic_embedding: Optional[list[float]] = None
    topic_text: str = ""
    last_activity: float = field(default_factory=time.time)
    silence_counter: int = 0                              # unrelated msgs since we last engaged
    bot_last_spoke: float = 0.0

    def to_dict(self) -> dict:
        return {
            "flow_id": self.flow_id,
            "channel_id": self.channel_id,
            "ns": self.ns,
            "participants": {str(u): ts for u, ts in self.participants.items()},
            "history": self.history,
            "topic_embedding": self.topic_embedding,
            "topic_text": self.topic_text,
            "last_activity": self.last_activity,
            "silence_counter": self.silence_counter,
            "bot_last_spoke": self.bot_last_spoke,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Flow":
        return cls(
            flow_id=d["flow_id"],
            channel_id=d.get("channel_id", 0),
            ns=d.get("ns", ""),
            participants=_parse_participants(d.get("participants")),
            history=d.get("history", []),
            topic_embedding=d.get("topic_embedding"),
            topic_text=d.get("topic_text", ""),
            last_activity=d.get("last_activity", time.time()),
            silence_counter=d.get("silence_counter", 0),
            bot_last_spoke=d.get("bot_last_spoke", 0.0),
        )

    def _key(self) -> str:
        return f"flow:{self.ns}:{self.channel_id}:{self.flow_id}"

    def add_message(self, author_id: int, name: str, content: str, is_bot: bool):
        role = "assistant" if is_bot else "user"
        # For the brain we prefix non-bot turns with the speaker name so it can
        # tell a 3-way conversation apart.
        text = content if is_bot else f"{name}: {content}"
        self.history.append({"role": role, "content": text})
        if len(self.history) > cfg.history_limit:
            self.history = self.history[-cfg.history_limit:]
        self.last_activity = time.time()
        if not is_bot:
            self.participants[author_id] = time.time()

    def transcript(self, n: int = 8) -> str:
        return "\n".join(m["content"] for m in self.history[-n:])

    def age(self) -> float:
        return time.time() - self.last_activity


def _parse_participants(p) -> dict[int, float]:
    """Accept either the new {uid: ts} form or the old [uid, ...] list form."""
    if isinstance(p, dict):
        return {int(u): ts for u, ts in p.items()}
    if isinstance(p, list):
        now = time.time()
        return {int(u): now for u in p}
    return {}


async def persist(flow: Flow) -> None:
    """Best-effort save of one flow, with a TTL so stale flows expire by
    themselves rather than resurrecting after a long downtime."""
    if not store.available():
        return
    ttl = int(cfg.engagement_timeout) + 30
    await store.set_json(flow._key(), flow.to_dict(), ex=ttl)


class FlowRegistry:
    """One registry per persona; maps channel_id -> list[Flow]."""

    def __init__(self, namespace: str = ""):
        self.namespace = namespace
        self._channels: dict[int, list[Flow]] = {}
        self._counter = 0

    def _new_id(self) -> str:
        self._counter += 1
        return f"flow-{self._counter}"

    def flows_for(self, channel_id: int) -> list[Flow]:
        return self._channels.setdefault(channel_id, [])

    def create_flow(self, channel_id: int) -> Flow:
        flow = Flow(flow_id=self._new_id(), channel_id=channel_id, ns=self.namespace)
        self.flows_for(channel_id).append(flow)
        return flow

    async def load_all(self) -> int:
        """Restore this persona's flows from Redis on boot (TTL not lapsed)."""
        restored = 0
        for key in await store.keys(f"flow:{self.namespace}:*"):
            d = await store.get_json(key)
            if not d:
                continue
            flow = Flow.from_dict(d)
            if flow.age() >= cfg.engagement_timeout:
                await store.delete(key)   # already stale; don't resurrect it
                continue
            self._channels.setdefault(flow.channel_id, []).append(flow)
            # keep flow-id counter ahead of anything we loaded
            try:
                n = int(flow.flow_id.split("-")[1])
                self._counter = max(self._counter, n)
            except (IndexError, ValueError):
                pass
            restored += 1
        if restored:
            print(f"[store] restored {restored} flow(s) from redis", flush=True)
        return restored

    async def _maybe_refresh_topic(self, flow: Flow, latest: str):
        """Keep the flow's topic current: track the latest line, and periodically
        re-embed from the recent transcript so semantic routing follows drift."""
        flow.topic_text = latest[:200]
        if cfg.topic_refresh_every <= 0:
            return
        n = len(flow.history)
        if n > 0 and n % cfg.topic_refresh_every == 0:
            emb = await llm.embed(flow.transcript(6))
            if emb:
                flow.topic_embedding = emb

    def snapshot(self) -> list[dict]:
        """Flat view of all active flows, for the debug dashboard."""
        now = time.time()
        out = []
        for cid, flows in self._channels.items():
            for f in flows:
                out.append({
                    "flow_id": f.flow_id,
                    "persona": self.namespace,
                    "channel": cid,
                    "participants": len(f.participants),
                    "messages": len(f.history),
                    "age": int(f.age()),
                    "expires_in": max(0, int(cfg.engagement_timeout - f.age())),
                    "silence": f.silence_counter,
                    "bot_spoke_ago": int(now - f.bot_last_spoke) if f.bot_last_spoke else None,
                    "topic": f.topic_text[:120],
                    "recent": [m["content"] for m in f.history[-4:]],
                })
        return out

    async def reaper_loop(self):
        """Sweep all channels on a timer so idle flows expire even when no new
        message arrives to trigger lazy reaping. Also deletes their Redis keys."""
        while True:
            await asyncio.sleep(30)
            try:
                for cid in list(self._channels.keys()):
                    expired = [f for f in self._channels.get(cid, [])
                               if f.age() >= cfg.engagement_timeout]
                    for f in expired:
                        await store.delete(f._key())
                    self.reap(cid)
                    if not self._channels.get(cid):
                        self._channels.pop(cid, None)
            except Exception as e:  # noqa: BLE001
                print(f"[flows] reaper error: {e}", flush=True)

    def reap(self, channel_id: int):
        """Drop flows that have gone quiet past the engagement timeout, and shed
        participants who haven't spoken recently so a flow can't grow into a
        permanent catch-all for the whole channel."""
        cutoff = time.time() - cfg.engagement_timeout
        kept = []
        for f in self.flows_for(channel_id):
            if f.age() >= cfg.engagement_timeout:
                continue
            f.participants = {u: ts for u, ts in f.participants.items() if ts >= cutoff}
            kept.append(f)
        self._channels[channel_id] = kept

    async def route(
        self,
        channel_id: int,
        author_id: int,
        name: str,
        content: str,
        bot_id: int,
        mentioned_ids: set[int],
        reply_to_author_id: Optional[int],
    ) -> tuple[Flow, str]:
        """Decide which flow this message belongs to. Returns (flow, match_reason).

        Cheapest checks first (social graph), then semantic, then a brand-new flow.
        """
        self.reap(channel_id)
        flows = self.flows_for(channel_id)

        # --- Layer A: social graph (zero cost) --------------------------------
        for f in flows:
            structurally_linked = (
                author_id in f.participants
                or (reply_to_author_id is not None and reply_to_author_id in f.participants)
                or bool(mentioned_ids & f.participants.keys())
            )
            if structurally_linked:
                f.silence_counter = 0
                await self._maybe_refresh_topic(f, content)
                return f, "structural"

        # --- Layer C: semantic continuation -----------------------------------
        # Preferred: one cheap local embedding + cosine similarity.
        emb = await llm.embed(content)
        if emb:
            best, best_sim = None, 0.0
            for f in flows:
                if f.topic_embedding:
                    sim = llm.cosine(emb, f.topic_embedding)
                    if sim > best_sim:
                        best, best_sim = f, sim
            if best is not None and best_sim >= cfg.semantic_threshold:
                best.silence_counter = 0
                best.topic_embedding = emb  # roll topic toward the latest message
                return best, f"semantic({best_sim:.2f})"
        elif flows:
            # Cloud-only fallback (EMBED_PROVIDER=none): no vectors available,
            # so ask the cheap gatekeeper LLM whether this continues the
            # most-recently-active thread. Bounded to one call.
            recent = max(flows, key=lambda f: f.last_activity)
            try:
                if await llm.gate_same_topic(recent.topic_text, recent.transcript(), content):
                    recent.silence_counter = 0
                    return recent, "semantic-llm"
            except Exception:
                pass  # fall through to a new flow

        # --- Side-chat accounting: this message belongs to none of the flows --
        for f in flows:
            f.silence_counter += 1

        # --- Layer B/new: spin up a fresh flow --------------------------------
        flow = Flow(flow_id=self._new_id(), channel_id=channel_id, ns=self.namespace)
        flow.topic_embedding = emb
        flow.topic_text = content[:200]
        flow.participants[author_id] = time.time()
        flows.append(flow)
        return flow, "new"
