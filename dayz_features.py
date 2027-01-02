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
DATA_FILE = Path(os.getenv("DAYZ_DATA_DIR", str(BASE_DIR / "dayz_data"))) / "dayz_features.json"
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
    """Return a player's faction, tolerating legacy numeric or string member IDs."""
    target_id = str(user_id)
    for key, faction in guild.get("factions", {}).items():
        if not isinstance(faction, dict):
            continue
        if target_id in {
            str(faction.get("leader_id") or ""),
            str(faction.get("co_leader_id") or ""),
        }:
            return key, faction
        members = faction.get("members", []) or []
        if any(str(member_id) == target_id for member_id in members):
            return key, faction
    return None, None


def _faction_tracking_ignored(guild, player, guid=""):
    """Whether a linked faction member has been exempted from faction tracking."""
    name = str((player or {}).get("name", "")).strip()
    linked_id = str(guild.get("player_links", {}).get(name.casefold(), "")).strip()
    if not linked_id:
        return False
    _key, faction = _faction_for(guild, linked_id)
    if not faction:
        return False
    ignored = {str(value) for value in faction.get("ignored_members", [])}
    return linked_id in ignored


def _can_manage_radar_ignore(interaction, zone, member=None):
    """Admins, faction leaders/co-leaders and appointed radar managers can manage ignores."""
    if _admin(interaction): return True
    if not interaction.guild or not zone or zone.get("type") != "radar": return False
    user_id = str(interaction.user.id)
    if zone.get("visibility") == "players": return user_id in {str(value) for value in zone.get("player_ids", [])}
    _key, faction = _faction_for(guild_data(interaction.guild_id), interaction.user.id)
    if not faction or str(zone.get("faction_role_id") or "") != str(faction.get("role_id") or ""): return False
    faction_members = {str(faction.get("leader_id", "")), str(faction.get("co_leader_id") or ""), *[str(value) for value in faction.get("members", [])]}
    if member is not None and str(member.id) not in faction_members: return False
    return user_id in {str(faction.get("leader_id", "")), str(faction.get("co_leader_id") or ""), *[str(value) for value in zone.get("manager_ids", [])]}

