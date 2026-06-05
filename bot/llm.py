"""Pluggable LLM access.

Three roles, each independently routable to a backend via env (config.py):
  - embed:      vector embeddings for topic/flow similarity
  - gatekeeper: tiny YES/NO + routing classifier (cheap)
  - brain:      the actual in-character reply

Backends ("ollama" | "anthropic" | "openai"):
  - ollama:    local models on the GPU (default; no API key)
  - anthropic: Claude (Haiku gate / Sonnet brain), persona prompt-cached
  - openai:    any OpenAI-COMPATIBLE endpoint via OPENAI_BASE_URL — real OpenAI,
               OpenRouter, Together, vLLM, LM Studio, etc. Has real embeddings.

Mix freely: e.g. local gatekeeper + OpenAI brain, or all three on OpenAI for a
GPU-less VPS.
"""
from __future__ import annotations

import math
from typing import Optional

import httpx

from .config import cfg

_http = httpx.AsyncClient(timeout=60.0)
_anthropic = None  # lazy
_openai = None     # lazy


def _get_anthropic():
    global _anthropic
    if _anthropic is None:
        from anthropic import AsyncAnthropic

        _anthropic = AsyncAnthropic(api_key=cfg.anthropic_api_key)
    return _anthropic


def _get_openai():
    global _openai
    if _openai is None:
        from openai import AsyncOpenAI

        _openai = AsyncOpenAI(api_key=cfg.openai_api_key, base_url=cfg.openai_base_url)
    return _openai


async def _openai_chat(model: str, messages: list[dict], max_out: int,
                       temperature: float | None) -> str:
    """Chat completion that adapts to model quirks: newer models (gpt-5.x) need
    `max_completion_tokens` and may reject a custom temperature; older / 3rd-party
    OpenAI-compatible endpoints want `max_tokens`. We try, read the 400, adjust."""
    client = _get_openai()
    kwargs: dict = {"model": model, "messages": messages, "max_completion_tokens": max_out}
    if temperature is not None:
        kwargs["temperature"] = temperature
    for _ in range(3):
        try:
            resp = await client.chat.completions.create(**kwargs)
            return resp.choices[0].message.content or ""
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if "max_completion_tokens" in msg and "max_completion_tokens" in kwargs:
                kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
            elif "max_tokens" in msg and "max_tokens" in kwargs:
                kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
            elif "temperature" in msg and "temperature" in kwargs:
                kwargs.pop("temperature")
            else:
                raise
    raise RuntimeError("openai chat failed after parameter adjustments")


# --------------------------------------------------------------------------- #
# Embeddings (used for topic isolation between flows)
# --------------------------------------------------------------------------- #
async def embed(text: str) -> Optional[list[float]]:
    if cfg.embed_provider == "ollama":
        r = await _http.post(
            f"{cfg.ollama_host}/api/embeddings",
            json={"model": cfg.embed_model, "prompt": text},
        )
        r.raise_for_status()
        return r.json().get("embedding")
    if cfg.embed_provider == "openai":
        client = _get_openai()
        resp = await client.embeddings.create(model=cfg.openai_embed_model, input=text)
        return resp.data[0].embedding
    # "none" / anything else -> caller uses the LLM topic fallback.
    return None


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Gatekeeper: should the character interject? / does a msg continue a thread?
# --------------------------------------------------------------------------- #
async def gate_should_interject(topic: str, transcript: str) -> bool:
    system = (
        f"You are deciding, on behalf of a Discord user named {topic_owner()}, "
        "whether they would naturally jump into the conversation below right now. "
        "Real people are selective and don't reply to everything. "
        "Answer with ONLY 'YES' or 'NO'."
    )
    user = (
        f"Current topic they care about: {topic or 'none in particular'}\n\n"
        f"Recent messages:\n{transcript}\n\n"
        "Would they chime in right now? YES or NO:"
    )
    return (await _gate_text(system, user)).strip().upper().startswith("Y")


def topic_owner() -> str:
    from . import persona

    return persona.get_name()


async def gate_same_topic(topic: str, transcript: str, candidate: str) -> bool:
    """Topic-isolation fallback when no embeddings are available (EMBED_PROVIDER=none)."""
    system = (
        "You judge whether a new Discord message continues an ongoing "
        "conversation thread or starts a different one. Answer ONLY 'YES' or 'NO'."
    )
    user = (
        f"Ongoing thread topic: {topic or 'unknown'}\n"
        f"Recent thread messages:\n{transcript}\n\n"
        f"New message:\n{candidate}\n\n"
        "Does the new message continue this same thread? YES or NO:"
    )
    return (await _gate_text(system, user)).strip().upper().startswith("Y")


