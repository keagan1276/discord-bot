"""DayZ zones, radar permissions, factions, events and reset scheduling.

Persistent state is kept in a single JSON document so it works on Railway's
existing filesystem layout. Zone ban toggles are configuration only until
the server's admin log exposes a verifiable placement event; the bot never
bans from a position snapshot alone.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "dayz_features.json"
_LOCK = threading.RLock()
DEFAULT = {"guilds": {}}
# Official DayZ flag classnames and the maps on which each variant is available.
FLAG_OPTIONS = (
    ("Flag_Altis", "Livonia, Sakhal"),
    ("Flag_APA", "Livonia, Sakhal"),
    ("Flag_BabyDeer", "Chernarus, Livonia, Sakhal"),
    ("Flag_Bear", "Livonia, Sakhal"),
    ("Flag_Bohemia", "Chernarus, Livonia, Sakhal"),
    ("Flag_BrainZ", "Livonia, Sakhal"),
    ("Flag_Cannibals", "Chernarus, Livonia, Sakhal"),
    ("Flag_CDF", "Chernarus"),
    ("Flag_Chedaki", "Chernarus"),
    ("Flag_CHEL", "Chernarus"),
    ("Flag_Chernarus", "Chernarus"),
    ("Flag_CMC", "Chernarus"),
    ("Flag_Crook", "Livonia, Sakhal"),
    ("Flag_DayZ", "Chernarus, Livonia, Sakhal"),
    ("Flag_HunterZ", "Chernarus"),
    ("Flag_Livonia", "Livonia"),
    ("Flag_LivoniaArmy", "Livonia"),
    ("Flag_LivoniaPolice", "Livonia"),
    ("Flag_NAPA", "Chernarus"),
    ("Flag_NSahrani", "Livonia, Sakhal"),
    ("Flag_Pirates", "Chernarus, Livonia, Sakhal"),
    ("Flag_Refuge", "Chernarus, Livonia, Sakhal"),
    ("Flag_Rex", "Livonia, Sakhal"),
    ("Flag_Rooster", "Chernarus"),
    ("Flag_RSTA", "Chernarus, Livonia, Sakhal"),
    ("Flag_Sakhal", "Sakhal"),
    ("Flag_Snake", "Chernarus, Livonia, Sakhal"),
    ("Flag_SSahrani", "Livonia, Sakhal"),
    ("Flag_TEC", "Chernarus"),
    ("Flag_UEC", "Chernarus"),
    ("Flag_White", "Chernarus, Livonia, Sakhal"),
    ("Flag_Wolf", "Chernarus"),
    ("Flag_Zagorky", "Livonia, Sakhal"),
    ("Flag_Zenit", "Chernarus"),
)
PERMISSIONS = ("bank", "zone_ignore_add", "zone_ignore_remove", "zone_ignore_view", "manage_members")
RADAR_PERMISSIONS = ("view", "ignore_add", "ignore_remove", "ignore_view")


def _read():
    with _LOCK:
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("guilds"), dict):
                return data
        except (OSError, ValueError):
            pass
        return json.loads(json.dumps(DEFAULT))


def _write(data):
    with _LOCK:
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DATA_FILE)


def guild_data(guild_id):
    data = _read()
    return data.setdefault("guilds", {}).setdefault(str(guild_id), {
        "zones": {}, "factions": {}, "radar_roles": [],
        "reset": {"enabled": False, "times": [], "channel_id": None, "timezone": "UTC"},
        "heatmap": [],
    })


def _mutate(guild_id, callback):
    data = _read()
    guild = data.setdefault("guilds", {}).setdefault(str(guild_id), {
        "zones": {}, "factions": {}, "radar_roles": [],
        "reset": {"enabled": False, "times": [], "channel_id": None, "timezone": "UTC"},
        "heatmap": [],
    })
    result = callback(guild)
    _write(data)
    return result


def _admin(interaction):
    return bool(interaction.guild and interaction.user.guild_permissions.administrator)


def _faction_for(guild, user_id):
    for key, faction in guild.get("factions", {}).items():
        if str(user_id) == str(faction.get("leader_id")) or str(user_id) == str(faction.get("co_leader_id")) or str(user_id) in faction.get("members", []):
            return key, faction
    return None, None


def record_kill(guild_id, event):
    """Persist kill points for the dashboard heatmap."""
    pos = event.get("victim_pos") or event.get("killer_pos")
    if not isinstance(pos, dict):
        return
    try:
        x, z = float(pos["x"]), float(pos["z"])
    except (KeyError, TypeError, ValueError):
        return
    item = {
        "x": x, "z": z, "killer": str(event.get("killer", ""))[:64],
        "victim": str(event.get("victim", ""))[:64],
        "weapon": str(event.get("weapon", "Unknown"))[:64],
        "timestamp": time.time(),
    }
    def apply(g):
        points = g.setdefault("heatmap", [])
        points.append(item)
        del points[:-5000]
        stats = g.setdefault("player_stats", {})
        links = g.setdefault("player_links", {})
        for side in ("killer", "victim"):
            name = str(event.get(side, "")).strip()
            if not name:
                continue
            record = stats.setdefault(name.casefold(), {"name": name[:64], "kills": 0, "deaths": 0})
            record["discord_id"] = links.get(name.casefold(), record.get("discord_id"))
            record["kills" if side == "killer" else "deaths"] += 1
    _mutate(guild_id, apply)


async def process_zone_positions(bot, guild_id, positions, map_name="Livonia"):
    """Track entry/exit transitions independently for every configured radar."""
    if not positions:
        return
    g = guild_data(guild_id)
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return
    presence = g.setdefault("zone_presence", {})
    links = g.get("player_links", {})
    radars = [(key, zone) for key, zone in g.get("zones", {}).items()
              if zone.get("type") == "radar" and zone.get("channel_id")]
    if not radars:
        return
    if not g.get("zone_baseline_initialized"):
        for key, zone in radars:
            for guid, player in positions.items():
                try:
                    presence[f"{key}:{guid}"] = math.hypot(float(player["x"])-float(zone["x"]), float(player["z"])-float(zone["z"])) <= float(zone["radius"])
                except (KeyError, TypeError, ValueError):
                    continue
        _mutate(guild_id, lambda current: current.update(zone_presence=presence, zone_baseline_initialized=True))
        return
    changed = False
    for key, zone in radars:
        channel = guild.get_channel(int(zone["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            continue
        faction = g.get("factions", {}).get(zone.get("faction_key", ""), {})
        faction_ids = {str(v) for v in faction.get("members", [])}
        faction_ids.update(str(faction.get(k)) for k in ("leader_id", "co_leader_id") if faction.get(k))
        for guid, player in positions.items():
            try:
                x, z = float(player["x"]), float(player["z"])
                inside = math.hypot(x-float(zone["x"]), z-float(zone["z"])) <= float(zone["radius"])
            except (KeyError, TypeError, ValueError):
                continue
            state_key = f"{key}:{guid}"
            was_inside = bool(presence.get(state_key, False))
            presence[state_key] = inside
            changed = True
            discord_id = links.get(str(player.get("name", "")).casefold())
            ignored = bool(discord_id and str(discord_id) in {str(v) for v in zone.get("ignore", [])})
            visibility = zone.get("visibility", "admin")
            if visibility == "faction" and (not discord_id or str(discord_id) not in faction_ids):
                continue
            if ignored:
                continue
            if inside == was_inside:
                continue
            y = float(player.get("y", 0))
            coords = f"X {x:.0f} · Y {y:.1f} · Z {z:.0f}"
            terrain = "livonia/" if "livonia" in str(map_name).casefold() or "enoch" in str(map_name).casefold() else ""
            link = f"https://www.izurvive.com/{terrain}#location={x:.1f};{z:.1f};5"
            event = "entered" if inside else "left"
            await channel.send(f"📡 **{zone.get('name', key)} · Zone {event.upper()}**\n**{str(player.get('name', 'Player'))[:64]}** · [{coords}]({link})")
    if changed:
        _mutate(guild_id, lambda current: current.update(zone_presence=presence))


def record_playtime(guild_id, event):
    guid = str(event.get("player_guid") or "")
    if not guid:
        return
    now = time.time()
    def apply(g):
        players = g.setdefault("playtime", {})
        record = players.setdefault(guid, {"name": str(event.get("player", "Player"))[:64], "seconds": 0, "joined_at": None})
        record["name"] = str(event.get("player", record.get("name", "Player")))[:64]
        record["discord_id"] = g.setdefault("player_links", {}).get(record["name"].casefold(), record.get("discord_id"))
        if event.get("type") == "join":
            if record.get("joined_at") is None:
                record["joined_at"] = now
        elif event.get("type") == "leave" and record.get("joined_at") is not None:
            record["seconds"] = int(record.get("seconds", 0)) + max(0, int(now - float(record["joined_at"])))
            record["joined_at"] = None
    _mutate(guild_id, apply)



def wipe_pvp_data(guild_id):
    """Clear PvP counters and heatmap points while preserving PvE/playtime data."""
    def apply(g):
        for record in g.get("player_stats", {}).values():
            record["kills"] = 0
            record["deaths"] = 0
        g["heatmap"] = []
    _mutate(guild_id, apply)


def heatmap_data(guild_id, limit=2000):
    g = guild_data(guild_id)
    return list(g.get("heatmap", []))[-max(1, min(int(limit), 5000)):]


def _zone(guild, name):
    return guild.setdefault("zones", {}).get(name.casefold())


def _faction_stats(guild, faction):
    members = set(faction.get("members", []))
    members.add(str(faction.get("leader_id", "")))
    if faction.get("co_leader_id"):
        members.add(str(faction["co_leader_id"]))
    kills = 0
    seconds = 0
    for player in guild.get("playtime", {}).values():
        # Player link IDs are optionally stored by /faction link-player.
        if str(player.get("discord_id", "")) in members:
            seconds += int(player.get("seconds", 0))
            if player.get("joined_at"):
                seconds += max(0, int(time.time() - float(player["joined_at"])))
    for name, stats in guild.get("player_stats", {}).items():
        if str(stats.get("discord_id", "")) in members:
            kills += int(stats.get("kills", 0))
    return kills, seconds


def register_dayz_commands(bot):
    zone = app_commands.Group(name="zone", description="Manage DayZ radar and protected zones")
    faction = app_commands.Group(name="faction", description="Manage DayZ factions")
    radar = app_commands.Group(name="radar", description="Manage radar visibility")
    reset = app_commands.Group(name="reset", description="Configure DayZ server reset announcements")
    event = app_commands.Group(name="event", description="Record DayZ faction event results")

    async def reply(interaction, message, *, ephemeral=True):
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(message, ephemeral=ephemeral)

    @bot.tree.command(name="link-player", description="Link your own Xbox DayZ gamertag")
    @app_commands.describe(gamertag="Your exact Xbox DayZ gamertag")
    async def link_dayz_player(interaction: discord.Interaction, gamertag: str):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        clean = gamertag.strip()
        if not clean or len(clean) > 64:
            return await reply(interaction, "Enter a gamertag between 1 and 64 characters.")
        normalized = clean.casefold()
        def apply(g):
            links = g.setdefault("player_links", {})
            owner = links.get(normalized)
            if owner and str(owner) != str(interaction.user.id):
                return "That gamertag is already linked to another Discord account. Ask a server admin for help if this is a mistake."
            for existing_name, existing_owner in links.items():
                if str(existing_owner) == str(interaction.user.id) and existing_name != normalized:
                    return f"You already linked **{existing_name}**. Unlink it first with /unlink-player."
            links[normalized] = str(interaction.user.id)
            for record in g.get("player_stats", {}).values():
                if str(record.get("name", "")).casefold() == normalized:
                    record["discord_id"] = str(interaction.user.id)
            for record in g.get("playtime", {}).values():
                if str(record.get("name", "")).casefold() == normalized:
                    record["discord_id"] = str(interaction.user.id)
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Linked **{clean}** to your Discord account. You can now use /whereami and /stats without joining a faction.")

    @bot.tree.command(name="unlink-player", description="Unlink your Xbox DayZ gamertag")
    async def unlink_dayz_player(interaction: discord.Interaction):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        def apply(g):
            links = g.setdefault("player_links", {})
            owned = [name for name, owner in links.items() if str(owner) == str(interaction.user.id)]
            for name in owned:
                links.pop(name, None)
            for records in (g.get("player_stats", {}), g.get("playtime", {})):
                for record in records.values():
                    if str(record.get("discord_id", "")) == str(interaction.user.id):
                        record.pop("discord_id", None)
            return owned
        owned = _mutate(interaction.guild_id, apply)
        await reply(interaction, "Your DayZ gamertag has been unlinked." if owned else "You don't currently have a linked DayZ gamertag.")

    # Zones: each zone owns its radius, ban switch and independent ignore list.
    @zone.command(name="create", description="Create a zone at map coordinates")
    @app_commands.describe(name="Zone name", zone_type="trader, faction, event or safe", x="Map X coordinate", z="Map Z coordinate", radius="Radius in metres")
    @app_commands.choices(zone_type=[
        app_commands.Choice(name="Trader", value="trader"),
        app_commands.Choice(name="Faction", value="faction"),
        app_commands.Choice(name="Event", value="event"),
        app_commands.Choice(name="Safe", value="safe"),
    ])
    async def zone_create(interaction: discord.Interaction, name: str, zone_type: app_commands.Choice[str], x: float, z: float, radius: app_commands.Range[int, 25, 10000]):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can create zones.")
        key = name.strip().casefold()
        if not key or len(key) > 40 or not (0 <= x <= 20000 and 0 <= z <= 20000):
            return await reply(interaction, "Use a zone name up to 40 characters and valid DayZ map coordinates.")
        def apply(g):
            g.setdefault("zones", {})[key] = {
                "name": name.strip(), "type": zone_type.value, "x": x, "z": z,
                "radius": int(radius), "ban_enabled": False, "ignore": [],
            }
        _mutate(interaction.guild_id, apply)
        await reply(interaction, f"Created **{name}** ({zone_type.value}) with a {radius}m radius. Automatic bans are OFF.")

    @zone.command(name="list", description="List configured zones")
    async def zone_list(interaction: discord.Interaction):
        zones = guild_data(interaction.guild_id).get("zones", {})
        if not zones:
            return await reply(interaction, "No zones have been configured.")
        lines = [f"**{v['name']}** · {v['type']} · radius {v['radius']}m · bans {'ON' if v.get('ban_enabled') else 'OFF'} · ignored {len(v.get('ignore', []))}" for v in zones.values()]
        await reply(interaction, "\n".join(lines))

    @zone.command(name="radius", description="Change a zone's radius")
    async def zone_radius(interaction: discord.Interaction, name: str, radius: app_commands.Range[int, 25, 10000]):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change zone settings.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            z["radius"] = int(radius)
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        await reply(interaction, f"Updated **{name}** radius to {radius}m.")

    @zone.command(name="ban", description="Enable or disable automatic bans for a zone")
    async def zone_ban(interaction: discord.Interaction, name: str, enabled: bool):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can enable or disable zone bans.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            z["ban_enabled"] = bool(enabled)
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        suffix = " This is saved as a policy switch; automatic enforcement requires a verified placement event in the Nitrado log." if enabled else ""
        await reply(interaction, f"Automatic bans for **{name}** are {'ON' if enabled else 'OFF'}.{suffix}")

    zone_ignore = app_commands.Group(name="ignore", description="Manage a zone's independent ignore list")

    @zone_ignore.command(name="add", description="Add a member to this zone's ignore list")
    async def zone_ignore_add_nested(interaction: discord.Interaction, name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage zone exemptions.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            if str(member.id) not in z.setdefault("ignore", []): z["ignore"].append(str(member.id))
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        await reply(interaction, f"Added {member.mention} to **{name}**'s ignore list.")

    @zone_ignore.command(name="remove", description="Remove a member from this zone's ignore list")
    async def zone_ignore_remove_nested(interaction: discord.Interaction, name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage zone exemptions.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            z["ignore"] = [v for v in z.get("ignore", []) if v != str(member.id)]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        await reply(interaction, f"Removed {member.mention} from **{name}**'s ignore list.")

    @zone_ignore.command(name="list", description="View this zone's ignore list")
    async def zone_ignore_list_nested(interaction: discord.Interaction, name: str):
        z = _zone(guild_data(interaction.guild_id), name)
        if not z:
            return await reply(interaction, "Zone not found.")
        members = [f"<@{uid}>" for uid in z.get("ignore", [])]
        await reply(interaction, f"**{z['name']} ignore list**\n" + ("\n".join(members) if members else "No ignored members."))

    zone.add_command(zone_ignore)

    @zone.command(name="ignore-add", description="Exempt a member from one zone")
    async def zone_ignore_add(interaction: discord.Interaction, name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage zone exemptions.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            if str(member.id) not in z.setdefault("ignore", []):
                z["ignore"].append(str(member.id))
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        await reply(interaction, f"Added {member.mention} to **{name}**'s ignore list.")

    @zone.command(name="ignore-remove", description="Remove a member from one zone's ignore list")
    async def zone_ignore_remove(interaction: discord.Interaction, name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage zone exemptions.")
        def apply(g):
            z = _zone(g, name)
            if not z: return False
            z["ignore"] = [v for v in z.setdefault("ignore", []) if v != str(member.id)]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Zone not found.")
        await reply(interaction, f"Removed {member.mention} from **{name}**'s ignore list.")

    @zone.command(name="ignore-list", description="View a zone's ignore list")
    async def zone_ignore_list(interaction: discord.Interaction, name: str):
        z = _zone(guild_data(interaction.guild_id), name)
        if not z:
            return await reply(interaction, "Zone not found.")
        members = [f"<@{uid}>" for uid in z.get("ignore", [])]
        await reply(interaction, f"**{z['name']} ignore list**\n" + ("\n".join(members) if members else "No ignored members."))

    # Named radars are stored as zones, with a full XYZ centre and leader delegation.
    @radar.command(name="create", description="Admin: create a named radar with XYZ, radius, channel and visibility")
    @app_commands.choices(visibility=[
        app_commands.Choice(name="Admins only", value="admin"),
        app_commands.Choice(name="Faction only", value="faction"),
        app_commands.Choice(name="Public", value="public"),
    ])
    async def radar_create(interaction: discord.Interaction, name: str, x: float, y: float, z: float, radius: app_commands.Range[int, 25, 10000], channel: discord.TextChannel, visibility: app_commands.Choice[str]):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can create radars.")
        key = name.strip().casefold()
        if not key or len(key) > 40 or not (0 <= x <= 20000 and 0 <= z <= 20000):
            return await reply(interaction, "Use a radar name up to 40 characters and valid DayZ X/Z coordinates.")
        if _zone(guild_data(interaction.guild_id), name):
            return await reply(interaction, "A zone or radar with that name already exists. Choose a unique name.")
        try:
            await channel.set_permissions(interaction.guild.default_role, view_channel=(visibility.value == "public"), send_messages=False)
            if interaction.guild.me:
                await channel.set_permissions(interaction.guild.me, view_channel=True, read_message_history=True, send_messages=True)
        except discord.Forbidden:
            return await reply(interaction, "I need Manage Channels permission to configure radar channel visibility.")
        def apply(g):
            g.setdefault("zones", {})[key] = {
                "name": name.strip(), "type": "radar", "x": x, "y": y, "z": z,
                "radius": int(radius), "ban_enabled": False, "ignore": [],
                "radar_permissions": [], "share_permissions": False,
                "channel_id": str(channel.id), "visibility": visibility.value,
                "zone_baseline_initialized": False,
            }
        _mutate(interaction.guild_id, apply)
        await reply(interaction, f"Created radar **{name}** in {channel.mention} · {visibility.name} · radius {radius}m. Assign its faction with /radar assign-leader.")


    @radar.command(name="assign-leader", description="Admin: appoint a faction leader to manage a radar")
    async def radar_assign_leader(interaction: discord.Interaction, name: str, faction_name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can appoint radar leaders.")
        def apply(g):
            z = _zone(g, name)
            f = g.setdefault("factions", {}).get(faction_name.casefold())
            if not z or z.get("type") != "radar": return "Radar not found."
            if not f: return "Faction not found."
            z["leader_id"] = str(f.get("leader_id"))
            z["faction_key"] = faction_name.casefold()
            z.setdefault("radar_permissions", [])
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        current = guild_data(interaction.guild_id)
        radar_record = _zone(current, name)
        faction_record = current.get("factions", {}).get(faction_name.casefold(), {})
        leader = interaction.guild.get_member(int(faction_record.get("leader_id", 0)))
        channel = interaction.guild.get_channel(int(radar_record.get("channel_id", 0))) if radar_record and radar_record.get("channel_id") else None
        if leader and isinstance(channel, discord.TextChannel) and "view" in radar_record.get("radar_permissions", []):
            try:
                await channel.set_permissions(leader, view_channel=True, read_message_history=True, send_messages=False)
            except discord.Forbidden:
                return await reply(interaction, f"Leader assigned, but I couldn't grant {leader.mention} access to {channel.mention}. Check Manage Channels.")
        await reply(interaction, f"Assigned the leader of **{faction_name}** to radar **{name}**. An admin can still change all radar settings.")

    @radar.command(name="update", description="Admin: update a radar's XYZ centre and radius")
    async def radar_update(interaction: discord.Interaction, name: str, x: float, y: float, z: float, radius: app_commands.Range[int, 25, 10000]):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can update radar settings.")
        if not (0 <= x <= 20000 and 0 <= z <= 20000):
            return await reply(interaction, "Use valid DayZ X/Z map coordinates.")
        def apply(g):
            record = _zone(g, name)
            if not record or record.get("type") != "radar": return False
            record.update(x=x, y=y, z=z, radius=int(radius))
            record["zone_baseline_initialized"] = False
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Updated **{name}** to X {x:.1f}, Y {y:.1f}, Z {z:.1f}, radius {radius}m.")

    @radar.command(name="leader-permission", description="Admin: grant or remove a radar permission for its faction leader")
    @app_commands.choices(permission=[app_commands.Choice(name=v.replace("_", " ").title(), value=v) for v in RADAR_PERMISSIONS])
    async def radar_leader_permission(interaction: discord.Interaction, name: str, permission: app_commands.Choice[str], enabled: bool):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change delegated radar permissions.")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            values = z.setdefault("radar_permissions", [])
            if enabled and permission.value not in values: values.append(permission.value)
            if not enabled: z["radar_permissions"] = [v for v in values if v != permission.value]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        current = guild_data(interaction.guild_id)
        radar_record = _zone(current, name)
        leader = interaction.guild.get_member(int(radar_record.get("leader_id", 0))) if radar_record and radar_record.get("leader_id") else None
        channel = interaction.guild.get_channel(int(radar_record.get("channel_id", 0))) if radar_record and radar_record.get("channel_id") else None
        if permission.value == "view" and isinstance(channel, discord.TextChannel):
            try:
                if leader:
                    if enabled:
                        await channel.set_permissions(leader, view_channel=True, read_message_history=True, send_messages=False)
                    else:
                        await channel.set_permissions(leader, overwrite=None)
                faction_record = current.get("factions", {}).get(radar_record.get("faction_key", ""), {}) if radar_record else {}
                role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None
                if role and radar_record and radar_record.get("share_permissions"):
                    if enabled:
                        await channel.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False)
                    else:
                        await channel.set_permissions(role, overwrite=None)
            except discord.Forbidden:
                return await reply(interaction, "Permission saved, but I couldn't update the radar channel access. Check Manage Channels.")
        await reply(interaction, f"Radar **{name}** leader permission **{permission.value}** {'enabled' if enabled else 'removed'}.")

    def _radar_allowed(guild_data_value, user_id, radar_zone, permission):
        if str(user_id) == str(radar_zone.get("leader_id")) and permission in radar_zone.get("radar_permissions", []):
            return True
        faction = guild_data_value.get("factions", {}).get(radar_zone.get("faction_key", ""), {})
        if radar_zone.get("share_permissions") and str(user_id) in faction.get("members", []) and permission in radar_zone.get("radar_permissions", []):
            return True
        return False

    @radar.command(name="share-permissions", description="Faction leader: share this radar's granted permissions with faction members")
    async def radar_share_permissions(interaction: discord.Interaction, name: str, enabled: bool):
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return "Radar not found."
            faction = g.get("factions", {}).get(z.get("faction_key", ""), {})
            if not _admin(interaction) and str(interaction.user.id) != str(faction.get("leader_id")):
                return "Only the assigned faction leader or a Discord admin can change permission sharing."
            z["share_permissions"] = bool(enabled)
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        current = guild_data(interaction.guild_id)
        radar_record = _zone(current, name)
        faction_record = current.get("factions", {}).get(radar_record.get("faction_key", ""), {}) if radar_record else {}
        role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None
        channel = interaction.guild.get_channel(int(current.get("radar_channel_id", 0))) if current.get("radar_channel_id") else None
        if role and isinstance(channel, discord.TextChannel):
            try:
                if enabled and "view" in radar_record.get("radar_permissions", []):
                    await channel.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False)
                else:
                    await channel.set_permissions(role, overwrite=None)
            except discord.Forbidden:
                return await reply(interaction, "Permission sharing was saved, but I couldn't update the radar channel's role permissions. Check Manage Channels.")
        await reply(interaction, f"Radar **{name}** permissions sharing {'enabled' if enabled else 'disabled'}.")

    @radar.command(name="ignore-add", description="Radar manager: add a member to the radar ignore list")
    async def radar_ignore_add(interaction: discord.Interaction, name: str, member: discord.Member):
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return "Radar not found."
            if not (_admin(interaction) or _radar_allowed(g, interaction.user.id, z, "ignore_add")): return "You do not have permission to edit this radar ignore list."
            values = z.setdefault("ignore", [])
            if str(member.id) not in values: values.append(str(member.id))
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Added {member.mention} to **{name}**'s ignore list.")

    @radar.command(name="ignore-remove", description="Radar manager: remove a member from the radar ignore list")
    async def radar_ignore_remove(interaction: discord.Interaction, name: str, member: discord.Member):
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return "Radar not found."
            if not (_admin(interaction) or _radar_allowed(g, interaction.user.id, z, "ignore_remove")): return "You do not have permission to edit this radar ignore list."
            z["ignore"] = [v for v in z.get("ignore", []) if v != str(member.id)]
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Removed {member.mention} from **{name}**'s ignore list.")

    @radar.command(name="ignore-list", description="View a radar ignore list")
    async def radar_ignore_list(interaction: discord.Interaction, name: str):
        g = guild_data(interaction.guild_id)
        z = _zone(g, name)
        if not z or z.get("type") != "radar":
            return await reply(interaction, "Radar not found.")
        if not (_admin(interaction) or _radar_allowed(g, interaction.user.id, z, "ignore_view")):
            return await reply(interaction, "You do not have permission to view this radar ignore list.")
        entries = [f"<@{uid}>" for uid in z.get("ignore", [])]
        await reply(interaction, f"**{name} ignore list**\n" + ("\n".join(entries) if entries else "No ignored members."))

    # Radar visibility can be restricted to explicitly approved Discord roles.
    @radar.command(name="set-channel", description="Admin: change the output channel for one radar")
    async def radar_set_channel(interaction: discord.Interaction, name: str, channel: discord.TextChannel):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure radar channels.")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            z["channel_id"] = str(channel.id)
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Radar **{name}** will now post in {channel.mention}. Configure channel visibility with /radar set-visibility.")

    @radar.command(name="set-visibility", description="Admin: set who can receive and view a radar")
    @app_commands.choices(visibility=[
        app_commands.Choice(name="Admins only", value="admin"),
        app_commands.Choice(name="Faction only", value="faction"),
        app_commands.Choice(name="Public", value="public"),
    ])
    async def radar_set_visibility(interaction: discord.Interaction, name: str, visibility: app_commands.Choice[str]):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change radar visibility.")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            z["visibility"] = visibility.value
            z["zone_baseline_initialized"] = False
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        current = guild_data(interaction.guild_id)
        record = _zone(current, name)
        channel = interaction.guild.get_channel(int(record.get("channel_id", 0))) if record and record.get("channel_id") else None
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.set_permissions(interaction.guild.default_role, view_channel=(visibility.value == "public"), send_messages=False)
                faction_record = current.get("factions", {}).get(record.get("faction_key", ""), {}) if record else {}
                role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None
                if role:
                    if visibility.value == "faction":
                        await channel.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False)
                    else:
                        await channel.set_permissions(role, overwrite=None)
                if interaction.guild.me:
                    await channel.set_permissions(interaction.guild.me, view_channel=True, read_message_history=True, send_messages=True)
            except discord.Forbidden:
                return await reply(interaction, "Visibility was saved, but I couldn't update channel access. Check Manage Channels.")
        await reply(interaction, f"Radar **{name}** visibility set to **{visibility.name}**.")


    @radar.command(name="allow-role", description="Allow a Discord role to view radar alerts")
    async def radar_allow_role(interaction: discord.Interaction, role: discord.Role):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change radar access.")
        g = guild_data(interaction.guild_id)
        channel = interaction.guild.get_channel(int(g.get("radar_channel_id", 0))) if g.get("radar_channel_id") else None
        if not isinstance(channel, discord.TextChannel):
            return await reply(interaction, "Set a radar channel first with /radar set-channel.")
        try:
            await channel.set_permissions(interaction.guild.default_role, view_channel=False, send_messages=False)
            await channel.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False)
        except discord.Forbidden:
            return await reply(interaction, "I need Manage Channels permission to configure radar visibility.")
        def apply(current):
            roles = current.setdefault("radar_roles", [])
            if str(role.id) not in roles: roles.append(str(role.id))
        _mutate(interaction.guild_id, apply)
        await reply(interaction, f"{role.mention} can now view {channel.mention}.")

    @radar.command(name="remove-role", description="Remove a role's radar access")
    async def radar_remove_role(interaction: discord.Interaction, role: discord.Role):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change radar access.")
        g = guild_data(interaction.guild_id)
        channel = interaction.guild.get_channel(int(g.get("radar_channel_id", 0))) if g.get("radar_channel_id") else None
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.set_permissions(role, overwrite=None)
            except discord.Forbidden:
                return await reply(interaction, "I need Manage Channels permission to update radar visibility.")
        _mutate(interaction.guild_id, lambda current: current.update(radar_roles=[v for v in current.get("radar_roles", []) if v != str(role.id)]))
        await reply(interaction, f"Removed {role.mention} from radar access.")

    @radar.command(name="roles", description="List roles allowed to view radar")
    async def radar_roles(interaction: discord.Interaction):
        roles = guild_data(interaction.guild_id).get("radar_roles", [])
        await reply(interaction, "Allowed radar roles: " + (", ".join(f"<@&{v}>" for v in roles) if roles else "None yet (only admins and the bot can view the private channel)."))

    # Factions.
    @faction.command(name="flags", description="List all available DayZ faction flag names")
    async def faction_flags(interaction: discord.Interaction):
        lines = [classname for classname, _maps in FLAG_OPTIONS]
        await reply(interaction, "DayZ faction flags (use the exact classname in /faction create):\n" + "\n".join(lines))

    async def faction_flag_autocomplete(interaction: discord.Interaction, current: str):
        query = current.casefold().strip()
        matches = [
            app_commands.Choice(name=classname, value=classname)
            for classname, maps in FLAG_OPTIONS
            if query in classname.casefold()
        ]
        return matches[:25]

    @faction.command(name="create", description="Create a faction using any DayZ flag name")
    @app_commands.autocomplete(flag=faction_flag_autocomplete)
    async def faction_create(interaction: discord.Interaction, name: str, flag: str, colour_code: str = "#5865F2", role: discord.Role = None, motto: str = ""):
        if not interaction.guild:
            return await reply(interaction, "Use this command in a server.")
        key = name.strip().casefold()
        if not key or len(key) > 50:
            return await reply(interaction, "Faction names must be 1–50 characters.")
        hex_colour = colour_code.strip().removeprefix("#")
        if len(hex_colour) != 6 or any(char not in "0123456789abcdefABCDEF" for char in hex_colour):
            return await reply(interaction, "Enter a valid hex colour code, such as #FF5733.")
        faction_colour = discord.Colour(int(hex_colour, 16))
        def apply(g):
            if _faction_for(g, interaction.user.id)[0]:
                return "You already belong to a faction."
            if key in g.setdefault("factions", {}):
                return "That faction name already exists."
            g["factions"][key] = {
                "name": name.strip(), "leader_id": str(interaction.user.id), "co_leader_id": None,
                "members": [], "flag": flag, "role_id": str(role.id) if role else None, "motto": motto[:120], "balance": 0,
                "permissions": {}, "wins": [],
            }
            return None
        if role is None:
            try:
                role = await interaction.guild.create_role(name=f"Faction · {name[:80]}", colour=faction_colour, reason="Automatic role for a new DayZ faction")
            except discord.Forbidden:
                return await reply(interaction, "I need Manage Roles permission to create the faction role. Please grant it or supply an existing role.")
        error = _mutate(interaction.guild_id, apply)
        if error:
            if role and role.name.startswith("Faction · "):
                try: await role.delete(reason="Faction creation did not complete")
                except discord.HTTPException: pass
            return await reply(interaction, error)
        try:
            await interaction.user.add_roles(role, reason="Faction creator")
        except discord.HTTPException:
            pass
        await reply(interaction, f"Created faction {flag} **{name}** ({role.mention}). You are its leader.")

    @faction.command(name="set-role", description="Admin: set or repair the Discord role for an existing faction")
    async def faction_set_role(interaction: discord.Interaction, faction_name: str, role: discord.Role):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can set an existing faction's role.")
        def apply(g):
            f = g.setdefault("factions", {}).get(faction_name.casefold())
            if not f: return None
            f["role_id"] = str(role.id)
            return [str(f.get("leader_id")), str(f.get("co_leader_id")) if f.get("co_leader_id") else None, *f.get("members", [])]
        member_ids = _mutate(interaction.guild_id, apply)
        if member_ids is None:
            return await reply(interaction, "Faction not found.")
        assigned = 0
        for user_id in member_ids:
            if not user_id: continue
            member = interaction.guild.get_member(int(user_id))
            if member:
                try:
                    await member.add_roles(role, reason="Faction role configured by an administrator")
                    assigned += 1
                except discord.HTTPException:
                    pass
        await reply(interaction, f"Set {role.mention} as the role for **{faction_name}** and assigned it to {assigned} current faction member(s).")

    def leader_or_permission(guild, user_id, faction, permission):
        if str(user_id) in {str(faction.get("leader_id")), str(faction.get("co_leader_id"))}:
            return True
        if faction.get("share_leader_permissions") and str(user_id) in faction.get("members", []):
            return True
        return permission in faction.get("permissions", {}).get(str(user_id), [])

    @faction.command(name="add-member", description="Leader: add a member to your faction")
    async def faction_add_member(interaction: discord.Interaction, member: discord.Member):
        def apply(g):
            key, f = _faction_for(g, interaction.user.id)
            if not f or not leader_or_permission(g, interaction.user.id, f, "manage_members"): return "Only your faction leader can add members."
            if _faction_for(g, member.id)[0]: return "That member already belongs to a faction."
            f.setdefault("members", []).append(str(member.id))
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        current = guild_data(interaction.guild_id)
        _, current_faction = _faction_for(current, interaction.user.id)
        role = interaction.guild.get_role(int(current_faction.get("role_id", 0))) if current_faction and current_faction.get("role_id") else None
        if role:
            try: await member.add_roles(role, reason="Added to DayZ faction")
            except discord.HTTPException: return await reply(interaction, f"Added {member.mention} to the faction, but I couldn't assign {role.mention}. Check my Manage Roles permission and role position.")
        await reply(interaction, f"Added {member.mention} to your faction" + (f" and assigned {role.mention}." if role else "."))

    @faction.command(name="remove-member", description="Leader: remove a member from your faction")
    async def faction_remove_member(interaction: discord.Interaction, member: discord.Member):
        before = guild_data(interaction.guild_id)
        _, prior_faction = _faction_for(before, interaction.user.id)
        prior_role_id = prior_faction.get("role_id") if prior_faction else None
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or not leader_or_permission(g, interaction.user.id, f, "manage_members"): return "Only your faction leader can remove members."
            f["members"] = [v for v in f.get("members", []) if v != str(member.id)]
            f.get("permissions", {}).pop(str(member.id), None)
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        # Remove the faction role when the member leaves the faction.
        if prior_role_id:
            role = interaction.guild.get_role(int(prior_role_id))
            if role:
                try: await member.remove_roles(role, reason="Removed from DayZ faction")
                except discord.HTTPException: pass
        await reply(interaction, f"Removed {member.mention} from your faction and updated their faction role.")

    @faction.command(name="promote", description="Leader: promote a faction member to co-leader")
    async def faction_promote(interaction: discord.Interaction, member: discord.Member):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or str(interaction.user.id) != str(f.get("leader_id")): return "Only the faction leader can appoint a co-leader."
            if str(member.id) not in f.get("members", []): return "That person must be a faction member first."
            old = f.get("co_leader_id")
            if old and old not in f["members"]: f["members"].append(old)
            f["members"].remove(str(member.id))
            f["co_leader_id"] = str(member.id)
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Promoted {member.mention} to co-leader.")

    @faction.command(name="zone-ignore-add", description="Add a member to a zone ignore list")
    async def faction_zone_ignore_add(interaction: discord.Interaction, zone_name: str, member: discord.Member):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or not leader_or_permission(g, interaction.user.id, f, "zone_ignore_add"):
                return "You do not have permission to add zone exemptions."
            z = _zone(g, zone_name)
            if not z: return "Zone not found."
            if str(member.id) not in z.setdefault("ignore", []): z["ignore"].append(str(member.id))
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Added {member.mention} to **{zone_name}**'s ignore list.")

    @faction.command(name="zone-ignore-remove", description="Remove a member from a zone ignore list")
    async def faction_zone_ignore_remove(interaction: discord.Interaction, zone_name: str, member: discord.Member):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or not leader_or_permission(g, interaction.user.id, f, "zone_ignore_remove"):
                return "You do not have permission to remove zone exemptions."
            z = _zone(g, zone_name)
            if not z: return "Zone not found."
            z["ignore"] = [v for v in z.get("ignore", []) if v != str(member.id)]
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Removed {member.mention} from **{zone_name}**'s ignore list.")

    @faction.command(name="zone-ignore-list", description="View a zone ignore list")
    async def faction_zone_ignore_list(interaction: discord.Interaction, zone_name: str):
        g = guild_data(interaction.guild_id)
        _, f = _faction_for(g, interaction.user.id)
        if not f or not leader_or_permission(g, interaction.user.id, f, "zone_ignore_view"):
            return await reply(interaction, "You do not have permission to view zone exemptions.")
        z = _zone(g, zone_name)
        if not z: return await reply(interaction, "Zone not found.")
        members = ", ".join(f"<@{uid}>" for uid in z.get("ignore", [])) or "No ignored members."
        await reply(interaction, f"**{zone_name} ignore list**\n{members}")

    @faction.command(name="share-permissions", description="Leader: let all faction members share the leader's permissions")
    async def faction_share_permissions(interaction: discord.Interaction, enabled: bool):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or str(interaction.user.id) != str(f.get("leader_id")):
                return "Only the faction leader can change shared faction permissions."
            f["share_leader_permissions"] = bool(enabled)
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Shared faction permissions {'enabled' if enabled else 'disabled'} for all members.")

    @faction.command(name="permission", description="Leader: grant or revoke a faction permission")
    @app_commands.choices(permission=[app_commands.Choice(name=v.replace("_", " ").title(), value=v) for v in PERMISSIONS])
    async def faction_permission(interaction: discord.Interaction, member: discord.Member, permission: app_commands.Choice[str], enabled: bool):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or str(interaction.user.id) != str(f.get("leader_id")): return "Only the faction leader can grant permissions."
            if str(member.id) not in f.get("members", []) and str(member.id) != str(f.get("co_leader_id")): return "That person is not in your faction."
            perms = f.setdefault("permissions", {}).setdefault(str(member.id), [])
            if enabled and permission.value not in perms: perms.append(permission.value)
            if not enabled: f["permissions"][str(member.id)] = [v for v in perms if v != permission.value]
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"{'Granted' if enabled else 'Revoked'} **{permission.name}** for {member.mention}.")

    @faction.command(name="info", description="Show your faction information")
    async def faction_info(interaction: discord.Interaction, name: str = ""):
        g = guild_data(interaction.guild_id)
        if name:
            f = g.get("factions", {}).get(name.casefold())
        else:
            _, f = _faction_for(g, interaction.user.id)
        if not f:
            return await reply(interaction, "Faction not found, or you are not in a faction.")

        leader = f"<@{f['leader_id']}>"
        co = f"<@{f['co_leader_id']}>" if f.get("co_leader_id") else "None"
        members = ", ".join(f"<@{v}>" for v in f.get("members", [])) or "None"
        member_count = len(f.get("members", [])) + 1 + bool(f.get("co_leader_id"))
        role = interaction.guild.get_role(int(f["role_id"])) if interaction.guild and f.get("role_id") else None
        embed = discord.Embed(
            title=f"{f['flag']} {f['name']}",
            colour=role.colour if role and role.colour.value else discord.Colour.blurple(),
            description=f.get("motto") or "No faction motto set.",
        )
        if role:
            embed.add_field(name="Discord role", value=role.mention, inline=True)
        embed.add_field(name="Leader", value=leader, inline=True)
        embed.add_field(name="Co-leader", value=co, inline=True)
        embed.add_field(name=f"Members ({member_count})", value=members, inline=False)
        embed.add_field(name="Faction bank", value=f"{int(f.get('balance', 0)):,}", inline=True)
        embed.add_field(name="Event wins", value=str(len(f.get("wins", []))), inline=True)
        flag_name = f.get("flag", "")
        if flag_name in {classname for classname, _maps in FLAG_OPTIONS}:
            embed.set_image(url=f"https://uploads.dzbot.de/uploads/item-images/2026-10-full/full/{flag_name}.webp")
        embed.set_footer(text=f"DayZ faction • {flag_name}")
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    @faction.command(name="list", description="List all factions")
    async def faction_list(interaction: discord.Interaction):
        factions = guild_data(interaction.guild_id).get("factions", {}).values()
        lines = []
        for f in factions:
            role_text = f"<@&{f['role_id']}>" if f.get("role_id") else ""
            member_count = len(f.get("members", [])) + 1 + bool(f.get("co_leader_id"))
            lines.append(f"{f['flag']} **{f['name']}** {role_text} · Leader <@{f['leader_id']}> · {member_count} members · {len(f.get('wins', []))} event wins")
        await reply(interaction, "\n".join(lines) if lines else "No factions have been created.")

    @faction.command(name="stats", description="Show faction kills, bank and combined playtime")
    async def faction_stats(interaction: discord.Interaction, name: str = ""):
        g = guild_data(interaction.guild_id)
        if name:
            f = g.get("factions", {}).get(name.casefold())
        else:
            _, f = _faction_for(g, interaction.user.id)
        if not f:
            return await reply(interaction, "Faction not found, or you are not in a faction.")
        kills, seconds = _faction_stats(g, f)
        hours = seconds / 3600
        wins = ", ".join(str(v.get("name", "Event")) for v in f.get("wins", [])) or "None"
        await reply(interaction, f"**{f['flag']} {f['name']} stats**\nKills: **{kills}**\nBank: **{int(f.get('balance', 0))}**\nCombined tracked playtime: **{hours:.1f} hours**\nEvent wins: {wins}\n\nFor accurate member stats, link each Discord member to their DayZ player record first.")

    @faction.command(name="bank", description="Deposit or withdraw from your faction bank")
    @app_commands.choices(action=[app_commands.Choice(name="Deposit", value="deposit"), app_commands.Choice(name="Withdraw", value="withdraw")])
    async def faction_bank(interaction: discord.Interaction, action: app_commands.Choice[str], amount: app_commands.Range[int, 1, 100000000]):
        def apply(g):
            _, f = _faction_for(g, interaction.user.id)
            if not f or not leader_or_permission(g, interaction.user.id, f, "bank"): return "You do not have faction bank permission."
            if action.value == "withdraw" and str(interaction.user.id) not in {str(f.get("leader_id")), str(f.get("co_leader_id"))} and int(f.get("balance", 0)) < amount:
                return "Insufficient faction funds."
            if action.value == "deposit":
                f["balance"] = int(f.get("balance", 0)) + amount
            else:
                f["balance"] = max(0, int(f.get("balance", 0)) - amount)
            return None
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Faction bank updated. Current balance: **{int(guild_data(interaction.guild_id).get('factions', {}).get(_faction_for(guild_data(interaction.guild_id), interaction.user.id)[0] or '', {}).get('balance', 0))}**")

    # Admin awards an event win to a faction.
    @event.command(name="award", description="Admin: record an event win for a faction")
    async def event_award(interaction: discord.Interaction, faction_name: str, event_name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can award event wins.")
        def apply(g):
            f = g.setdefault("factions", {}).get(faction_name.casefold())
            if not f: return False
            f.setdefault("wins", []).append({"name": event_name[:80], "timestamp": time.time(), "awarded_by": str(interaction.user.id)})
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Faction not found.")
        await reply(interaction, f"Recorded **{event_name}** as a win for **{faction_name}**.")

    # Reset schedule: UTC times, daily. The bot sends a 10-minute warning and reset notice.
    @reset.command(name="set", description="Admin: set a daily reset time (24-hour UTC)")
    async def reset_set(interaction: discord.Interaction, time_utc: str, channel: discord.TextChannel):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure reset announcements.")
        try:
            hour, minute = [int(v) for v in time_utc.split(":")]
            if not (0 <= hour <= 23 and 0 <= minute <= 59): raise ValueError
        except (ValueError, TypeError):
            return await reply(interaction, "Enter a time in HH:MM format, UTC.")
        times = _mutate(interaction.guild_id, lambda g: g.update(reset={"enabled": True, "times": [f"{hour:02d}:{minute:02d}"], "channel_id": str(channel.id), "timezone": "UTC"}))
        await reply(interaction, f"Daily reset announcements set for **{hour:02d}:{minute:02d} UTC** in {channel.mention}. The bot sends a 10-minute warning and a due-time notice.")

    @reset.command(name="add", description="Admin: add another daily reset time (UTC)")
    async def reset_add(interaction: discord.Interaction, time_utc: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure reset announcements.")
        try:
            hour, minute = [int(v) for v in time_utc.split(":")]
            if not (0 <= hour <= 23 and 0 <= minute <= 59): raise ValueError
        except (ValueError, TypeError):
            return await reply(interaction, "Enter a time in HH:MM format, UTC.")
        value = f"{hour:02d}:{minute:02d}"
        def apply(g):
            cfg = g.setdefault("reset", {})
            if not cfg.get("channel_id"):
                return False
            times = cfg.setdefault("times", [])
            if value not in times: times.append(value)
            times.sort()
            cfg["enabled"] = True
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Set the reset channel first with /reset set.")
        await reply(interaction, f"Added daily reset time **{value} UTC**.")

    @reset.command(name="remove", description="Admin: remove a daily reset time")
    async def reset_remove(interaction: discord.Interaction, time_utc: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure reset announcements.")
        def apply(g):
            cfg = g.setdefault("reset", {})
            cfg["times"] = [v for v in cfg.get("times", []) if v != time_utc]
            if not cfg["times"]: cfg["enabled"] = False
        _mutate(interaction.guild_id, apply)
        await reply(interaction, f"Removed reset time **{time_utc}**.")

    @reset.command(name="status", description="View the configured reset announcement schedule")
    async def reset_status(interaction: discord.Interaction):
        cfg = guild_data(interaction.guild_id).get("reset", {})
        times = ", ".join(cfg.get("times", [])) or "None"
        channel = f"<#{cfg['channel_id']}>" if cfg.get("channel_id") else "Not set"
        await reply(interaction, f"Reset announcements: **{'Enabled' if cfg.get('enabled') else 'Disabled'}**\nTimes (UTC): {times}\nChannel: {channel}")

    @reset.command(name="disable", description="Admin: disable reset announcements")
    async def reset_disable(interaction: discord.Interaction):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure reset announcements.")
        _mutate(interaction.guild_id, lambda g: g.update(reset={"enabled": False, "times": [], "channel_id": None, "timezone": "UTC"}))
        await reply(interaction, "Reset announcements disabled.")


    @radar.command(name="list", description="List all configured radar zones")
    async def radar_list(interaction: discord.Interaction):
        records = [(k, v) for k, v in guild_data(interaction.guild_id).get("zones", {}).items() if v.get("type") == "radar"]
        if not records:
            return await reply(interaction, "No radar zones configured.")
        lines = [f"**{v.get('name', k)}** · {v.get('visibility', 'admin')} · {v.get('radius', 0)}m · <#{v.get('channel_id')}>" for k, v in records]
        await reply(interaction, "\n".join(lines))

    @radar.command(name="delete", description="Admin: delete one radar zone")
    async def radar_delete(interaction: discord.Interaction, name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can delete radars.")
        def apply(g):
            key = name.casefold()
            z = g.get("zones", {}).get(key)
            if not z or z.get("type") != "radar": return False
            del g["zones"][key]
            prefix = key + ":"
            g["zone_presence"] = {k: v for k, v in g.get("zone_presence", {}).items() if not k.startswith(prefix)}
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Deleted radar **{name}**. Other radars are unchanged.")

    @radar.command(name="status", description="Show one radar's configuration")
    async def radar_status(interaction: discord.Interaction, name: str):
        g = guild_data(interaction.guild_id)
        z = _zone(g, name)
        if not z or z.get("type") != "radar":
            return await reply(interaction, "Radar not found.")
        if z.get("visibility") == "admin" and not _admin(interaction):
            return await reply(interaction, "This radar is admin-only.")
        await reply(interaction, f"**{z['name']}**\nCentre: X {z['x']}, Y {z.get('y', 0)}, Z {z['z']}\nRadius: {z['radius']}m\nVisibility: {z.get('visibility', 'admin')}\nChannel: <#{z.get('channel_id')}>\nFaction: {z.get('faction_key', 'Not assigned')}\nIgnored players: {len(z.get('ignore', []))}")

    @radar.command(name="allow-role", description="Admin: grant a Discord role access to a radar channel")
    async def radar_allow_role(interaction: discord.Interaction, name: str, role: discord.Role, enabled: bool = True):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage radar channel roles.")
        z = _zone(guild_data(interaction.guild_id), name)
        if not z or z.get("type") != "radar" or not z.get("channel_id"):
            return await reply(interaction, "Radar or its channel was not found.")
        channel = interaction.guild.get_channel(int(z["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            return await reply(interaction, "Radar channel is unavailable.")
        try:
            await channel.set_permissions(role, view_channel=enabled, read_message_history=enabled, send_messages=False if enabled else None)
        except discord.Forbidden:
            return await reply(interaction, "I need Manage Channels permission.")
        await reply(interaction, f"{'Granted' if enabled else 'Removed'} {role.mention} access to **{name}**.")

    @radar.command(name="assign-leader", description="Admin: appoint a faction leader to manage a radar")
    async def radar_assign_leader(interaction: discord.Interaction, name: str, faction_name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can appoint radar leaders.")
        def apply(g):
            z = _zone(g, name)
            f = g.get("factions", {}).get(faction_name.casefold())
            if not z or z.get("type") != "radar": return "Radar not found."
            if not f: return "Faction not found."
            z["leader_id"] = str(f.get("leader_id"))
            z["faction_key"] = faction_name.casefold()
            return None
        error = _mutate(interaction.guild_id, apply)
        if error: return await reply(interaction, error)
        current = guild_data(interaction.guild_id)
        z = _zone(current, name)
        channel = interaction.guild.get_channel(int(z.get("channel_id", 0))) if z.get("channel_id") else None
        faction_record = current.get("factions", {}).get(faction_name.casefold(), {})
        role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None
        try:
            if isinstance(channel, discord.TextChannel):
                leader = interaction.guild.get_member(int(faction_record.get("leader_id", 0)))
                if leader and "view" in z.get("radar_permissions", []):
                    await channel.set_permissions(leader, view_channel=True, read_message_history=True, send_messages=False)
                if role and z.get("visibility") == "faction":
                    await channel.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False)
        except discord.Forbidden:
            return await reply(interaction, "Faction assigned, but channel access could not be updated. Check Manage Channels.")
        await reply(interaction, f"Assigned **{faction_name}** to radar **{name}**.")

    @radar.command(name="permissions", description="Admin: grant or revoke a faction radar-management permission")
    @app_commands.choices(permission=[app_commands.Choice(name=v.replace("_", " ").title(), value=v) for v in RADAR_PERMISSIONS])
    async def radar_permissions(interaction: discord.Interaction, name: str, permission: app_commands.Choice[str], enabled: bool):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can configure radar permissions.")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            values = z.setdefault("radar_permissions", [])
            if enabled and permission.value not in values: values.append(permission.value)
            if not enabled: z["radar_permissions"] = [v for v in values if v != permission.value]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Permission **{permission.value}** {'granted' if enabled else 'revoked'} for **{name}**'s assigned faction leader.")

    for group in (zone, faction, radar, reset, event):
        bot.tree.add_command(group)

    @tasks.loop(seconds=20)
    async def reset_announcement_loop():
        now = datetime.now(timezone.utc)
        data = _read()
        dirty = False
        for gid, g in data.get("guilds", {}).items():
            cfg = g.get("reset", {})
            if not cfg.get("enabled") or not cfg.get("channel_id"):
                continue
            guild_obj = bot.get_guild(int(gid))
            channel = guild_obj.get_channel(int(cfg["channel_id"])) if guild_obj else None
            if not isinstance(channel, discord.TextChannel):
                continue
            for item in cfg.get("times", []):
                try:
                    hour, minute = map(int, item.split(":"))
                    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if target < now - timedelta(seconds=60):
                        target += timedelta(days=1)
                    delta = int((target - now).total_seconds())
                    key = target.strftime("%Y-%m-%dT%H:%M")
                    sent = cfg.setdefault("sent", [])
                    if 570 <= delta <= 610 and f"{key}:warning" not in sent:
                        await channel.send(f"⚠️ **DayZ server restart in 10 minutes!**")
                        sent.append(f"{key}:warning")
                    if -60 <= delta <= 20 and f"{key}:reset" not in sent:
                        await channel.send("🔄 **DayZ server restart is due now.**")
                        sent.append(f"{key}:reset")
                    cfg["sent"] = sent[-100:]
                    dirty = True
                except (ValueError, discord.HTTPException):
                    continue
        if dirty:
            _write(data)

    bot._dayz_reset_loop = reset_announcement_loop


def start_dayz_reset_loop(bot):
    loop = getattr(bot, "_dayz_reset_loop", None)
    if loop and not loop.is_running():
        loop.start()
