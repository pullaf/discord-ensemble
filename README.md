# discord-ensemble

One Discord bot that hosts **many AI characters**. A single bot user acts as an
**orchestrator** — it never speaks as itself; instead it decides which
character(s) should respond and posts their replies through **webhooks** (each
with its own name and avatar). Characters read the room, hold conversations,
remember the people they talk to, and can even banter with each other — without
spamming the channel.

## Highlights

- **Multi-character via webhooks** — add as many characters as you like; each
  appears with its own name/avatar. No separate bot token per character.
- **Mention-only by default, wild where you want it** — out of the box a
  character speaks only when one of its names/nicknames is used or someone
  replies to it. Flip individual channels to free-chatter with
  `/persona wild on` (run it in the channel — no IDs to copy).
- **Orchestrator + gatekeeper** — debounces bursts, then decides *whether* each
  character should speak. In a **wild** channel: direct mention/reply → always;
  interest keywords → sometimes; ambient chatter → rarely; quiet 1:1 → eager. In
  a normal channel only the mention/reply path fires. It doesn't reply to
  everything.
- **Reads the room** — once a character is engaged with someone, *other*
  characters stop treating the channel as a solo 1:1 and only jump in on genuine
  interest, so a conversation stays between its participants instead of everyone
  piling onto every message.
- **Hush on demand** — tell them to pipe down ("shut up", "be quiet", …) or run
  `/persona hush`, and the channel goes quiet until a character is named again or
  the room has been idle a while. They actually read the "stfu".
- **Conversation flows + topic isolation** — tracks independent conversation
  threads per channel so a character engages the thread it's in and ignores
  unrelated side-chat; flows expire when idle.
- **Loop governor** — caps character-to-character chatter so they can riff off
  each other without looping forever.
- **Per-character memory** — a cheap model distills durable facts about each
  user (per character, per server), stored as JSON files; stale facts decay and
  long-absent users are forgotten.
- **Pluggable LLM per role** — `embed` / `gatekeeper` / `brain`, each
  independently `ollama` (local) | `anthropic` | `openai` (or any
  OpenAI-compatible endpoint via `OPENAI_BASE_URL`).
- **Live dashboard** — watch decisions, flows, and memory; tune behavior; and
  create/edit characters (including pasting an avatar image) — all without a
  restart.
- **Slash commands** — `/persona list | add | enable | disable | remove | wild |
  hush | unhush`, with `/persona add` generating a character from just a name,
  `/persona wild on|off|status` toggling free chatter for the current channel,
  and `/persona hush` muting it until re-summoned. `/persona add` takes a name
  plus an optional brief ("a strict but caring Japanese teacher") so you can spin
  up an original persona, not just a famous character.
- **Default language** — `DEFAULT_LANGUAGE` (also live-tunable in the dashboard)
  keeps the bot's *internal* text — user-memory profiles and generated personas —
  in one language, even when users chat in many. Replies still mirror the user.

## Two-tier model strategy

| Role | What it does | Local default | Cloud option |
|------|--------------|---------------|--------------|
| `embed` | topic similarity between flows | `nomic-embed-text` | OpenAI `text-embedding-3-small` |
| `gatekeeper` | "should this character speak?" + routing | `qwen2.5:3b-instruct` | `gpt-5.4-nano` / `claude-haiku` |
| `brain` | the in-character reply | `qwen2.5:7b-instruct` | `gpt-5.4-mini` / `claude-sonnet` |

The high-frequency gating/embeddings can stay cheap/local while only actual
replies hit a bigger model — or run everything in the cloud (no GPU).

## Requirements

- A Discord application + bot, invited with the **`bot`** and
  **`applications.commands`** scopes and the **Manage Webhooks** permission, and
  with the **Message Content Intent** enabled (Developer Portal → Bot →
  Privileged Gateway Intents).
- Docker + Docker Compose.
- *(local GPU profile only)* an NVIDIA GPU + the NVIDIA Container Toolkit.

## Setup

```bash
cp .env.example .env       # set DISCORD_TOKEN, pick providers, add API keys
```

### Run locally with a GPU (small models on the card)

```bash
docker compose --profile local up --build -d
```

Starts the bot, Redis, and Ollama (pulls + warms the local models on first run).

### Run on a server / VPS (all cloud, no GPU)

In `.env` set the providers to a cloud backend, e.g. OpenAI:

```
GATEKEEPER_PROVIDER=openai
BRAIN_PROVIDER=openai
EMBED_PROVIDER=openai
OPENAI_API_KEY=sk-...
```

then deploy with the production compose (pulls the prebuilt image from GHCR):

```bash
docker compose -f docker-compose.prod.yml up -d
```

## Slash commands

| Command | Description |
|---------|-------------|
| `/persona list` | list characters and whether they're enabled |
| `/persona add <name>` | create a character (its persona is AI-generated) |
| `/persona enable <name>` / `disable <name>` | toggle a character |
| `/persona remove <name>` | delete a character |

Restricted to members with **Manage Server**.

## Dashboard

Served at `http://localhost:${DASHBOARD_PORT:-8080}`:

- **Activity** — live decision feed (who, which flow, tier, reply or why-silent)
- **Flows** — active conversation threads with expiry/participants
- **Memory** — per-character durable facts about each user (with a "forget" button)
- **Config** — every behavior knob, with descriptions, applied live & persisted
- **Characters** — list/add/edit/enable/disable, including pasting an avatar image

> ⚠️ **The dashboard has no authentication** and can edit characters/config. Do
> **not** expose its port to the public internet — bind it to localhost or a
> private LAN/VPN interface (`DASHBOARD_BIND`) and/or firewall it.

## Persistence

- **Durable** (JSON files under `data/`): characters (`data/personas/`),
  avatars, tuned config (`data/config.json`), and per-user memory
  (`data/memory/`). Migrate by copying the `data/` folder.
- **Ephemeral** (Redis): conversation flows, which expire by TTL.

## Layout

```
bot/
  main.py        # orchestrator: routing, gatekeeper, arbiter, loop governor, dispatch
  personas.py    # character registry (data/personas/*.json)
  webhooks.py    # per-character webhooks + avatars
  commands.py    # /persona slash commands
  flows.py       # conversation flows + topic isolation
  gatekeeper.py  # "should this character speak?" decision
  usermem.py     # per-character per-user memory (files + decay)
  llm.py         # pluggable embed / gatekeeper / brain backends
  monitor.py     # the web dashboard
  persona.py     # the default seed character
  config.py      # all env- and dashboard-driven settings
  store.py       # Redis access (flows only)
```
