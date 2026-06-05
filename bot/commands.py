"""Slash commands for managing personas (the orchestrator's control surface).

Self-documenting in Discord's UI — users type /persona and see the options.
Restricted to members with Manage Server. Registered on the client's command
tree and synced per-guild on ready (instant) by main.py.
"""
from __future__ import annotations

from typing import Literal

import discord
from discord import app_commands

from . import llm, channels


def register(tree: app_commands.CommandTree, persona_reg) -> None:
    group = app_commands.Group(
        name="persona", description="Manage AI characters",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def _find(name: str):
        return persona_reg.get(name) or persona_reg.by_name(name)

    @group.command(name="list", description="List the characters active in this server")
    async def list_cmd(interaction: discord.Interaction):
        gid = interaction.guild_id or 0
        ps = [p for p in persona_reg.all() if gid in p.guilds]
        if not ps:
            await interaction.response.send_message(
                "No characters are assigned to this server yet. "
                "Add them via the dashboard.", ephemeral=True)
            return
        lines = [f"{'🟢' if p.enabled else '⚪'} **{p.name}** (`{p.slug}`) — {len(p.keywords)} keywords"
                 for p in ps]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @group.command(name="enable", description="Enable a character")
    @app_commands.describe(name="character name or slug")
    async def enable_cmd(interaction: discord.Interaction, name: str):
        p = _find(name)
        if not p:
            await interaction.response.send_message(f"No character `{name}`.", ephemeral=True)
            return
        persona_reg.set_enabled(p.slug, True)
        await interaction.response.send_message(f"🟢 Enabled **{p.name}**.", ephemeral=True)

    @group.command(name="disable", description="Disable a character")
    @app_commands.describe(name="character name or slug")
    async def disable_cmd(interaction: discord.Interaction, name: str):
        p = _find(name)
        if not p:
            await interaction.response.send_message(f"No character `{name}`.", ephemeral=True)
            return
        persona_reg.set_enabled(p.slug, False)
        await interaction.response.send_message(f"⚪ Disabled **{p.name}**.", ephemeral=True)

    @group.command(name="remove", description="Delete a character permanently")
    @app_commands.describe(name="character name or slug")
    async def remove_cmd(interaction: discord.Interaction, name: str):
        p = _find(name)
        if not p:
            await interaction.response.send_message(f"No character `{name}`.", ephemeral=True)
            return
        persona_reg.remove(p.slug)
        await interaction.response.send_message(f"🗑️ Removed **{p.name}**.", ephemeral=True)

    @group.command(name="add", description="Create a character (AI-generated persona)")
    @app_commands.describe(
        name="the character's name, e.g. 'Hermione Granger' or 'Sensei Yuki'",
        brief="optional: describe the persona, e.g. 'a strict but caring Japanese teacher'",
    )
    async def add_cmd(interaction: discord.Interaction, name: str, brief: str = ""):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            gen = await llm.generate_persona(name, brief)
        except Exception as e:  # noqa: BLE001
            await interaction.followup.send(f"Generation failed: {e}", ephemeral=True)
            return
        p = persona_reg.create(name, gen["prompt"], gen["keywords"])
        await interaction.followup.send(
            f"✨ Created **{p.name}** (`{p.slug}`), enabled with "
            f"{len(p.keywords)} keywords. Tweak it in the dashboard.", ephemeral=True)

    @group.command(name="wild", description="Let characters chat freely in THIS channel (default: mention-only)")
    @app_commands.describe(mode="on = free chatter here · off = mention-only · status = show current mode")
    async def wild_cmd(interaction: discord.Interaction, mode: Literal["on", "off", "status"] = "status"):
        cid = interaction.channel_id
        if mode == "status":
            state = "🔊 **wild** (free chatter)" if channels.is_wild(cid) else "🔇 **mention-only**"
            await interaction.response.send_message(f"This channel is {state}.", ephemeral=True)
            return
        on = mode == "on"
        channels.set_wild(cid, on)
        msg = ("🔊 This channel is now **wild** — characters may chat freely."
               if on else
               "🔇 This channel is now **mention-only** — characters reply only when named or replied to.")
        await interaction.response.send_message(msg, ephemeral=True)

    @group.command(name="hush", description="Make the characters pipe down in THIS channel until re-summoned")
    async def hush_cmd(interaction: discord.Interaction):
        channels.set_hushed(interaction.channel_id, True)
        await interaction.response.send_message(
            "🤫 Hushed — characters will stay quiet here until one is named "
            "again (or the channel goes quiet for a while).", ephemeral=True)

    @group.command(name="unhush", description="Let the characters talk again in THIS channel")
    async def unhush_cmd(interaction: discord.Interaction):
        channels.set_hushed(interaction.channel_id, False)
        await interaction.response.send_message("🔊 Un-hushed.", ephemeral=True)

    tree.add_command(group)
