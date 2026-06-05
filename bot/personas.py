"""Registry of characters (personas).

Each persona is a durable file data/personas/<slug>.json:
  {slug, name, prompt, keywords[], avatar_url, enabled}

On first boot, if the dir is empty, we migrate the existing single character
(from data/persona.txt + persona_meta.json, or the baked persona.py defaults)
into the first persona. The orchestrator posts each persona via webhooks.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

from .config import cfg
from . import persona as legacy  # baked defaults + old single-character files


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return s or "persona"


@dataclass
class Persona:
    slug: str
    name: str
    prompt: str
    keywords: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)  # nicknames that summon this persona; falls back to [name]
    avatar_url: str = ""
    enabled: bool = True
    guilds: list[int] = field(default_factory=list)  # opt-in: empty = silent everywhere

    def to_dict(self) -> dict:
        return {
            "slug": self.slug, "name": self.name, "prompt": self.prompt,
            "keywords": self.keywords, "names": self.names,
            "avatar_url": self.avatar_url, "enabled": self.enabled,
            "guilds": self.guilds,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Persona":
        return cls(
            slug=d["slug"], name=d.get("name", d["slug"]),
            prompt=d.get("prompt", ""),
            keywords=[str(k).lower() for k in d.get("keywords", [])],
            names=[str(n) for n in d.get("names", []) if str(n).strip()],
            avatar_url=d.get("avatar_url", ""),
            enabled=bool(d.get("enabled", True)),
            guilds=[int(g) for g in d.get("guilds", []) if str(g).isdigit() or isinstance(g, int)],
        )

    def listen_names(self) -> list[str]:
        """Names/nicknames that summon this persona. Falls back to the
        canonical name when no nicknames are configured."""
        return self.names or [self.name]

    def active_in(self, guild_id: int) -> bool:
        """Is this persona active in the given guild?
        enabled is the master switch; guilds is the per-server opt-in list.
        An empty guilds list means silent everywhere — characters must be
        explicitly assigned to servers to speak."""
        return self.enabled and guild_id in self.guilds


class PersonaRegistry:
    def __init__(self):
        self._p: dict[str, Persona] = {}

    # --- persistence ---------------------------------------------------- #
    def _path(self, slug: str) -> str:
        return os.path.join(cfg.personas_dir, f"{slug}.json")

    def load_all(self) -> int:
        os.makedirs(cfg.personas_dir, exist_ok=True)
        files = [f for f in os.listdir(cfg.personas_dir) if f.endswith(".json")]
        if not files:
            self._migrate_single()
            files = [f for f in os.listdir(cfg.personas_dir) if f.endswith(".json")]
        self._p.clear()
        for f in files:
            try:
                with open(os.path.join(cfg.personas_dir, f)) as fh:
                    p = Persona.from_dict(json.load(fh))
                self._p[p.slug] = p
            except (OSError, ValueError, KeyError) as e:
                print(f"[personas] skip {f}: {e}", flush=True)
        print(f"[personas] loaded {len(self._p)}: {', '.join(self._p)}", flush=True)
        return len(self._p)

    def _migrate_single(self):
        """Seed the first persona from the old single-character setup."""
        try:
            prompt = legacy.get_system_prompt()
            meta = legacy.get_meta()
            name, keywords = meta["name"], meta["keywords"]
        except Exception:  # noqa: BLE001
            prompt = legacy.DEFAULT_SYSTEM_PROMPT
            name, keywords = legacy.CHARACTER_NAME, list(legacy.CHARACTER_KEYWORDS)
        self.save(Persona(slug=slugify(name), name=name, prompt=prompt,
                          keywords=keywords, enabled=True))
        print(f"[personas] migrated single character -> {slugify(name)}", flush=True)

    def save(self, p: Persona) -> bool:
        try:
            os.makedirs(cfg.personas_dir, exist_ok=True)
            with open(self._path(p.slug), "w") as fh:
                json.dump(p.to_dict(), fh, indent=2)
            self._p[p.slug] = p
            return True
        except OSError as e:
            print(f"[personas] save failed: {e}", flush=True)
            return False

    def remove(self, slug: str) -> bool:
        self._p.pop(slug, None)
        try:
            os.remove(self._path(slug))
        except OSError:
            pass
        return True

    # --- queries -------------------------------------------------------- #
    def all(self) -> list[Persona]:
        return list(self._p.values())

    def enabled(self) -> list[Persona]:
        return [p for p in self._p.values() if p.enabled]

    def get(self, slug: str) -> Persona | None:
        return self._p.get(slug)

    def by_name(self, name: str) -> Persona | None:
        n = name.strip().lower()
        for p in self._p.values():
            if p.name.lower() == n or p.slug == slugify(name):
                return p
        return None

    def create(self, name: str, prompt: str, keywords=None, avatar_url: str = "") -> Persona:
        slug = slugify(name)
        # avoid clobbering an existing different persona with same slug
        base, i = slug, 2
        while slug in self._p and self._p[slug].name.lower() != name.lower():
            slug, i = f"{base}-{i}", i + 1
        p = Persona(slug=slug, name=name, prompt=prompt,
                    keywords=[str(k).lower() for k in (keywords or [])],
                    avatar_url=avatar_url, enabled=True)
        self.save(p)
        return p

    def set_enabled(self, slug: str, on: bool) -> bool:
        p = self._p.get(slug)
        if not p:
            return False
        p.enabled = on
        return self.save(p)