async def memory_summarize(name: str, existing: str, recent: list[str]) -> str:
    """Distill a concise, durable memory profile of a user (cheap gate model)."""
    system = (
        "You maintain a SHORT, durable memory profile of a Discord user, written "
        "for a character who chats with them. A good profile captures who this "
        "PERSON is — their interests, hobbies, work or studies, relationships, "
        "personality, and how they like to interact — things still true next week.\n"
        "Rules:\n"
        "- MERGE the new messages into the existing profile; keep it lean (aim for "
        "4-8 bullets) and drop anything outdated, contradicted, or trivial.\n"
        "- ONLY record durable facts about the PERSON. IGNORE talk about the bot, "
        "the AI characters, or the chat system itself (complaints about replies or "
        "spam, moderation, server/channel setup, bots being on, links like 'click "
        "above'), and ignore fleeting reactions, greetings, and one-off questions. "
        "Also remove any EXISTING bullets that are really about the bot/system "
        "rather than the person.\n"
        "- Do NOT invent. If the new messages add nothing durable, repeat the "
        "existing profile unchanged; if there is genuinely nothing worth "
        "remembering about the person, output nothing at all.\n"
        f"- Always write the profile in {cfg.default_language}, regardless of the "
        "user's language (translate existing bullets if needed).\n"
        "Output ONLY the bullet lines (each starting with '- '), nothing else."
    )
    user = (
        f"Existing memory about {name}:\n{existing or '(none yet)'}\n\n"
        f"Recent messages from {name}:\n" + "\n".join(recent) + "\n\nUpdated memory:"
    )
    return (await _gate_text(system, user, max_tokens=200)).strip()


async def generate_persona(name: str, brief: str = "") -> dict:
    """Use the brain model to draft a persona from a character name, and an
    optional free-text brief describing the kind of persona wanted (e.g. "a
    strict but caring Japanese teacher"). Returns {"prompt": str, "keywords": [str]}."""
    import json

    system = (
        "You write Discord roleplay character personas. You're given a character "
        "name and, optionally, a brief describing the kind of character wanted. "
        "If it's a well-known character, stay true to them; otherwise invent a "
        "fitting personality from the brief. Output a JSON object with exactly "
        "two fields:\n"
        '  "prompt": a vivid 2nd-person system prompt ("You are ...") describing '
        "the character's personality, speech style, quirks, and how they behave in "
        "casual Discord chat. No instructions about being an AI, no markdown.\n"
        '  "keywords": 8-14 lowercase topic words the character would perk up at.\n'
        f"Write the prompt in {cfg.default_language}.\n"
        "Output ONLY the JSON object, nothing else."
    )
    ask = f"Character name: {name}"
    if brief.strip():
        ask += f"\nBrief: {brief.strip()}"
    raw = (await brain_reply(system, [{"role": "user", "content": ask}])).strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("{"):raw.rfind("}") + 1] if "{" in raw else raw
    try:
        data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        prompt = (data.get("prompt") or "").strip()
        kws = data.get("keywords", [])
        if isinstance(kws, str):
            kws = [k.strip() for k in kws.split(",")]
        if not prompt:
            raise ValueError("empty prompt")
        return {"prompt": prompt, "keywords": [str(k).lower() for k in kws if str(k).strip()]}
    except (ValueError, json.JSONDecodeError):
        # Fallback: treat the whole output as the prompt.
        return {"prompt": raw or f"You are {name}, chatting casually on Discord.",
                "keywords": []}


async def _gate_text(system: str, user: str, max_tokens: int = 5) -> str:
    """A completion from the cheap gatekeeper model (yes/no checks, summaries)."""
    provider = cfg.gatekeeper_provider
    if provider == "anthropic":
        client = _get_anthropic()
        msg = await client.messages.create(
            model=cfg.anthropic_gatekeeper_model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return msg.content[0].text
    if provider == "openai":
        return await _openai_chat(
            cfg.openai_gatekeeper_model,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_out=max_tokens, temperature=0.0,
        )
    # ollama
    r = await _http.post(
        f"{cfg.ollama_host}/api/chat",
        json={
            "model": cfg.gatekeeper_model,
            "stream": False,
            "options": {"temperature": 0.0, "num_predict": max_tokens},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        },
    )
    r.raise_for_status()
    return r.json()["message"]["content"]


# --------------------------------------------------------------------------- #
# Brain: generate the in-character reply
# --------------------------------------------------------------------------- #
async def brain_reply(system_prompt: str, history: list[dict], memory: str = "") -> str:
    """history: [{"role": "user"/"assistant", "content": "..."}] for this flow.
    memory: optional durable per-user profile, appended to the system prompt."""
    if memory:
        system_prompt = f"{system_prompt}\n\n{memory}"
    provider = cfg.brain_provider
    if provider == "anthropic":
        client = _get_anthropic()
        msg = await client.messages.create(
            model=cfg.anthropic_brain_model,
            max_tokens=400,
            # Cache the (stable) persona so repeated calls in a busy channel are cheap.
            system=[{"type": "text", "text": system_prompt,
                     "cache_control": {"type": "ephemeral"}}],
            messages=history,
        )
        return msg.content[0].text.strip()
    if provider == "openai":
        out = await _openai_chat(
            cfg.openai_brain_model,
            [{"role": "system", "content": system_prompt}, *history],
            max_out=400, temperature=0.8,
        )
        return out.strip()
    # ollama
    r = await _http.post(
        f"{cfg.ollama_host}/api/chat",
        json={
            "model": cfg.brain_model,
            "stream": False,
            "options": {"temperature": 0.8, "num_predict": 300},
            "messages": [{"role": "system", "content": system_prompt}, *history],
        },
    )
    r.raise_for_status()
    return r.json()["message"]["content"].strip()


async def aclose():
    await _http.aclose()