def _heatmap_point(kind, position, **details):
    if not isinstance(position, dict):
        return None
    try:
        x, z = float(position["x"]), float(position["z"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= x <= 20000 and 0 <= z <= 20000):
        return None
    return {"type": kind, "x": x, "z": z, "timestamp": time.time(), **details}



def link_player_account(guild_id, discord_id, gamertag):
    """Link an Xbox gamertag to a Discord owner, preserving Main then Alt order."""
    clean = str(gamertag or "").strip()
    owner_id = str(discord_id)
    if not clean or len(clean) > 64 or any(ord(ch) < 32 for ch in clean):
        raise ValueError("Enter a valid Xbox gamertag (1–64 characters).")
    key = clean.casefold()
    def apply(g):
        links = g.setdefault("player_links", {})
        existing_owner = links.get(key)
        if existing_owner and str(existing_owner) != owner_id:
            raise ValueError("That gamertag is already linked to another Discord account.")
        owned = [str(name) for name, owner in links.items() if str(owner) == owner_id]
        order = g.setdefault("player_account_roles", {})
        account_order = order.setdefault(owner_id, [])
        owned_keys = {name.casefold() for name in owned}
        account_order[:] = [str(item).casefold() for item in account_order if str(item).casefold() in owned_keys]
        # Preserve any pre-existing legacy link as Main before adding new accounts.
        for existing_name in sorted(owned, key=str.casefold):
            if existing_name.casefold() not in account_order:
                account_order.append(existing_name.casefold())
        if key not in {str(item).casefold() for item in account_order}:
            account_order.append(key)
        links[key] = owner_id
        role = "Main" if account_order.index(key) == 0 else "Alt"
        for records in (g.get("player_stats", {}), g.get("playtime", {})):
            for record in records.values():
                if str(record.get("name", "")).casefold() == key:
                    record["discord_id"] = owner_id
        return {"gamertag": clean, "role": role, "number": account_order.index(key)}
    return _mutate(guild_id, apply)


def linked_player_accounts(guild_id, discord_id):
    g = guild_data(guild_id)
    owner_id = str(discord_id)
    links = g.get("player_links", {}) or {}
    owned = [(str(name), str(owner)) for name, owner in links.items() if str(owner) == owner_id]
    order = [str(name).casefold() for name in (g.get("player_account_roles", {}) or {}).get(owner_id, [])]
    by_key = {name.casefold(): name for name, _owner in owned}
    ordered = [by_key.pop(key) for key in order if key in by_key]
    ordered.extend(sorted(by_key.values(), key=str.casefold))
    return [{"gamertag": name, "role": "Main" if i == 0 else "Alt", "number": i} for i, name in enumerate(ordered)]

def _life_record(guild, name, now=None):
    name = str(name or "").strip()
    if not name:
        return None
    now = time.time() if now is None else now
    key = name.casefold()
    record = guild.setdefault("player_stats", {}).setdefault(
        key, {"name": name[:64], "kills": 0, "deaths": 0}
    )
    record["name"] = name[:64]
    record["discord_id"] = guild.setdefault("player_links", {}).get(
        key, record.get("discord_id")
    )
    if not record.get("life_started_at"):
        record["life_started_at"] = now
    return record


def record_kill(guild_id, event):
    """Record a PvP kill, death, survival-life transition and map hotspots."""
    now = time.time()
    kill_point = _heatmap_point(
        "kill", event.get("victim_pos") or event.get("killer_pos"),
        killer=str(event.get("killer", ""))[:64],
        victim=str(event.get("victim", ""))[:64],
        weapon=str(event.get("weapon", "Unknown"))[:64],
    )
    death_point = _heatmap_point(
        "death", event.get("victim_pos"),
        player=str(event.get("victim", ""))[:64],
        cause="PvP",
    )
    def apply(g):
        points = g.setdefault("heatmap", [])
        if kill_point:
            points.append(kill_point)
        if death_point:
            points.append(death_point)
        del points[:-5000]
        killer_name = str(event.get("killer", "")).strip()
        victim_name = str(event.get("victim", "")).strip()
        killer = _life_record(g, killer_name, now)
        victim = _life_record(g, victim_name, now)
        if killer is not None:
            killer["kills"] = int(killer.get("kills", 0)) + 1
        if victim is not None:
            victim["deaths"] = int(victim.get("deaths", 0)) + 1
            started = float(victim.get("life_started_at", now) or now)
            duration = max(0, int(now - started))
            victim["longest_life_seconds"] = max(
                int(victim.get("longest_life_seconds", 0) or 0), duration
            )
            victim["last_death_at"] = now
            victim["life_started_at"] = now
    _mutate(guild_id, apply)


def record_death(guild_id, event):
    """Record a non-PvP death and reset the player's uninterrupted-life timer."""
    now = time.time()
    point = _heatmap_point(
        "death", event.get("victim_pos"),
        player=str(event.get("victim", ""))[:64],
        cause=str(event.get("reason", "PvE"))[:64],
    )
    def apply(g):
        if point:
            points = g.setdefault("heatmap", [])
            points.append(point)
            del points[:-5000]
        victim = _life_record(g, event.get("victim"), now)
        if victim is not None:
            victim["deaths"] = int(victim.get("deaths", 0)) + 1
            started = float(victim.get("life_started_at", now) or now)
            victim["longest_life_seconds"] = max(
                int(victim.get("longest_life_seconds", 0) or 0),
                max(0, int(now - started)),
            )
            victim["last_death_at"] = now
            victim["life_started_at"] = now
    _mutate(guild_id, apply)


def record_activity_positions(guild_id, positions):
    """Add blue player-activity samples only when a player meaningfully moves."""
    now = time.time()
    def apply(g):
        points = g.setdefault("heatmap", [])
        previous = g.setdefault("activity_positions", {})
        for guid, player in (positions or {}).items():
            try:
                x, z = float(player["x"]), float(player["z"])
            except (KeyError, TypeError, ValueError):
                continue
            _life_record(g, player.get("name", "Player"), now)
            old = previous.get(str(guid), {})
            moved = math.hypot(x - float(old.get("x", x)), z - float(old.get("z", z)))
            elapsed = now - float(old.get("timestamp", 0) or 0)
            if old and moved < 25 and elapsed < 60:
                continue
            points.append({
                "type": "activity", "x": x, "z": z,
                "player": str(player.get("name", "Player"))[:64],
                "timestamp": now,
            })
            previous[str(guid)] = {"x": x, "z": z, "timestamp": now}
        del points[:-5000]


def leaderboard_data(guild_id):
    """Return player records with live survival duration and personal best."""
    now = time.time()
    guild = guild_data(guild_id)
    result = []
    for record in guild.get("player_stats", {}).values():
        item = dict(record)
        started = float(item.get("life_started_at", now) or now)
        item["current_life_seconds"] = max(0, int(now - started))
        item["longest_life_seconds"] = max(
            int(item.get("longest_life_seconds", 0) or 0),
            item["current_life_seconds"],
        )
        result.append(item)
    return result


def _radar_player_is_ignored(guild_data, zone, player, guid=""):
    ignored = {str(value).casefold() for value in zone.get("ignore", [])}
    name = str(player.get("name", "")).strip()
    player_guid = str(player.get("guid") or guid or "").strip()
    linked_id = str(guild_data.get("player_links", {}).get(name.casefold(), "")).strip()
    return bool(
        (name and name.casefold() in ignored)
        or (player_guid and player_guid.casefold() in ignored)
        or (linked_id and linked_id.casefold() in ignored)
    )


def _radar_location_link(map_name, position):
    if not isinstance(position, dict) or "x" not in position or "z" not in position:
        return None
    name = str(map_name or "").casefold()
    if "livonia" in name or "enoch" in name:
        base = "https://www.izurvive.com/livonia/"
    elif "chernarus" in name:
        base = "https://www.izurvive.com/"
    elif "sakhal" in name:
        base = "https://www.izurvive.com/sakhal/"
    else:
        return None
    try:
        x, z = float(position["x"]), float(position["z"])
        y = float(position.get("y", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= x <= 20000 and 0 <= z <= 20000):
        return None
    return f"{base}#location={x:.1f};{z:.1f};5"


def _radar_embed(zone, player_name, event_label, position, map_name, colour):
    safe_player = discord.utils.escape_markdown(str(player_name or "Unknown player"))[:128]
    embed = discord.Embed(
        title=f"📡 {str(zone.get('name', 'Radar'))[:220]}",
        description=f"**Player:** {safe_player}\n**Event:** {event_label}",
        colour=colour,
        timestamp=datetime.now(timezone.utc),
    )
    if isinstance(position, dict):
        try:
            x, y, z = float(position["x"]), float(position.get("y", 0)), float(position["z"])
            coords = f"X: {x:.1f} | Y: {y:.1f} | Z: {z:.1f}"
            url = _radar_location_link(map_name, position)
            embed.add_field(
                name="Location",
                value=f"[{coords}]({url})" if url else coords,
                inline=False,
            )
        except (KeyError, TypeError, ValueError):
            pass
    embed.set_footer(text=f"{str(zone.get('name', 'Radar'))[:200]} • All times UTC")
    return embed


def radar_kill_ban_zones(guild_id, event):
    """Return admin-only radar zones whose kill rule matches this killer's ADM position."""
    if not isinstance(event, dict) or event.get("type") != "kill":
        return []
    position = event.get("killer_pos")
    if not isinstance(position, dict):
        return []
    try:
        x, z = float(position["x"]), float(position["z"])
    except (KeyError, TypeError, ValueError):
        return []
    guild = guild_data(guild_id)
    player = {
        "name": str(event.get("killer", "")).strip(),
        "guid": str(event.get("killer_guid", "")).strip(),
    }
    if not player["name"] or not player["guid"] or _faction_tracking_ignored(guild, player, player["guid"]):
        return []
    matches = []
    for key, zone in guild.get("zones", {}).items():
        if not isinstance(zone, dict) or zone.get("type") != "radar":
            continue
        if zone.get("visibility") != "admin":
            continue
        if not bool((zone.get("ban_rules") or {}).get("kill")):
            continue
        if _radar_player_is_ignored(guild, zone, player):
            continue
        try:
            inside = math.hypot(x - float(zone["x"]), z - float(zone["z"])) <= float(zone["radius"])
        except (KeyError, TypeError, ValueError):
            continue
        if inside:
            matches.append((key, dict(zone)))
    return matches


async def process_zone_player_event(bot, guild_id, event, map_name="Livonia"):
    """Send connection/disconnection embeds to radars containing the player's last known position."""
    if event.get("type") not in {"join", "leave"}:
        return
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return
    g = guild_data(guild_id)
    if _faction_tracking_ignored(g, {"name": event.get("player", "")}, event.get("player_guid", "")):
        return
    position = event.get("position")
    if not isinstance(position, dict):
        return
    try:
        x, z = float(position["x"]), float(position["z"])
    except (KeyError, TypeError, ValueError):
        return
    for key, zone in g.get("zones", {}).items():
        if zone.get("type") != "radar" or not zone.get("channel_id"):
            continue
        if _radar_player_is_ignored(g, zone, {
            "name": event.get("player", ""),
            "guid": event.get("player_guid", ""),
        }):
            continue
        try:
            inside = math.hypot(x - float(zone["x"]), z - float(zone["z"])) <= float(zone["radius"])
        except (KeyError, TypeError, ValueError):
            continue
        if not inside:
            continue
        channel = guild.get_channel(int(zone["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            continue
        joined = event["type"] == "join"
        embed = _radar_embed(
            zone,
            event.get("player", "Unknown player"),
            "Player connected" if joined else "Player disconnected",
            position,
            map_name,
            discord.Colour.green() if joined else discord.Colour.red(),
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            continue


async def process_zone_activity_event(bot, guild_id, event, map_name="Livonia"):
    """Send build and placement alerts only to radar zones containing the event."""
    if event.get("type") not in {"build", "placement"}:
        return
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return
    position = event.get("position")
    if not isinstance(position, dict):
        return
    try:
        x, z = float(position["x"]), float(position["z"])
    except (KeyError, TypeError, ValueError):
        return
    g = guild_data(guild_id)
    player = {"name": event.get("player", ""), "guid": event.get("player_guid", "")}
    if _faction_tracking_ignored(g, player, player.get("guid")):
        return
    action = str(event.get("action", "")).strip().casefold()
    item = discord.utils.escape_markdown(str(event.get("item", "Unknown item"))[:160])
    if event.get("type") == "placement":
        label = f"Placed item: {item}"
    else:
        labels = {"built": "Built", "dismantled": "Dismantled", "destroyed": "Destroyed", "raised": "Raised", "lowered": "Lowered"}
        label = f"{labels.get(action, action.title() or 'Build activity')}: {item}"
    for zone in g.get("zones", {}).values():
        if zone.get("type") != "radar" or not zone.get("channel_id"):
            continue
        if _radar_player_is_ignored(g, zone, player):
            continue
        try:
            inside = math.hypot(x - float(zone["x"]), z - float(zone["z"])) <= float(zone["radius"])
        except (KeyError, TypeError, ValueError):
            continue
        if not inside:
            continue
        channel = guild.get_channel(int(zone["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            continue
        embed = _radar_embed(zone, event.get("player", "Unknown player"), label, position, map_name, discord.Colour.orange())
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            continue

async def process_zone_positions(bot, guild_id, positions, map_name="Livonia"):
    """Process newly observed ADM coordinates and alert on radar boundary crossings."""
    if not positions:
        return
    g = guild_data(guild_id)
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return
    presence = g.setdefault("zone_presence", {})
    radars = [(key, zone) for key, zone in g.get("zones", {}).items()
              if zone.get("type") == "radar" and zone.get("channel_id")]
    if not radars:
        return

    changed = False
    for key, zone in radars:
        channel = guild.get_channel(int(zone["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            continue
        for guid, player in positions.items():
            if _faction_tracking_ignored(g, player, guid):
                continue
            if _radar_player_is_ignored(g, zone, player, guid):
                continue
            try:
                x, z = float(player["x"]), float(player["z"])
                inside = math.hypot(x - float(zone["x"]), z - float(zone["z"])) <= float(zone["radius"])
            except (KeyError, TypeError, ValueError):
                continue
            state_key = f"{key}:{guid}"
            had_previous_sample = state_key in presence
            was_inside = bool(presence.get(state_key, False))
            presence[state_key] = inside
            changed = True

            # First fresh sample inside a radar is reported rather than silently
            # suppressed by a one-time baseline.
            if inside == was_inside and (had_previous_sample or not inside):
                continue

            position = {"x": x, "y": float(player.get("y", 0)), "z": z}
            event_label = "Player entered radar zone" if inside else "Player left radar zone"
            embed = _radar_embed(
                zone, player.get("name", "Unknown player"), event_label,
                position, map_name,
                discord.Colour.green() if inside else discord.Colour.orange(),
            )
            try:
                await channel.send(embed=embed)
            except discord.HTTPException as error:
                print(f"DayZ radar alert failed for zone {zone.get('name', key)}: {error}")

    if changed:
        def save(current):
            current["zone_presence"] = presence
        _mutate(guild_id, save)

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
            _life_record(g, record["name"], now)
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
    members = set(str(value) for value in faction.get("members", []))
    members.add(str(faction.get("leader_id", "")))
    if faction.get("co_leader_id"):
        members.add(str(faction["co_leader_id"]))
    members.difference_update(str(value) for value in faction.get("ignored_members", []))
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


async def _update_killcounter_message(bot, cfg):
    channel = bot.get_channel(int(cfg.get("channel_id", 0)))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(cfg.get("channel_id", 0)))
        except discord.HTTPException:
            return
    try:
        message = await channel.fetch_message(int(cfg.get("message_id", 0)))
        rows = sorted(cfg.get("kills", {}).items(), key=lambda item: (-int(item[1]), item[0].casefold()))
        board = "\n".join(f"{i}. {name} — {count}" for i, (name, count) in enumerate(rows[:20], 1)) or "Waiting for the first qualifying kill…"
        active = bool(cfg.get("active")) and time.time() < float(cfg.get("ends_at", 0))
        embed = discord.Embed(title="🎯 LIVE LOCATION KILL COUNTER" if active else "🏁 LOCATION KILL COUNTER — FINISHED", description=f"Centre X {float(cfg.get('x', 0)):.1f} / Z {float(cfg.get('z', 0)):.1f}\nRadius {int(cfg.get('radius', 0)):,}m · Ends <t:{int(cfg.get('ends_at', 0))}:R>", color=discord.Color.gold() if active else discord.Color.dark_grey())
        embed.add_field(name=f"Leaderboard · {sum(int(v) for v in cfg.get('kills', {}).values())} kills", value=board, inline=False)
        await message.edit(embed=embed)
    except discord.HTTPException:
        return

async def process_killcounter_event(bot, guild_id, event):
    if event.get("type") != "kill":
        return
    pos = event.get("killer_pos")
    if not isinstance(pos, dict) or pos.get("x") is None or pos.get("z") is None:
        return
    cfg = guild_data(guild_id).get("killcounter", {})
    if not cfg or not cfg.get("active"):
        return
    now = time.time()
    if now >= float(cfg.get("ends_at", 0)):
        _mutate(guild_id, lambda g: g.setdefault("killcounter", {}).update(active=False))
        cfg["active"] = False
        await _update_killcounter_message(bot, cfg)
        return
    dx, dz = float(pos["x"]) - float(cfg.get("x", 0)), float(pos["z"]) - float(cfg.get("z", 0))
    if dx * dx + dz * dz > float(cfg.get("radius", 0)) ** 2:
        return
    event_id = str(event.get("id") or "")
    killer = str(event.get("killer") or "Unknown").strip()[:64]
    if not event_id:
        return
    def apply(g):
        current = g.setdefault("killcounter", {})
        if not current.get("active") or now >= float(current.get("ends_at", 0)):
            return None
        seen = current.setdefault("event_ids", [])
        if event_id in seen:
            return None
        seen.append(event_id)
        current["event_ids"] = seen[-2000:]
        board = current.setdefault("kills", {})
        board[killer] = int(board.get(killer, 0)) + 1
        return dict(current)
    updated = _mutate(guild_id, apply)
    if updated:
        await _update_killcounter_message(bot, updated)




def register_dayz_commands(bot):
    zone = app_commands.Group(name="zone", description="Manage DayZ radar and protected zones")
    faction = app_commands.Group(name="faction", description="Manage DayZ factions")
    radar = app_commands.Group(name="radar", description="Manage radar visibility")
    reset = app_commands.Group(name="reset", description="Configure DayZ server reset announcements")
    event = app_commands.Group(name="event", description="Record DayZ faction event results")

    killcounter = app_commands.Group(name="killcounter", description="Timed location-based kill leaderboard")

    @killcounter.command(name="setup", description="Start a timed kill counter at map coordinates")
    @app_commands.describe(x="Centre X coordinate", z="Centre Z coordinate", radius="Radius in metres", duration_minutes="Counter duration in minutes", channel="Leaderboard channel")
    async def killcounter_setup(interaction: discord.Interaction, x: app_commands.Range[float, 0, 200000], z: app_commands.Range[float, 0, 200000], radius: app_commands.Range[int, 25, 10000], duration_minutes: app_commands.Range[int, 1, 10080], channel: discord.TextChannel):
        if not _admin(interaction):
            return await reply(interaction, "Only server admins can start a kill counter.")
        now = time.time()
        cfg = {"active": True, "x": float(x), "z": float(z), "radius": int(radius), "started_at": now, "ends_at": now + int(duration_minutes) * 60, "channel_id": int(channel.id), "message_id": None, "kills": {}, "event_ids": []}
        _mutate(interaction.guild_id, lambda g: g.update(killcounter=cfg))
        embed = discord.Embed(title="🎯 LIVE LOCATION KILL COUNTER", description=f"Centre X {x:.1f} / Z {z:.1f}\nRadius {radius:,}m\nDuration {duration_minutes} minutes\nEnds <t:{int(cfg['ends_at'])}:R>\nOnly kills with the killer inside this radius count.", color=discord.Color.gold())
        embed.add_field(name="Leaderboard", value="Waiting for the first qualifying kill…", inline=False)
        try:
            message = await channel.send(embed=embed)
        except discord.HTTPException as error:
            _mutate(interaction.guild_id, lambda g: g.update(killcounter={"active": False}))
            return await reply(interaction, f"Could not post the leaderboard: {error}")
        cfg["message_id"] = int(message.id)
        _mutate(interaction.guild_id, lambda g: g.update(killcounter=cfg))
        await reply(interaction, f"Kill counter started: {message.jump_url}")

    @killcounter.command(name="status", description="View the current kill counter leaderboard")
    async def killcounter_status(interaction: discord.Interaction):
        cfg = guild_data(interaction.guild_id).get("killcounter", {})
        if not cfg:
            return await reply(interaction, "No kill counter has been configured.")
        active = bool(cfg.get("active")) and time.time() < float(cfg.get("ends_at", 0))
        rows = sorted(cfg.get("kills", {}).items(), key=lambda item: (-int(item[1]), item[0].casefold()))
        board = "\n".join(f"{i}. {name} — {count}" for i, (name, count) in enumerate(rows[:20], 1)) or "No qualifying kills yet."
        await reply(interaction, f"Kill counter: {'LIVE' if active else 'FINISHED'}\nCentre X {cfg.get('x')} / Z {cfg.get('z')} · Radius {cfg.get('radius')}m\nEnds <t:{int(cfg.get('ends_at', 0))}:R>\n\n{board}")

    @killcounter.command(name="stop", description="Stop the active kill counter")
    async def killcounter_stop(interaction: discord.Interaction):
        if not _admin(interaction):
            return await reply(interaction, "Only server admins can stop the kill counter.")
        _mutate(interaction.guild_id, lambda g: g.setdefault("killcounter", {}).update(active=False))
        await reply(interaction, "Kill counter stopped. Results have been preserved.")

    @killcounter.command(name="reset", description="Clear the kill counter results")
    async def killcounter_reset(interaction: discord.Interaction):
        if not _admin(interaction):
            return await reply(interaction, "Only server admins can reset the kill counter.")
        _mutate(interaction.guild_id, lambda g: g.update(killcounter={"active": False, "kills": {}, "event_ids": []}))
        await reply(interaction, "Kill counter results cleared.")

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
        try:
            linked = link_player_account(interaction.guild_id, interaction.user.id, clean)
        except ValueError as error:
            return await reply(interaction, str(error))
        label = "Main account" if linked["role"] == "Main" else f"Alt account #{linked['number']}"
        message = f"✅ **{clean}** linked as your **{label}**. Your linked accounts share your Discord identity and stats."
        configured_role_id = guild_data(interaction.guild_id).get("linked_player_role_id")
        if configured_role_id:
            role = interaction.guild.get_role(int(configured_role_id))
            if role is None:
                message += "\n⚠️ The configured linked-player role no longer exists. An admin should run /link-role-add again."
            elif role not in interaction.user.roles:
                try:
                    await interaction.user.add_roles(role, reason="Automatically assigned after linking a DayZ gamertag")
                    message += f"\n🎖️ You have also been given {role.mention}."
                except discord.Forbidden:
                    message += "\n⚠️ I couldn't assign the linked-player role. Please ask an admin to check my Manage Roles permission and role position."
                except discord.HTTPException:
                    message += "\n⚠️ Your gamertag linked, but Discord couldn't assign the linked-player role. Please ask an admin to check the bot."
        await reply(interaction, message)

    @bot.tree.command(name="link-role-add", description="Set the role automatically given when a player links a DayZ gamertag")
    @app_commands.describe(role="Role to give members after they use /link-player")
    async def link_role_add(interaction: discord.Interaction, role: discord.Role):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        if not _admin(interaction):
            return await reply(interaction, "Only server administrators can configure the linked-player role.")
        if role.is_default() or role.managed:
            return await reply(interaction, "Choose a normal, assignable server role.")
        me = interaction.guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return await reply(interaction, "I need the Manage Roles permission before I can assign that role.")
        if role >= me.top_role:
            return await reply(interaction, "Move my bot role above the role you want me to assign, then try again.")
        _mutate(interaction.guild_id, lambda g: g.update(linked_player_role_id=str(role.id)))
        await reply(interaction, f"✅ {role.mention} will now be given automatically whenever a member successfully uses /link-player.")

    @bot.tree.command(name="link-role-remove", description="Stop automatically assigning the linked-player role")
    async def link_role_remove(interaction: discord.Interaction):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        if not _admin(interaction):
            return await reply(interaction, "Only server administrators can configure the linked-player role.")
        _mutate(interaction.guild_id, lambda g: g.pop("linked_player_role_id", None))
        await reply(interaction, "The automatic linked-player role has been disabled. Members keep any role they already received.")

    @bot.tree.command(name="link-role-list", description="Show the role automatically assigned to linked DayZ players")
    async def link_role_list(interaction: discord.Interaction):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        if not _admin(interaction):
            return await reply(interaction, "Only server administrators can view the linked-player role setting.")
        role_id = guild_data(interaction.guild_id).get("linked_player_role_id")
        role = interaction.guild.get_role(int(role_id)) if role_id else None
        await reply(interaction, f"Automatic linked-player role: {role.mention}" if role else "No automatic linked-player role is configured.")

    @bot.tree.command(name="linked-accounts", description="Show the Main and Alt Xbox accounts linked to a Discord member")
    @app_commands.describe(member="Staff only: view another Discord member's linked accounts")
    async def linked_accounts_command(interaction: discord.Interaction, member: discord.Member = None):
        if interaction.guild is None:
            return await reply(interaction, "Use this command in your DayZ Discord server.")
        target = member or interaction.user
        if target.id != interaction.user.id and not interaction.user.guild_permissions.manage_guild:
            return await reply(interaction, "Only server managers can view another member's linked accounts.")
        accounts = linked_player_accounts(interaction.guild_id, target.id)
        if not accounts:
            return await reply(interaction, f"{target.mention} has no linked Xbox accounts yet.")
        lines = [f"**Main:** {discord.utils.escape_markdown(accounts[0]['gamertag'])}"]
        lines.extend(f"**Alt #{i}:** {discord.utils.escape_markdown(item['gamertag'])}" for i, item in enumerate(accounts[1:], 1))
        await reply(interaction, f"🎮 **Linked Xbox accounts for {target.display_name}**\n" + "\n".join(lines))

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

    zone_ignore = app_commands.Group(name="ignore", description="Manage a radar's ignore list")

    async def _radar_ignore_record(interaction, name, member=None):
        record = _zone(guild_data(interaction.guild_id), name)
        if not record or record.get("type") != "radar":
            await reply(interaction, "Radar not found.")
            return None
        if not _can_manage_radar_ignore(interaction, record, member):
            await reply(interaction, "Only admins, assigned solo/duo players, the faction leader/co-leader, or an appointed radar manager can use this ignore list.")
            return None
        return record

    def _clean_radar_gamertag(value):
        tag = str(value or "").strip()
        if not tag or len(tag) > 64 or any(ch.isspace() or ord(ch) < 32 for ch in tag):
            return None
        return tag

    def _radar_ignore_display(record):
        values = [str(value).strip() for value in record.get("ignore", []) if str(value).strip()]
        return [f"<@{value}>" if value.isdigit() else value for value in values]

    @zone_ignore.command(name="add", description="Add an Xbox gamertag to a radar's ignore list")
    async def zone_ignore_add_nested(interaction: discord.Interaction, name: str, gamertag: str):
        if await _radar_ignore_record(interaction, name) is None:
            return
        tag = _clean_radar_gamertag(gamertag)
        if tag is None:
            return await reply(interaction, "Enter one Xbox gamertag (1–64 characters, no spaces).")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            ignored = [str(value).strip() for value in z.setdefault("ignore", []) if str(value).strip()]
            if not any(value.casefold() == tag.casefold() for value in ignored):
                ignored.append(tag)
            z["ignore"] = ignored
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Added Xbox gamertag **{discord.utils.escape_markdown(tag)}** to **{name}**'s radar ignore list.")

    @zone_ignore.command(name="remove", description="Remove an Xbox gamertag from a radar's ignore list")
    async def zone_ignore_remove_nested(interaction: discord.Interaction, name: str, gamertag: str):
        if await _radar_ignore_record(interaction, name) is None:
            return
        tag = _clean_radar_gamertag(gamertag)
        if tag is None:
            return await reply(interaction, "Enter one Xbox gamertag (1–64 characters, no spaces).")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            z["ignore"] = [str(value) for value in z.get("ignore", []) if str(value).strip().casefold() != tag.casefold()]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Removed Xbox gamertag **{discord.utils.escape_markdown(tag)}** from **{name}**'s radar ignore list.")

    @zone_ignore.command(name="list", description="View a radar's ignore list")
    async def zone_ignore_list_nested(interaction: discord.Interaction, name: str):
        z = await _radar_ignore_record(interaction, name)
        if z is None:
            return
        members = _radar_ignore_display(z)
        await reply(interaction, f"**{z['name']} radar ignore list**\\n" + ("\\n".join(members) if members else "No ignored gamertags."))

    zone.add_command(zone_ignore)

    @zone.command(name="ignore-add", description="Add an Xbox gamertag to a radar's ignore list")
    async def zone_ignore_add(interaction: discord.Interaction, name: str, gamertag: str):
        if await _radar_ignore_record(interaction, name) is None:
            return
        tag = _clean_radar_gamertag(gamertag)
        if tag is None:
            return await reply(interaction, "Enter one Xbox gamertag (1–64 characters, no spaces).")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            ignored = [str(value).strip() for value in z.setdefault("ignore", []) if str(value).strip()]
            if not any(value.casefold() == tag.casefold() for value in ignored):
                ignored.append(tag)
            z["ignore"] = ignored
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Added Xbox gamertag **{discord.utils.escape_markdown(tag)}** to **{name}**'s radar ignore list.")

    @zone.command(name="ignore-remove", description="Remove an Xbox gamertag from a radar's ignore list")
    async def zone_ignore_remove(interaction: discord.Interaction, name: str, gamertag: str):
        if await _radar_ignore_record(interaction, name) is None:
            return
        tag = _clean_radar_gamertag(gamertag)
        if tag is None:
            return await reply(interaction, "Enter one Xbox gamertag (1–64 characters, no spaces).")
        def apply(g):
            z = _zone(g, name)
            if not z or z.get("type") != "radar": return False
            z["ignore"] = [str(value) for value in z.get("ignore", []) if str(value).strip().casefold() != tag.casefold()]
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Removed Xbox gamertag **{discord.utils.escape_markdown(tag)}** from **{name}**'s radar ignore list.")

    @zone.command(name="ignore-list", description="View a radar's ignore list")
    async def zone_ignore_list(interaction: discord.Interaction, name: str):
        z = await _radar_ignore_record(interaction, name)
        if z is None:
            return
        members = _radar_ignore_display(z)
        await reply(interaction, f"**{z['name']} radar ignore list**\\n" + ("\\n".join(members) if members else "No ignored gamertags."))

    # Simple radar setup: one radar, one channel, one audience.
    @radar.command(name="create", description="Create a private faction, admin, or public radar")
    @app_commands.choices(audience=[
        app_commands.Choice(name="Faction only", value="faction"),
        app_commands.Choice(name="Admins only", value="admin"),
        app_commands.Choice(name="Everyone", value="public"),
        app_commands.Choice(name="Solo / Duo players", value="players"),
    ])
    @app_commands.describe(
        name="A unique radar name",
        x="DayZ map X coordinate",
        z="DayZ map Z coordinate",
        radius="Detection radius in metres",
        channel="Dedicated Discord channel for this radar",
        audience="Who can view this radar channel",
        faction_role="Required for faction-only radars",
        player_one="First player for a solo/duo radar",
        player_two="Optional second player for a duo radar",
    )
    async def radar_create(
        interaction: discord.Interaction,
        name: str,
        x: float,
        z: float,
        radius: app_commands.Range[int, 25, 10000],
        channel: discord.TextChannel,
        audience: app_commands.Choice[str],
        faction_role: discord.Role = None,
        player_one: discord.Member = None,
        player_two: discord.Member = None,
    ):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can create radars.")
        key = name.strip().casefold()
        if not key or len(key) > 40 or not (0 <= x <= 20000 and 0 <= z <= 20000):
            return await reply(interaction, "Enter a name up to 40 characters and valid DayZ X/Z coordinates.")
        if audience.value == "faction" and faction_role is None:
            return await reply(interaction, "Choose the faction's Discord role for a faction-only radar.")
        if audience.value == "players" and player_one is None:
            return await reply(interaction, "Choose at least one player for a solo/duo radar.")
        player_ids = list(dict.fromkeys(str(m.id) for m in (player_one, player_two) if m is not None))
        if _zone(guild_data(interaction.guild_id), name):
            return await reply(interaction, "That name is already in use. Choose another radar name.")

        try:
            # This must be a dedicated radar channel: remove old explicit grants
            # so a different faction cannot retain access from an earlier setup.
            for target in list(channel.overwrites):
                if target == interaction.guild.default_role or target == interaction.guild.me:
                    continue
                if audience.value == "public":
                    # Public radar channels must not retain stale explicit denies.
                    await channel.set_permissions(target, overwrite=None)
                elif target != faction_role and not (
                    audience.value == "players" and isinstance(target, discord.Member)
                    and str(target.id) in player_ids
                ):
                    # Private channels must not retain stale grants from earlier setups.
                    await channel.set_permissions(
                        target, view_channel=False, read_message_history=False, send_messages=False
                    )
            await channel.set_permissions(
                interaction.guild.default_role,
                view_channel=(audience.value == "public"),
                read_message_history=(audience.value == "public"),
                send_messages=False,
            )
            if faction_role:
                if audience.value == "faction":
                    await channel.set_permissions(
                        faction_role, view_channel=True, read_message_history=True, send_messages=False
                    )
                else:
                    await channel.set_permissions(faction_role, overwrite=None)
            if audience.value == "players":
                for selected in (player_one, player_two):
                    if selected is not None:
                        await channel.set_permissions(
                            selected, view_channel=True, read_message_history=True, send_messages=False
                        )
            if interaction.guild.me:
                await channel.set_permissions(
                    interaction.guild.me, view_channel=True, read_message_history=True, send_messages=True
                )
        except discord.Forbidden:
            return await reply(interaction, "I need Manage Channels permission to secure that radar channel.")
        except discord.HTTPException:
            return await reply(interaction, "Discord couldn't update that channel's permissions. No radar was created.")

        def apply(g):
            g.setdefault("zones", {})[key] = {
                "name": name.strip(),
                "type": "radar",
                "x": float(x), "y": 0.0, "z": float(z),
                "radius": int(radius),
                "channel_id": str(channel.id),
                "visibility": audience.value,
                "faction_role_id": str(faction_role.id) if audience.value == "faction" else None,
                "player_ids": player_ids if audience.value == "players" else [],
                "ignore": [],
                "ban_rules": {"build": False, "place": False, "logout": False, "entry": False},
                "baseline_initialized": False,
            }
            g.setdefault("zone_presence", {})
        _mutate(interaction.guild_id, apply)
        audience_text = faction_role.mention if audience.value == "faction" else (", ".join(m.mention for m in (player_one, player_two) if m is not None) if audience.value == "players" else audience.name)
        await reply(
            interaction,
            f"Created **{name}** in {channel.mention}. Audience: {audience_text}. "
            f"Radius: **{radius}m**. It detects all players, regardless of faction."
        )

    async def radar_ban_autocomplete(interaction: discord.Interaction, current: str):
        guild = guild_data(interaction.guild_id) if interaction.guild_id else {}
        query = current.casefold().strip()
        matches = [
            app_commands.Choice(name=str(zone.get("name", key))[:100], value=key)
            for key, zone in guild.get("zones", {}).items()
            if zone.get("type") == "radar" and zone.get("visibility") == "admin"
            and query in str(zone.get("name", key)).casefold()
        ]
        return matches[:25]
    @radar.command(name="ban", description="Toggle a ban rule for an admin-only radar")
    @app_commands.choices(event=[
        app_commands.Choice(name="Ban on build", value="build"),
        app_commands.Choice(name="Ban on place", value="place"),
        app_commands.Choice(name="Ban on logout", value="logout"),
        app_commands.Choice(name="Ban on entry", value="entry"),
        app_commands.Choice(name="Ban the killer on PvP kill inside radar", value="kill"),
    ])
    @app_commands.describe(name="Choose the admin-only radar to configure", event="Which event should trigger the ban rule", enabled="Turn this rule ON or OFF")
    @app_commands.autocomplete(name=radar_ban_autocomplete)
    async def radar_ban(interaction: discord.Interaction, name: str, event: app_commands.Choice[str], enabled: bool):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can change radar ban settings.")
        key = name.strip().casefold()
        def apply(g):
            zone_record = g.get("zones", {}).get(key)
            if not zone_record or zone_record.get("type") != "radar":
                return "not_found"
            if zone_record.get("visibility") != "admin":
                return "admin_only"
            rules = zone_record.setdefault("ban_rules", {})
            for rule in ("build", "place", "logout", "entry", "kill"):
                rules.setdefault(rule, False)
            rules[event.value] = bool(enabled)
            return dict(rules)
        result = _mutate(interaction.guild_id, apply)
        if result == "not_found":
            return await reply(interaction, "Admin radar not found.")
        if result == "admin_only":
            return await reply(interaction, "Ban rules can only be configured on an Admins-only radar.")
        labels = (("build", "Build"), ("place", "Place"), ("logout", "Logout"), ("entry", "Entry"), ("kill", "Kill"))
        states = " | ".join(label + ": " + ("ON" if result.get(rule) else "OFF") for rule, label in labels)
        status = "ON" if enabled else "OFF"
        await reply(interaction, "Saved " + event.name + " as " + status + " for " + name + ".\n" + states + "\nSafety: this stores the rule only. It does not submit an Xbox ban to Nitrado; automatic enforcement remains disabled until the console ban-list API and player identity are verified.")
    @radar.command(name="list", description="List all configured radars")
    async def radar_list(interaction: discord.Interaction):
        records = [
            zone for zone in guild_data(interaction.guild_id).get("zones", {}).values()
            if zone.get("type") == "radar"
        ]
        if not records:
            return await reply(interaction, "No radars are configured. Use /radar create to add one.")
        lines = []
        for zone in records:
            audience = (
                f"Faction role <@&{zone.get('faction_role_id')}>"
                if zone.get("visibility") == "faction" and zone.get("faction_role_id")
                else (", ".join(f"<@{uid}>" for uid in zone.get("player_ids", [])) if zone.get("visibility") == "players"
                      else {"admin": "Admins", "public": "Everyone"}.get(zone.get("visibility"), "Admins"))
            )
            lines.append(
                f"**{zone.get('name', 'Unnamed')}** · {audience} · {zone.get('radius', 0)}m · "
                f"<#{zone.get('channel_id')}> · X {zone.get('x', 0):.0f}, Z {zone.get('z', 0):.0f}"
            )
        await reply(interaction, "\n".join(lines))

    async def radar_delete_autocomplete(interaction: discord.Interaction, current: str):
        guild = guild_data(interaction.guild_id) if interaction.guild_id else {}
        query = current.casefold().strip()
        matches = [
            app_commands.Choice(name=str(zone.get("name", key))[:100], value=key)
            for key, zone in guild.get("zones", {}).items()
            if isinstance(zone, dict) and zone.get("type") == "radar"
            and query in str(zone.get("name", key)).casefold()
        ]
        return matches[:25]

    @radar.command(name="delete", description="Choose a radar from the list and delete it")
    @app_commands.autocomplete(name=radar_delete_autocomplete)
    async def radar_delete(interaction: discord.Interaction, name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can delete radars.")
        key = name.strip().casefold()
        selected_name = None
        def apply(g):
            nonlocal selected_name
            record = g.get("zones", {}).get(key)
            if not record or record.get("type") != "radar":
                return False
            selected_name = record.get("name", key)
            del g["zones"][key]
            prefix = key + ":"
            g["zone_presence"] = {
                state: value for state, value in g.get("zone_presence", {}).items()
                if not state.startswith(prefix)
            }
            return True
        if not _mutate(interaction.guild_id, apply):
            return await reply(interaction, "That radar was not found. Run /radar delete again and choose one from the suggestions.")
        await reply(interaction, f"Deleted radar **{selected_name or name}**.")

    async def radar_manager_autocomplete(interaction: discord.Interaction, current: str):
        guild = guild_data(interaction.guild_id) if interaction.guild_id else {}
        query = current.casefold().strip()
        return [app_commands.Choice(name=str(zone.get("name", key))[:100], value=key) for key, zone in guild.get("zones", {}).items() if isinstance(zone, dict) and zone.get("type") == "radar" and zone.get("visibility") == "faction" and query in str(zone.get("name", key)).casefold()][:25]

    @radar.command(name="assign-manager", description="Appoint a faction member to manage a faction radar ignore list")
    @app_commands.autocomplete(name=radar_manager_autocomplete)
    async def radar_assign_manager(interaction: discord.Interaction, name: str, member: discord.Member):
        key = name.strip().casefold()
        zone_record = _zone(guild_data(interaction.guild_id), key)
        if not zone_record or zone_record.get("type") != "radar" or zone_record.get("visibility") != "faction": return await reply(interaction, "Choose an existing faction-only radar.")
        faction_key, faction = _faction_for(guild_data(interaction.guild_id), interaction.user.id)
        if not _admin(interaction) and (not faction or str(zone_record.get("faction_role_id") or "") != str(faction.get("role_id") or "") or str(interaction.user.id) not in {str(faction.get("leader_id")), str(faction.get("co_leader_id") or "")}): return await reply(interaction, "Only admins or that faction leader/co-leader can appoint radar managers.")
        if not _admin(interaction):
            target_key, _target_faction = _faction_for(guild_data(interaction.guild_id), member.id)
            if target_key != faction_key: return await reply(interaction, "The appointed radar manager must belong to your faction.")
        def apply(g):
            z = g.get("zones", {}).get(key)
            if not z or z.get("type") != "radar": return False
            managers = [str(value) for value in z.setdefault("manager_ids", [])]
            if str(member.id) not in managers: managers.append(str(member.id))
            z["manager_ids"] = managers
            return True
        if not _mutate(interaction.guild_id, apply): return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Appointed {member.mention} as a manager for {zone_record.get('name', name)}. They can manage its ignore list.")

    @radar.command(name="remove-manager", description="Remove faction radar management access")
    @app_commands.autocomplete(name=radar_manager_autocomplete)
    async def radar_remove_manager(interaction: discord.Interaction, name: str, member: discord.Member):
        key = name.strip().casefold()
        zone_record = _zone(guild_data(interaction.guild_id), key)
        if not zone_record or zone_record.get("type") != "radar" or zone_record.get("visibility") != "faction": return await reply(interaction, "Choose an existing faction-only radar.")
        _faction_key, faction = _faction_for(guild_data(interaction.guild_id), interaction.user.id)
        if not _admin(interaction) and (not faction or str(zone_record.get("faction_role_id") or "") != str(faction.get("role_id") or "") or str(interaction.user.id) not in {str(faction.get("leader_id")), str(faction.get("co_leader_id") or "")}): return await reply(interaction, "Only admins or that faction leader/co-leader can remove radar managers.")
        def apply(g):
            z = g.get("zones", {}).get(key)
            if not z or z.get("type") != "radar": return False
            z["manager_ids"] = [str(value) for value in z.get("manager_ids", []) if str(value) != str(member.id)]
            return True
        if not _mutate(interaction.guild_id, apply): return await reply(interaction, "Radar not found.")
        await reply(interaction, f"Removed {member.mention} from radar managers for {zone_record.get('name', name)}.")
    @radar.command(name="clear", description="Remove every radar and reset radar tracking")
    async def radar_clear(interaction: discord.Interaction):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can clear radars.")
        def apply(g):
            g["zones"] = {
                key: value for key, value in g.get("zones", {}).items()
                if value.get("type") != "radar"
            }
            g["zone_presence"] = {}
            g.pop("zone_baseline_initialized", None)
            g["radar_roles"] = []
            g.pop("radar_channel_id", None)
            return True
        _mutate(interaction.guild_id, apply)
        await reply(interaction, "All radar configurations and radar tracking data have been cleared. Factions and other DayZ settings were kept.")

    # Factions.
    @faction.command(name="flags", description="List all available DayZ faction flag names")
    async def faction_flags(interaction: discord.Interaction):
        lines = [classname for classname, _maps in FLAG_OPTIONS]
        await reply(interaction, "DayZ faction flags (use the exact classname in /faction create):\n" + "\n".join(lines))

    def faction_flag_usage(guild):
        used = {}
        for key, record in (guild.get("factions", {}) or {}).items():
            if isinstance(record, dict) and str(record.get("flag") or "").strip():
                used[str(record["flag"]).strip()] = str(record.get("name") or key)
        available = [classname for classname, _maps in FLAG_OPTIONS if classname not in used]
        taken = [(classname, used[classname]) for classname, _maps in FLAG_OPTIONS if classname in used]
        return available, taken

    @faction.command(name="available-flags", description="Show available and taken faction flags")
    async def faction_available_flags(interaction: discord.Interaction):
        available, taken = faction_flag_usage(guild_data(interaction.guild_id))
        available_text = "\n".join("☑️ " + classname for classname in available) or "No flags currently available."
        taken_text = "\n".join("🔒 " + classname + " — " + name for classname, name in taken) or "No flags are currently taken."
        embed = discord.Embed(title="DayZ faction flag register", description="Live register: flags are reserved by active factions. Removing a faction or changing its flag automatically releases the old flag.", colour=discord.Colour.gold())
        embed.add_field(name="Available (ticked): " + str(len(available)), value=available_text[:1024], inline=True)
        embed.add_field(name="Taken: " + str(len(taken)), value=taken_text[:1024], inline=True)
        embed.set_footer(text="Pirate Man Codes • Hellbound DayZ")
        await interaction.response.send_message(embed=embed, ephemeral=True)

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
    async def faction_create(interaction: discord.Interaction, name: str, flag: str, colour_code: str = "#5865F2", role: discord.Role = None, motto: str = "", leader: discord.Member = None):
        if not interaction.guild:
            return await reply(interaction, "Use this command in a server.")
        key = name.strip().casefold()
        if not key or len(key) > 50:
            return await reply(interaction, "Faction names must be 1–50 characters.")
        hex_colour = colour_code.strip().removeprefix("#")
        if len(hex_colour) != 6 or any(char not in "0123456789abcdefABCDEF" for char in hex_colour):
            return await reply(interaction, "Enter a valid hex colour code, such as #FF5733.")
        faction_colour = discord.Colour(int(hex_colour, 16))
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can create factions and assign their leaders.")
        if leader is None:
            return await reply(interaction, "Select a leader for the new faction.")
        if flag not in {classname for classname, _maps in FLAG_OPTIONS}:
            return await reply(interaction, "Choose a valid DayZ flag from the autocomplete list.")
        taken_by = next((faction_name for used_flag, faction_name in faction_flag_usage(guild_data(interaction.guild_id))[1] if used_flag == flag), None)
        if taken_by:
            return await reply(interaction, "That flag is already reserved by " + taken_by + ". Run /faction available-flags.")
        faction_leader = leader
        if _faction_for(guild_data(interaction.guild_id), faction_leader.id)[0]:
            return await reply(interaction, "The selected leader already belongs to a faction.")
        if key in guild_data(interaction.guild_id).get("factions", {}):
            return await reply(interaction, "That faction name already exists.")

        managed_role = role is None
        if role is None:
            try:
                role = await interaction.guild.create_role(name=f"Faction · {name[:80]}", colour=faction_colour, reason="Automatic role for a new DayZ faction")
            except discord.Forbidden:
                return await reply(interaction, "I need Manage Roles permission to create the faction role.")
        else:
            try:
                await role.edit(colour=faction_colour, reason=f"Set faction role colour for {name.strip()}")
            except discord.Forbidden:
                return await reply(interaction, "I need Manage Roles permission to set the selected faction role colour.")
            except discord.HTTPException:
                return await reply(interaction, "I couldn't update the selected faction role colour.")
        slug = "".join(char.lower() if char.isalnum() else "-" for char in name.strip()).strip("-")
        while "--" in slug:
            slug = slug.replace("--", "-")
        channel_name = f"{slug[:88] or 'faction'}-radar"
        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True),
        }
        if interaction.guild.me:
            overwrites[interaction.guild.me] = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, manage_channels=True)
        try:
            radar_channel = await interaction.guild.create_text_channel(
                channel_name, overwrites=overwrites,
                topic=f"Private radar channel for {name.strip()}",
                reason=f"Automatic radar channel for DayZ faction {name.strip()}",
            )
        except (discord.Forbidden, discord.HTTPException):
            if managed_role:
                try: await role.delete(reason="Faction channel creation failed")
                except discord.HTTPException: pass
            return await reply(interaction, "I couldn't create the faction radar channel. Check my Manage Channels permission.")

        def apply(g):
            if _faction_for(g, faction_leader.id)[0]:
                return "The selected leader already belongs to a faction."
            if key in g.setdefault("factions", {}):
                return "That faction name already exists."
            if any(isinstance(record, dict) and str(record.get("flag") or "") == flag for record in g["factions"].values()):
                return "That flag has just been taken. Run /faction available-flags and choose another."
            g["factions"][key] = {
                "name": name.strip(), "leader_id": str(faction_leader.id), "co_leader_id": None,
                "members": [], "flag": flag, "role_id": str(role.id), "role_managed": managed_role,
                "radar_channel_id": str(radar_channel.id), "motto": motto[:120], "balance": 0,
                "permissions": {}, "wins": [],
            }
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            try: await radar_channel.delete(reason="Faction creation did not complete")
            except discord.HTTPException: pass
            if managed_role:
                try: await role.delete(reason="Faction creation did not complete")
                except discord.HTTPException: pass
            return await reply(interaction, error)
        try:
            await faction_leader.add_roles(role, reason="Assigned as DayZ faction leader")
        except discord.HTTPException:
            pass
        # Post a command guide in the new faction's private radar channel.
        welcome = discord.Embed(
            title=f"🏴 Welcome to {name.strip()}",
            description=(
                f"{faction_leader.mention}, your faction channel is ready. "
                "Use the commands below to manage your faction and its radar."
            ),
            colour=faction_colour,
        )
        welcome.add_field(
            name="👑 Faction leader commands",
            value=(
                "`/faction info` — View your faction details, roster and bank balance.\n"
                "`/faction leaders` — Check the faction leader and co-leader.\n"
                "`/faction stats` — View faction statistics and event results.\n"
                "`/faction add-member` — Invite/add a Discord member to your faction.\n"
                "`/faction remove-member` — Remove a member from your faction.\n"
                "`/faction promote` — Appoint a member as co-leader.\n"
                "`/faction permission` — Grant or revoke a member permission.\n"
                "`/faction share-permissions` — Share leader permissions with faction members.\n"
                "`/faction bank` — Deposit or withdraw faction coins.\n"
                "`/faction set-flag` — Change the faction flag."
            ),
            inline=False,
        )
        welcome.add_field(
            name="⚔️ Faction member commands",
            value=(
                "`/faction info` — View faction details and members.\n"
                "`/faction leaders` — See who leads the faction.\n"
                "`/faction stats` — Check faction performance.\n"
                "`/faction bank` — Use the bank when you have been granted bank permission.\n"
                "`/zone ignore-list` — View the faction radar ignore list.\n"
                "`/zone ignore-add` and `/zone ignore-remove` — Add or remove radar ignores when you have the required leadership or manager permission."
            ),
            inline=False,
        )
        welcome.add_field(
            name="🛡️ Server admin commands",
            value=(
                "`/faction admin-add-member` and `/faction admin-remove-member` — Add or remove members in any faction.\n"
                "`/faction set-leader` — Assign a new faction leader.\n"
                "`/faction rename` — Rename a faction.\n"
                "`/faction set-role` — Change the faction Discord role.\n"
                "`/faction remove` — Delete a faction."
            ),
            inline=False,
        )
        welcome.set_footer(text="Pirate Man Codes • Hellbound DayZ")
        try:
            await radar_channel.send(embed=welcome)
        except discord.HTTPException as error:
            print(f"Faction welcome guide failed for {name.strip()}: {error}")
        await reply(interaction, f"Created faction {flag} **{name}** ({role.mention}) and private radar channel {radar_channel.mention}. Leader: {faction_leader.mention}.")

    async def faction_leader_autocomplete(interaction: discord.Interaction, current: str):
        query = current.casefold().strip()
        factions = guild_data(interaction.guild_id).get("factions", {})
        return [app_commands.Choice(name=str(record.get("name") or key)[:100], value=str(key)[:100]) for key, record in factions.items() if query in str(record.get("name") or key).casefold() or query in str(key).casefold()][:25]

    @faction.command(name="admin-add-member", description="Admin: add a Discord member to an existing faction")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_add_member(interaction: discord.Interaction, faction_name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can add members to factions.")
        if not interaction.guild:
            return await reply(interaction, "Use this command in a server.")
        key = faction_name.strip().casefold()
        current = guild_data(interaction.guild_id)
        faction_record = current.get("factions", {}).get(key)
        if not faction_record:
            return await reply(interaction, "Faction not found.")
        other_key, other_faction = _faction_for(current, member.id)
        if other_key:
            if other_key == key:
                return await reply(interaction, f"{member.mention} is already in **{faction_record.get('name', faction_name)}**.")
            return await reply(interaction, f"{member.mention} already belongs to **{other_faction.get('name', other_key)}**. Remove them from that faction first.")
        role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None

        def apply(g):
            f = g.setdefault("factions", {}).get(key)
            if not f:
                return "Faction not found."
            leader_id = str(f.get("leader_id") or "")
            co_leader_id = str(f.get("co_leader_id") or "")
            member_id = str(member.id)
            if member_id in {leader_id, co_leader_id} or member_id in [str(value) for value in f.get("members", [])]:
                return "That member is already part of this faction."
            other_key_now, _ = _faction_for(g, member.id)
            if other_key_now:
                return "That member already belongs to another faction."
            f.setdefault("members", []).append(member_id)
            return None

        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        role_note = ""
        if role:
            try:
                await member.add_roles(role, reason=f"Added to DayZ faction {faction_record.get('name', faction_name)} by {interaction.user}")
            except discord.Forbidden:
                role_note = " The faction record was updated, but I couldn't assign the Discord role; check my Manage Roles permission and role hierarchy."
            except discord.HTTPException:
                role_note = " The faction record was updated, but Discord wouldn't let me assign the faction role."
        await reply(interaction, f"Added {member.mention} to **{faction_record.get('name', faction_name)}**.{role_note}")

    @faction.command(name="ignore-add", description="Admin: exclude a faction member from faction tracking and rules")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_ignore_add(interaction: discord.Interaction, faction_name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage faction ignores.")
        key = faction_name.strip().casefold()
        def apply(g):
            f = g.setdefault("factions", {}).get(key)
            if not f:
                return "Faction not found."
            member_id = str(member.id)
            roster = {str(f.get("leader_id") or ""), str(f.get("co_leader_id") or "")}
            roster.update(str(value) for value in f.get("members", []))
            if member_id not in roster:
                return "That Discord member is not in the selected faction."
            ignored = f.setdefault("ignored_members", [])
            if member_id not in [str(value) for value in ignored]:
                ignored.append(member_id)
            return None
        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        await reply(interaction, f"Added {member.mention} to **{faction_name}**'s faction ignore list. They are excluded from faction stats and radar tracking/rules until removed.")

    @faction.command(name="ignore-remove", description="Admin: restore a faction member to faction tracking and rules")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_ignore_remove(interaction: discord.Interaction, faction_name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can manage faction ignores.")
        key = faction_name.strip().casefold()
        def apply(g):
            f = g.setdefault("factions", {}).get(key)
            if not f:
                return "Faction not found."
            ignored = f.setdefault("ignored_members", [])
            before = len(ignored)
            f["ignored_members"] = [str(value) for value in ignored if str(value) != str(member.id)]
            return None if len(f["ignored_members"]) != before else "That member was not on this faction's ignore list."
        error = _mutate(interaction.guild_id, apply)
        await reply(interaction, error or f"Restored {member.mention} to **{faction_name}**'s faction tracking and rules.")

    @faction.command(name="ignore-list", description="Admin: view a faction's ignored members")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_ignore_list(interaction: discord.Interaction, faction_name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can view faction ignore lists.")
        key = faction_name.strip().casefold()
        g = guild_data(interaction.guild_id)
        f = g.get("factions", {}).get(key)
        if not f:
            return await reply(interaction, "Faction not found.")
        ids = [str(value) for value in f.get("ignored_members", [])]
        lines = [f"<@{uid}>" for uid in ids]
        await reply(interaction, f"**{f.get('name', faction_name)} faction ignore list**\n" + ("\n".join(lines) if lines else "No ignored members."))

    @faction.command(name="set-leader", description="Admin: assign a new leader to an existing faction")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_set_leader(interaction: discord.Interaction, faction_name: str, member: discord.Member):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can reassign a faction leader.")
        key = faction_name.strip().casefold()
        current = guild_data(interaction.guild_id)
        faction_record = current.get("factions", {}).get(key)
        if not faction_record:
            return await reply(interaction, "Faction not found.")
        other_key, _ = _faction_for(current, member.id)
        if other_key and other_key != key:
            return await reply(interaction, "That member already belongs to another faction.")
        old_leader_id = str(faction_record.get("leader_id", ""))
        role = interaction.guild.get_role(int(faction_record.get("role_id", 0))) if faction_record.get("role_id") else None

        def apply(g):
            f = g.setdefault("factions", {}).get(key)
            if not f:
                return "Faction not found."
            old_leader = str(f.get("leader_id", ""))
            new_id = str(member.id)
            if new_id != old_leader:
                members = f.setdefault("members", [])
                if new_id in members:
                    members.remove(new_id)
                if old_leader and old_leader not in members:
                    members.append(old_leader)
                f["leader_id"] = new_id
                f.setdefault("permissions", {}).pop(new_id, None)
                if str(f.get("co_leader_id") or "") == new_id:
                    f["co_leader_id"] = None
            return None

        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        if role:
            old_member = interaction.guild.get_member(int(old_leader_id)) if old_leader_id.isdigit() else None
            if old_member:
                try: await old_member.remove_roles(role, reason="Faction leader reassigned")
                except discord.HTTPException: pass
            try: await member.add_roles(role, reason="Assigned as DayZ faction leader")
            except discord.HTTPException: pass
        await reply(interaction, f"Assigned {member.mention} as leader of **{faction_record.get('name', faction_name)}**.")

    @faction.command(name="rename", description="Admin: rename a faction")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete)
    async def faction_rename(interaction: discord.Interaction, faction_name: str, new_name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can rename factions.")
        clean_name = new_name.strip()
        if not clean_name or len(clean_name) > 50:
            return await reply(interaction, "Faction names must be 1–50 characters.")
        old_key = faction_name.strip().casefold()
        new_key = clean_name.casefold()
        current = guild_data(interaction.guild_id)
        record = current.get("factions", {}).get(old_key)
        if not record:
            return await reply(interaction, "Faction not found.")
        if new_key != old_key and new_key in current.get("factions", {}):
            return await reply(interaction, "A faction with that name already exists.")

        def apply(g):
            factions = g.setdefault("factions", {})
            faction_record = factions.get(old_key)
            if not faction_record:
                return "Faction not found."
            if new_key != old_key and new_key in factions:
                return "A faction with that name already exists."
            faction_record["name"] = clean_name
            if new_key != old_key:
                factions[new_key] = faction_record
                del factions[old_key]
            return None

        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)

        role = interaction.guild.get_role(int(record.get("role_id", 0))) if record.get("role_id") else None
        if role:
            try:
                await role.edit(name=f"Faction · {clean_name}"[:100], reason=f"Faction renamed by {interaction.user}")
            except discord.HTTPException:
                pass
        channel = interaction.guild.get_channel(int(record.get("radar_channel_id", 0))) if record.get("radar_channel_id") else None
        if isinstance(channel, discord.TextChannel):
            slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in clean_name).strip("-")
            while "--" in slug:
                slug = slug.replace("--", "-")
            try:
                await channel.edit(name=f"{slug[:88] or 'faction'}-radar", topic=f"Private radar channel for {clean_name}", reason=f"Faction renamed by {interaction.user}")
            except discord.HTTPException:
                pass
        await reply(interaction, f"Renamed faction **{record.get('name', faction_name)}** to **{clean_name}**. Its faction data has been updated.")

    @faction.command(name="set-flag", description="Change the flag used by a faction")
    @app_commands.autocomplete(faction_name=faction_leader_autocomplete, flag=faction_flag_autocomplete)
    async def faction_set_flag(interaction: discord.Interaction, faction_name: str, flag: str):
        current = guild_data(interaction.guild_id)
        key = faction_name.strip().casefold()
        faction_record = current.get("factions", {}).get(key)
        if not faction_record:
            return await reply(interaction, "Faction not found.")
        is_admin = _admin(interaction)
        if not is_admin:
            own_key, own_faction = _faction_for(current, interaction.user.id)
            is_faction_lead = own_key == key and (
                str(own_faction.get("leader_id") or "") == str(interaction.user.id)
                or str(own_faction.get("co_leader_id") or "") == str(interaction.user.id)
            )
            if not is_faction_lead:
                return await reply(interaction, "Only an admin or that faction's leader/co-leader can change its flag.")
        valid_flags = {classname for classname, _maps in FLAG_OPTIONS}
        if flag not in valid_flags:
            return await reply(interaction, "Choose a flag from /faction available-flags.")
        owner = next((str(other.get("name") or other_key) for other_key, other in current.get("factions", {}).items() if other_key != key and isinstance(other, dict) and str(other.get("flag") or "") == flag), None)
        if owner:
            return await reply(interaction, "That flag is already reserved by " + owner + ". Choose an available flag.")

        def apply(g):
            record = g.setdefault("factions", {}).get(key)
            if not record:
                return "Faction not found."
            if any(other_key != key and isinstance(other, dict) and str(other.get("flag") or "") == flag for other_key, other in g["factions"].items()):
                return "That flag has just been taken. Choose an available flag."
            record["flag"] = flag
            return None

        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)
        await reply(interaction, f"Changed **{faction_record.get('name', faction_name)}**'s faction flag to **{flag}**. The faction profile will now show the new flag.")

    async def faction_remove_autocomplete(interaction: discord.Interaction, current: str):
        query = current.casefold().strip()
        factions = guild_data(interaction.guild_id).get("factions", {})
        matches = []
        for key, record in factions.items():
            faction_name = str(record.get("name") or key)
            if query in faction_name.casefold() or query in str(key).casefold():
                matches.append(app_commands.Choice(name=faction_name[:100], value=str(key)[:100]))
        return matches[:25]

    @faction.command(name="remove", description="Admin: remove a faction, its radar channel and its managed role")
    @app_commands.autocomplete(name=faction_remove_autocomplete)
    async def faction_remove(interaction: discord.Interaction, name: str):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can remove factions.")
        faction_record = guild_data(interaction.guild_id).get("factions", {}).get(name.casefold())
        if not faction_record:
            return await reply(interaction, "Faction not found.")
        role_id = faction_record.get("role_id")
        channel_id = faction_record.get("radar_channel_id")
        def remove_record(g):
            return g.setdefault("factions", {}).pop(name.casefold(), None)
        _mutate(interaction.guild_id, remove_record)
        role = interaction.guild.get_role(int(role_id)) if role_id else None
        if role:
            for member in list(role.members):
                try:
                    await member.remove_roles(role, reason=f"DayZ faction {name} removed")
                except discord.HTTPException:
                    pass
            if faction_record.get("role_managed"):
                try:
                    await role.delete(reason=f"DayZ faction {name} removed")
                except discord.HTTPException:
                    pass
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if channel:
            try:
                await channel.delete(reason=f"DayZ faction {name} removed")
            except discord.HTTPException:
                pass
        await reply(interaction, f"Removed faction **{faction_record.get('name', name)}** and its radar channel. Its saved faction membership and permissions were cleared; player stats and links were kept.")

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

    @faction.command(name="admin-remove-member", description="Admin: remove a member from any faction")
    @app_commands.describe(faction_name="Faction to remove the member from", member="Member to remove", reason="Reason for the administrative removal")
    @app_commands.autocomplete(faction_name=faction_remove_autocomplete)
    async def faction_admin_remove_member(
        interaction: discord.Interaction,
        faction_name: str,
        member: discord.Member,
        reason: str = "Administrative faction removal",
    ):
        if not _admin(interaction):
            return await reply(interaction, "Only Discord admins can use this backup faction-removal command.")

        key = faction_name.strip().casefold()
        current = guild_data(interaction.guild_id)
        faction_record = current.get("factions", {}).get(key)
        if not faction_record:
            return await reply(interaction, "Faction not found.")

        target_id = str(member.id)
        leader_id = str(faction_record.get("leader_id", ""))
        if target_id == leader_id:
            return await reply(interaction, "The faction leader cannot be removed with this command. Use /faction set-leader first, then remove them.")

        is_member = target_id in [str(value) for value in faction_record.get("members", [])]
        is_co_leader = target_id == str(faction_record.get("co_leader_id") or "")
        if not is_member and not is_co_leader:
            return await reply(interaction, f"{member.mention} is not a member of **{faction_record.get('name', faction_name)}**.")

        role_id = str(faction_record.get("role_id") or "")
        faction_display = str(faction_record.get("name") or faction_name)
        clean_reason = (reason or "Administrative faction removal").strip()[:300]

        def apply(g):
            faction = g.setdefault("factions", {}).get(key)
            if not faction:
                return "Faction not found."
            if str(faction.get("leader_id", "")) == target_id:
                return "The faction leader cannot be removed with this command. Assign a new leader first."
            members = [str(value) for value in faction.get("members", [])]
            co_leader = str(faction.get("co_leader_id") or "")
            if target_id not in members and target_id != co_leader:
                return "That member is no longer in this faction."
            faction["members"] = [value for value in members if value != target_id]
            if co_leader == target_id:
                faction["co_leader_id"] = None
            faction.get("permissions", {}).pop(target_id, None)
            return None

        error = _mutate(interaction.guild_id, apply)
        if error:
            return await reply(interaction, error)

        role_update_failed = False
        role = interaction.guild.get_role(int(role_id)) if role_id.isdigit() else None
        if role and role in member.roles:
            try:
                await member.remove_roles(role, reason=f"Admin faction removal by {interaction.user} — {clean_reason}")
            except discord.HTTPException:
                role_update_failed = True

        status = (
            f"Removed {member.mention} from **{faction_display}**. Their faction membership and permissions have been cleared."
        )
        if role_update_failed:
            status += f" I couldn't remove the Discord role {role.mention}; please remove it manually."
        elif role:
            status += f" The {role.mention} role was also removed."
        status += f"\n**Admin:** {interaction.user.mention}\n**Reason:** {clean_reason}"
        await reply(interaction, status)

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

    @faction.command(name="leaders", description="View every faction and its leaders")
    async def faction_leaders(interaction: discord.Interaction):
        factions = guild_data(interaction.guild_id).get("factions", {})
        if not factions:
            return await reply(interaction, "No factions have been created.")
        lines = []
        for key, f in sorted(factions.items(), key=lambda item: str(item[1].get("name") or item[0]).casefold()):
            name = discord.utils.escape_markdown(str(f.get("name") or key))
            leader_id = str(f.get("leader_id") or "")
            co_id = str(f.get("co_leader_id") or "")
            leader = f"<@{leader_id}>" if leader_id else "Not assigned"
            co_leader = f"<@{co_id}>" if co_id else "None"
            lines.append(f"**{name}**\nLeader: {leader}\nCo-leader: {co_leader}")
        chunks = []
        current_lines = []
        current_length = 0
        for line in lines:
            if current_lines and current_length + len(line) + 2 > 1800:
                chunks.append("\n\n".join(current_lines))
                current_lines = []
                current_length = 0
            current_lines.append(line)
            current_length += len(line) + 2
        if current_lines:
            chunks.append("\n\n".join(current_lines))
        await reply(interaction, "**Faction leaders**\n\n" + chunks[0])
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True)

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


    for group in (zone, faction, radar, reset, event, killcounter):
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
