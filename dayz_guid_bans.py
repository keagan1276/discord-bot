"""GUID-only permanent BattlEye bans for DayZ servers."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from rcon.battleye import Client

_GUID_RE = re.compile(r"^[A-Fa-f0-9]{32}$")
_LOCK = threading.RLock()


def _load_history(path: str) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"bans": []}
    except (OSError, ValueError, TypeError):
        return {"bans": []}


def _save_history(path: str, value: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def _rcon_ban_and_verify(config: dict, guid: str, reason: str) -> str:
    host = str(config.get("battleye_rcon_host") or os.getenv("DAYZ_BATTLEYE_RCON_HOST", "")).strip()
    port_value = config.get("battleye_rcon_port") or os.getenv("DAYZ_BATTLEYE_RCON_PORT", "")
    password = str(config.get("battleye_rcon_password") or os.getenv("DAYZ_BATTLEYE_RCON_PASSWORD", "")).strip()
    if not host or not password or not str(port_value).strip():
        raise RuntimeError(
            "BattlEye RCon is not configured. Set DAYZ_BATTLEYE_RCON_HOST, "
            "DAYZ_BATTLEYE_RCON_PORT and DAYZ_BATTLEYE_RCON_PASSWORD on the Discord Bot "
            "Railway service, or configure the matching server profile."
        )
    try:
        port = int(port_value)
    except (TypeError, ValueError):
        raise RuntimeError("BattlEye RCon port must be a number.")
    if not 1 <= port <= 65535:
        raise RuntimeError("BattlEye RCon port must be between 1 and 65535.")

    # RCon commands are line-oriented. Strip control characters so a reason
    # cannot inject a second console command.
    safe_reason = " ".join(str(reason).replace('"', "").replace("'", "").split())[:120]
    with Client(host, port, passwd=password) as client:
        before = str(client.run("bans") or "")
        if guid.casefold() in before.casefold():
            return "already_banned"
        client.run(f"addBan {guid} 0 {safe_reason}")
        after = str(client.run("bans") or "")
        if guid.casefold() not in after.casefold():
            raise RuntimeError(
                "BattlEye did not show the GUID in its ban list after the addBan command. "
                "No success was recorded; check RCon permissions and the server response."
            )
    return "added"


def register_guid_ban_command(bot, config_getter, history_path: str) -> None:
    """Register /ban-player with Discord administrator permission enforcement."""
    @bot.tree.command(
        name="ban-player",
        description="Permanently ban a DayZ player by BattlEye GUID",
    )
    @app_commands.describe(
        guid="The player's 32-character BattlEye GUID (hexadecimal)",
        reason="Reason for the permanent ban",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def ban_player(interaction: discord.Interaction, guid: str, reason: str):
        if interaction.guild is None or interaction.guild_id is None:
            return await interaction.response.send_message(
                "Use this command in the DayZ Discord server.", ephemeral=True
            )
        normalized_guid = str(guid).strip().lower()
        clean_reason = " ".join(str(reason).split())[:120]
        if not _GUID_RE.fullmatch(normalized_guid):
            return await interaction.response.send_message(
                "Invalid BattlEye GUID. Enter exactly 32 hexadecimal characters. No IP address is accepted.",
                ephemeral=True,
            )
        if not clean_reason:
            return await interaction.response.send_message(
                "A ban reason is required.", ephemeral=True
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            config = config_getter(interaction.guild_id) or {}
            outcome = await asyncio.to_thread(
                _rcon_ban_and_verify, config, normalized_guid, clean_reason
            )
            entry = {
                "guild_id": str(interaction.guild_id),
                "guid": normalized_guid,
                "reason": clean_reason,
                "admin_id": str(interaction.user.id),
                "admin_name": str(interaction.user),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "permanent": True,
                "verified": True,
                "outcome": outcome,
            }
            with _LOCK:
                history = _load_history(history_path)
                bans = history.setdefault("bans", [])
                bans.append(entry)
                _save_history(history_path, history)
            message = (
                "This GUID was already present in the BattlEye ban list; the existing ban was verified."
                if outcome == "already_banned"
                else "BattlEye confirmed the GUID in its ban list. The permanent ban is applied."
            )
            embed = discord.Embed(
                title="Permanent DayZ GUID Ban",
                description=message,
                colour=discord.Colour.red(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="BattlEye GUID", value=f"\u0060{normalized_guid}\u0060", inline=False)
            embed.add_field(name="Reason", value=clean_reason, inline=False)
            embed.add_field(name="Duration", value="Permanent", inline=True)
            embed.add_field(name="Admin", value=interaction.user.mention, inline=True)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as error:
            # Keep secrets and raw connection details out of Discord responses.
            detail = str(error)
            if any(token in detail.casefold() for token in ("password", "passwd", "unauthorized")):
                detail = "BattlEye RCon authentication failed. Check the saved RCon credentials."
            await interaction.followup.send(
                f"Permanent GUID ban failed: {detail[:500]}", ephemeral=True
            )

    return ban_player
