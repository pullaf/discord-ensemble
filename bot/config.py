"""Central config, loaded from environment.

Everything tunable lives here so you can A/B the bot's "feel" and swap
LLM backends without touching code.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _s(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass
class Config:
    # --- Discord ---
    discord_token: str = field(default_factory=lambda: _s("DISCORD_TOKEN", ""))

    # --- Provider selection: "ollama" or "anthropic" for each role ---
    gatekeeper_provider: str = field(default_factory=lambda: _s("GATEKEEPER_PROVIDER", "ollama"))
    brain_provider: str = field(default_factory=lambda: _s("BRAIN_PROVIDER", "ollama"))
    embed_provider: str = field(default_factory=lambda: _s("EMBED_PROVIDER", "ollama"))

    # --- Ollama (local, on the GPU) ---
    ollama_host: str = field(default_factory=lambda: _s("OLLAMA_HOST", "http://ollama:11434"))
    gatekeeper_model: str = field(default_factory=lambda: _s("GATEKEEPER_MODEL", "qwen2.5:3b-instruct"))
    brain_model: str = field(default_factory=lambda: _s("BRAIN_MODEL", "qwen2.5:7b-instruct"))
    embed_model: str = field(default_factory=lambda: _s("EMBED_MODEL", "nomic-embed-text"))

    # --- Anthropic (cloud, for the "big brain" option) ---
    anthropic_api_key: str = field(default_factory=lambda: _s("ANTHROPIC_API_KEY", ""))
    anthropic_brain_model: str = field(default_factory=lambda: _s("ANTHROPIC_BRAIN_MODEL", "claude-sonnet-4-6"))
    anthropic_gatekeeper_model: str = field(default_factory=lambda: _s("ANTHROPIC_GATEKEEPER_MODEL", "claude-haiku-4-5-20251001"))

    # --- OpenAI-compatible (real OpenAI, OpenRouter, Together, vLLM, LM Studio...) ---
    # base_url is what makes this generic; leave default for OpenAI itself.
    openai_api_key: str = field(default_factory=lambda: _s("OPENAI_API_KEY", ""))
    openai_base_url: str = field(default_factory=lambda: _s("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    openai_brain_model: str = field(default_factory=lambda: _s("OPENAI_BRAIN_MODEL", "gpt-4o-mini"))
    openai_gatekeeper_model: str = field(default_factory=lambda: _s("OPENAI_GATEKEEPER_MODEL", "gpt-4o-mini"))
    openai_embed_model: str = field(default_factory=lambda: _s("OPENAI_EMBED_MODEL", "text-embedding-3-small"))

    # Language for the bot's *internal* text (user-memory profiles, generated
    # personas). Replies still mirror whatever language the user writes in; this
    # only governs operational text so memories don't end up in random languages.
    default_language: str = field(default_factory=lambda: _s("DEFAULT_LANGUAGE", "English"))

    # --- Behaviour / "feel" tuning ---
    debounce_seconds: float = field(default_factory=lambda: _f("DEBOUNCE_SECONDS", 4.0))
    engagement_timeout: float = field(default_factory=lambda: _f("ENGAGEMENT_TIMEOUT", 120.0))
    semantic_threshold: float = field(default_factory=lambda: _f("SEMANTIC_THRESHOLD", 0.72))
    flow_max_silence: int = field(default_factory=lambda: _i("FLOW_MAX_SILENCE", 5))
    history_limit: int = field(default_factory=lambda: _i("HISTORY_LIMIT", 24))

    # Response probabilities per tier (see gatekeeper.py)
    p_engaged: float = field(default_factory=lambda: _f("P_ENGAGED", 0.9))
    p_keyword: float = field(default_factory=lambda: _f("P_KEYWORD", 0.35))
    p_ambient: float = field(default_factory=lambda: _f("P_AMBIENT", 0.03))
    p_distraction: float = field(default_factory=lambda: _f("P_DISTRACTION", 0.05))

    # Cooldown: suppress ambient/keyword chatter shortly after the bot spoke
    speak_cooldown: float = field(default_factory=lambda: _f("SPEAK_COOLDOWN", 30.0))

    # Anti-flood: max replies queued per channel. If she's already this far
    # behind, new triggers are dropped (a human wouldn't answer every message
    # in a fast-moving channel either). Hard safety against runaway monologuing.
    max_queued: int = field(default_factory=lambda: _i("MAX_QUEUED", 2))

    # "Quiet channel" handling: if <= solo_max_humans distinct humans have
    # spoken within active_window seconds, the user is basically talking to her,
    # so non-addressed messages get solo_p (high) instead of the ambient trickle.
    active_window: float = field(default_factory=lambda: _f("ACTIVE_WINDOW", 300.0))
    solo_max_humans: int = field(default_factory=lambda: _i("SOLO_MAX_HUMANS", 1))
    solo_p: float = field(default_factory=lambda: _f("SOLO_P", 0.85))
    # A persona counts as "still engaged" in a channel for this long after it last
    # spoke. While someone is engaged, OTHER personas stop treating the channel as
    # a solo 1:1 and only chime in on genuine interest (read-the-room).
    engaged_window: float = field(default_factory=lambda: _f("ENGAGED_WINDOW", 120.0))

    # Hush: when a user tells the characters to stop (a phrase or /persona hush),
    # the channel goes quiet (mention-only) until a character is named again, or
    # the room has been silent this long and someone starts a fresh conversation.
    hush_reset_silence: float = field(default_factory=lambda: _f("HUSH_RESET_SILENCE", 300.0))

    # Typing simulation
    chars_per_second: float = field(default_factory=lambda: _f("CHARS_PER_SECOND", 18.0))
    max_typing_delay: float = field(default_factory=lambda: _f("MAX_TYPING_DELAY", 7.0))

    # Use the gatekeeper LLM as a final YES/NO interjection check for
    # non-addressed messages (costs one cheap call). Turn off to rely on
    # pure heuristics + probabilities.
    use_llm_gate: bool = field(default_factory=lambda: _s("USE_LLM_GATE", "true").lower() == "true")

    # Built-in debug web dashboard
    dashboard_enabled: bool = field(default_factory=lambda: _s("DASHBOARD_ENABLED", "true").lower() == "true")
    dashboard_port: int = field(default_factory=lambda: _i("DASHBOARD_PORT", 8080))

    # Optional Redis persistence for ephemeral flow state. Empty = off.
    redis_url: str = field(default_factory=lambda: _s("REDIS_URL", ""))

    # Durable per-user memory (LLM-summarized facts, scoped per persona+server).
    # Stored as JSON files (not Redis) so it's durable and inspectable.
    memory_enabled: bool = field(default_factory=lambda: _s("MEMORY_ENABLED", "true").lower() == "true")
    memory_dir: str = field(default_factory=lambda: _s("MEMORY_DIR", "/app/data/memory"))
    memory_every: int = field(default_factory=lambda: _i("MEMORY_EVERY", 6))     # summarize every N user msgs
    memory_buffer: int = field(default_factory=lambda: _i("MEMORY_BUFFER", 16))  # raw msgs kept between summaries
    # Forget a user a persona hasn't interacted with for this many days (each
    # interaction renews it). 0 = never forget.
    memory_retention_days: float = field(default_factory=lambda: _f("MEMORY_RETENTION_DAYS", 90.0))
    # Also consolidate a user's pending buffer once they've been idle this long,
    # so "2 messages then left for the night" still gets remembered.
    memory_idle_flush: float = field(default_factory=lambda: _f("MEMORY_IDLE_FLUSH", 600.0))
    # Re-embed a flow's topic from its recent transcript every N messages, so
    # semantic routing tracks the conversation as it drifts.
    topic_refresh_every: int = field(default_factory=lambda: _i("TOPIC_REFRESH_EVERY", 5))

    # Shared channel buffer: how many messages to keep per channel. All personas
    # draw their brain context from this unified history (not per-character silos),
    # so every character sees the same reality of what was actually said.
    channel_buffer_size: int = field(default_factory=lambda: _i("CHANNEL_BUFFER_SIZE", 50))

    # Durable config file. Seeded from .env on first ever boot, then it becomes
    # the source of truth (the dashboard writes here; .env no longer overrides).
    config_file: str = field(default_factory=lambda: _s("CONFIG_FILE", "/app/data/config.json"))
    # Durable, live-editable persona/system prompt (seeded from persona.py).
    persona_file: str = field(default_factory=lambda: _s("PERSONA_FILE", "/app/data/persona.txt"))

    # --- Multi-character (orchestrator + webhook personas) ---
    personas_dir: str = field(default_factory=lambda: _s("PERSONAS_DIR", "/app/data/personas"))
    # Channels flipped to "wild" (full gatekeeper behaviour). Empty = mention-only
    # everywhere, the safe default. Managed live via /persona wild.
    wild_channels_file: str = field(default_factory=lambda: _s("WILD_CHANNELS_FILE", "/app/data/wild_channels.json"))
    webhook_name: str = field(default_factory=lambda: _s("WEBHOOK_NAME", "Personas"))
    # Inter-character loop control:
    max_persona_chain: int = field(default_factory=lambda: _i("MAX_PERSONA_CHAIN", 3))      # consecutive persona turns w/o a human
    persona_react_window: float = field(default_factory=lambda: _f("PERSONA_REACT_WINDOW", 90.0))  # personas only react to each other if a human spoke this recently
    persona_reply_cooldown: float = field(default_factory=lambda: _f("PERSONA_REPLY_COOLDOWN", 3.0))  # min seconds between persona posts in a channel
    max_personas_per_msg: int = field(default_factory=lambda: _i("MAX_PERSONAS_PER_MSG", 2))  # cap how many personas answer one message
    # Webhooks can't use native replies, so personas occasionally prepend a small
    # "↪ replying to …" quote-link instead. Only in multi-user flows, this often.
    reply_quote_chance: float = field(default_factory=lambda: _f("REPLY_QUOTE_CHANCE", 0.35))

    # ----- live-tunable knobs (editable from the dashboard at runtime) -----
    def tunable(self) -> dict:
        return {k: getattr(self, k) for k in _TUNABLE}

    def load_or_seed_file(self) -> tuple[dict, bool]:
        """If the config file exists, load it as the source of truth and apply it.
        Otherwise seed it from the current (.env-derived) values. Returns
        (changed_or_seeded_values, seeded?)."""
        import json
        import os

        path = self.config_file
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    data = json.load(fh)
                return self.apply_overrides(data), False
            except (OSError, ValueError) as e:
                print(f"[config] could not read {path} ({e}); using .env values", flush=True)
                return {}, False
        # First boot: persist current values so .env never overrides again.
        self.save_file()
        return self.tunable(), True

    def save_file(self) -> bool:
        import json
        import os

        path = self.config_file
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w") as fh:
                json.dump(self.tunable(), fh, indent=2)
            return True
        except OSError as e:
            print(f"[config] save to {path} failed: {e}", flush=True)
            return False

    def apply_overrides(self, data: dict) -> dict:
        """Set tunable fields from a dict (e.g. dashboard POST or Redis). Ignores
        unknown keys and bad values. Returns the keys actually changed."""
        changed = {}
        for k, caster in _TUNABLE.items():
            if k not in data:
                continue
            try:
                changed[k] = caster(data[k])
                setattr(self, k, changed[k])
            except (ValueError, TypeError):
                pass
        return changed


def _as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# name -> caster, for the params exposed to live tuning
_TUNABLE = {
    "debounce_seconds": float,
    "engagement_timeout": float,
    "semantic_threshold": float,
    "p_engaged": float,
    "p_keyword": float,
    "p_ambient": float,
    "p_distraction": float,
    "speak_cooldown": float,
    "max_queued": int,
    "memory_every": int,
    "memory_idle_flush": float,
    "memory_retention_days": float,
    "topic_refresh_every": int,
    "max_persona_chain": int,
    "persona_react_window": float,
    "persona_reply_cooldown": float,
    "max_personas_per_msg": int,
    "reply_quote_chance": float,
    "active_window": float,
    "solo_max_humans": int,
    "solo_p": float,
    "engaged_window": float,
    "hush_reset_silence": float,
    "default_language": str,
    "chars_per_second": float,
    "max_typing_delay": float,
    "use_llm_gate": _as_bool,
    "channel_buffer_size": int,
}


cfg = Config()
