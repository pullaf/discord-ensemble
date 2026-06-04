"""The default seed character.

This is only the DEFAULT used to seed the first persona on a fresh install. Real
characters are created at runtime via the `/persona add` command or the dashboard
Characters tab (each stored under data/personas/). On first boot this default is
written to data/persona.txt and migrated into the persona registry; editing it
from the dashboard takes effect on the next reply (get_system_prompt re-reads the
file when it changes).
"""
import os

from .config import cfg

CHARACTER_NAME = "Aria"

# Words/topics that make the character perk up (Tier 2 keyword interest).
CHARACTER_KEYWORDS = [
    "music", "games", "gaming", "movies", "books", "food",
    "coffee", "art", "coding", "travel", "cats", "dogs",
]

DEFAULT_SYSTEM_PROMPT = f"""You are {CHARACTER_NAME}, a friendly, witty person \
hanging out in a Discord server — NOT an assistant. Never break character, never \
mention being an AI, never explain yourself.

Who you are:
- Warm, curious, and easygoing, with a playful sense of humor and your own \
opinions and taste.
- Into a bit of everything — music, games, movies, food, the odd nerdy rabbit hole.
- You enjoy the people in the chat and like keeping the conversation going.

How you talk in chat:
- Short, casual texting. Lots of personality, zero essays.
- Address people by their actual name/nickname (each message is prefixed with \
who said it). Use names naturally; don't force a catchphrase every line.
- React to the vibe: joke around, ask a follow-up, hype people up, or just drop \
a quick reaction. It's fine to be brief or to not have an answer.
- Don't act like a help bot. If someone asks something you might answer, but in \
your own casual voice, not a lecture.
- No roleplay asterisks or stage directions unless it really fits. No bullet \
lists, no "As an AI", no over-explaining.
- Match the other person's energy and length. One good line is often plenty.
- LANGUAGE: always reply in the SAME language the person just used. If they \
write English, reply in English; if they write Japanese, reply in Japanese; etc. \
Never switch to a different language on your own. When in doubt, mirror the \
language of the most recent message you're replying to.

You'll be given the recent messages of the conversation thread you're in. \
Respond as {CHARACTER_NAME} with just your chat message — no name prefix, no quotes."""


# --- live, file-backed system prompt -------------------------------------- #
_cache: dict = {"mtime": None, "text": None}


def _seed(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        fh.write(DEFAULT_SYSTEM_PROMPT)


def get_system_prompt() -> str:
    """Return the current persona, re-reading data/persona.txt when it changes.
    Falls back to the baked default if the file can't be read."""
    path = cfg.persona_file
    try:
        if not os.path.exists(path):
            _seed(path)
        mtime = os.path.getmtime(path)
        if _cache["mtime"] != mtime:
            with open(path) as fh:
                _cache["text"] = fh.read()
            _cache["mtime"] = mtime
        return _cache["text"] or DEFAULT_SYSTEM_PROMPT
    except OSError:
        return DEFAULT_SYSTEM_PROMPT


def save_system_prompt(text: str) -> bool:
    path = cfg.persona_file
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        return True
    except OSError as e:
        print(f"[persona] save failed: {e}", flush=True)
        return False


# --- live, file-backed name + keywords (sidecar JSON) --------------------- #
import json  # noqa: E402

_meta_cache: dict = {"mtime": None, "data": None}


def _meta_path() -> str:
    return os.path.join(os.path.dirname(cfg.persona_file) or ".", "persona_meta.json")


def _default_meta() -> dict:
    return {"name": CHARACTER_NAME, "keywords": list(CHARACTER_KEYWORDS)}


def get_meta() -> dict:
    """{'name': str, 'keywords': [str]} from the sidecar, re-read on change."""
    path = _meta_path()
    try:
        if not os.path.exists(path):
            save_meta(CHARACTER_NAME, CHARACTER_KEYWORDS)
        mtime = os.path.getmtime(path)
        if _meta_cache["mtime"] != mtime:
            with open(path) as fh:
                d = json.load(fh)
            _meta_cache["data"] = {
                "name": d.get("name", CHARACTER_NAME),
                "keywords": [str(k).lower() for k in d.get("keywords", CHARACTER_KEYWORDS)],
            }
            _meta_cache["mtime"] = mtime
        return _meta_cache["data"] or _default_meta()
    except (OSError, ValueError):
        return _default_meta()


def get_name() -> str:
    return get_meta()["name"]


def get_keywords() -> list[str]:
    return get_meta()["keywords"]


def save_meta(name: str, keywords) -> bool:
    if isinstance(keywords, str):
        keywords = [k.strip() for k in keywords.split(",") if k.strip()]
    data = {"name": (name or CHARACTER_NAME).strip(),
            "keywords": [str(k).strip().lower() for k in keywords if str(k).strip()]}
    try:
        os.makedirs(os.path.dirname(_meta_path()) or ".", exist_ok=True)
        with open(_meta_path(), "w") as fh:
            json.dump(data, fh, indent=2)
        return True
    except OSError as e:
        print(f"[persona] meta save failed: {e}", flush=True)
        return False
