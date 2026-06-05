"""The 'should I speak?' decision, layered cheap -> expensive.

Returns a Decision describing whether to respond and why (handy for logging /
tuning the personality's chattiness).
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

from .config import cfg
from .flows import Flow
from . import llm


@dataclass
class Decision:
    respond: bool
    tier: str
    detail: str = ""


async def decide(
    flow: Flow,
    *,
    addressed: bool,          # @mention or reply to the bot
    text: str,
    match_reason: str,        # how the msg was routed into this flow
    active_humans: int = 99,  # distinct humans who spoke recently in the channel
    keywords: list[str] | None = None,  # this persona's interest keywords
    wild: bool = True,        # channel allows ambient/solo/keyword chatter
    others_engaged: bool = False,  # another persona is already in conversation here
) -> Decision:
    now = time.time()
    lowered = text.lower()

    # Tier 1 — directly addressed: always answer, enter/refresh engagement.
    if addressed:
        return Decision(True, "direct", "addressed")

    # Mention-only channel: nothing below this line may fire. The persona speaks
    # solely when named or replied-to (both handled by `addressed`).
    if not wild:
        return Decision(False, "mention-only", "channel not wild")

    # If this flow already contains the bot, we're "in the circle": high prob.
    bot_in_flow = match_reason in ("structural", "semantic") and flow.bot_last_spoke > 0
    cooling = (now - flow.bot_last_spoke) < cfg.speak_cooldown

    quiet = active_humans <= cfg.solo_max_humans

    if bot_in_flow:
        # Active participant in this thread — stay in the conversation. In a
        # quiet 1:1 she's eager (no cooldown). In a busy GROUP she paces herself
        # with the cooldown, so she can't reply to ~everything and run away.
        if not quiet and cooling:
            return Decision(False, "engaged", "cooling (group)")
        # In a group, also scale the reply chance down by how many people are
        # active, so she's a participant, not a firehose.
        prob = cfg.p_engaged if quiet else cfg.p_engaged / max(1, active_humans - cfg.solo_max_humans)
        if random.random() < prob:
            return Decision(True, "engaged", f"p={prob:.2f}")
        return Decision(False, "engaged", "rolled no")

    # Quiet channel — if essentially only this user is talking, they're really
    # talking to her. Respond eagerly: no cooldown, no LLM gate. BUT only if no
    # other character has already picked up the conversation: once someone's
    # engaged, this isn't a solo 1:1 anymore, it's a chat in progress, so a
    # bystander persona shouldn't pounce on every message — it falls through to
    # the genuine-interest tiers below (read the room).
    if quiet and not others_engaged:
        if random.random() < cfg.solo_p:
            return Decision(True, "solo", f"alone({active_humans}) p={cfg.solo_p:.2f}")
        return Decision(False, "solo", f"alone({active_humans}) rolled no")

    # Tier 2 — keyword interest.
    if any(k in lowered for k in (keywords or [])):
        prob = cfg.p_keyword * (0.0 if cooling else 1.0)
        if random.random() < prob and await _llm_ok(flow, text):
            return Decision(True, "keyword", f"p={prob:.2f}")
        return Decision(False, "keyword", "rolled no")

    # Distraction window — tiny chance to chase a shiny new flow.
    if match_reason == "new" and random.random() < cfg.p_distraction and not cooling:
        if await _llm_ok(flow, text):
            return Decision(True, "distraction", "shiny object")

    # Tier 3 — ambient lurking.
    prob = cfg.p_ambient * (0.0 if cooling else 1.0)
    if random.random() < prob and await _llm_ok(flow, text):
        return Decision(True, "ambient", f"p={prob:.2f}")

    return Decision(False, "lurk", "stayed quiet")


async def _llm_ok(flow: Flow, text: str) -> bool:
    """Optional final sanity check with the cheap model."""
    if not cfg.use_llm_gate:
        return True
    try:
        return await llm.gate_should_interject(flow.topic_text, flow.transcript())
    except Exception:
        # If the gatekeeper model is unavailable, fail open to the dice roll.
        return True
