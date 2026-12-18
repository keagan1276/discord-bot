import discord
from discord.ext import commands, tasks
from discord import app_commands
import json
import random
from datetime import datetime, timedelta, timezone
import asyncio
import time
import os
import shutil
from math import floor

# Set before importing DayZ modules so they share the same persistent directory.
os.environ.setdefault(
    "DAYZ_DATA_DIR",
    "/data/dayz" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "dayz_data"),
)
from dotenv import load_dotenv
load_dotenv()
import re
from flask import Flask, jsonify, request
from threading import Thread
from discord.ext import tasks
import secrets
import urllib.request
import urllib.error
import urllib.parse
import ftplib
import fnmatch
import hashlib
import io
import posixpath

import dayz_features
import dayz_rotator
import dayz_shop
from dayz_parser import parse_admin_log
from dayz_sources import fetch_dayz_logs
from dayz_features import register_dayz_commands, start_dayz_reset_loop, record_kill as dayz_record_kill, record_playtime as dayz_record_playtime, heatmap_data as dayz_heatmap_data, process_zone_positions as dayz_process_zone_positions, process_zone_player_event as dayz_process_zone_player_event, guild_data as dayz_guild_data

app = Flask(__name__)
print("BOT.PY IS RUNNING")
DASHBOARD_API_KEY = os.getenv("DASHBOARD_API_KEY", "")


def dashboard_authorized():
    supplied_key = request.headers.get("X-Dashboard-Key", "")
    return bool(DASHBOARD_API_KEY) and secrets.compare_digest(supplied_key, DASHBOARD_API_KEY)


@app.route("/")
def home():
    return "Bot is running!"


@app.route("/api/bot-status")
def bot_status():
    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    if not bot.is_ready():
        return jsonify({
            "online": False,
            "bot_name": "Starting...",
            "servers": 0,
            "members": 0,
            "latency_ms": 0
        })

    member_count = sum(guild.member_count or 0 for guild in bot.guilds)

    return jsonify({
        "online": True,
        "bot_name": str(bot.user),
        "bot_id": str(bot.user.id),
        "servers": len(bot.guilds),
        "members": member_count,
        "latency_ms": round(bot.latency * 1000)
    })


@app.route("/api/commands")
def bot_commands():
    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    prefix_commands = [
        {
            "name": command.qualified_name,
            "description": command.help or "No description",
            "type": "prefix"
        }
        for command in bot.walk_commands()
        if not command.hidden
    ]

    slash_commands = []
    for command in bot.tree.get_commands():
        slash_commands.append({
            "name": command.name,
            "description": getattr(command, "description", "No description") or "No description",
            "type": "slash"
        })

    return jsonify({
        "prefix_commands": prefix_commands,
        "slash_commands": slash_commands,
        "total": len(prefix_commands) + len(slash_commands)
    })
@app.route("/api/command-permissions/<int:guild_id>", methods=["GET", "POST"])
def api_command_permissions(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    guild = bot.get_guild(guild_id)
    if guild is None:
        return jsonify({"ok": False, "error": "Guild not found"}), 404
    root = load_json(COMMAND_PERMISSIONS_FILE, {"guilds": {}})
    if not isinstance(root, dict):
        root = {"guilds": {}}
    guilds = root.setdefault("guilds", {})
    guild_settings = guilds.setdefault(str(guild_id), {"commands": {}})
    if request.method == "GET":
        return jsonify({"ok": True, "commands": guild_settings.get("commands", {})})
    payload = request.get_json(silent=True) or {}
    incoming = payload.get("commands")
    if not isinstance(incoming, dict):
        return jsonify({"ok": False, "error": "commands must be an object"}), 400
    cleaned = {}
    for name, rule in incoming.items():
        key = str(name).strip().lower()
        if not key or len(key) > 100 or not isinstance(rule, dict):
            continue
        access = str(rule.get("access", "everyone")).lower()
        if access not in {"everyone", "staff", "roles"}:
            access = "everyone"
        role_ids = [str(v) for v in rule.get("role_ids", []) if str(v).isdigit()]
        channel_ids = [str(v) for v in rule.get("channel_ids", []) if str(v).isdigit()]
        cleaned[key] = {"enabled": bool(rule.get("enabled", True)), "access": access,
                        "role_ids": list(dict.fromkeys(role_ids)),
                        "channel_ids": list(dict.fromkeys(channel_ids))}
    guild_settings["commands"] = cleaned
    guilds[str(guild_id)] = guild_settings
    save_json(COMMAND_PERMISSIONS_FILE, root)
    return jsonify({"ok": True, "saved": len(cleaned)})


@app.route("/api/guilds")
def api_guilds():

    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    return jsonify([
        {
            "id": str(guild.id),
            "name": guild.name
        }
        for guild in bot.guilds
    ])


@app.route("/api/guild/<int:guild_id>/channels")
def api_channels(guild_id):

    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    guild = bot.get_guild(guild_id)

    if guild is None:
        return jsonify({"error": "Guild not found"}), 404

    channels = [
        {
            "id": str(channel.id),
            "name": channel.name,
            "type": str(channel.type)
        }
        for channel in guild.channels
    ]

    return jsonify(channels)


@app.route("/api/guild/<int:guild_id>/roles")
def api_roles(guild_id):

    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    guild = bot.get_guild(guild_id)

    if guild is None:
        return jsonify({"error": "Guild not found"}), 404

    roles = [
        {
            "id": str(role.id),
            "name": role.name
        }
        for role in guild.roles
        if not role.is_default()
    ]

    return jsonify(roles)

async def change_member_role(
    guild_id,
    member_id,
    role_id,
    action
):
    guild = bot.get_guild(
        int(guild_id)
    )

    if guild is None:
        raise ValueError(
            "Guild not found"
        )

    member = guild.get_member(
        int(member_id)
    )

    if member is None:
        try:
            member = await guild.fetch_member(
                int(member_id)
            )
        except discord.NotFound:
            raise ValueError(
                "Member not found"
            )

    role = guild.get_role(
        int(role_id)
    )

    if role is None:
        raise ValueError(
            "Role not found"
        )

    bot_member = guild.me

    if bot_member is None:
        raise ValueError(
            "Bot member not found"
        )

    if role.is_default():
        raise ValueError(
            "The @everyone role cannot be changed"
        )

    if role >= bot_member.top_role:
        raise ValueError(
            "Move the bot role above the selected role"
        )

    if action == "add":
        if role not in member.roles:
            await member.add_roles(
                role,
                reason="Role Manager dashboard"
            )

        message = (
            f"Added {role.name} to "
            f"{member.display_name}"
        )

    elif action == "remove":
        if role in member.roles:
            await member.remove_roles(
                role,
                reason="Role Manager dashboard"
            )

        message = (
            f"Removed {role.name} from "
            f"{member.display_name}"
        )

    else:
        raise ValueError(
            "Invalid role action"
        )

    return {
        "ok": True,
        "message": message,
        "member_id": str(member.id),
        "role_id": str(role.id),
        "action": action
    }
    
@app.route(
    "/api/guild/<int:guild_id>/members"
)

def api_members(guild_id):
    if not dashboard_authorized():
        return jsonify(
            {
                "error": "Unauthorized"
            }
        ), 401

    guild = bot.get_guild(
        guild_id
    )

    if guild is None:
        return jsonify(
            {
                "error": "Guild not found"
            }
        ), 404

    members = []

    for member in guild.members:
        members.append({
            "id": str(member.id),
            "name": member.display_name,
            "username": str(member),
            "avatar_url": str(
                member.display_avatar.url
            ),
            "bot": member.bot,
            "role_ids": [
                str(role.id)
                for role in member.roles
                if not role.is_default()
            ]
        })

    return jsonify(
        members
    )

@app.route("/api/guild/<int:guild_id>/categories")
def api_categories(guild_id):

    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    guild = bot.get_guild(guild_id)

    if guild is None:
        return jsonify({"error": "Guild not found"}), 404

    categories = [
        {
            "id": str(category.id),
            "name": category.name
        }
        for category in guild.categories
    ]

    return jsonify(categories)
@app.route(
    "/api/guild/<int:guild_id>/member-role",
    methods=["POST"]
)
def api_member_role(guild_id):
    if not dashboard_authorized():
        return jsonify(
            {
                "error": "Unauthorized"
            }
        ), 401

    if not bot.is_ready():
        return jsonify(
            {
                "error": "Bot is not ready"
            }
        ), 503

    payload = request.get_json(
        silent=True
    ) or {}

    member_id = payload.get(
        "member_id"
    )

    role_id = payload.get(
        "role_id"
    )

    action = str(
        payload.get(
            "action",
            ""
        )
    ).strip().lower()

    if not member_id or not role_id:
        return jsonify(
            {
                "error": "Member ID and role ID are required"
            }
        ), 400

    if action not in {
        "add",
        "remove"
    }:
        return jsonify(
            {
                "error": "Invalid action"
            }
        ), 400

    future = asyncio.run_coroutine_threadsafe(
        change_member_role(
            guild_id=guild_id,
            member_id=member_id,
            role_id=role_id,
            action=action
        ),
        bot.loop
    )

    try:
        result = future.result(
            timeout=15
        )

        return jsonify(
            result
        )

    except Exception as error:
        return jsonify(
            {
                "error": str(error)
            }
        ), 500



@app.route("/api/dashboard/roast-settings/<int:guild_id>", methods=["GET", "POST"])
def api_roast_settings(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    guild = bot.get_guild(guild_id)
    if guild is None:
        return jsonify({"ok": False, "error": "Guild not found"}), 404

    root = _read_config(ROAST_AI_FILE, {"guilds": {}})
    if not isinstance(root, dict):
        root = {"guilds": {}}
    guilds = root.setdefault("guilds", {})
    key = str(guild_id)

    if request.method == "GET":
        settings = guilds.get(key, {}) if isinstance(guilds.get(key), dict) else {}
        return jsonify({
            "ok": True,
            "settings": {
                "enabled": bool(settings.get("enabled", False)),
                "channel_id": str(settings.get("channel_id", "")),
                "tone": str(settings.get("tone", "savage")),
                "cooldown": int(settings.get("cooldown", 30) or 30),
                "chance": int(settings.get("chance", 25) or 25),
                "include_gif": bool(settings.get("include_gif", False)),
                "excluded_user_ids": list(settings.get("excluded_user_ids", [])),
            },
            "ai_configured": bool(GEMINI_API_KEY),
            "gif_configured": True,
        })

    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", False))
    if enabled and not GEMINI_API_KEY:
        return jsonify({"ok": False, "error": "Configure GEMINI_API_KEY on the bot service before enabling AI Roast Mode."}), 400
    channel_id = str(payload.get("channel_id", "*")).strip() or "*"
    if channel_id.lower() in {"all", "*"}:
        channel_id = "*"
    else:
        if not channel_id.isdigit():
            return jsonify({"ok": False, "error": "Choose All Channels or a valid text channel."}), 400
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            return jsonify({"ok": False, "error": "That channel does not belong to this server."}), 400

    tone = str(payload.get("tone", "savage")).lower()
    if tone not in {"light", "savage", "chaotic"}:
        tone = "savage"
    try:
        cooldown = max(10, min(600, int(payload.get("cooldown", 30))))
        chance = max(5, min(100, int(payload.get("chance", 25))))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Cooldown and reply chance must be numbers."}), 400

    excluded = payload.get("excluded_user_ids", [])
    if isinstance(excluded, str):
        excluded = [item.strip() for item in excluded.split(",") if item.strip()]
    if not isinstance(excluded, list):
        excluded = []
    excluded = [str(item).strip() for item in excluded if str(item).strip().isdigit()][:100]

    guilds[key] = {
        "enabled": enabled,
        "channel_id": channel_id,
        "tone": tone,
        "cooldown": cooldown,
        "chance": chance,
        "include_gif": bool(payload.get("include_gif", False)),
        "excluded_user_ids": excluded,
    }
    _write_config(ROAST_AI_FILE, root)
    return jsonify({"ok": True, "settings": guilds[key], "ai_configured": bool(GEMINI_API_KEY)})


@app.route("/api/dashboard/apply/<feature>", methods=["POST"])
def dashboard_apply_feature(feature):
    if not dashboard_authorized():
        return jsonify({"error": "Unauthorized"}), 401

    allowed = {
        "welcome", "tickets", "moderation", "embeds",
        "reaction_roles", "rules", "settings", "economy",
        "polls", "giveaways", "dayz"
    }
    if feature not in allowed:
        return jsonify({"error": "Unknown feature"}), 404

    if not bot.is_ready():
        return jsonify({"error": "Bot is not ready"}), 503

    payload = request.get_json(silent=True) or {}
    guild_id = str(payload.get("guild_id", "")).strip()
    if feature in SERVER_SCOPED_FEATURES and not guild_id.isdigit():
        return jsonify({"error": "A valid guild_id is required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        apply_dashboard_feature(feature, guild_id=guild_id or None),
        bot.loop
    )
    try:
        result = future.result(timeout=15)
        return jsonify({"ok": True, **(result or {})})
    except Exception as error:
        print(f"Dashboard apply error ({feature}): {error}")
        return jsonify({"error": str(error)}), 500


@app.route("/api/dayz/heatmap/<int:guild_id>", methods=["GET"])
def api_dayz_heatmap(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if bot.get_guild(guild_id) is None:
        return jsonify({"ok": False, "error": "Guild not found"}), 404
    return jsonify({
        "ok": True,
        "guild_id": str(guild_id),
        "points": dayz_heatmap_data(guild_id),
    })


@app.route("/api/logs/<int:guild_id>", methods=["GET"])
def api_logs(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    guild = bot.get_guild(guild_id)
    if guild is None:
        return jsonify({"ok": False, "error": "Guild not found"}), 404

    logs_data = load_json(LOGS_FILE, {"guilds": {}})
    if not isinstance(logs_data, dict):
        logs_data = {"guilds": {}}

    entries = logs_data.get("guilds", {}).get(str(guild_id), [])
    if not isinstance(entries, list):
        entries = []

    entries = sorted(
        entries,
        key=lambda item: float(item.get("timestamp", 0) or 0),
        reverse=True
    )

    return jsonify({
        "ok": True,
        "guild_id": str(guild_id),
        "logs": entries
    })


@app.route("/api/logs/<int:guild_id>/clear", methods=["POST"])
def api_clear_logs(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    guild = bot.get_guild(guild_id)
    if guild is None:
        return jsonify({"ok": False, "error": "Guild not found"}), 404

    logs_data = load_json(LOGS_FILE, {"guilds": {}})
    if not isinstance(logs_data, dict):
        logs_data = {"guilds": {}}

    logs_data.setdefault("guilds", {})[str(guild_id)] = []
    save_json(LOGS_FILE, logs_data)

    return jsonify({
        "ok": True,
        "guild_id": str(guild_id),
        "message": "Logs cleared"
    })


def run_web():
    port = int(
        os.getenv(
            "PORT",
            "10000"
        )
    )

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False
    )


print("BOT FILE STARTED")
# ------------------- Bot Setup -------------------
intents = discord.Intents.default()
intents.voice_states = True
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree
register_dayz_commands(bot)
from music_features import register_music_commands, _connect_lavalink
register_music_commands(bot)

TICKET_CATEGORY_NAME = "Tickets"
STAFF_ROLES = ["Admin", "Staff"]
DAILY_REWARD = 500

# ------------------- DYNAMIC RULES SYSTEM -------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DAYZ_DATA_DIR = os.environ["DAYZ_DATA_DIR"]
os.makedirs(DAYZ_DATA_DIR, exist_ok=True)

# Persist every bot-owned setting and runtime record on the Railway volume.
BOT_CONFIG_DIR = os.path.join(DAYZ_DATA_DIR, "bot_config")
os.makedirs(BOT_CONFIG_DIR, exist_ok=True)

def _copy_missing_persistent_tree(source, destination):
    if not os.path.isdir(source):
        return
    os.makedirs(destination, exist_ok=True)
    for _root, _dirs, _files in os.walk(source):
        _relative = os.path.relpath(_root, source)
        _target_root = destination if _relative == "." else os.path.join(destination, _relative)
        os.makedirs(_target_root, exist_ok=True)
        for _filename in _files:
            _src = os.path.join(_root, _filename)
            _dst = os.path.join(_target_root, _filename)
            if not os.path.exists(_dst):
                _tmp = _dst + ".migrating"
                shutil.copy2(_src, _tmp)
                os.replace(_tmp, _dst)

# One-way, non-destructive migration: existing volume data always wins.
_DAYZ_PERSISTENT_FILES = (
    "dayz.json", "dayz_state.json", "dayz_stats.json", "dayz_players.json",
    "dayz_bounties.json", "dayz_shop.json", "dayz_spawn_queue.json",
    "xbox_players.json", "dayz_features.json",
)
for _dayz_filename in _DAYZ_PERSISTENT_FILES:
    _legacy_path = os.path.join(BASE_DIR, _dayz_filename)
    _persistent_path = os.path.join(DAYZ_DATA_DIR, _dayz_filename)
    if os.path.isfile(_legacy_path) and not os.path.exists(_persistent_path):
        _migration_path = _persistent_path + ".migrating"
        shutil.copy2(_legacy_path, _migration_path)
        os.replace(_migration_path, _persistent_path)

for _filename in os.listdir(BASE_DIR):
    if _filename.endswith(".json") and _filename not in _DAYZ_PERSISTENT_FILES:
        _legacy_file = os.path.join(BASE_DIR, _filename)
        _persistent_file = os.path.join(BOT_CONFIG_DIR, _filename)
        if os.path.isfile(_legacy_file) and not os.path.exists(_persistent_file):
            _migration_file = _persistent_file + ".migrating"
            shutil.copy2(_legacy_file, _migration_file)
            os.replace(_migration_file, _persistent_file)
_copy_missing_persistent_tree(os.path.join(BASE_DIR, "guild_data"), os.path.join(BOT_CONFIG_DIR, "guild_data"))
_copy_missing_persistent_tree(os.path.join(BASE_DIR, "ticket_transcripts"), os.path.join(BOT_CONFIG_DIR, "ticket_transcripts"))

RULES_FILE = os.path.join(BOT_CONFIG_DIR, "rules.json")
WELCOME_FILE = os.path.join(BOT_CONFIG_DIR, "welcome.json")
TICKET_FILE = os.path.join(BOT_CONFIG_DIR, "ticket.json")
MODERATION_FILE = os.path.join(BOT_CONFIG_DIR, "moderation.json")
COMMAND_PERMISSIONS_FILE = os.path.join(BOT_CONFIG_DIR, "command_permissions.json")
EMBED_FILE = os.path.join(BOT_CONFIG_DIR, "embeds.json")
REACTION_ROLE_FILE = os.path.join(BOT_CONFIG_DIR, "reaction_roles.json")
DASHBOARD_FILE = os.path.join(BOT_CONFIG_DIR, "dashboard.json")
ECONOMY_FILE = os.path.join(BOT_CONFIG_DIR, "economy.json")
POLL_FILE = os.path.join(BOT_CONFIG_DIR, "polls.json")
GIVEAWAY_FILE = os.path.join(BOT_CONFIG_DIR, "giveaways.json")
JOBS_CONFIG_FILE = os.path.join(BOT_CONFIG_DIR, "jobs_config.json")
JOBS_USERS_FILE = os.path.join(BOT_CONFIG_DIR, "jobs_users.json")
ACTIVITY_FILE = os.path.join(BOT_CONFIG_DIR, "activity.json")
STICKY_FILE = os.path.join(BOT_CONFIG_DIR, "sticky_messages.json")
ANNOUNCEMENTS_FILE = os.path.join(BOT_CONFIG_DIR, "auto_announcements.json")
REMINDERS_FILE = os.path.join(BOT_CONFIG_DIR, "reminders.json")
ROLE_MANAGER_FILE = os.path.join(BOT_CONFIG_DIR, "role_manager.json")
ROAST_AI_FILE = os.path.join(BOT_CONFIG_DIR, "roast_ai.json")
LOGS_FILE = os.path.join(BOT_CONFIG_DIR, "logs.json")
DAYZ_FILE = os.path.join(DAYZ_DATA_DIR, "dayz.json")
DAYZ_STATE_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_state.json")
DAYZ_STATS_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_stats.json")
DAYZ_PLAYERS_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_players.json")
DAYZ_BOUNTIES_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_bounties.json")
DAYZ_SHOP_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_shop.json")
DAYZ_SPAWN_QUEUE_FILE = os.path.join(DAYZ_DATA_DIR, "dayz_spawn_queue.json")
XBOX_PLAYERS_FILE = os.path.join(DAYZ_DATA_DIR, "xbox_players.json")
OPENXBL_API_KEY = os.getenv("OPENXBL_API_KEY", "").strip()
OPENXBL_BASE_URL = os.getenv(
    "OPENXBL_BASE_URL",
    "https://xbl.io/api/v2"
).rstrip("/")

if OPENXBL_BASE_URL.rstrip("/").lower() in {
    "https://api.xbl.io/api/v2",
    "https://api.xbl.io/v2"
}:
    OPENXBL_BASE_URL = "https://xbl.io/api/v2"

# OpenXBL's api.xbl.io gateway serves /v2/... directly. Older DayZ Discord Bot
# builds used /api/v2, which now returns HTTP 404. Repair an old Railway
# override automatically so the integration keeps working after deployment.
if OPENXBL_BASE_URL.rstrip("/").lower() == "https://xbl.io/api/v2":
    OPENXBL_BASE_URL = "https://xbl.io/api/v2"

TRANSCRIPTS_FOLDER = os.path.join(BOT_CONFIG_DIR, "ticket_transcripts")
os.makedirs(TRANSCRIPTS_FOLDER, exist_ok=True)


# ------------------- DASHBOARD COMMUNICATION -------------------
FEATURE_FILES = {
    "welcome": WELCOME_FILE,
    "tickets": TICKET_FILE,
    "moderation": MODERATION_FILE,
    "embeds": EMBED_FILE,
    "reaction_roles": REACTION_ROLE_FILE,
    "rules": RULES_FILE,
    "settings": DASHBOARD_FILE,
    "economy": ECONOMY_FILE,
    "polls": POLL_FILE,
    "giveaways": GIVEAWAY_FILE,
    "dayz": DAYZ_FILE,
}

SERVER_SCOPED_FEATURES = {
    "welcome",
    "tickets",
    "moderation",
    "embeds",
    "reaction_roles",
    "rules",
    "economy",
    "polls",
    "giveaways",
    "dayz",
}


def _guild_feature_read(path, guild_id, default=None):
    default = {} if default is None else default
    root = _read_config(path, {"guilds": {}})
    if isinstance(root, dict) and isinstance(root.get("guilds"), dict):
        value = root["guilds"].get(str(guild_id))
        if isinstance(value, dict):
            return value
        return json.loads(json.dumps(default))
    # Legacy single-server file: do not expose it to every guild.
    return json.loads(json.dumps(default))

def _guild_feature_write(path, guild_id, settings):
    root = _read_config(path, {"guilds": {}})
    if not isinstance(root, dict) or not isinstance(root.get("guilds"), dict):
        root = {"guilds": {}}
    root["guilds"][str(guild_id)] = settings
    _write_config(path, root)
    return root


def _dz_servers():
    """Return the per-Discord-server DayZ settings stored in dayz.json."""
    data = _read_config(DAYZ_FILE, {"servers": {}})
    if not isinstance(data, dict):
        return {}
    servers = data.get("servers", {})
    return servers if isinstance(servers, dict) else {}


def _dz_api(config, path):
    """Call the Nitrado API using the token saved for this Discord server."""
    token = str(config.get("nitrado_api_token", "")).strip()
    if not token:
        raise RuntimeError("Nitrado API token is not configured.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    request = urllib.request.Request(
        f"{base}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Nitrado API returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach the Nitrado API: {exc.reason}") from exc


def _dz_test_nitrado(config):
    """Validate the configured Nitrado service ID and API credentials."""
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not service_id.isdigit():
        raise RuntimeError("Enter a valid Nitrado service ID.")
    return _dz_api(config, f"/services/{service_id}/gameservers")


def _dz_fetch_logs(config):
    """Read logs from the Nitrado File Server API, then FTPS backup."""
    return fetch_dayz_logs(config)

def _dz_nitrado_status_snapshot(config):
    """Read Nitrado's status and last-status-change marker (read-only)."""
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not service_id.isdigit():
        raise RuntimeError("Nitrado service ID is missing or invalid.")
    payload = _dz_api(config, f"/services/{service_id}/gameservers")
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    gameserver = data.get("gameserver", {}) if isinstance(data, dict) else {}
    if not isinstance(gameserver, dict):
        raise RuntimeError("Nitrado response did not contain gameserver status.")
    raw_status = str(gameserver.get("status") or "").strip()
    return {
        "status": dayz_rotator.normalize_nitrado_status(raw_status),
        "raw_status": raw_status,
        "last_status_change": str(gameserver.get("last_status_change") or "").strip(),
    }

def _dz_read(path, default):
    data = _read_config(path, default)
    return data if isinstance(data, dict) else default.copy()


def _dz_stats():
    r=_dz_read(DAYZ_STATS_FILE,{"servers":{}}); r.setdefault("servers",{}); return r



LEADERBOARD_METRICS = [
    app_commands.Choice(name="Money", value="money"),
    app_commands.Choice(name="PvP Kills", value="kills"),
    app_commands.Choice(name="PvP Deaths", value="deaths"),
    app_commands.Choice(name="Longest Kill", value="longest_kill"),
    app_commands.Choice(name="Highest Kill Streak", value="best_streak"),
    app_commands.Choice(name="Highest Deaths Streak", value="best_death_streak"),
]


@bot.tree.command(name="leaderboard", description="Show the top 20 players for a selected statistic")
@app_commands.describe(category="Choose what the leaderboard ranks")
@app_commands.choices(category=LEADERBOARD_METRICS)
async def dayz_leaderboard_command(
    interaction: discord.Interaction,
    category: app_commands.Choice[str],
):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "Use this command in your DayZ Discord server.", ephemeral=True
        )

    guild_id = interaction.guild_id
    feature_guild = dayz_features.guild_data(guild_id)
    links = feature_guild.get("player_links", {}) or {}
    names_by_discord = {
        str(discord_id): name
        for name, discord_id in links.items()
    }

    entries = []
    if category.value == "money":
        for user_id, record in get_bank(guild_id).items():
            if not isinstance(record, dict):
                continue
            total_money = int(record.get("wallet", 0) or 0) + int(record.get("bank", 0) or 0)
            member = interaction.guild.get_member(int(user_id)) if str(user_id).isdigit() else None
            display = member.display_name if member else names_by_discord.get(str(user_id), f"Player {str(user_id)[-4:]}")
            entries.append((display, total_money, f"Wallet {int(record.get('wallet', 0) or 0):,} · Bank {int(record.get('bank', 0) or 0):,}"))
        unit = "coins"
    else:
        server = _dz_stats().get("servers", {}).get(str(guild_id), {})
        players = server.get("players", {}) or {}
        metric_key = category.value
        for gamertag, record in players.items():
            if not isinstance(record, dict):
                continue
            value = float(record.get(metric_key, 0) or 0)
            entries.append((str(gamertag), value, None))
        unit = "m" if category.value == "longest_kill" else ""

    entries.sort(key=lambda item: (-item[1], item[0].casefold()))
    entries = entries[:20]
    title = f"🏆 Top 20 — {category.name}"
    embed = discord.Embed(
        title=title,
        colour=discord.Colour.gold(),
        timestamp=datetime.now(timezone.utc),
    )
    if not entries:
        embed.description = "No leaderboard data has been recorded yet."
    else:
        lines = []
        for position, (name, value, detail) in enumerate(entries, start=1):
            if category.value == "longest_kill":
                score = f"{value:,.1f} m"
            elif category.value == "money":
                score = f"{int(value):,} coins"
            else:
                score = f"{int(value):,}"
            suffix = f" — {detail}" if detail else ""
            safe_name = discord.utils.escape_markdown(str(name))[:64]
            lines.append(f"**{position}.** {safe_name} — **{score}**{suffix}")
        embed.description = "\\n".join(lines)
    embed.set_footer(text="DayZ server leaderboard · Top 20")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="stats", description="View DayZ player statistics")
@app_commands.describe(player="Another player (Discord admins only)")
async def dayz_stats_command(interaction: discord.Interaction, player: discord.Member = None):
    if interaction.guild is None:
        return await interaction.response.send_message("Use this command in your DayZ Discord server.", ephemeral=True)
    target = player or interaction.user
    if player is not None and player.id != interaction.user.id and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Only Discord admins can view another member's stats.", ephemeral=True)

    feature_guild = dayz_features.guild_data(interaction.guild_id)
    links = feature_guild.get("player_links", {})
    linked_names = [
        name for name, discord_id in links.items()
        if str(discord_id) == str(target.id)
    ]
    if not linked_names:
        return await interaction.response.send_message(
            f"{target.mention} has no linked DayZ gamertag yet. Ask a faction leader to use **/faction link-player** first.",
            ephemeral=True,
        )

    server = _dz_stats().get("servers", {}).get(str(interaction.guild_id), {})
    players = server.get("players", {})
    records = [
        record for name, record in players.items()
        if name.casefold() in {value.casefold() for value in linked_names}
    ]
    if not records:
        return await interaction.response.send_message(
            f"No DayZ statistics have been recorded for {target.mention} yet. Stats begin updating as new admin-log events arrive.",
            ephemeral=True,
        )

    total = lambda key: sum(int(record.get(key, 0) or 0) for record in records)
    kills = total("kills")
    deaths = total("deaths")
    pve_deaths = total("pve_deaths")
    current_streak = max((int(record.get("streak", 0) or 0) for record in records), default=0)
    best_streak = max((int(record.get("best_streak", 0) or 0) for record in records), default=0)
    longest_kill = max((float(record.get("longest_kill", 0) or 0) for record in records), default=0.0)
    weapon_counts = {}
    for record in records:
        for weapon, count in (record.get("weapons", {}) or {}).items():
            weapon_counts[str(weapon)] = weapon_counts.get(str(weapon), 0) + int(count or 0)
    most_used = min(weapon_counts, key=lambda weapon: (-weapon_counts[weapon], weapon)) if weapon_counts else "No data"
    least_used = min(weapon_counts, key=lambda weapon: (weapon_counts[weapon], weapon)) if weapon_counts else "No data"
    embed = discord.Embed(
        title=f"📊 DayZ Statistics — {target.display_name}",
        colour=discord.Colour.blurple(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="PvP Kills", value=f"**{kills}**", inline=True)
    embed.add_field(name="PvP Deaths", value=f"**{deaths}**", inline=True)
    embed.add_field(name="PvE Deaths", value=f"**{pve_deaths}**", inline=True)
    embed.add_field(name="Current Killstreak", value=f"**{current_streak}**", inline=True)
    embed.add_field(name="Highest Killstreak", value=f"**{best_streak}**", inline=True)
    embed.add_field(name="Longest Kill", value=f"**{longest_kill:.1f} m**", inline=True)
    embed.add_field(name="Most Used Weapon", value=f"{most_used} ({weapon_counts.get(most_used, 0) if weapon_counts else 0})", inline=True)
    embed.add_field(name="Least Used Weapon", value=f"{least_used} ({weapon_counts.get(least_used, 0) if weapon_counts else 0})", inline=True)
    embed.add_field(name="Headshots", value="Not currently identifiable from the server log events being tracked.", inline=False)
    embed.set_footer(text="Stats are based on recorded DayZ admin-log events.")
    await interaction.response.send_message(embed=embed)

def _dz_state():
    r=_dz_read(DAYZ_STATE_FILE,{"servers":{}}); r.setdefault("servers",{}); return r

def _dz_players():
    r=_dz_read(DAYZ_PLAYERS_FILE,{"guilds":{}}); r.setdefault("guilds",{}); return r

def _dz_bounties():
    r=_dz_read(DAYZ_BOUNTIES_FILE,{"guilds":{}}); r.setdefault("guilds",{}); return r

def _dz_shop():
    r=_dz_read(DAYZ_SHOP_FILE,{"guilds":{}}); r.setdefault("guilds",{}); return r

def _dz_queue():
    r=_dz_read(DAYZ_SPAWN_QUEUE_FILE,{"guilds":{}}); r.setdefault("guilds",{}); return r

def _dz_config(guild_id): return _dz_servers().get(str(guild_id),{}) or {}


def _dz_restart_server(config):
    """Request a real gameserver restart through Nitrado's documented API."""
    token = str(config.get("nitrado_api_token", "")).strip()
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not token:
        raise RuntimeError("The Nitrado API token is not configured in the DayZ dashboard settings.")
    if not service_id.isdigit():
        raise RuntimeError("The Nitrado service ID is missing or invalid in the DayZ dashboard settings.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    body = urllib.parse.urlencode({
        "message": "Server restart requested from Discord by an administrator.",
        "restart_message": "The server is restarting. Please reconnect in a few minutes.",
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/services/{service_id}/gameservers/restart",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Nitrado rejected the restart request (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not reach Nitrado to request the restart: {exc}") from exc
    if not isinstance(payload, dict) or str(payload.get("status", "")).casefold() not in {"success", "ok"}:
        message = payload.get("message", "Nitrado returned an unexpected response.") if isinstance(payload, dict) else "Nitrado returned an unexpected response."
        raise RuntimeError(str(message)[:300])
    return str(payload.get("message") or "Nitrado accepted the restart request.")


class _DayZRestartConfirmView(discord.ui.View):
    def __init__(self, requester_id, guild_id):
        super().__init__(timeout=30)
        self.requester_id = int(requester_id)
        self.guild_id = int(guild_id)
        self.running = False

    async def interaction_check(self, interaction):
        if interaction.user.id != self.requester_id or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only the administrator who opened this confirmation can use it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm restart", style=discord.ButtonStyle.danger)
    async def confirm_restart(self, interaction, button):
        if self.running:
            return await interaction.response.send_message("A restart request is already being processed.", ephemeral=True)
        self.running = True
        button.disabled = True
        self.cancel_restart.disabled = True
        await interaction.response.edit_message(content="Sending the restart request to Nitrado…", view=self)
        try:
            result = await asyncio.to_thread(_dz_restart_server, _dz_config(self.guild_id))
        except Exception as exc:
            await interaction.edit_original_response(content=f"❌ Restart request failed: {str(exc)[:500]}", view=None)
            return
        await interaction.edit_original_response(content=f"✅ {result} Nitrado has accepted the request; the server may take a few minutes to come back online.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_restart(self, interaction, button):
        await interaction.response.edit_message(content="Restart cancelled. No request was sent to Nitrado.", view=None)


server_group = app_commands.Group(name="server", description="Nitrado DayZ server controls")


@server_group.command(name="status", description="Check whether the DayZ server is online and connected")
async def server_status(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "This command can only be used in the server Discord.", ephemeral=True
        )
    config = _dz_config(interaction.guild_id)
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not str(config.get("nitrado_api_token", "")).strip() or not service_id.isdigit():
        return await interaction.response.send_message(
            "Nitrado is not fully configured. Check the DayZ integration settings.", ephemeral=True
        )
    await interaction.response.defer(thinking=True)
    try:
        payload = await asyncio.to_thread(_dz_api, config, f"/services/{service_id}/gameservers")
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        game_server = data.get("gameserver", {}) if isinstance(data, dict) else {}
        if not isinstance(game_server, dict):
            game_server = {}
        raw_status = str(game_server.get("status", "unknown")).strip()
        normalized_status = dayz_rotator.normalize_nitrado_status(raw_status)
        online = dayz_rotator.nitrado_status_is_online(normalized_status)
        if normalized_status in {"stopped", "stopping", "restarting", "rebooting", "shutting_down"}:
            status_label = "Offline" if normalized_status == "stopped" else normalized_status.replace("_", " ").title()
        elif online:
            status_label = "Online"
        else:
            status_label = normalized_status.replace("_", " ").title() or "Unknown"
        query_data = game_server.get("query") if isinstance(game_server.get("query"), dict) else {}
        server_name = query_data.get("server_name") or config.get("server_name", "DayZ Server")
        embed = discord.Embed(
            title="🖥️ DayZ Server Status",
            description=f"**{discord.utils.escape_markdown(str(server_name))}**",
            colour=discord.Colour.green() if online else discord.Colour.red(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Server", value=("🟢 " if online else "🔴 ") + status_label, inline=True)
        embed.add_field(name="Nitrado connection", value="🟢 Connected", inline=True)
        game_name = game_server.get("game") or query_data.get("game")
        if game_name:
            embed.add_field(name="Game", value=str(game_name)[:100], inline=True)
        embed.set_footer(text="Status supplied by Nitrado")
        await interaction.followup.send(embed=embed)
    except Exception as error:
        await interaction.followup.send(
            "❌ Could not check server status. Nitrado connection failed: " + str(error)[:700]
        )


@server_group.command(name="restart", description="Restart the DayZ server through Nitrado")
@app_commands.checks.has_permissions(administrator=True)
async def server_restart(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("This command can only be used in the server Discord.", ephemeral=True)
    config = _dz_config(interaction.guild_id)
    if not str(config.get("nitrado_api_token", "")).strip() or not str(config.get("nitrado_service_id", "")).strip().isdigit():
        return await interaction.response.send_message("Nitrado is not fully configured for this Discord server. Check the existing DayZ dashboard settings.", ephemeral=True)
    view = _DayZRestartConfirmView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(
        "⚠️ **Restart the DayZ server now?** This will disconnect everyone currently playing. Confirm only if you are ready.",
        view=view,
        ephemeral=True,
    )


tree.add_command(server_group)

@tree.command(name="whereami", description="Show your linked DayZ character's exact XYZ position")
async def whereami(interaction: discord.Interaction, member: discord.Member = None):
    if interaction.guild is None:
        return await interaction.response.send_message("Use this command in your Discord server.", ephemeral=True)
    target = member or interaction.user
    if target.id != interaction.user.id and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You can only look up your own character location.", ephemeral=True)
    guild_dayz = dayz_guild_data(interaction.guild_id)
    linked_names = {str(name).casefold() for name, discord_id in guild_dayz.get("player_links", {}).items() if str(discord_id) == str(target.id)}
    server = _dz_stats().get("servers", {}).get(str(interaction.guild_id), {})
    positions = server.get("positions", {})
    matches = []
    # Playtime records work for connected players even if they have never had a PvP kill.
    for guid, record in guild_dayz.get("playtime", {}).items():
        if str(record.get("discord_id", "")) == str(target.id):
            position = positions.get(str(guid))
            if position:
                matches.append((float(position.get("updated_at", 0)), record.get("name", "DayZ player"), position))
    # Also support linked players with an existing PvP stats record.
    for name, record in server.get("players", {}).items():
        if str(name).casefold() in linked_names:
            position = positions.get(str(record.get("guid", "")))
            if position:
                matches.append((float(position.get("updated_at", 0)), name, position))
    if not matches:
        return await interaction.response.send_message("I don't have a live location for that linked DayZ character yet. Link your gamertag with /link-player, then wait for the next position update.", ephemeral=True)
    _, gamertag, position = max(matches, key=lambda item: item[0])
    x, y, z = float(position.get("x", 0)), float(position.get("y", 0)), float(position.get("z", 0))
    embed = discord.Embed(title=f"📍 {gamertag} — current DayZ location", colour=discord.Colour.blurple())
    url = _dz_map_url(_dz_config(interaction.guild_id).get("map_name", "Livonia"), position)
    coords = f"X: **{x:.1f}**\nY (height): **{y:.1f}**\nZ: **{z:.1f}**"
    embed.description = f"[{coords}]({url})" if url else coords
    embed.set_footer(text="Location is based on the latest position recorded in the admin log.")
    await interaction.response.send_message(embed=embed, ephemeral=True)




# Admin-log parsing lives in dayz_parser.py so it can be tested independently.

# Approximate settlement centres for the Livonia map, in DayZ world metres.
# The map grid is 1 km per square; X increases east and Z increases south.
_DZ_LIVONIA_PLACES = (
    ("Brena",6600,1500),("Nadbor",6100,8800),("Radunin",7200,6300),
    ("Tarnow",9300,1800),("Topolin",1800,5400),("Adamow",3000,5900),
    ("Bielawa",1500,3100),("Borek",9800,4300),("Dolnik",11300,12100),
    ("Gieraltow",11200,8400),("Gliniska",4900,2800),("Grabin",10600,1700),
    ("Huta",5100,7300),("Karlin",10000,5800),("Kolembrody",8400,800),
    ("Konopki",11400,9900),("Lembork",8600,6100),("Lipina",5900,5900),
    ("Lukow",3500,800),("Muratyn",4500,6400),("Nidek",6100,4700),
    ("Olszanka",4800,5100),("Polana",3200,10600),("Radacz",4000,4800),
    ("Roztoka",7600,7400),("Sarnowek",3300,7800),("Sitnik",11500,3200),
    ("Sobotka",6200,2500),("Zalesie",800,7200),("Zapadlisko",8000,4000),
)


def _dz_map_url(map_name, position, zoom=5):
    """Build a documented iZurvive location link for supported official maps."""
    if not isinstance(position, dict) or "x" not in position or "z" not in position:
        return None
    name = str(map_name or "Livonia").casefold()
    if "livonia" in name or "enoch" in name:
        terrain = "livonia"
    elif "chernarus" in name:
        terrain = ""  # iZurvive's default terrain is Chernarus+
    elif "sakhal" in name:
        terrain = "sakhal"
    elif "nasdara" in name or "badlands" in name:
        terrain = "nasdara"
    else:
        return None
    try:
        x, z = float(position["x"]), float(position["z"])
    except (TypeError, ValueError):
        return None
    if not (0 <= x <= 20000 and 0 <= z <= 20000):
        return None
    base = f"https://www.izurvive.com/{terrain}/" if terrain else "https://www.izurvive.com/"
    return f"{base}#location={x:.1f};{z:.1f};{int(zoom)}"


def _dz_location_name(map_name, position):
    if not isinstance(position, dict) or "x" not in position or "z" not in position:
        return "Location unavailable"
    x, z = float(position["x"]), float(position["z"])
    if "livonia" in str(map_name or "").casefold():
        places = _DZ_LIVONIA_PLACES
    else:
        places = []
    if not places:
        return f"X {x:.1f} • Z {z:.1f}"
    place = min(
        places,
        key=lambda item: (item[1] - x) ** 2 + (item[2] - z) ** 2
    )
    distance = ((place[1] - x) ** 2 + (place[2] - z) ** 2) ** 0.5
    return place[0] if distance <= 1800 else f"Near {place[0]}"


def _dz_update_online(online_players, event, historical=False):
    guid = str(event.get("player_guid") or "")
    if not guid:
        return
    if event.get("type") == "join":
        existing = online_players.get(guid, {})
        has_position = bool(event.get("position") or existing.get("position"))
        online_players[guid] = {
            "name": event.get("player", "Unknown player"),
            "guid": guid,
            "position": event.get("position") or existing.get("position"),
            "last_seen": time.time(),
            "announced": True,
            "pending_join": False,
        }
    elif event.get("type") == "leave":
        online_players.pop(guid, None)


def _dz_parse(raw):
    return parse_admin_log(raw)

def _dz_link(guild_id, discord_id=None, guid=None, gamertag=None):
    root=_dz_players(); guild=root["guilds"].setdefault(str(guild_id),{"users":{}}); users=guild.setdefault("users",{})
    if discord_id is not None: return users.get(str(discord_id))
    for uid,r in users.items():
        if guid and str(r.get("guid","")).casefold()==str(guid).casefold(): return uid,r
        if gamertag and str(r.get("gamertag","")).casefold()==str(gamertag).casefold(): return uid,r
    return None,None

def _dz_add_money(guild_id, uid, amount):
    users=get_bank(guild_id); uid=str(uid); users.setdefault(uid,{"wallet":0,"bank":0,"last_daily":None}); users[uid]["wallet"]=int(users[uid].get("wallet",0))+max(0,int(amount)); save_bank(guild_id,users)

def _dz_take_money(guild_id, uid, amount):
    users=get_bank(guild_id); uid=str(uid); users.setdefault(uid,{"wallet":0,"bank":0,"last_daily":None}); amount=max(0,int(amount))
    if int(users[uid].get("wallet",0))<amount: return False
    users[uid]["wallet"]-=amount; save_bank(guild_id,users); return True

def _dz_wallet_balance(guild_id, uid):
    record = get_bank(guild_id).get(str(uid), {})
    return int(record.get("wallet", 0) or 0)


def _dz_shop_position(guild_id, user_id):
    guild_dayz = dayz_guild_data(guild_id)
    linked_names = {str(name).casefold() for name, discord_id in guild_dayz.get("player_links", {}).items() if str(discord_id) == str(user_id)}
    server = _dz_stats().get("servers", {}).get(str(guild_id), {})
    positions = server.get("positions", {})
    matches = []
    for guid, record in guild_dayz.get("playtime", {}).items():
        if str(record.get("discord_id", "")) == str(user_id):
            position = positions.get(str(guid))
            if position:
                matches.append((float(position.get("updated_at", 0)), position))
    for name, record in server.get("players", {}).items():
        if str(name).casefold() in linked_names:
            position = positions.get(str(record.get("guid", "")))
            if position:
                matches.append((float(position.get("updated_at", 0)), position))
    if not matches:
        return None
    return dict(max(matches, key=lambda item: item[0])[1])


dayz_shop.register_commands(
    bot,
    shop_path=DAYZ_SHOP_FILE,
    queue_path=DAYZ_SPAWN_QUEUE_FILE,
    balance_fn=_dz_wallet_balance,
    debit_fn=_dz_take_money,
    credit_fn=_dz_add_money,
    config_fn=_dz_config,
    position_fn=_dz_shop_position,
)

def _dz_update_stats(root,gid,event):
    server=root["servers"].setdefault(str(gid),{"players":{},"positions":{}}); players=server.setdefault("players",{})
    def rec(name,guid):
        record = players.setdefault(name,{"guid":guid,"kills":0,"deaths":0,"streak":0,"best_streak":0,"death_streak":0,"best_death_streak":0,"longest_kill":0,"weapons":{}})
        record.setdefault("death_streak", 0)
        record.setdefault("best_death_streak", 0)
        return record
    if event["type"]=="kill":
        k=rec(event["killer"],event.get("killer_guid","")); v=rec(event["victim"],event.get("victim_guid",""))
        k["kills"]+=1; k["streak"]+=1; k["best_streak"]=max(k["best_streak"],k["streak"]); k["death_streak"]=0
        k["longest_kill"]=max(float(k.get("longest_kill",0)),float(event.get("distance",0)))
        w=k.setdefault("weapons",{}); w[event.get("weapon","Unknown")]=int(w.get(event.get("weapon","Unknown"),0))+1
        v["deaths"]+=1; v["streak"]=0; v["death_streak"]+=1; v["best_death_streak"]=max(v["best_death_streak"],v["death_streak"])
    elif event["type"]=="pve_death":
        v=rec(event["victim"],event.get("victim_guid","")); v["pve_deaths"]=int(v.get("pve_deaths",0))+1

async def _dz_post(config, event, stats=None, guild_id=None):
    event_type = event.get("type", "death")
    if event_type == "server_reset":
        channel_id = config.get("server_reset_channel") or config.get("player_activity_channel") or config.get("killfeed_channel")
    elif event_type in {"join", "leave"}:
        channel_id = config.get("player_activity_channel") or config.get("killfeed_channel")
    elif event_type == "kill":
        channel_id = config.get("killfeed_channel")
    elif event_type == "hit":
        channel_id = config.get("hitfeed_channel") or config.get("killfeed_channel")
    elif event_type == "pve_death":
        channel_id = config.get("pvefeed_channel") or config.get("deathfeed_channel")
    else:
        channel_id = config.get("deathfeed_channel")
    ch = _find_text_channel(channel_id)
    if not ch:
        raise RuntimeError(
            f"DayZ {event_type} feed channel is not configured or is unavailable to the bot."
        )

    colour = parse_colour(config.get("embed_color", "991111"))
    map_name = config.get("map_name", "Livonia")
    timestamp = datetime.now(timezone.utc)
    embed = discord.Embed(
        colour=colour,
        timestamp=timestamp,
    )
    def add_location(label, position):
        if not isinstance(position, dict):
            return
        url = _dz_map_url(map_name, position)
        coords = f"X {float(position.get('x', 0)):.1f} • Y {float(position.get('y', 0)):.1f} • Z {float(position.get('z', 0)):.1f}"
        value = f"[{coords}]({url})" if url else coords
        embed.add_field(name=label, value=value, inline=False)

    if event_type == "server_reset":
        embed.title = "🔄 DayZ Server Reset Detected"
        embed.description = (
            f"**{discord.utils.escape_markdown(str(config.get('server_name', 'DayZ Server')))}** "
            "has started a new admin-log session. This is the bot's restart detection signal."
        )
        embed.colour = discord.Colour.orange()
        embed.add_field(name="Detection time", value=discord.utils.format_dt(timestamp, style="F"), inline=False)
        if event.get("log_file"):
            embed.add_field(name="New log session", value=str(event["log_file"])[:1024], inline=False)
    elif event_type in {"join", "leave"}:
        joined = event_type == "join"
        player = discord.utils.escape_markdown(str(event.get("player", "Unknown player")))
        embed.title = "🟢 Player Joined" if joined else "🔴 Player Left"
        embed.description = f"**{player}** {'joined' if joined else 'left'} the server."
        embed.colour = discord.Colour.green() if joined else discord.Colour.red()
        add_location("Last known location", event.get("position"))
    elif event_type == "kill":
        killer = discord.utils.escape_markdown(str(event.get("killer", "Unknown")))
        victim = discord.utils.escape_markdown(str(event.get("victim", "Unknown")))
        embed.title = str(config.get("killfeed_title", "☠️ DayZ Killfeed"))[:256]
        embed.description = f"**{killer}** eliminated **{victim}**"
        if event.get("hitzone") and str(event.get("hitzone")).strip().casefold() not in {"unknown", "none", "n/a"}:
            embed.add_field(name="Hit location", value=str(event["hitzone"]).strip()[:1024], inline=True)
        if event.get("damage") is not None:
            embed.add_field(name="Damage", value=f"{float(event['damage']):.1f}", inline=True)
        if config.get("show_weapon", True):
            embed.add_field(name="Weapon", value=str(event.get("weapon", "Unknown"))[:1024])
        if config.get("show_distance", True) and event.get("distance"):
            embed.add_field(name="Distance", value=f"{float(event['distance']):.1f} metres")
        if config.get("show_location", True):
            add_location("Location — open iZurvive", event.get("victim_pos"))
        if stats is not None and guild_id is not None:
            players = stats.get("servers", {}).get(str(guild_id), {}).get("players", {})
            killer_stats = players.get(event.get("killer"), {})
            victim_stats = players.get(event.get("victim"), {})
            kills = int(killer_stats.get("kills", 0)) + 1
            deaths = int(killer_stats.get("deaths", 0))
            streak = int(killer_stats.get("streak", 0)) + 1
            embed.add_field(
                name="Killer stats",
                value=f"Kills: {kills} • Deaths: {deaths} • K/D: {kills / max(deaths, 1):.2f} • Streak: {streak}",
                inline=False,
            )
            embed.add_field(
                name="Victim stats",
                value=f"Kills: {int(victim_stats.get('kills', 0))} • Deaths: {int(victim_stats.get('deaths', 0)) + 1} • K/D: {int(victim_stats.get('kills', 0)) / max(int(victim_stats.get('deaths', 0)) + 1, 1):.2f}",
                inline=False,
            )
    elif event_type in {"death", "pve_death"}:
        victim = discord.utils.escape_markdown(str(event.get("victim", "Unknown")))
        embed.title = ("💚 DayZ PvE Death" if event_type == "pve_death" else str(config.get("deathfeed_title", "💀 DayZ Deathfeed")))[:256]
        embed.description = f"**{victim}** — {event.get('reason', 'died')}"
        add_location("Location — open iZurvive", event.get("victim_pos"))
    elif event_type == "hit":
        victim = discord.utils.escape_markdown(str(event.get("victim", "Unknown")))
        attacker = discord.utils.escape_markdown(str(event.get("attacker", "Unknown")))
        embed.title = "🎯 DayZ Hit Feed"
        details = [f"**{attacker}** hit **{victim}**"]
        if event.get("hitzone") and event["hitzone"] != "Unknown": details.append(f"Body part: {event['hitzone']}")
        if event.get("damage") is not None: details.append(f"Damage: {float(event['damage']):.1f}")
        if event.get("weapon"): details.append(f"Weapon: {event['weapon']}")
        elif event.get("ammo"): details.append(f"Damage source: {event['ammo']}")
        if event.get("distance") is not None: details.append(f"Distance: {float(event['distance']):.1f}m")
        embed.description = " • ".join(details)[:4000]
        add_location("Victim location — open iZurvive", event.get("position"))
    embed.set_footer(text=str(config.get("server_name", "DayZ Server"))[:2048])
    await ch.send(embed=embed)

async def _dz_economy(gid, config, event):
    if event.get("type") != "kill":
        return

    killer_name = str(event.get("killer", "")).strip()
    victim_name = str(event.get("victim", "")).strip()
    killer_id, _ = _dz_link(gid, guid=event.get("killer_guid"), gamertag=killer_name)
    linked_players = dayz_guild_data(gid).get("player_links", {})
    killer_id = killer_id or linked_players.get(killer_name.casefold())

    if killer_id and config.get("pay_per_kill_enabled", False):
        _dz_add_money(gid, killer_id, int(config.get("pay_per_kill", 0) or 0))

    root = _dz_bounties()
    guild = root["guilds"].setdefault(str(gid), {"items": []})
    items = guild.setdefault("items", [])
    target = victim_name.casefold()
    active = [item for item in items if item.get("status") == "active" and str(item.get("target_gamertag", "")).casefold() == target]

    # A confirmed player-versus-player kill clears every active bounty on the victim.
    # Only a linked, non-funder killer receives the cash reward; environmental/PvE deaths never enter here.
    eligible = [item for item in active if killer_id and str(item.get("placed_by")) != str(killer_id)]
    reward = sum(max(0, int(item.get("amount", 0) or 0)) for item in eligible)
    if killer_id and reward:
        _dz_add_money(gid, killer_id, reward)
    for item in active:
        item.update(
            status="claimed" if killer_id and str(item.get("placed_by")) != str(killer_id) else "cleared_pvp",
            claimed_by=str(killer_id) if killer_id else None,
            claimed_by_gamertag=killer_name[:64],
            claimed_at=time.time(),
        )

    # Optional automatic bounty escalation for linked players on kill streaks.
    threshold = max(2, int(config.get("auto_bounty_killstreak", 5) or 5))
    streaks = guild.setdefault("kill_streaks", {})
    victim_key = victim_name.casefold()
    killer_key = killer_name.casefold()
    streaks[victim_key] = 0
    streaks[killer_key] = int(streaks.get(killer_key, 0) or 0) + 1
    streak = streaks[killer_key]
    if killer_name:
        if config.get("auto_bounty_enabled", False) and streak >= threshold:
            base = max(1, int(config.get("auto_bounty_amount", 250) or 250))
            step = max(0, int(config.get("auto_bounty_increment", 100) or 100))
            cap = max(base, int(config.get("auto_bounty_max", 5000) or 5000))
            target_cap = max(cap, int(config.get("maximum_active_bounty", cap) or cap))
            existing_total = sum(max(0, int(item.get("amount", 0) or 0)) for item in items if item.get("status") == "active" and str(item.get("target_gamertag", "")).casefold() == killer_key)
            auto_amount = min(cap, base + max(0, streak - threshold) * step)
            auto_amount = min(auto_amount, max(0, target_cap - existing_total))
            auto_record = next((item for item in items if item.get("status") == "active" and item.get("auto_generated") and str(item.get("target_gamertag", "")).casefold() == killer_key), None)
            if auto_record:
                auto_record["amount"] = max(int(auto_record.get("amount", 0) or 0), auto_amount)
                auto_record["updated_at"] = time.time()
            else:
                items.append({
                    "id": "AUTO-" + secrets.token_hex(3).upper(),
                    "target_gamertag": killer_name[:64],
                    "target_discord_id": str(killer_id) if killer_id else "",
                    "placed_by": "system",
                    "amount": auto_amount,
                    "status": "active",
                    "created_at": time.time(),
                    "auto_generated": True,
                    "killstreak_at_creation": streak,
                })

    if active or (killer_name and config.get("auto_bounty_enabled", False)):
        _write_config(DAYZ_BOUNTIES_FILE, root)


@tree.command(name="bounty", description="Place a cash bounty on a linked DayZ player")
@app_commands.describe(gamertag="Exact gamertag of the linked DayZ player", amount="Cash to put into the bounty")
async def bounty_place(interaction: discord.Interaction, gamertag: str, amount: app_commands.Range[int, 1, 2000000000]):
    if interaction.guild is None:
        return await interaction.response.send_message("Use this command in your DayZ Discord server.", ephemeral=True)
    target_name = gamertag.strip()
    if not target_name or len(target_name) > 64:
        return await interaction.response.send_message("Enter a valid DayZ gamertag (1–64 characters).", ephemeral=True)
    links = dayz_guild_data(interaction.guild_id).get("player_links", {})
    target_owner = links.get(target_name.casefold())
    if not target_owner:
        return await interaction.response.send_message("That gamertag is not linked. The target must link their character with /link-player first.", ephemeral=True)
    if str(target_owner) == str(interaction.user.id):
        return await interaction.response.send_message("You cannot place a bounty on your own linked character.", ephemeral=True)
    settings = _dz_config(interaction.guild_id)
    minimum = max(1, int(settings.get("minimum_bounty", 100) or 100))
    maximum = max(minimum, int(settings.get("maximum_bounty", 10000) or 10000))
    if amount < minimum or amount > maximum:
        return await interaction.response.send_message("Bounties must be between $" + format(minimum, ",") + " and $" + format(maximum, ",") + ".", ephemeral=True)
    root = _dz_bounties()
    guild_bounties = root["guilds"].setdefault(str(interaction.guild_id), {"items": []})
    active_on_target = [item for item in guild_bounties.get("items", []) if item.get("status") == "active" and str(item.get("target_gamertag", "")).casefold() == target_name.casefold()]
    target_cap = max(maximum, int(settings.get("maximum_active_bounty", maximum * 3) or maximum * 3))
    active_total = sum(max(0, int(item.get("amount", 0) or 0)) for item in active_on_target)
    if active_total + amount > target_cap:
        return await interaction.response.send_message("That would exceed the target's active bounty cap of $" + format(target_cap, ",") + ". Current total: $" + format(active_total, ",") + ".", ephemeral=True)
    if not _dz_take_money(interaction.guild_id, interaction.user.id, amount):
        return await interaction.response.send_message("You do not have enough cash in your wallet to fund that bounty.", ephemeral=True)

    bounty_id = secrets.token_hex(4).upper()
    record = {
        "id": bounty_id,
        "target_gamertag": target_name,
        "target_discord_id": str(target_owner),
        "placed_by": str(interaction.user.id),
        "amount": int(amount),
        "status": "active",
        "created_at": time.time(),
    }
    guild_bounties.setdefault("items", []).append(record)
    try:
        _write_config(DAYZ_BOUNTIES_FILE, root)
    except Exception:
        _dz_add_money(interaction.guild_id, interaction.user.id, amount)
        raise
    await interaction.response.send_message(
        f"☠️ **Bounty #{bounty_id} placed**\n"
        f"Target: **{discord.utils.escape_markdown(target_name)}**\n"
        f"Reward: **${amount:,}**\n"
        "The reward is paid automatically to the linked hunter when the killfeed confirms the elimination."
    )


@tree.command(name="bounty-payoff", description="Pay double the total value to clear all bounties on your character")
async def bounty_payoff(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("Use this command in your DayZ Discord server.", ephemeral=True)
    links = dayz_guild_data(interaction.guild_id).get("player_links", {})
    own_names = {str(name).casefold() for name, owner in links.items() if str(owner) == str(interaction.user.id)}
    if not own_names:
        return await interaction.response.send_message("Link your DayZ character first before paying off a bounty.", ephemeral=True)
    root = _dz_bounties()
    items = root.get("guilds", {}).get(str(interaction.guild_id), {}).get("items", [])
    active = [item for item in items if item.get("status") == "active" and str(item.get("target_gamertag", "")).casefold() in own_names]
    if not active:
        return await interaction.response.send_message("You do not have any active bounties to pay off.", ephemeral=True)
    total = sum(max(0, int(item.get("amount", 0) or 0)) for item in active)
    cost = total * 2
    if cost <= 0:
        return await interaction.response.send_message("Your active bounty total is invalid; ask an administrator to check the bounty records.", ephemeral=True)
    if not _dz_take_money(interaction.guild_id, interaction.user.id, cost):
        return await interaction.response.send_message("You need $" + format(cost, ",") + " in your wallet to clear all active bounties (double their combined value).", ephemeral=True)
    now = time.time()
    for item in active:
        item.update(status="paid_off", paid_off_by=str(interaction.user.id), paid_off_at=now, payoff_cost=cost)
    try:
        _write_config(DAYZ_BOUNTIES_FILE, root)
    except Exception:
        _dz_add_money(interaction.guild_id, interaction.user.id, cost)
        raise
    await interaction.response.send_message(
        "💸 **Bounties paid off!** Your " + str(len(active)) + " active bounty/bounties have been cleared.\n"
        + "Combined bounty value: **$" + format(total, ",") + "**\n"
        + "Payoff (double): **$" + format(cost, ",") + "**"
    )


@tree.command(name="bounty-channel", description="Admin: choose where live bounty location alerts are posted")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.guild_only()
async def bounty_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    data = _read_config(DAYZ_FILE, {"servers": {}})
    if not isinstance(data, dict):
        data = {"servers": {}}
    server = data.setdefault("servers", {}).setdefault(str(interaction.guild_id), {})
    server["bounty_alert_channel_id"] = str(channel.id)
    _write_config(DAYZ_FILE, data)
    await interaction.response.send_message("☠️ Live bounty location alerts will be posted in " + channel.mention + ".", ephemeral=True)


@tree.command(name="bounties", description="View active DayZ player bounties")
async def bounty_list(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("Use this command in your DayZ Discord server.", ephemeral=True)
    records = _dz_bounties().get("guilds", {}).get(str(interaction.guild_id), {}).get("items", [])
    active = [item for item in records if item.get("status") == "active"]
    if not active:
        return await interaction.response.send_message("There are no active DayZ bounties right now.")
    lines = [
        f"**#{item.get('id', '????')}** — {discord.utils.escape_markdown(str(item.get('target_gamertag', 'Unknown')))} "
        f"• **${int(item.get('amount', 0)):,}** (placed by <@{item.get('placed_by')}> )"
        for item in active[:25]
    ]
    await interaction.response.send_message("☠️ **Active DayZ Bounties**\n" + "\n".join(lines))


def _dz_dist(a,b): return ((float(a["x"])-float(b["x"]))**2+(float(a["z"])-float(b["z"]))**2)**0.5

async def _dz_rotator_notify(guild_id, channel_id, message):
    channel = _find_guild_text_channel(guild_id, channel_id)
    if channel is None:
        print(f"DayZ JSON rotator notification skipped: channel {channel_id!r} is unavailable.")
        return
    await channel.send(message[:1900])


@tasks.loop(seconds=10)
async def dayz_log_loop():
    servers = _dz_servers()
    state = _dz_state()
    stats = _dz_stats()
    changed = False
    stat_changed = False
    now = time.time()

    for gid, config in servers.items():
        if not isinstance(config, dict) or not config.get("enabled"):
            continue
        server_state = state["servers"].setdefault(
            str(gid), {"seen": [], "seen_by_file": {}, "last_poll": 0}
        )
        if now - float(server_state.get("last_poll", 0) or 0) < 15:
            continue

        server_state["last_poll"] = now
        changed = True
        try:
            # Watch Nitrado status transitions. An explicit stopping/restarting
            # state is recorded before the server goes down; rotation is queued
            # only after Nitrado reports started again.
            if now - float(server_state.get("nitrado_status_checked_at", 0) or 0) >= 25:
                try:
                    current_status = await asyncio.to_thread(_dz_nitrado_status_snapshot, config)
                    previous_status = server_state.get("nitrado_status_snapshot", {})
                    previous_status = previous_status if isinstance(previous_status, dict) else {}
                    status_changed = (
                        previous_status.get("status") != current_status.get("status")
                        or previous_status.get("last_status_change") != current_status.get("last_status_change")
                    )
                    if status_changed:
                        print(
                            "DayZ Nitrado status poll: "
                            f"status={current_status.get('status')!r}; "
                            f"raw_status={current_status.get('raw_status')!r}; "
                            f"last_status_change={current_status.get('last_status_change')!r}; "
                            f"previous={previous_status.get('status')!r}."
                        )
                    rotator_settings = config.get("json_rotator", {})
                    rotator_state = server_state.setdefault("json_rotator", {})
                    if isinstance(rotator_settings, dict) and rotator_settings.get("enabled"):
                        if dayz_rotator.nitrado_reset_starting(previous_status, current_status):
                            marker = current_status.get("last_status_change") or f"pre-reset:{int(now)}"
                            rotator_state["nitrado_reset_pending"] = True
                            rotator_state["nitrado_reset_start_marker"] = marker
                            changed = True
                            print(
                                "DayZ JSON rotator: Nitrado reported a pre-reset state "
                                f"({previous_status.get('status')} -> {current_status.get('status')}); "
                                "waiting for the server to return online."
                            )
                        elif (
                            dayz_rotator.nitrado_status_is_online(current_status.get("status"))
                            and (
                                rotator_state.get("nitrado_reset_pending")
                                or dayz_rotator.nitrado_restart_detected(previous_status, current_status)
                            )
                        ):
                            marker = (
                                rotator_state.get("nitrado_reset_start_marker")
                                or current_status.get("last_status_change")
                                or f"restart:{int(now)}"
                            )
                            if rotator_state.get("last_nitrado_restart_marker") != marker:
                                rotator_state["last_nitrado_restart_marker"] = marker
                                dayz_rotator.queue_rotation_after_reset(rotator_state, now)
                                rotator_state["pending_reset_file"] = "nitrado-status:" + marker
                                print(
                                    "DayZ JSON rotator: reset completed; rotation queued for "
                                    f"{dayz_rotator.ROTATION_SETTLE_DELAY_SECONDS // 60} minutes "
                                    "after Nitrado reports the server online."
                                )
                            rotator_state["nitrado_reset_pending"] = False
                            rotator_state.pop("nitrado_reset_start_marker", None)
                            changed = True
                    server_state["nitrado_status_snapshot"] = current_status
                    server_state["nitrado_status_checked_at"] = now
                    changed = True
                except Exception as status_error:
                    print(f"DayZ Nitrado status check unavailable for guild {gid}: {status_error}")
            logs = await asyncio.to_thread(_dz_fetch_logs, config)
            seen_by_file = server_state.setdefault("seen_by_file", {})
            # On the first-ever poll, baseline existing archives to avoid
            # replaying old history. Once initialized, a newly rotated file
            # is treated as live and its events are processed.
            tracking_initialized = server_state.get(
                "file_tracking_initialized", bool(seen_by_file)
            )
            online_players = server_state.setdefault("online_players", {})
            rebuild_online = not server_state.get("online_tracking_initialized", False)
            latest_filename = max(
                (filename for filename, _ in logs),
                default=None
            )
            all_event_ids = set()

            line_counts = server_state.setdefault("line_counts_by_file", {})
            line_checkpoints = server_state.setdefault("line_checkpoints_by_file", {})
            all_event_ids = set()

            for filename, raw in logs:
                lines = raw.splitlines()
                events, positions = _dz_parse(raw)

                # Keep the newest full position snapshot even when no new feed
                # events have appeared since the previous poll.
                stats["servers"].setdefault(
                    str(gid), {"players": {}, "positions": {}}
                ).setdefault("positions", {}).update(positions)
                if positions:
                    stat_changed = True
                    if filename == latest_filename:
                        await dayz_process_zone_positions(bot, gid, positions, config.get("map_name", "Livonia"))
                    bounty_channel_id = config.get("bounty_alert_channel_id") or config.get("bounty_channel")
                    bounty_channel_obj = _find_guild_text_channel(gid, bounty_channel_id) if bounty_channel_id else None
                    if bounty_channel_obj:
                        bounty_root = _dz_bounties()
                        bounty_items = bounty_root.get("guilds", {}).get(str(gid), {}).get("items", [])
                        bounty_changed = False
                        for logged_player in positions.values():
                            player_name = str(logged_player.get("name", "")).strip()
                            if not player_name:
                                continue
                            wanted = [item for item in bounty_items if item.get("status") == "active" and str(item.get("target_gamertag", "")).casefold() == player_name.casefold()]
                            if not wanted:
                                continue
                            current_pos = {"x": round(float(logged_player["x"]), 1), "z": round(float(logged_player["z"]), 1), "y": round(float(logged_player.get("y", 0) or 0), 1)}
                            total_for_target = sum(max(0, int(item.get("amount", 0) or 0)) for item in wanted)
                            if all(bounty.get("last_alerted_position") == current_pos for bounty in wanted):
                                continue
                            alert = (
                                "🚨 **BOUNTY LOCATION — " + discord.utils.escape_markdown(player_name) + "**\n"
                                + "Active bounty: **$" + format(total_for_target, ",") + "**\n"
                                + "Latest logged position: **X " + str(current_pos["x"]) + ", Z " + str(current_pos["z"]) + ", Y " + str(current_pos["y"]) + "**"
                            )
                            try:
                                await bounty_channel_obj.send(alert, allowed_mentions=discord.AllowedMentions.none())
                                for bounty in wanted:
                                    bounty["last_alerted_position"] = current_pos
                                    bounty["last_alerted_at"] = time.time()
                                bounty_changed = True
                            except discord.HTTPException as alert_error:
                                print("DayZ bounty location alert failed for " + player_name + ": " + str(alert_error))
                        if bounty_changed:
                            _write_config(DAYZ_BOUNTIES_FILE, bounty_root)

                # Rebuild the roster once from the latest session file when
                # the bot first starts, without replaying historical feeds.
                if rebuild_online and filename == latest_filename:
                    for historical_event in events:
                        if historical_event["type"] in {"join", "leave"}:
                            _dz_update_online(online_players, historical_event, historical=True)

                previous_count = line_counts.get(filename)
                previous_checkpoint = line_checkpoints.get(filename)
                checkpoint_start = max(0, int(previous_count or 0) - 3)
                current_checkpoint = hashlib.sha256(
                    "\n".join(lines[checkpoint_start:int(previous_count or 0)]).encode()
                ).hexdigest() if previous_count is not None else None

                if previous_count is None:
                    if not tracking_initialized or filename in seen_by_file:
                        # First-ever poll or migration from the older event-ID
                        # tracker: existing files are history, not new events.
                        new_lines = []
                    else:
                        # A genuinely new .ADM file is a live log rotation.
                        new_lines = lines
                        if filename == latest_filename and server_state.get("last_reset_file") != filename:
                            server_state["last_reset_file"] = filename
                            rotator_settings = config.get("json_rotator", {})
                            if isinstance(rotator_settings, dict) and rotator_settings.get("enabled"):
                                rotator_state = server_state.setdefault("json_rotator", {})
                                dayz_rotator.queue_rotation_after_reset(rotator_state, time.time())
                                rotator_state["pending_reset_file"] = filename
                                changed = True
                            rotator_settings = config.get("json_rotator", {})
                            queued_shop_orders = dayz_shop.list_orders(
                                DAYZ_SPAWN_QUEUE_FILE, gid, status="queued"
                            )
                            if any(order.get("spawner_path") for order in queued_shop_orders):
                                server_state["pending_shop_finalize_at"] = time.time() + 180
                            await _dz_post(config, {
                                "type": "server_reset",
                                "log_file": filename,
                            }, stats, gid)
                        if filename == latest_filename:
                            online_players.clear()
                            stats["servers"].setdefault(
                                str(gid), {"players": {}, "positions": {}}
                            ).setdefault("positions", {}).clear()
                            stat_changed = True
                elif (
                    len(lines) >= int(previous_count)
                    and current_checkpoint == previous_checkpoint
                ):
                    # Normal live append: process only lines added since the
                    # last poll, even though Nitrado serves the whole file.
                    new_lines = lines[int(previous_count):]
                else:
                    # The same filename was truncated or rewritten. Treat a
                    # truncated newest session file as a restart signal too;
                    # some Nitrado servers reuse the active .ADM filename.
                    new_lines = lines
                    if (
                        filename == latest_filename
                        and len(lines) < int(previous_count or 0)
                        and server_state.get("last_reset_signature") != (
                            filename, len(lines), hashlib.sha256("\n".join(lines[-3:]).encode()).hexdigest()
                        )
                    ):
                        server_state["last_reset_file"] = filename
                        server_state["last_reset_signature"] = (
                            filename, len(lines), hashlib.sha256("\n".join(lines[-3:]).encode()).hexdigest()
                        )
                        rotator_settings = config.get("json_rotator", {})
                        if isinstance(rotator_settings, dict) and rotator_settings.get("enabled"):
                            rotator_state = server_state.setdefault("json_rotator", {})
                            dayz_rotator.queue_rotation_after_reset(rotator_state, time.time())
                            rotator_state["pending_reset_file"] = filename
                            changed = True
                        rotator_settings = config.get("json_rotator", {})
                        await _dz_post(config, {
                            "type": "server_reset",
                            "log_file": filename,
                        }, stats, gid)
                        online_players.clear()
                        stats["servers"].setdefault(
                            str(gid), {"players": {}, "positions": {}}
                        ).setdefault("positions", {}).clear()
                        stat_changed = True

                new_events, _ = _dz_parse("\n".join(new_lines))
                print(
                    "DayZ ADM processing: "
                    f"file={filename}; total_lines={len(lines)}; "
                    f"parsed_events_in_file={len(events)}; "
                    f"new_lines={len(new_lines)}; new_events={len(new_events)}"
                )
                event_ids = [event["id"] for event in new_events]
                all_event_ids.update(event_ids)
                delivered_ids = list(seen_by_file.get(filename, []))
                delivered_set = set(delivered_ids)

                for event in new_events:
                    # A previous poll may have delivered early events before a later
                    # send failed. Skip only confirmed/handled event IDs on retry.
                    if event["id"] in delivered_set:
                        continue
                    if event["type"] in {"join", "leave"}:
                        player_guid = str(event.get("player_guid", ""))
                        # Radar connect/disconnect alerts require coordinates on this
                        # event itself. Never reuse a previous session's last-known position.
                        await dayz_process_zone_player_event(
                            bot, gid, event, config.get("map_name", "Livonia")
                        )
                        # Avoid duplicate join announcements on respawn records.
                        existing_player = online_players.get(player_guid, {})
                        should_post = event["type"] == "leave" or not existing_player.get("announced", False)
                        if should_post:
                            await _dz_post(config, event, stats, gid)
                        _dz_update_online(online_players, event)
                        dayz_record_playtime(gid, event)
                        if event["type"] == "leave":
                            stats["servers"].setdefault(str(gid), {"players": {}, "positions": {}}).setdefault("positions", {}).pop(player_guid, None)
                    else:
                        await _dz_post(config, event, stats, gid)
                        if event["type"] in {"kill", "death", "pve_death"}:
                            _dz_update_stats(stats, gid, event)
                        if event["type"] == "kill":
                            dayz_record_kill(gid, event)
                            await _dz_economy(gid, config, event)
                    delivered_set.add(event["id"])
                    delivered_ids.append(event["id"])
                    seen_by_file[filename] = delivered_ids[-1000:]
                    stat_changed = True

                # Apply the newest positions to the live roster every poll,
                # independently of whether the log contains feed events.
                for player_guid, online_player in online_players.items():
                    latest_position = positions.get(player_guid)
                    if latest_position:
                        online_player["position"] = {
                            "x": latest_position["x"],
                            "z": latest_position["z"],
                            "y": latest_position.get("y", 0),
                        }
                        online_player["last_seen"] = latest_position.get("updated_at", time.time())
                        if (
                            not rebuild_online
                            and online_player.get("pending_join")
                            and not online_player.get("announced")
                        ):
                            await _dz_post(config, {
                                "type": "join",
                                "player": online_player.get("name", "Unknown player"),
                                "player_guid": player_guid,
                                "position": online_player["position"],
                            })
                            online_player["announced"] = True
                            online_player["pending_join"] = False

                line_counts[filename] = len(lines)
                checkpoint_start = max(0, len(lines) - 3)
                line_checkpoints[filename] = hashlib.sha256(
                    "\n".join(lines[checkpoint_start:]).encode()
                ).hexdigest()
                seen_by_file[filename] = delivered_ids[-1000:]
                if new_events:
                    print(
                        f"DayZ live update: {filename}; "
                        f"processed {len(new_events)} new event(s)."
                    )

            # Initial activation is immediate. Subsequent rotations only run
            # after a detected Nitrado reset has returned to started and the
            # short startup-settle delay has elapsed.
            rotator_settings = config.get("json_rotator", {})
            rotator_state = server_state.setdefault("json_rotator", {})
            if isinstance(rotator_settings, dict) and rotator_settings.get("enabled"):
                retry_after = float(rotator_state.get("retry_after", 0) or 0)
                status_is_online = dayz_rotator.nitrado_status_is_online(
                    server_state.get("nitrado_status_snapshot", {}).get("status")
                )
                should_prepare = not rotator_state.get("initialized") and status_is_online
                should_rotate = (
                    rotator_state.get("initialized")
                    and status_is_online
                    and dayz_rotator.rotation_due(rotator_state, now)
                )
                if (should_prepare or should_rotate) and now >= retry_after:
                    previous_paths = list(rotator_state.get("managed_paths", []))
                    try:
                        result = await asyncio.to_thread(
                            dayz_rotator.execute_rotation, config, rotator_state, gid
                        )
                        dayz_rotator.record_rotation_success(rotator_state, now)
                        rotator_state["last_error"] = ""
                        rotator_state.pop("retry_after", None)
                        changed = True
                        if rotator_settings.get("admin_logs_enabled"):
                            added = sorted(set(result.get("managed_paths", [])) - set(previous_paths))
                            removed = sorted(set(previous_paths) - set(result.get("managed_paths", [])))
                            detail = []
                            if added:
                                detail.append("Added: " + ", ".join(added))
                            if removed:
                                detail.append("Removed: " + ", ".join(removed))
                            if result.get("selected"):
                                for group_name, entries in result["selected"].items():
                                    summary = ", ".join(
                                        f"{item.get('source')} -> {item.get('active_file')}"
                                        for item in entries
                                    )
                                    detail.append(f"{group_name}: {summary}")
                            if not detail:
                                detail.append("Active JSON selection refreshed.")
                            await _dz_rotator_notify(
                                gid, rotator_settings.get("admin_log_channel"),
                                "🔁 **DayZ JSON rotator**\n" + "\n".join(detail)
                            )
                        if rotator_settings.get("announcements_enabled") and result.get("announcements"):
                            await _dz_rotator_notify(
                                gid, rotator_settings.get("announcement_channel"),
                                "📦 **DayZ event rotation**\n" + "\n".join(result["announcements"])
                            )
                    except Exception as rotator_error:
                        rotator_state["last_error"] = str(rotator_error)[:500]
                        rotator_state["retry_after"] = now + 60
                        changed = True
                        print(f"DayZ JSON rotator error for guild {gid}: {rotator_error}")
            elif rotator_state.get("active"):
                if (
                    isinstance(rotator_settings, dict)
                    and rotator_settings.get("restore_on_disable")
                    and now < float(rotator_state.get("retry_after", 0) or 0)
                ):
                    continue
                if isinstance(rotator_settings, dict) and rotator_settings.get("restore_on_disable"):
                    try:
                        result = await asyncio.to_thread(
                            dayz_rotator.restore_original, config, rotator_state
                        )
                        if rotator_settings.get("admin_logs_enabled"):
                            await _dz_rotator_notify(
                                gid, rotator_settings.get("admin_log_channel"),
                                "♻️ **DayZ JSON rotator**\nOriginal cfggameplay.json restored from backup."
                            )
                    except Exception as restore_error:
                        rotator_state["last_error"] = str(restore_error)[:500]
                        rotator_state["retry_after"] = now + 60
                        print(f"DayZ JSON rotator restore error for guild {gid}: {restore_error}")
                        changed = True
                        continue
                rotator_state["active"] = False
                rotator_state["pending_rotation"] = False
                changed = True

            shop_finalize_at = float(server_state.get("pending_shop_finalize_at", 0) or 0)
            if shop_finalize_at and now >= shop_finalize_at:
                try:
                    shop_result = await asyncio.to_thread(
                        dayz_shop.finalize_deliveries, config, DAYZ_SPAWN_QUEUE_FILE, gid
                    )
                    server_state.pop("pending_shop_finalize_at", None)
                    changed = True
                    if shop_result.get("delivered"):
                        print(
                            f"DayZ JSON shop delivered {len(shop_result['delivered'])} order(s) "
                            f"after restart for guild {gid}."
                        )
                except Exception as shop_error:
                    server_state["pending_shop_finalize_at"] = now + 60
                    server_state["shop_delivery_error"] = str(shop_error)[:500]
                    changed = True
                    print(f"DayZ JSON shop delivery finalization error for guild {gid}: {shop_error}")

            known_positions = stats["servers"].setdefault(
                str(gid), {"players": {}, "positions": {}}
            ).setdefault("positions", {})
            for player_guid, online_player in online_players.items():
                latest_position = known_positions.get(player_guid)
                if latest_position:
                    online_player["position"] = {
                        "x": latest_position["x"],
                        "z": latest_position["z"],
                        "y": latest_position.get("y", 0),
                    }
                    online_player["last_seen"] = latest_position.get("updated_at", time.time())

            server_state["file_tracking_initialized"] = True
            server_state["online_tracking_initialized"] = True

            # Retain only files still present in the configured folder.
            active_files = {filename for filename, _ in logs}
            for filename in list(seen_by_file):
                if filename not in active_files:
                    del seen_by_file[filename]
            for filename in list(line_counts):
                if filename not in active_files:
                    line_counts.pop(filename, None)
                    line_checkpoints.pop(filename, None)

            # Keep compatibility with older state readers while the per-file
            # signatures become the source of truth.
            server_state["seen"] = list(all_event_ids)[-1000:]
            server_state.pop("last_error", None)
            print(
                "DayZ poll successful: fetched "
                f"{len(logs)} admin log file(s); "
                f"tracked {len(seen_by_file)} file(s)."
            )
        except Exception as error:
            server_state["last_error"] = str(error)[:500]
            print(f"DayZ poll error for guild {gid}: {error}")

    if changed:
        _write_config(DAYZ_STATE_FILE, state)
    if stat_changed:
        _write_config(DAYZ_STATS_FILE, stats)

@dayz_log_loop.before_loop
async def before_dayz_log_loop(): await bot.wait_until_ready()



@app.route("/api/dashboard/dayz/shop/catalog", methods=["GET"])
def dashboard_dayz_shop_catalog():
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    return jsonify({"ok": True, "maps": ["Chernarus", "Livonia", "Sakhal", "Nasdara"], "categories": {
        name: [
            {"name": label, "classname": code,
             "maps": dayz_shop.CATALOG_META.get(code, {}).get("maps", [])}
            for label, code in entries
        ]
        for name, entries in dayz_shop.CATALOG.items()
    }})


@app.route("/api/dashboard/dayz/<guild_id>/shop", methods=["GET", "POST"])
def dashboard_dayz_shop(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if not str(guild_id).isdigit():
        return jsonify({"ok": False, "error": "Invalid guild ID"}), 400
    if request.method == "GET":
        shop = dayz_shop.get_shop(DAYZ_SHOP_FILE, guild_id)
        orders = dayz_shop.list_orders(DAYZ_SPAWN_QUEUE_FILE, guild_id)
        return jsonify({"ok": True, "shop": shop, "orders": orders})
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Expected a JSON object"}), 400
    try:
        shop = dayz_shop.save_shop(
            DAYZ_SHOP_FILE, guild_id,
            payload.get("settings", {}),
            payload.get("items", []),
        )
        return jsonify({"ok": True, "shop": shop})
    except (TypeError, ValueError) as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/api/dashboard/dayz/<guild_id>/shop/orders/<order_id>", methods=["POST"])
def dashboard_dayz_shop_order(guild_id, order_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).lower()
    if action not in {"deliver", "refund"}:
        return jsonify({"ok": False, "error": "Action must be deliver or refund"}), 400
    try:
        order = dayz_shop.update_order(
            DAYZ_SPAWN_QUEUE_FILE, guild_id, order_id,
            "delivered" if action == "deliver" else "cancelled",
        )
        if action == "refund":
            dayz_shop.restock_item(DAYZ_SHOP_FILE, guild_id, order.get("item_key", ""))
            _dz_add_money(guild_id, order["user_id"], int(order["price"]))
        return jsonify({"ok": True, "order": order})
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/api/dashboard/dayz/<guild_id>/rotator/files", methods=["GET", "POST"])
def dashboard_dayz_rotator_files(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if not str(guild_id).isdigit():
        return jsonify({"ok": False, "error": "Invalid guild ID"}), 400
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        filename = str(payload.get("filename", "")).strip()
        encoded = payload.get("content_base64", "")
        try:
            import base64
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("The uploaded file content is missing.")
            raw = base64.b64decode(encoded, validate=True).decode("utf-8")
            saved = dayz_rotator.save_uploaded_json_file(guild_id, filename, raw)
            return jsonify({"ok": True, "file": saved})
        except (ValueError, UnicodeDecodeError) as error:
            return jsonify({"ok": False, "error": str(error)[:300]}), 400
        except Exception as error:
            return jsonify({"ok": False, "error": str(error)[:300]}), 500
    try:
        return jsonify({"ok": True, "files": dayz_rotator.list_uploaded_json_files(guild_id)})
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)[:500], "files": []}), 500


@app.route("/api/dashboard/settings/dayz/<guild_id>", methods=["GET"])
def dashboard_get_dayz_settings(guild_id):
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    data = _read_config(DAYZ_FILE, {"servers": {}})
    settings = dict(data.get("servers", {}).get(str(guild_id), {}) or {})
    settings["api_token_configured"] = bool(settings.get("nitrado_api_token"))
    settings["ftp_password_configured"] = bool(settings.get("ftp_password"))
    settings.pop("nitrado_api_token", None)
    settings.pop("ftp_password", None)
    return jsonify({"ok": True, "settings": settings})


@app.route("/api/dashboard/settings/<feature>", methods=["POST"])
def dashboard_save_feature(feature):
    """Persist dashboard settings without allowing one guild to overwrite another."""
    if not dashboard_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    target_file = FEATURE_FILES.get(feature)
    if target_file is None:
        return jsonify({"ok": False, "error": "Unknown feature"}), 404
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "The request body must be a JSON object"}), 400

    # DayZ uses its own servers[guild_id] format.
    if feature == "dayz":
        settings = payload.get("settings", payload)
        guild_id = str(payload.get("guild_id") or settings.get("guild_id", "")).strip()
        if not guild_id.isdigit():
            return jsonify({"ok": False, "error": "A valid guild_id is required"}), 400
        root = _read_config(target_file, {"servers": {}})
        servers = root.setdefault("servers", {})
        existing = servers.get(guild_id, {}) if isinstance(servers.get(guild_id), dict) else {}
        settings = dict(settings)
        if not str(settings.get("nitrado_api_token", "")) and existing.get("nitrado_api_token"):
            settings["nitrado_api_token"] = existing["nitrado_api_token"]
        if not str(settings.get("ftp_password", "")) and existing.get("ftp_password"):
            settings["ftp_password"] = existing["ftp_password"]
        settings.pop("api_token_configured", None)
        settings.pop("ftp_password_configured", None)
        settings["guild_id"] = guild_id
        servers[guild_id] = settings
        _write_config(target_file, root)
    elif feature in SERVER_SCOPED_FEATURES:
        guild_id = str(payload.get("guild_id", "")).strip()
        settings = payload.get("settings")
        if not guild_id.isdigit() or not isinstance(settings, dict):
            return jsonify({"ok": False, "error": "guild_id and settings are required"}), 400
        settings = dict(settings)
        settings["guild_id"] = guild_id
        _guild_feature_write(target_file, guild_id, settings)
    else:
        settings = payload.get("settings", payload)
        _write_config(target_file, settings)

    return jsonify({"ok": True, "feature": feature, "guild_id": str(payload.get("guild_id", "")), "message": f"{feature} settings saved for this server"})

def load_rules(guild_id=None) -> dict:
    if guild_id is not None:
        return _guild_feature_read(RULES_FILE, guild_id, {"menu": {}, "sections": {}})
    try:
        with open(RULES_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
            return data if "guilds" not in data else {"menu": {}, "sections": {}}
    except FileNotFoundError:
        return {"menu": {}, "sections": {}}
    except json.JSONDecodeError as error:
        print(f"rules.json is invalid: {error}")
        return {"menu": {}, "sections": {}}


def parse_colour(value: str, default: int = 0x991111) -> int:
    try:
        return int(str(value).replace("#", ""), 16)
    except (TypeError, ValueError):
        return default


class RuleSectionButton(discord.ui.Button):
    def __init__(self, section_key: str, section: dict, row: int):
        super().__init__(
            label=section.get("button_label", section_key.replace("_", " ").title()),
            emoji=section.get("button_emoji") or None,
            style=discord.ButtonStyle.danger,
            custom_id=f"pirates_rules:{section_key}",
            row=row
        )
        self.section_key = section_key

    async def callback(self, interaction: discord.Interaction):
        section = load_rules(interaction.guild_id).get("sections", {}).get(self.section_key)
        if section is None:
            await interaction.response.send_message(
                "❌ This rules section no longer exists.",
                ephemeral=True
            )
            return

        embed = discord.Embed(
            title=section.get("title", self.section_key.replace("_", " ").title()),
            description=section.get("description", "No rules have been added to this section."),
            colour=parse_colour(section.get("color", "991111"))
        )

        thumbnail_url = str(section.get("thumbnail_url", "")).strip()
        image_url = str(section.get("image_url", "")).strip()
        footer = str(section.get("footer", "🏴‍☠️ DayZ Discord Bot Rules")).strip()

        if thumbnail_url:
            embed.set_thumbnail(url=thumbnail_url)
        if image_url:
            embed.set_image(url=image_url)
        if footer:
            embed.set_footer(text=footer)

        await interaction.response.send_message(embed=embed, ephemeral=True)


class RulesMenuView(discord.ui.View):
    def __init__(self, guild_id=None):
        super().__init__(timeout=None)
        sections = load_rules(guild_id).get("sections", {})

        for index, (section_key, section) in enumerate(sections.items()):
            row = index // 5
            if row > 4:
                break
            self.add_item(RuleSectionButton(section_key, section, row))


@bot.command(name="rulesmenu")
@commands.has_permissions(administrator=True)
async def rules_menu(ctx: commands.Context):
    rules_data = load_rules(ctx.guild.id)
    menu = rules_data.get("menu", {})
    sections = rules_data.get("sections", {})

    if not sections:
        await ctx.send("❌ No rules sections exist. Add one in the dashboard first.")
        return

    embed = discord.Embed(
        title=menu.get("title", "🏴‍☠️ Pirates Server Rules"),
        description=menu.get("description", "Choose a rules section below."),
        colour=parse_colour(menu.get("color", "991111"))
    )

    thumbnail_url = str(menu.get("thumbnail_url", "")).strip()
    image_url = str(menu.get("image_url", "")).strip()
    footer = str(menu.get("footer", "")).strip()

    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if image_url:
        embed.set_image(url=image_url)
    if footer:
        embed.set_footer(text=footer)

    target_channel = ctx.channel
    channel_id = str(menu.get("channel_id", "")).strip()

    if channel_id:
        try:
            target_channel = ctx.guild.get_channel(int(channel_id))
        except ValueError:
            await ctx.send("❌ The rules channel ID is invalid.")
            return

        if target_channel is None:
            await ctx.send("❌ I could not find the selected rules channel.")
            return

    message = await target_channel.send(embed=embed, view=RulesMenuView(guild_id))
    menu["message_id"] = str(message.id)

    with open(RULES_FILE, "w", encoding="utf-8") as file:
        json.dump(rules_data, file, indent=4, ensure_ascii=False)

    if target_channel.id != ctx.channel.id:
        await ctx.send(f"✅ Rules menu posted in {target_channel.mention}.")


@rules_menu.error
async def rules_menu_error(ctx: commands.Context, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ Only administrators can post the rules menu.")
        return
    raise error
# ------------------- GIVEAWAY VIEW -------------------
class GiveawayView(discord.ui.View):
    def __init__(self, duration: int, prize: str, author=None, winner_count: int = 1):
        super().__init__(timeout=duration)
        self.entries = []
        self.prize = prize
        self.author = author
        self.winner_count = max(1, int(winner_count))
        self.message = None

    @discord.ui.button(
        label="Enter Giveaway 🎉",
        style=discord.ButtonStyle.green,
        custom_id="pirates:giveaway_enter"
    )
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id in self.entries:
            await interaction.response.send_message("❌ You already entered!", ephemeral=True)
        else:
            self.entries.append(interaction.user.id)
            await interaction.response.send_message("✅ You entered the giveaway!", ephemeral=True)

    async def on_timeout(self):
        if not self.message:
            return
        if not self.entries:
            await self.message.edit(content=f"🎉 Giveaway for **{self.prize}** ended! No entries 😢", view=None)
            return
        selected_ids = random.sample(
            self.entries,
            k=min(self.winner_count, len(self.entries))
        )
        winner_mentions = []
        winners = []
        for winner_id in selected_ids:
            winner = self.message.guild.get_member(winner_id)
            winners.append(winner)
            winner_mentions.append(winner.mention if winner else f"<@{winner_id}>")

        await self.message.edit(
            content=(
                f"🎉 Giveaway for **{self.prize}** ended! "
                f"Winner{'s' if len(winner_mentions) != 1 else ''}: "
                + ", ".join(winner_mentions)
            ),
            view=None
        )
        for winner in winners:
            if winner:
                try:
                    await winner.send(
                        f"🎉 Congrats! You won the giveaway for **{self.prize}** "
                        f"in {self.message.guild.name}!"
                    )
                except discord.HTTPException:
                    pass
  
 # ------------------- POLL -------------------
class PollView(discord.ui.View):
    def __init__(self, question):
        super().__init__(timeout=None)  # Never timeout unless you want
        self.question = question
        self.votes = {"yes": [], "no": []}  # Track user IDs

    async def update_message(self, interaction: discord.Interaction):
        yes_count = len(self.votes["yes"])
        no_count = len(self.votes["no"])
        embed = discord.Embed(
            title="📊 Poll",
            description=f"**{self.question}**",
            color=discord.Color.blurple()
        )
        embed.add_field(name="✅ Yes", value=str(yes_count), inline=True)
        embed.add_field(name="❌ No", value=str(no_count), inline=True)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="✅ Yes", style=discord.ButtonStyle.green, custom_id="pirates:poll_yes")
    async def yes_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id in self.votes["yes"]:
            return await interaction.response.send_message("You already voted ✅", ephemeral=True)
        if interaction.user.id in self.votes["no"]:
            self.votes["no"].remove(interaction.user.id)
        self.votes["yes"].append(interaction.user.id)
        await self.update_message(interaction)

    @discord.ui.button(label="❌ No", style=discord.ButtonStyle.red, custom_id="pirates:poll_no")
    async def no_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id in self.votes["no"]:
            return await interaction.response.send_message("You already voted ❌", ephemeral=True)
        if interaction.user.id in self.votes["yes"]:
            self.votes["yes"].remove(interaction.user.id)
        self.votes["no"].append(interaction.user.id)
        await self.update_message(interaction)

#Slash command
@tree.command(name="poll", description="Create a simple yes/no poll")
@app_commands.describe(question="Your poll question")
async def poll(interaction: discord.Interaction, question: str):
    view = PollView(question)
    embed = discord.Embed(
        title="📊 Poll",
        description=f"**{question}**",
        color=discord.Color.blurple()
    )
    embed.add_field(name="✅ Yes", value="0", inline=True)
    embed.add_field(name="❌ No", value="0", inline=True)
    await interaction.response.send_message(embed=embed, view=view)

# ------------------- 8 ball -------------------
# 8-ball answers
EIGHT_BALL_ANSWERS = [
    "Yes ✅", "No ❌", "Maybe 🤔", "Definitely 😎", 
    "Absolutely not 🙅‍♂️", "Ask again later ⏳", "It is certain ✔️", "Very doubtful 😬"
]

# /8ball with GIF animation
@tree.command(name="8ball", description="Ask the magic 8-ball a question")
@app_commands.describe(question="Your question for the 8-ball")
async def eight_ball(interaction: discord.Interaction, question: str):
    await interaction.response.defer()  # Let Discord know we're thinking

    # GIF URL for 8-ball shaking
    shake_gif_url = "https://media.giphy.com/media/3o6ZsXjFZqROc7t3xy/giphy.gif"  # Replace with a cool 8-ball GIF if you want

    # Send the initial embed with the shaking GIF
    embed = discord.Embed(
        title="🎱 Magic 8-Ball",
        description="Shaking the 8-ball...",
        color=discord.Color.blue()
    )
    embed.set_image(url=shake_gif_url)
    msg = await interaction.followup.send(embed=embed)

    # Wait a few seconds to simulate shaking
    await asyncio.sleep(3)

    # Pick a random answer
    answer = random.choice(EIGHT_BALL_ANSWERS)

    # Edit the embed to reveal the answer
    result_embed = discord.Embed(
        title="🎱 Magic 8-Ball",
        description=f"**Question:** {question}\n**Answer:** {answer}",
        color=discord.Color.green()
    )
    result_embed.set_thumbnail(url="https://upload.wikimedia.org/wikipedia/commons/8/8b/Magic_eight_ball.png")
    await msg.edit(embed=result_embed)
    
    # ------------------- PIRATE JACK SPARROW -------------------
@tree.command(name="pirate", description="Show a picture of Captain Jack Sparrow 🏴‍☠️")
async def pirate(interaction: discord.Interaction):
    # Example image URL (Jack Sparrow)
    image_url = "https://th.bing.com/th/id/OIP.FtCQVH4TWNF5EpU3XykJNQHaFj?w=205&h=180&c=7&r=0&o=7&pid=1.7&rm=3"

    embed = discord.Embed(
        title="🏴‍☠️ Captain Jack Sparrow",
        description="Savvy?",
        color=discord.Color.gold()
    )
    embed.set_image(url=image_url)

    await interaction.response.send_message(embed=embed)

# ------------------- GIVEAWAY SLASH COMMAND -------------------
@tree.command(name="giveaway", description="Start a giveaway")
@app_commands.describe(duration="Duration in seconds", prize="Prize for the giveaway")
@app_commands.checks.has_permissions(administrator=True)
async def giveaway(interaction: discord.Interaction, duration: int, prize: str):
    view = GiveawayView(duration, prize, interaction.user)
    await interaction.response.send_message(
        f"🎉 **GIVEAWAY STARTED** 🎉\nPrize: **{prize}**\nEnds in {duration} seconds!\nClick below to enter!",
        view=view
    )
    view.message = await interaction.original_response()
    
    # ------------------- EMBED COMMAND -------------------
@tree.command(name="embed", description="Create a custom embed message")
@app_commands.describe(
    title="Title of the embed",
    description="Description/content of the embed",
    color="Hex color code (optional, e.g., #FF0000)"
)
async def embed(interaction: discord.Interaction, title: str, description: str, color: str = "#00FF00"):
    # Check if the user has permission to manage messages (optional)
    if not interaction.user.guild_permissions.manage_messages:
        return await interaction.response.send_message("❌ You need Manage Messages permission to use this.", ephemeral=True)
    
    # Convert hex color string to Discord color
    try:
        color_value = int(color.strip("#"), 16)
        embed_color = discord.Color(color_value)
    except:
        embed_color = discord.Color.green()

    embed = discord.Embed(
        title=title,
        description=description,
        color=embed_color
    )
    
    await interaction.response.send_message(embed=embed)



# ------------------- STAFF CHECK (ADDED) -------------------
def is_staff():
    async def predicate(interaction: discord.Interaction):
        if interaction.user.guild_permissions.administrator:
            return True
        user_roles = [role.name for role in interaction.user.roles]
        return any(r in STAFF_ROLES for r in user_roles)
    return app_commands.check(predicate)

# ------------------- JSON HELPERS -------------------
def _persistent_json_path(file):
    path = os.fspath(file)
    if os.path.isabs(path):
        return path
    return os.path.join(BOT_CONFIG_DIR, path)

def load_json(file, default):
    path = _persistent_json_path(file)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default

def save_json(file, data):
    path = _persistent_json_path(file)
    os.makedirs(os.path.dirname(path) or BOT_CONFIG_DIR, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(temporary, path)

def _bank_root():
    """
    Economy balances are strictly isolated per Discord guild.

    New format:
    {
        "guilds": {
            "<guild_id>": {
                "users": {
                    "<discord_user_id>": {
                        "wallet": 0,
                        "bank": 0,
                        "last_daily": None
                    }
                }
            }
        }
    }

    Any old flat/global bank.json data is preserved under legacy_global once,
    but it is never used as a live balance for any guild.
    """
    data = load_json("bank.json", {"guilds": {}})

    if not isinstance(data, dict):
        data = {"guilds": {}}

    if "guilds" not in data:
        legacy = {
            str(key): value
            for key, value in data.items()
            if isinstance(value, dict)
        }
        data = {
            "guilds": {},
            "legacy_global": legacy
        }
        save_json("bank.json", data)

    data.setdefault("guilds", {})
    return data


def get_bank(guild_id):
    guild_id = str(guild_id or "").strip()
    if not guild_id:
        return {}

    root = _bank_root()
    guild_data = root["guilds"].setdefault(
        guild_id,
        {"users": {}}
    )
    users = guild_data.setdefault("users", {})

    if not isinstance(users, dict):
        users = {}
        guild_data["users"] = users

    return users


def save_bank(guild_id, users):
    guild_id = str(guild_id or "").strip()
    if not guild_id:
        raise ValueError("A guild_id is required for economy data.")

    root = _bank_root()
    root["guilds"].setdefault(
        guild_id,
        {"users": {}}
    )["users"] = users
    save_json("bank.json", root)


def update_bank(guild_id, user_id, change=0, bank=False):
    users = get_bank(guild_id)
    uid = str(user_id)
    users.setdefault(
        uid,
        {"wallet": 0, "bank": 0, "last_daily": None}
    )
    key = "bank" if bank else "wallet"
    users[uid][key] = int(users[uid].get(key, 0)) + int(change)
    save_bank(guild_id, users)

def get_welcome_settings():
    return load_json("welcome.json", {})

def update_welcome_settings(data):
    save_json("welcome.json", data)

def get_reaction_roles():
    return load_json("reaction_roles.json", {})

def update_reaction_roles(data):
    save_json("reaction_roles.json", data)
    
def get_command_access(guild_id, command_name):
    data = load_json(COMMAND_PERMISSIONS_FILE, {"guilds": {}})
    commands_data = data.get("guilds", {}).get(str(guild_id), {}).get("commands", {})
    raw = commands_data.get(str(command_name).lower(), "everyone")
    if isinstance(raw, str):
        return {"enabled": raw != "disabled", "access": "staff" if raw == "staff" else "everyone", "role_ids": [], "channel_ids": []}
    if not isinstance(raw, dict):
        raw = {}
    access = str(raw.get("access", "everyone")).lower()
    if access not in {"everyone", "staff", "roles"}:
        access = "everyone"
    return {"enabled": bool(raw.get("enabled", True)), "access": access,
            "role_ids": [str(v) for v in raw.get("role_ids", [])],
            "channel_ids": [str(v) for v in raw.get("channel_ids", [])]}


def member_is_command_staff(member):
    if member is None:
        return False
    if member.guild_permissions.administrator:
        return True
    member_role_names = {role.name.lower() for role in member.roles}
    return any(role_name.lower() in member_role_names for role_name in STAFF_ROLES)


def command_rule_denial(guild_id, command_name, member, channel_id):
    rule = get_command_access(guild_id, command_name)
    if not rule["enabled"]:
        return "This command is disabled in this server."
    if rule["channel_ids"] and str(channel_id) not in set(rule["channel_ids"]):
        return "This command can only be used in its configured channels."
    if rule["access"] == "staff" and not member_is_command_staff(member):
        return "This command is restricted to staff."
    if rule["access"] == "roles":
        allowed = set(rule["role_ids"])
        member_roles = {str(role.id) for role in getattr(member, "roles", [])}
        if not allowed or not allowed.intersection(member_roles):
            return "You do not have a role allowed to use this command."
    return None


@bot.check
async def check_prefix_command_permissions(ctx):
    if ctx.guild is None or ctx.command is None:
        return True
    command_name = ctx.command.qualified_name.split(" ")[0].lower()
    denial = command_rule_denial(ctx.guild.id, command_name, ctx.author, ctx.channel.id)
    if denial:
        await ctx.send("❌ " + denial)
        return False
    return True


async def check_slash_command_permissions(interaction):
    if interaction.guild is None or interaction.command is None:
        return True
    command_name = str(interaction.command.name).lower()
    denial = command_rule_denial(interaction.guild.id, command_name, interaction.user, interaction.channel_id)
    if denial:
        if not interaction.response.is_done():
            await interaction.response.send_message("❌ " + denial, ephemeral=True)
        return False
    return True


bot.tree.interaction_check = check_slash_command_permissions


# =========================================================
# LOGGING ENGINE
# =========================================================

MAX_LOGS_PER_GUILD = 5000


def save_guild_log(
    guild_id,
    log_type,
    data
):
    logs_data = load_json(
        LOGS_FILE,
        {
            "guilds": {}
        }
    )

    if not isinstance(logs_data, dict):
        logs_data = {
            "guilds": {}
        }

    guilds = logs_data.setdefault(
        "guilds",
        {}
    )

    guild_logs = guilds.setdefault(
        str(guild_id),
        []
    )

    if not isinstance(guild_logs, list):
        guild_logs = []
        guilds[str(guild_id)] = guild_logs

    entry = {
        "id": secrets.token_hex(8),
        "type": str(log_type),
        "timestamp": time.time(),
        "data": data
    }

    guild_logs.append(
        entry
    )

    if len(guild_logs) > MAX_LOGS_PER_GUILD:
        guilds[str(guild_id)] = guild_logs[
            -MAX_LOGS_PER_GUILD:
        ]

    save_json(
        LOGS_FILE,
        logs_data
    )   
    # =========================================================
# MESSAGE LOG EVENTS
# =========================================================

@bot.event
async def on_message_delete(
    message: discord.Message
):
    if not message.guild:
        return

    if message.author.bot:
        return

    attachments = [
        attachment.url
        for attachment in message.attachments
    ]

    save_guild_log(
        message.guild.id,
        "message_delete",
        {
            "user_id": str(message.author.id),
            "user_name": str(message.author),
            "display_name": message.author.display_name,
            "channel_id": str(message.channel.id),
            "channel_name": getattr(
                message.channel,
                "name",
                "Unknown"
            ),
            "message": message.content[:2000],
            "attachments": attachments,
            "message_id": str(message.id)
        }
    )


@bot.event
async def on_message_edit(
    before: discord.Message,
    after: discord.Message
):
    if not before.guild:
        return

    if before.author.bot:
        return

    if before.content == after.content:
        return

    save_guild_log(
        before.guild.id,
        "message_edit",
        {
            "user_id": str(before.author.id),
            "user_name": str(before.author),
            "display_name": before.author.display_name,
            "channel_id": str(before.channel.id),
            "channel_name": getattr(
                before.channel,
                "name",
                "Unknown"
            ),
            "before": before.content[:2000],
            "after": after.content[:2000],
            "message_id": str(before.id),
            "jump_url": after.jump_url
        }
    )
    # =========================================================
# MEMBER JOIN / LEAVE LOGS
# =========================================================

@bot.event
async def on_member_join(member: discord.Member):
    save_guild_log(
        member.guild.id,
        "member_join",
        {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "joined_at": (
                member.joined_at.isoformat()
                if member.joined_at
                else None
            ),
            "created_at": (
                member.created_at.isoformat()
            ),
            "bot": member.bot
        }
    )


@bot.event
async def on_member_remove(member: discord.Member):
    save_guild_log(
        member.guild.id,
        "member_leave",
        {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "joined_at": (
                member.joined_at.isoformat()
                if member.joined_at
                else None
            ),
            "bot": member.bot
        }
    )
@bot.event
async def on_member_update(
    before: discord.Member,
    after: discord.Member
):
    if before.display_name != after.display_name:
        save_guild_log(
            after.guild.id,
            "nickname_change",
            {
                "user_id": str(after.id),
                "user_name": str(after),
                "before": before.display_name,
                "after": after.display_name
            }
        )

# =========================================================
# EXTRA SERVER AUDIT LOG EVENTS
# =========================================================

@bot.event
async def on_guild_channel_create(channel):
    save_guild_log(
        channel.guild.id,
        "channel_create",
        {
            "channel_id": str(channel.id),
            "channel_name": channel.name,
            "channel_type": str(channel.type)
        }
    )


@bot.event
async def on_guild_channel_delete(channel):
    save_guild_log(
        channel.guild.id,
        "channel_delete",
        {
            "channel_id": str(channel.id),
            "channel_name": channel.name,
            "channel_type": str(channel.type)
        }
    )


@bot.event
async def on_guild_role_create(role):
    save_guild_log(
        role.guild.id,
        "role_create",
        {
            "role_id": str(role.id),
            "role_name": role.name
        }
    )


@bot.event
async def on_guild_role_delete(role):
    save_guild_log(
        role.guild.id,
        "role_delete",
        {
            "role_id": str(role.id),
            "role_name": role.name
        }
    )


@bot.event
async def on_voice_state_update(member, before, after):
    if bot.user and member.id == bot.user.id:
        print(
            "BOT VOICE STATE UPDATE:",
            "before=", before.channel.id if before.channel else None,
            "after=", after.channel.id if after.channel else None,
        )
    before_id = str(before.channel.id) if before.channel else ""
    after_id = str(after.channel.id) if after.channel else ""

    if before_id == after_id:
        return

    if before.channel is None and after.channel is not None:
        log_type = "voice_join"
    elif before.channel is not None and after.channel is None:
        log_type = "voice_leave"
    else:
        log_type = "voice_move"

    save_guild_log(
        member.guild.id,
        log_type,
        {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "before_channel_id": before_id,
            "before_channel_name": before.channel.name if before.channel else "",
            "after_channel_id": after_id,
            "after_channel_name": after.channel.name if after.channel else ""
        }
    )


# =========================================================
# PIRATE JOB SYSTEM
# =========================================================

DEFAULT_PIRATE_JOBS = {
    "deckhand": {
        "name": "Deckhand",
        "emoji": "⚓",
        "description": "Maintain the ship and keep the decks seaworthy.",
        "min_pay": 100,
        "max_pay": 250,
        "risk": 0,
        "enabled": True
    },
    "fisherman": {
        "name": "Fisherman",
        "emoji": "🎣",
        "description": "Catch food and valuable sea creatures.",
        "min_pay": 150,
        "max_pay": 350,
        "risk": 5,
        "enabled": True
    },
    "merchant": {
        "name": "Merchant",
        "emoji": "🪙",
        "description": "Trade cargo between ports for profit.",
        "min_pay": 250,
        "max_pay": 500,
        "risk": 10,
        "enabled": True
    },
    "navigator": {
        "name": "Navigator",
        "emoji": "🧭",
        "description": "Guide pirate ships safely across dangerous waters.",
        "min_pay": 300,
        "max_pay": 600,
        "risk": 15,
        "enabled": True
    },
    "treasure_hunter": {
        "name": "Treasure Hunter",
        "emoji": "🗺️",
        "description": "Search lost islands for buried treasure.",
        "min_pay": 400,
        "max_pay": 900,
        "risk": 25,
        "enabled": True
    },
    "privateer": {
        "name": "Privateer",
        "emoji": "⚔️",
        "description": "Hunt enemy vessels under a captain's command.",
        "min_pay": 600,
        "max_pay": 1300,
        "risk": 35,
        "enabled": True
    }
}


def load_jobs_config():
    data = load_json(
        JOBS_CONFIG_FILE,
        {
            "guilds": {}
        }
    )

    if not isinstance(data, dict):
        data = {
            "guilds": {}
        }

    data.setdefault("guilds", {})

    return data


def save_jobs_config(data):
    save_json(
        JOBS_CONFIG_FILE,
        data
    )


def get_guild_jobs_config(guild_id):
    data = load_jobs_config()
    guild_id = str(guild_id)

    guild_settings = data["guilds"].setdefault(
        guild_id,
        {
            "enabled": True,
            "daily_cooldown": 86400,
            "xp_min": 20,
            "xp_max": 45,
            "level_pay_bonus": 25,
            "jobs": DEFAULT_PIRATE_JOBS.copy()
        }
    )

    guild_settings.setdefault("enabled", True)
    guild_settings.setdefault("daily_cooldown", 86400)
    guild_settings.setdefault("xp_min", 20)
    guild_settings.setdefault("xp_max", 45)
    guild_settings.setdefault("level_pay_bonus", 25)
    guild_settings.setdefault(
        "jobs",
        DEFAULT_PIRATE_JOBS.copy()
    )

    if not isinstance(guild_settings["jobs"], dict):
        guild_settings["jobs"] = DEFAULT_PIRATE_JOBS.copy()

    save_jobs_config(data)

    return guild_settings


def load_jobs_users():
    data = load_json(
        JOBS_USERS_FILE,
        {
            "guilds": {}
        }
    )

    if not isinstance(data, dict):
        data = {
            "guilds": {}
        }

    data.setdefault("guilds", {})

    return data


def save_jobs_users(data):
    save_json(
        JOBS_USERS_FILE,
        data
    )


def job_level_requirement(level):
    return max(
        100,
        int(level) * 100
    )


def job_progress_bar(current_xp, required_xp):
    if required_xp <= 0:
        return "⬜" * 10

    filled = min(
        10,
        int((current_xp / required_xp) * 10)
    )

    return "🟥" * filled + "⬛" * (10 - filled)


def seconds_until_job_ready(last_worked, cooldown):
    if not last_worked:
        return 0

    try:
        last_timestamp = float(last_worked)
    except (TypeError, ValueError):
        return 0

    elapsed = time.time() - last_timestamp

    return max(
        0,
        int(cooldown - elapsed)
    )


def format_job_cooldown(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    parts = []

    if hours:
        parts.append(f"{hours}h")

    if minutes:
        parts.append(f"{minutes}m")

    if seconds or not parts:
        parts.append(f"{seconds}s")

    return " ".join(parts)


# ---------------------------------------------------------
# /jobs
# ---------------------------------------------------------

@tree.command(
    name="jobs",
    description="View the pirate jobs available in this server"
)
async def jobs_command(
    interaction: discord.Interaction
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    settings = get_guild_jobs_config(
        interaction.guild.id
    )

    if not settings.get("enabled", True):
        await interaction.response.send_message(
            "❌ The pirate jobs system is disabled in this server.",
            ephemeral=True
        )
        return

    available_jobs = [
        (job_key, job)
        for job_key, job in settings.get("jobs", {}).items()
        if job.get("enabled", True)
    ]

    embed = discord.Embed(
        title="🏴‍☠️ Pirate Careers",
        description=(
            "Choose your place aboard the fleet with "
            "`/choosejob`.\n\n"
            "Higher-risk jobs may earn more treasure, "
            "but a failed voyage can cost you gold."
        ),
        colour=discord.Colour.dark_red()
    )

    if not available_jobs:
        embed.description = (
            "No pirate jobs are currently available."
        )

    for job_key, job in available_jobs:
        embed.add_field(
            name=(
                f"{job.get('emoji', '⚓')} "
                f"{job.get('name', job_key.title())}"
            ),
            value=(
                f"{job.get('description', 'No description')}\n"
                f"**Pay:** ${int(job.get('min_pay', 0)):,}"
                f"–${int(job.get('max_pay', 0)):,}\n"
                f"**Risk:** {int(job.get('risk', 0))}%\n"
                f"**Job ID:** `{job_key}`"
            ),
            inline=False
        )

    embed.set_footer(
        text="DayZ Discord Bot • Choose wisely, matey."
    )

    await interaction.response.send_message(
        embed=embed
    )


# ---------------------------------------------------------
# /choosejob
# ---------------------------------------------------------

@tree.command(
    name="choosejob",
    description="Choose your pirate career"
)
@app_commands.describe(
    job="Job ID shown in /jobs"
)
async def choosejob(
    interaction: discord.Interaction,
    job: str
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    settings = get_guild_jobs_config(
        interaction.guild.id
    )

    if not settings.get("enabled", True):
        await interaction.response.send_message(
            "❌ The pirate jobs system is disabled.",
            ephemeral=True
        )
        return

    job_key = (
        str(job)
        .strip()
        .lower()
        .replace(" ", "_")
    )

    job_data = settings.get(
        "jobs",
        {}
    ).get(job_key)

    if not job_data or not job_data.get("enabled", True):
        await interaction.response.send_message(
            "❌ That pirate job does not exist or is disabled. "
            "Use `/jobs` to see the available jobs.",
            ephemeral=True
        )
        return

    users_data = load_jobs_users()
    guild_users = users_data["guilds"].setdefault(
        str(interaction.guild.id),
        {}
    )

    existing = guild_users.get(
        str(interaction.user.id),
        {}
    )

    guild_users[str(interaction.user.id)] = {
        "job": job_key,
        "level": max(
            1,
            int(existing.get("level", 1))
        ),
        "xp": max(
            0,
            int(existing.get("xp", 0))
        ),
        "total_earned": max(
            0,
            int(existing.get("total_earned", 0))
        ),
        "successful_jobs": max(
            0,
            int(existing.get("successful_jobs", 0))
        ),
        "failed_jobs": max(
            0,
            int(existing.get("failed_jobs", 0))
        ),
        "last_worked": existing.get(
            "last_worked"
        )
    }

    save_jobs_users(users_data)

    embed = discord.Embed(
        title="⚓ New Pirate Career",
        description=(
            f"{interaction.user.mention}, you are now a "
            f"**{job_data.get('name', job_key.title())}**!"
        ),
        colour=discord.Colour.dark_red()
    )

    embed.add_field(
        name="Role",
        value=(
            f"{job_data.get('emoji', '⚓')} "
            f"{job_data.get('name', job_key.title())}"
        ),
        inline=True
    )

    embed.add_field(
        name="Possible pay",
        value=(
            f"${int(job_data.get('min_pay', 0)):,}"
            f"–${int(job_data.get('max_pay', 0)):,}"
        ),
        inline=True
    )

    embed.add_field(
        name="Voyage risk",
        value=f"{int(job_data.get('risk', 0))}%",
        inline=True
    )

    await interaction.response.send_message(
        embed=embed
    )


# ---------------------------------------------------------
# /jobwork
# ---------------------------------------------------------

@tree.command(
    name="jobwork",
    description="Complete a voyage for your pirate job"
)
async def jobwork(
    interaction: discord.Interaction
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    await interaction.response.defer()

    settings = get_guild_jobs_config(
        interaction.guild.id
    )

    if not settings.get("enabled", True):
        await interaction.followup.send(
            "❌ The pirate jobs system is disabled.",
            ephemeral=True
        )
        return

    users_data = load_jobs_users()
    guild_users = users_data["guilds"].setdefault(
        str(interaction.guild.id),
        {}
    )

    user_id = str(interaction.user.id)
    user_data = guild_users.get(user_id)

    if not user_data:
        await interaction.followup.send(
            "❌ You do not have a pirate job. "
            "Use `/jobs` and `/choosejob` first.",
            ephemeral=True
        )
        return

    job_key = user_data.get("job")
    job_data = settings.get(
        "jobs",
        {}
    ).get(job_key)

    if not job_data or not job_data.get("enabled", True):
        await interaction.followup.send(
            "❌ Your selected job is no longer available.",
            ephemeral=True
        )
        return

    cooldown = max(
        0,
        int(settings.get("daily_cooldown", 86400))
    )

    remaining = seconds_until_job_ready(
        user_data.get("last_worked"),
        cooldown
    )

    if remaining > 0:
        await interaction.followup.send(
            "⏳ Your crew is still recovering from the last voyage. "
            f"Try again in **{format_job_cooldown(remaining)}**.",
            ephemeral=True
        )
        return

    level = max(
        1,
        int(user_data.get("level", 1))
    )

    base_pay = random.randint(
        int(job_data.get("min_pay", 0)),
        int(job_data.get("max_pay", 0))
    )

    level_bonus = (
        level
        * int(settings.get("level_pay_bonus", 25))
    )

    reward = max(
        0,
        base_pay + level_bonus
    )

    risk = max(
        0,
        min(
            100,
            int(job_data.get("risk", 0))
        )
    )

    failed = (
        risk > 0
        and random.randint(1, 100) <= risk
    )

    user_data["last_worked"] = time.time()

    if failed:
        loss = min(
            reward,
            get_bank(interaction.guild_id).get(
                user_id,
                {}
            ).get(
                "wallet",
                0
            )
        )

        if loss > 0:
            update_bank(
                interaction.guild_id,
                interaction.user.id,
                -loss
            )

        user_data["failed_jobs"] = (
            int(user_data.get("failed_jobs", 0))
            + 1
        )

        embed = discord.Embed(
            title="🌊 Voyage Failed",
            description=(
                f"{interaction.user.mention}, disaster struck "
                f"during your voyage as a "
                f"**{job_data.get('name', job_key.title())}**."
            ),
            colour=discord.Colour.red()
        )

        embed.add_field(
            name="Treasure lost",
            value=f"${loss:,}",
            inline=True
        )

        embed.add_field(
            name="Risk",
            value=f"{risk}%",
            inline=True
        )

    else:
        update_bank(
            interaction.guild_id,
            interaction.user.id,
            reward
        )

        xp_min = max(
            1,
            int(settings.get("xp_min", 20))
        )

        xp_max = max(
            xp_min,
            int(settings.get("xp_max", 45))
        )

        gained_xp = random.randint(
            xp_min,
            xp_max
        )

        user_data["xp"] = (
            int(user_data.get("xp", 0))
            + gained_xp
        )

        user_data["total_earned"] = (
            int(user_data.get("total_earned", 0))
            + reward
        )

        user_data["successful_jobs"] = (
            int(user_data.get("successful_jobs", 0))
            + 1
        )

        levels_gained = 0

        while (
            user_data["xp"]
            >= job_level_requirement(
                user_data["level"]
            )
        ):
            user_data["xp"] -= job_level_requirement(
                user_data["level"]
            )

            user_data["level"] += 1
            levels_gained += 1

        embed = discord.Embed(
            title="🏴‍☠️ Voyage Complete",
            description=(
                f"{interaction.user.mention} completed a voyage "
                f"as a **{job_data.get('name', job_key.title())}**."
            ),
            colour=discord.Colour.gold()
        )

        embed.add_field(
            name="Treasure earned",
            value=f"${reward:,}",
            inline=True
        )

        embed.add_field(
            name="Experience",
            value=f"+{gained_xp} XP",
            inline=True
        )

        embed.add_field(
            name="Current level",
            value=str(user_data["level"]),
            inline=True
        )

        if levels_gained:
            embed.add_field(
                name="🎉 Promotion",
                value=(
                    f"You gained **{levels_gained}** level"
                    f"{'s' if levels_gained != 1 else ''}!"
                ),
                inline=False
            )

    guild_users[user_id] = user_data
    save_jobs_users(users_data)

    await interaction.followup.send(
        embed=embed
    )


# ---------------------------------------------------------
# /jobinfo
# ---------------------------------------------------------

@tree.command(
    name="jobinfo",
    description="View your pirate career progress"
)
@app_commands.describe(
    user="Member to inspect, or leave blank for yourself"
)
async def jobinfo(
    interaction: discord.Interaction,
    user: discord.Member | None = None
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    target = user or interaction.user

    settings = get_guild_jobs_config(
        interaction.guild.id
    )

    users_data = load_jobs_users()
    user_data = (
        users_data.get("guilds", {})
        .get(str(interaction.guild.id), {})
        .get(str(target.id))
    )

    if not user_data:
        await interaction.response.send_message(
            f"❌ {target.mention} does not have a pirate job.",
            ephemeral=True
        )
        return

    job_key = user_data.get("job")
    job_data = settings.get(
        "jobs",
        {}
    ).get(
        job_key,
        {
            "name": job_key.title(),
            "emoji": "⚓",
            "min_pay": 0,
            "max_pay": 0,
            "risk": 0
        }
    )

    level = max(
        1,
        int(user_data.get("level", 1))
    )

    current_xp = max(
        0,
        int(user_data.get("xp", 0))
    )

    required_xp = job_level_requirement(
        level
    )

    embed = discord.Embed(
        title="📜 Pirate Career Record",
        description=target.mention,
        colour=discord.Colour.dark_red()
    )

    embed.set_thumbnail(
        url=target.display_avatar.url
    )

    embed.add_field(
        name="Career",
        value=(
            f"{job_data.get('emoji', '⚓')} "
            f"{job_data.get('name', job_key.title())}"
        ),
        inline=True
    )

    embed.add_field(
        name="Level",
        value=str(level),
        inline=True
    )

    embed.add_field(
        name="Risk",
        value=f"{int(job_data.get('risk', 0))}%",
        inline=True
    )

    embed.add_field(
        name="Experience",
        value=(
            f"{current_xp}/{required_xp} XP\n"
            f"{job_progress_bar(current_xp, required_xp)}"
        ),
        inline=False
    )

    embed.add_field(
        name="Total treasure earned",
        value=f"${int(user_data.get('total_earned', 0)):,}",
        inline=True
    )

    embed.add_field(
        name="Successful voyages",
        value=str(
            int(user_data.get("successful_jobs", 0))
        ),
        inline=True
    )

    embed.add_field(
        name="Failed voyages",
        value=str(
            int(user_data.get("failed_jobs", 0))
        ),
        inline=True
    )

    await interaction.response.send_message(
        embed=embed
    )


# ---------------------------------------------------------
# /jobleaderboard
# ---------------------------------------------------------

@tree.command(
    name="jobleaderboard",
    description="View the server's top pirate workers"
)
async def jobleaderboard(
    interaction: discord.Interaction
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    users_data = load_jobs_users()

    guild_users = (
        users_data.get("guilds", {})
        .get(str(interaction.guild.id), {})
    )

    ranked = sorted(
        guild_users.items(),
        key=lambda item: (
            int(item[1].get("level", 1)),
            int(item[1].get("total_earned", 0))
        ),
        reverse=True
    )[:10]

    embed = discord.Embed(
        title="🏆 Pirate Jobs Leaderboard",
        colour=discord.Colour.gold()
    )

    if not ranked:
        embed.description = (
            "No pirate workers have started a career yet."
        )

    settings = get_guild_jobs_config(
        interaction.guild.id
    )

    for position, (user_id, user_data) in enumerate(
        ranked,
        start=1
    ):
        member = interaction.guild.get_member(
            int(user_id)
        )

        member_name = (
            member.display_name
            if member
            else f"Unknown Pirate ({user_id})"
        )

        job_key = user_data.get(
            "job",
            "unknown"
        )

        job_data = settings.get(
            "jobs",
            {}
        ).get(
            job_key,
            {
                "name": job_key.title(),
                "emoji": "⚓"
            }
        )

        embed.add_field(
            name=f"#{position} — {member_name}",
            value=(
                f"{job_data.get('emoji', '⚓')} "
                f"**{job_data.get('name', job_key.title())}**\n"
                f"Level {int(user_data.get('level', 1))} • "
                f"${int(user_data.get('total_earned', 0)):,} earned"
            ),
            inline=False
        )

    await interaction.response.send_message(
        embed=embed
    )

# ---------- JSON HELPERS ----------
def load_jobs():
    try:
        with open(JOB_FILE, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

def save_jobs(data):
    with open(JOB_FILE, "w") as f:
        json.dump(data, f, indent=4)

def load_activity():
    try:
        with open(ACTIVITY_FILE, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

def save_activity(data):
    with open(ACTIVITY_FILE, "w") as f:
        json.dump(data, f, indent=4)
        
@bot.check
async def check_prefix_command_permissions(
    ctx
):
    if ctx.guild is None:
        return True

    if ctx.command is None:
        return True

    command_name = (
        ctx.command.qualified_name
        .split(" ")[0]
        .lower()
    )

    access = get_command_access(
        ctx.guild.id,
        command_name
    )

    if access == "disabled":
        await ctx.send(
            "❌ This command is disabled in this server."
        )
        return False

    if access == "staff":
        if not member_is_command_staff(
            ctx.author
        ):
            await ctx.send(
                "❌ This command is restricted to staff."
            )
            return False

    return True


async def check_slash_command_permissions(
    interaction
):
    if interaction.guild is None:
        return True

    command = interaction.command

    if command is None:
        return True

    command_name = str(
        command.name
    ).lower()

    access = get_command_access(
        interaction.guild.id,
        command_name
    )

    if access == "disabled":
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "❌ This command is disabled in this server.",
                ephemeral=True
            )
        return False

    if access == "staff":
        if not member_is_command_staff(
            interaction.user
        ):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ This command is restricted to staff.",
                    ephemeral=True
                )
            return False

    return True


bot.tree.interaction_check = (
    check_slash_command_permissions
)
    


# =========================================================
# XBOX / OPENXBL INTEGRATION
# =========================================================

def _xbox_load_links():
    data = load_json(
        XBOX_PLAYERS_FILE,
        {"guilds": {}}
    )
    if not isinstance(data, dict):
        data = {"guilds": {}}
    data.setdefault("guilds", {})
    return data


def _xbox_save_links(data):
    save_json(
        XBOX_PLAYERS_FILE,
        data
    )


def _xbox_get_link(guild_id, discord_user_id):
    root = _xbox_load_links()
    return (
        root.get("guilds", {})
        .get(str(guild_id), {})
        .get(str(discord_user_id))
    )


def _xbox_set_link(guild_id, discord_user_id, profile):
    root = _xbox_load_links()
    guilds = root.setdefault("guilds", {})
    guild_data = guilds.setdefault(str(guild_id), {})

    linked = {
        "gamertag": str(
            profile.get("gamertag")
            or profile.get("gameDisplayName")
            or profile.get("displayName")
            or ""
        ).strip(),
        "xuid": str(
            profile.get("xuid")
            or profile.get("id")
            or profile.get("xboxUserId")
            or ""
        ).strip(),
        "profile_picture": str(
            profile.get("profilePicture")
            or profile.get("displayPicRaw")
            or profile.get("displayPic")
            or ""
        ).strip(),
        "gamerscore": str(
            profile.get("gamerscore")
            or profile.get("gamerScore")
            or profile.get("Gamerscore")
            or ""
        ).strip(),
        "linked_at": time.time()
    }

    guild_data[str(discord_user_id)] = linked
    _xbox_save_links(root)
    return linked


def _xbox_unlink(guild_id, discord_user_id):
    root = _xbox_load_links()
    guild_data = root.get("guilds", {}).get(str(guild_id), {})
    removed = guild_data.pop(str(discord_user_id), None)
    _xbox_save_links(root)
    return removed


def _xbox_api_request(path, params=None):
    if not OPENXBL_API_KEY:
        raise RuntimeError(
            "OPENXBL_API_KEY is not configured on the bot service."
        )

    url = f"{OPENXBL_BASE_URL}/{str(path).lstrip('/')}"
    if params:
        query = urllib.parse.urlencode(
            {
                key: value
                for key, value in params.items()
                if value is not None and str(value) != ""
            }
        )
        if query:
            url += "?" + query

    request_obj = urllib.request.Request(
        url,
        method="GET",
        headers={
            "X-Authorization": OPENXBL_API_KEY,
            "Accept": "application/json",
            "User-Agent": "DayZDiscordBot-Xbox/1.0"
        }
    )

    try:
        with urllib.request.urlopen(
            request_obj,
            timeout=25
        ) as response:
            raw = response.read().decode(
                "utf-8",
                errors="replace"
            )
            payload = json.loads(raw) if raw else {}
            return payload
    except urllib.error.HTTPError as error:
        details = error.read().decode(
            "utf-8",
            errors="replace"
        )[:500]

        if error.code == 429:
            raise RuntimeError(
                "OpenXBL rate limit reached. Please try again shortly."
            ) from error

        raise RuntimeError(
            f"OpenXBL returned HTTP {error.code}: {details}"
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Could not connect to OpenXBL: {error}"
        ) from error


def _xbox_walk_objects(value):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _xbox_walk_objects(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _xbox_walk_objects(nested)


def _xbox_normalize_profile(payload, requested_gamertag=""):
    candidates = list(_xbox_walk_objects(payload))

    requested = str(requested_gamertag).casefold().strip()

    def score(item):
        value = str(
            item.get("gamertag")
            or item.get("gameDisplayName")
            or item.get("displayName")
            or ""
        ).casefold().strip()

        result = 0
        if value:
            result += 2
        if requested and value == requested:
            result += 10
        if item.get("xuid") or item.get("xboxUserId"):
            result += 4
        if item.get("gamerscore") or item.get("gamerScore"):
            result += 1
        return result

    candidates.sort(
        key=score,
        reverse=True
    )

    if not candidates or score(candidates[0]) == 0:
        raise RuntimeError(
            f"I could not find the Xbox profile `{requested_gamertag}`."
        )

    profile = dict(candidates[0])

    # Some API responses keep profile values in a settings list.
    settings = profile.get("settings")
    if isinstance(settings, list):
        for setting in settings:
            if not isinstance(setting, dict):
                continue
            key = str(
                setting.get("id")
                or setting.get("setting")
                or ""
            )
            value = setting.get("value")
            if key and value is not None:
                profile.setdefault(key, value)

    aliases = {
        "gamertag": (
            "gamertag",
            "GameDisplayName",
            "gameDisplayName",
            "displayName"
        ),
        "xuid": (
            "xuid",
            "xboxUserId",
            "id"
        ),
        "gamerscore": (
            "gamerscore",
            "gamerScore",
            "Gamerscore"
        ),
        "profilePicture": (
            "profilePicture",
            "GameDisplayPicRaw",
            "displayPicRaw",
            "displayPic"
        ),
        "accountTier": (
            "accountTier",
            "AccountTier"
        ),
        "tenure": (
            "tenure",
            "TenureLevel"
        )
    }

    normalized = {}
    for target, keys in aliases.items():
        for key in keys:
            value = profile.get(key)
            if value not in (None, ""):
                normalized[target] = value
                break

    normalized.update({
        key: value
        for key, value in profile.items()
        if key not in normalized
    })

    return normalized


def _xbox_lookup_profile(gamertag):
    gamertag = str(gamertag or "").strip()
    if not gamertag:
        raise RuntimeError("Enter an Xbox gamertag.")

    encoded = urllib.parse.quote(
        gamertag,
        safe=""
    )

    errors = []

    # OpenXBL's current OpenAPI spec defines gamertag lookup as:
    #   GET /api/v2/search/{gamertag}
    # and friend-list search as:
    #   GET /api/v2/friends/search/{gamertag}
    # Both use the gamertag as a PATH parameter, not ?gt=.
    for path, params in (
        (f"search/{encoded}", None),
        (f"friends/search/{encoded}", None),
    ):
        try:
            payload = _xbox_api_request(
                path,
                params
            )
            return _xbox_normalize_profile(
                payload,
                gamertag
            )
        except Exception as error:
            errors.append(str(error))

    if errors:
        raise RuntimeError(
            "Xbox profile lookup failed. "
            + " | ".join(errors[-2:])
        )

    raise RuntimeError(
        "Xbox profile lookup failed."
    )


def _xbox_extract_titles(payload):
    titles = []
    seen = set()

    for item in _xbox_walk_objects(payload):
        name = str(
            item.get("name")
            or item.get("titleName")
            or item.get("title")
            or item.get("displayName")
            or ""
        ).strip()

        title_id = str(
            item.get("titleId")
            or item.get("titleID")
            or item.get("id")
            or ""
        ).strip()

        if not name:
            continue

        marker = (
            name.casefold(),
            title_id
        )
        if marker in seen:
            continue

        # Avoid treating generic profile/user objects as games.
        game_signals = (
            "titleId",
            "titleID",
            "lastPlayed",
            "lastTimePlayed",
            "currentGamerscore",
            "maxGamerscore",
            "minutesPlayed",
            "playtime",
            "devices"
        )
        if not title_id and not any(
            signal in item
            for signal in game_signals
        ):
            continue

        seen.add(marker)
        titles.append({
            "name": name,
            "title_id": title_id,
            "raw": item
        })

    return titles


def _xbox_title_history(xuid):
    xuid = str(xuid or "").strip()
    if not xuid:
        raise RuntimeError(
            "This Xbox link does not have an XUID. Relink your gamertag."
        )

    errors = []

    # Endpoint variants are attempted for compatibility with OpenXBL API
    # revisions. Unsupported variants simply fall through to the next.
    candidates = (
        (f"player/titleHistory/{xuid}", None),
        (f"player/{xuid}/titleHistory", None),
        ("player/titleHistory", {"xuid": xuid}),
        (f"titleHistory/{xuid}", None),
    )

    for path, params in candidates:
        try:
            payload = _xbox_api_request(
                path,
                params
            )
            titles = _xbox_extract_titles(
                payload
            )
            if titles:
                return titles
        except Exception as error:
            errors.append(str(error))

    raise RuntimeError(
        "OpenXBL did not return Xbox title history for this account. "
        "The profile may be private, or the title-history endpoint may not "
        "be available for this account/API revision."
    )


def _xbox_find_title(titles, game):
    game_key = str(game or "").casefold().strip()
    if not game_key:
        return None

    exact = [
        title
        for title in titles
        if title["name"].casefold() == game_key
    ]
    if exact:
        return exact[0]

    contains = [
        title
        for title in titles
        if game_key in title["name"].casefold()
        or title["name"].casefold() in game_key
    ]
    if contains:
        contains.sort(
            key=lambda item: abs(
                len(item["name"]) - len(game)
            )
        )
        return contains[0]

    words = [
        word
        for word in re.findall(
            r"[a-z0-9]+",
            game_key
        )
        if len(word) >= 3
    ]

    scored = []
    for title in titles:
        name = title["name"].casefold()
        score = sum(
            1
            for word in words
            if word in name
        )
        if score:
            scored.append(
                (score, title)
            )

    if scored:
        scored.sort(
            key=lambda item: item[0],
            reverse=True
        )
        return scored[0][1]

    return None


def _xbox_achievement_items(payload):
    achievements = []
    seen = set()

    for item in _xbox_walk_objects(payload):
        name = str(
            item.get("name")
            or item.get("achievementName")
            or item.get("displayName")
            or ""
        ).strip()

        if not name:
            continue

        signals = (
            "progressState",
            "isSecret",
            "rewards",
            "rarity",
            "timeUnlocked",
            "progression",
            "description",
            "lockedDescription"
        )

        if not any(
            key in item
            for key in signals
        ):
            continue

        marker = (
            str(item.get("id", "")),
            name.casefold()
        )
        if marker in seen:
            continue
        seen.add(marker)
        achievements.append(item)

    return achievements


def _xbox_achievements(xuid, title_id=None):
    xuid = str(xuid or "").strip()
    title_id = str(title_id or "").strip()

    candidates = []

    if title_id:
        candidates.extend([
            (f"achievements/player/{xuid}/{title_id}", None),
            (f"achievements/player/{xuid}", {"titleId": title_id}),
            (f"player/{xuid}/achievements/{title_id}", None),
        ])

    candidates.extend([
        (f"achievements/player/{xuid}", None),
        (f"player/{xuid}/achievements", None),
    ])

    errors = []

    for path, params in candidates:
        try:
            payload = _xbox_api_request(
                path,
                params
            )
            items = _xbox_achievement_items(
                payload
            )
            if items:
                return items
        except Exception as error:
            errors.append(str(error))

    return []


def _xbox_value(raw, *keys):
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", []):
            return value
    return None


def _xbox_game_summary(link, game):
    titles = _xbox_title_history(
        link.get("xuid")
    )
    title = _xbox_find_title(
        titles,
        game
    )

    if not title:
        available = ", ".join(
            item["name"]
            for item in titles[:8]
        )
        raise RuntimeError(
            f"I couldn't find `{game}` in this Xbox title history."
            + (
                f" Recent titles include: {available}"
                if available
                else ""
            )
        )

    raw = title["raw"]
    achievements = _xbox_achievements(
        link.get("xuid"),
        title.get("title_id")
    )

    unlocked = 0
    for achievement in achievements:
        state = str(
            achievement.get("progressState")
            or achievement.get("state")
            or ""
        ).casefold()
        if state in {
            "achieved",
            "unlocked",
            "completed"
        }:
            unlocked += 1
        elif achievement.get("timeUnlocked"):
            unlocked += 1

    summary = {
        "gamertag": link.get("gamertag", ""),
        "game": title["name"],
        "title_id": title.get("title_id", ""),
        "achievements_unlocked": unlocked,
        "achievements_total": len(achievements),
        "current_gamerscore": _xbox_value(
            raw,
            "currentGamerscore",
            "gamerscore",
            "gamerScore"
        ),
        "max_gamerscore": _xbox_value(
            raw,
            "maxGamerscore",
            "totalGamerscore"
        ),
        "last_played": _xbox_value(
            raw,
            "lastPlayed",
            "lastTimePlayed",
            "lastPlayedDate",
            "lastUnlock"
        ),
        "playtime": _xbox_value(
            raw,
            "playtime",
            "minutesPlayed",
            "timePlayed",
            "totalTimePlayed"
        ),
        "raw_title": raw,
        "achievements": achievements
    }

    return summary


def _xbox_profile_embed(link, live_profile=None):
    profile = dict(link or {})
    if isinstance(live_profile, dict):
        profile.update({
            key: value
            for key, value in live_profile.items()
            if value not in (None, "")
        })

    gamertag = str(
        profile.get("gamertag")
        or "Linked Xbox Account"
    )

    embed = discord.Embed(
        title=f"🎮 Xbox Profile • {gamertag}",
        colour=discord.Colour.green()
    )

    gamerscore = profile.get("gamerscore")
    if gamerscore not in (None, ""):
        embed.add_field(
            name="Gamerscore",
            value=f"{gamerscore}",
            inline=True
        )

    xuid = profile.get("xuid")
    if xuid:
        embed.add_field(
            name="XUID",
            value=f"`{xuid}`",
            inline=True
        )

    tier = profile.get("accountTier")
    if tier:
        embed.add_field(
            name="Account Tier",
            value=str(tier),
            inline=True
        )

    tenure = profile.get("tenure")
    if tenure not in (None, ""):
        embed.add_field(
            name="Tenure",
            value=str(tenure),
            inline=True
        )

    picture = (
        profile.get("profilePicture")
        or profile.get("profile_picture")
    )
    if picture:
        embed.set_thumbnail(
            url=str(picture)
        )

    embed.set_footer(
        text="DayZ Discord Bot • Xbox via OpenXBL"
    )
    return embed


def _xbox_stats_embed(summary):
    embed = discord.Embed(
        title=f"🎮 {summary['game']}",
        description=(
            f"Xbox stats for **{summary['gamertag']}**"
        ),
        colour=discord.Colour.green()
    )

    total = int(
        summary.get("achievements_total")
        or 0
    )
    unlocked = int(
        summary.get("achievements_unlocked")
        or 0
    )

    if total:
        embed.add_field(
            name="Achievements",
            value=f"{unlocked}/{total} unlocked",
            inline=True
        )

    current_score = summary.get(
        "current_gamerscore"
    )
    max_score = summary.get(
        "max_gamerscore"
    )

    if current_score not in (None, ""):
        value = str(current_score)
        if max_score not in (None, ""):
            value += f"/{max_score}"
        embed.add_field(
            name="Game Gamerscore",
            value=value,
            inline=True
        )

    if summary.get("playtime") not in (None, ""):
        embed.add_field(
            name="Playtime",
            value=str(summary["playtime"]),
            inline=True
        )

    if summary.get("last_played") not in (None, ""):
        embed.add_field(
            name="Last Played",
            value=str(summary["last_played"])[:1024],
            inline=False
        )

    if summary.get("title_id"):
        embed.add_field(
            name="Title ID",
            value=f"`{summary['title_id']}`",
            inline=True
        )

    embed.set_footer(
        text=(
            "DayZ Discord Bot • Xbox via OpenXBL • "
            "Available stats depend on what Xbox exposes for each game"
        )
    )
    return embed


def _xbox_achievements_embed(summary):
    achievements = summary.get(
        "achievements",
        []
    )

    embed = discord.Embed(
        title=f"🏆 {summary['game']} Achievements",
        description=(
            f"Achievement data for **{summary['gamertag']}**"
        ),
        colour=discord.Colour.gold()
    )

    if not achievements:
        embed.description += (
            "\n\nNo achievement details were returned for this title."
        )
        return embed

    unlocked = []

    for achievement in achievements:
        state = str(
            achievement.get("progressState")
            or achievement.get("state")
            or ""
        ).casefold()

        if (
            state in {"achieved", "unlocked", "completed"}
            or achievement.get("timeUnlocked")
        ):
            unlocked.append(
                achievement
            )

    embed.add_field(
        name="Progress",
        value=(
            f"**{len(unlocked)} / {len(achievements)}** unlocked"
        ),
        inline=False
    )

    recent = unlocked[-8:] if unlocked else achievements[:8]

    lines = []
    for achievement in recent:
        name = str(
            achievement.get("name")
            or achievement.get("achievementName")
            or "Achievement"
        )[:80]
        lines.append(
            f"🏆 {name}"
        )

    if lines:
        embed.add_field(
            name=(
                "Unlocked Achievements"
                if unlocked
                else "Achievements"
            ),
            value="\n".join(lines)[:1024],
            inline=False
        )

    embed.set_footer(
        text="DayZ Discord Bot • Xbox via OpenXBL"
    )
    return embed


@app_commands.command(
    name="dayz-online",
    description="Show DayZ players currently online and their nearest town"
)
@app_commands.checks.has_permissions(administrator=True)
async def dayz_online_command(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a Discord server.",
            ephemeral=True
        )
        return
    config = _dz_config(interaction.guild.id)
    if not config.get("enabled"):
        await interaction.response.send_message(
            "DayZ is not enabled for this Discord server.",
            ephemeral=True
        )
        return
    server_state = _dz_state().get("servers", {}).get(str(interaction.guild.id), {})
    online = server_state.get("online_players", {})
    if not online:
        await interaction.response.send_message(
            "No connected players have been detected yet. The list updates from the Nitrado admin logs.",
            ephemeral=True
        )
        return

    linked_players = dayz_guild_data(interaction.guild.id).get("player_links", {}) or {}
    linked_lookup = {str(name).casefold(): str(user_id) for name, user_id in linked_players.items()}
    ordered_players = sorted(online.values(), key=lambda item: str(item.get("name","")).casefold())
    embeds = []
    for page_start in range(0, len(ordered_players), 15):
        page_players = ordered_players[page_start:page_start + 15]
        page_number = len(embeds) + 1
        embed = discord.Embed(
            title=f"🧟 DayZ Online • {len(online)} player(s)",
            description=(
                f"**Map:** {config.get('map_name', 'Unknown')}  •  "
                f"Page {page_number}\nLive positions from the latest admin-log data."
            ),
            colour=parse_colour(config.get("embed_color","991111")),
            timestamp=datetime.now(timezone.utc)
        )
        for player in page_players:
            name = str(player.get("name", "Unknown player"))
            safe_name = discord.utils.escape_markdown(name)[:150]
            user_id = linked_lookup.get(name.casefold())
            position = player.get("position") or {}
            if isinstance(position, dict) and "x" in position and "z" in position:
                x = float(position["x"])
                z = float(position["z"])
                y = float(position.get("y", 0) or 0)
                coords = f"**X:** {x:.1f}  **Y:** {y:.1f}  **Z:** {z:.1f}"
                map_url = _dz_map_url(config.get("map_name", "Chernarus"), position)
                location_line = f"{coords}\n[Open map]({map_url})" if map_url else coords
            else:
                location_line = "⏳ **XYZ:** Waiting for the next position in the admin log."
            if user_id:
                identity = f"🔗 Linked: <@{user_id}>"
            else:
                identity = "⚪ Not linked"
            embed.add_field(
                name=f"{safe_name} • {identity}"[:256],
                value=location_line[:1024],
                inline=False
            )
        embed.set_footer(
            text=f"{str(config.get('server_name','DayZ Server'))[:1800]} • XYZ requires position entries in Nitrado admin logs."
        )
        embeds.append(embed)

    # Discord allows at most 10 embeds per message; each page contains 15 players.
    await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)


bot.tree.add_command(dayz_online_command)


xbox_group = app_commands.Group(
    name="xbox",
    description="Xbox account linking, profiles and game statistics"
)


@xbox_group.command(
    name="link",
    description="Link your Discord account to an Xbox gamertag"
)
@app_commands.describe(
    gamertag="Your Xbox gamertag"
)
async def xbox_link_command(
    interaction: discord.Interaction,
    gamertag: str
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    await interaction.response.defer(
        ephemeral=True,
        thinking=True
    )

    try:
        profile = await asyncio.to_thread(
            _xbox_lookup_profile,
            gamertag
        )

        linked = _xbox_set_link(
            interaction.guild.id,
            interaction.user.id,
            profile
        )

        save_guild_log(
            interaction.guild.id,
            "xbox_link",
            {
                "discord_user_id": str(interaction.user.id),
                "discord_user_name": str(interaction.user),
                "gamertag": linked.get("gamertag"),
                "xuid": linked.get("xuid")
            }
        )

        embed = _xbox_profile_embed(
            linked,
            profile
        )
        embed.description = (
            f"✅ {interaction.user.mention} is now linked to this Xbox account."
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )

    except Exception as error:
        print(f"Xbox link error: {error}")
        await interaction.followup.send(
            f"❌ Xbox linking failed: {error}",
            ephemeral=True
        )


@xbox_group.command(
    name="profile",
    description="Show your linked Xbox profile"
)
async def xbox_profile_command(
    interaction: discord.Interaction
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    link = _xbox_get_link(
        interaction.guild.id,
        interaction.user.id
    )

    if not link:
        await interaction.response.send_message(
            "❌ You have not linked an Xbox account yet. "
            "Use `/xbox link gamertag:<your gamertag>`.",
            ephemeral=True
        )
        return

    await interaction.response.defer(
        thinking=True
    )

    live = None
    try:
        live = await asyncio.to_thread(
            _xbox_lookup_profile,
            link.get("gamertag")
        )
    except Exception as error:
        print(f"Xbox profile refresh error: {error}")

    await interaction.followup.send(
        embed=_xbox_profile_embed(
            link,
            live
        )
    )


@xbox_group.command(
    name="stats",
    description="Show your Xbox stats for a game"
)
@app_commands.describe(
    game="Game title, for example Call of Duty"
)
async def xbox_stats_command(
    interaction: discord.Interaction,
    game: str
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    link = _xbox_get_link(
        interaction.guild.id,
        interaction.user.id
    )

    if not link:
        await interaction.response.send_message(
            "❌ Link your Xbox account first with "
            "`/xbox link gamertag:<your gamertag>`.",
            ephemeral=True
        )
        return

    await interaction.response.defer(
        thinking=True
    )

    try:
        summary = await asyncio.to_thread(
            _xbox_game_summary,
            link,
            game
        )
        await interaction.followup.send(
            embed=_xbox_stats_embed(
                summary
            )
        )
    except Exception as error:
        print(f"Xbox stats error: {error}")
        await interaction.followup.send(
            f"❌ I couldn't load those Xbox stats: {error}",
            ephemeral=True
        )


@xbox_group.command(
    name="achievements",
    description="Show Xbox achievements for a game"
)
@app_commands.describe(
    game="Game title, for example Call of Duty"
)
async def xbox_achievements_command(
    interaction: discord.Interaction,
    game: str
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    link = _xbox_get_link(
        interaction.guild.id,
        interaction.user.id
    )

    if not link:
        await interaction.response.send_message(
            "❌ Link your Xbox account first with "
            "`/xbox link gamertag:<your gamertag>`.",
            ephemeral=True
        )
        return

    await interaction.response.defer(
        thinking=True
    )

    try:
        summary = await asyncio.to_thread(
            _xbox_game_summary,
            link,
            game
        )
        await interaction.followup.send(
            embed=_xbox_achievements_embed(
                summary
            )
        )
    except Exception as error:
        print(f"Xbox achievements error: {error}")
        await interaction.followup.send(
            f"❌ I couldn't load those achievements: {error}",
            ephemeral=True
        )


@xbox_group.command(
    name="unlink",
    description="Unlink your Xbox account from DayZ Discord Bot"
)
async def xbox_unlink_command(
    interaction: discord.Interaction
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    removed = _xbox_unlink(
        interaction.guild.id,
        interaction.user.id
    )

    if not removed:
        await interaction.response.send_message(
            "ℹ️ You do not currently have an Xbox account linked.",
            ephemeral=True
        )
        return

    save_guild_log(
        interaction.guild.id,
        "xbox_unlink",
        {
            "discord_user_id": str(interaction.user.id),
            "discord_user_name": str(interaction.user),
            "gamertag": removed.get("gamertag", "")
        }
    )

    await interaction.response.send_message(
        "✅ Your Xbox account has been unlinked.",
        ephemeral=True
    )


bot.tree.add_command(
    xbox_group
)


async def _pirate_try_xbox_request(message, question):
    """
    Handle natural Pirate Xbox questions before they are sent to Gemini.

    Examples:
      Pirate show me my Xbox stats for Call of Duty
      Pirate show my Xbox achievements for Minecraft
      Pirate show me my Xbox profile
    """
    if not message.guild:
        return False

    q = str(question or "").strip()

    if not re.search(
        r"(?i)\bxbox\b",
        q
    ):
        return False

    link = _xbox_get_link(
        message.guild.id,
        message.author.id
    )

    # Profile request.
    if re.search(
        r"(?i)\b(profile|account|gamertag)\b",
        q
    ) and not re.search(
        r"(?i)\b(stats?|achievements?)\b",
        q
    ):
        if not link:
            await message.reply(
                "🎮 You haven't linked an Xbox account yet. "
                "Use `/xbox link gamertag:<your gamertag>` first.",
                mention_author=False
            )
            return True

        live = None
        async with message.channel.typing():
            try:
                live = await asyncio.to_thread(
                    _xbox_lookup_profile,
                    link.get("gamertag")
                )
            except Exception as error:
                print(f"Pirate Xbox profile error: {error}")

        await message.reply(
            embed=_xbox_profile_embed(
                link,
                live
            ),
            mention_author=False
        )
        return True

    match = re.search(
        r"(?i)\b(?:stats?|achievements?)\b.*?\bfor\b\s+(.+)$",
        q
    )

    if not match:
        match = re.search(
            r"(?i)\bxbox\b.*?\bfor\b\s+(.+)$",
            q
        )

    if not match:
        return False

    game = match.group(1).strip(" .!?")

    if not game:
        return False

    if not link:
        await message.reply(
            "🎮 You haven't linked an Xbox account yet. "
            "Use `/xbox link gamertag:<your gamertag>` first.",
            mention_author=False
        )
        return True

    wants_achievements = bool(
        re.search(
            r"(?i)\bachievements?\b",
            q
        )
    )

    async with message.channel.typing():
        try:
            summary = await asyncio.to_thread(
                _xbox_game_summary,
                link,
                game
            )
        except Exception as error:
            print(f"Pirate Xbox stats error: {error}")
            await message.reply(
                f"🎮 I couldn't load your Xbox data for **{game}**: {error}",
                mention_author=False
            )
            return True

    embed = (
        _xbox_achievements_embed(summary)
        if wants_achievements
        else _xbox_stats_embed(summary)
    )

    await message.reply(
        embed=embed,
        mention_author=False
    )
    return True




# ------------------- PIRATE GEMINI AI HELPER -------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
PIRATE_AI_MODEL = (
    os.getenv("PIRATE_AI_MODEL", "gemini-3.5-flash-lite").strip()
    or "gemini-3.5-flash-lite"
)
PIRATE_AI_COOLDOWN = max(
    3,
    int(os.getenv("PIRATE_AI_COOLDOWN", "6") or 6)
)
PIRATE_AI_MAX_QUESTION = max(
    100,
    min(int(os.getenv("PIRATE_AI_MAX_QUESTION", "1600") or 1600), 4000)
)
PIRATE_AI_MEMORY_TURNS = max(
    2,
    min(int(os.getenv("PIRATE_AI_MEMORY_TURNS", "6") or 6), 12)
)

# Optional comma-separated Discord channel IDs.
# Blank means Pirate can answer in every channel.
PIRATE_AI_CHANNEL_IDS = {
    value.strip()
    for value in os.getenv("PIRATE_AI_CHANNEL_IDS", "").split(",")
    if value.strip().isdigit()
}

_pirate_ai_last_used = {}
_pirate_ai_history = {}

PIRATE_BOT_KNOWLEDGE = r"""
You are DayZ, the conversational AI helper built into the DayZ Discord Bot on Discord.

BEHAVIOUR:
- You can have normal conversations and answer general knowledge questions.
- You can also help users configure and use DayZ Discord Bot.
- Keep Discord answers useful and reasonably concise.
- Use a light pirate personality occasionally, but do not make every sentence
  pirate-themed.
- When asked about DayZ Discord Bot commands, use the supplied bot knowledge and
  LIVE REGISTERED COMMAND LIST. Never invent a DayZ Discord Bot command.
- When unsure whether a DayZ Discord Bot command exists, say so.
- For potentially current facts such as news, prices, sports, weather or
  current office-holders, explain that you may not have live/current data
  unless the user supplies it. Do not pretend you searched the web.
- Never reveal API keys, tokens, passwords, FTP credentials or hidden server
  configuration.
- Never ask users to paste secrets into Discord.
- If someone asks how to configure a Railway variable, tell them the variable
  NAME and where it belongs, not the secret value.

DAYZ DISCORD BOT DASHBOARD:
https://amusing-inspiration-production-eab1.up.railway.app/

ECONOMY:
- `/balance` shows wallet and bank.
- `/work` earns money.
- `/daily` claims the daily reward.
- `/deposit amount:<amount>` moves wallet money into bank.
- `/withdraw amount:<amount>` moves bank money into wallet.
- `/pay member:@User amount:<amount>` pays another member.
- `/rob member:@User` attempts to rob another member.
- `/leaderboard` shows the richest users.
- `/slots bet:<amount>` plays slots.
- `/blackjack bet:<amount>` plays blackjack.
- `/roulette amount:<amount> choice:<red|black|green|0-36>` plays roulette.

PIRATE JOBS:
- `/jobs` lists jobs.
- `/choosejob job:<job id>` selects a job.
- `/jobwork` works the selected job.
- `/jobinfo` shows job progress.
- `/jobleaderboard` shows top workers.

COMMUNITY:
- `/poll question:<question>` creates a poll.
- `/8ball question:<question>` asks the 8-ball.
- `/giveaway duration:<seconds> prize:<prize>` starts a giveaway where enabled.
- `/embed` creates a custom embed where enabled.
- `/remindme minutes:<minutes> message:<message>` creates a reminder.
- `/help setup` is an administrator command that posts the help guide.
- `/xbox link gamertag:<gamertag>` links the Discord user to an Xbox account.
- `/xbox profile` shows the linked Xbox profile.
- `/xbox stats game:<game>` shows available Xbox title/achievement stats for a game.
- `/xbox achievements game:<game>` shows achievement progress for a game.
- `/xbox unlink` removes the Xbox link.
- Users can also say `DayZ show me my Xbox stats for <game>` or
  `DayZ show me my Xbox achievements for <game>`.
- Xbox data comes from OpenXBL. Available game-specific statistics vary by title
  and privacy settings, so never invent kills, deaths, wins or other stats that
  are not returned by Xbox/OpenXBL.


DAYZ:
- `/dz link gamertag:<name> guid:<optional guid>` links a DayZ player.
- `/dz whereami` shows the latest logged DayZ position.
- `/dz stats` shows DayZ stats.
- `/dz leaderboard` shows the DayZ leaderboard.
- `/dz playerlocations` is administrator-only.
- `/dz bounty gamertag:<name> amount:<amount>` places a DayZ bounty.
- `/dz bounties` lists active DayZ bounties.
- `/dz buy item_key:<key> quantity:<number>` buys a DayZ shop item.
- `/buy item:<key> quantity:<number>` is the shorter shop command.
- Custom-location items can also use x, z and y coordinates.
- Administrators can force a player link using:
  `/force link game:DayZ member:@User gamertag:<name> guid:<optional>`.

BOT / DASHBOARD SETUP:
- Sign into the dashboard with Discord.
- Open Manage Servers.
- The user must own the Discord server or have Manage Server/Administrator.
- DayZ Discord Bot must be invited to the server before it can be managed.
- After inviting the bot, refresh the Manage Servers page / sign in again if
  Discord's guild list is stale.
- Bot installs need `bot` and `applications.commands` scopes.
- If channel or role selectors are empty, make sure the correct server is
  selected and DayZ Discord Bot can view those channels/roles.
- Settings are server-specific.
- The dashboard can configure Welcome, Tickets, Rules, Reaction Roles,
  Moderation, Embeds, Polls, Giveaways, Economy, Jobs, Command Permissions,
  DayZ and the other enabled Discord modules.
- `DASHBOARD_API_KEY` must match between the bot and dashboard services.
- `BOT_API_URL` on the dashboard must point to the bot API service.
- Typical Railway variable names include `DISCORD_TOKEN`,
  `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_REDIRECT_URI`,
  `DASHBOARD_API_KEY`, `BOT_API_URL`, `FLASK_SECRET_KEY`, `BOT_OWNER_ID`,
  and `GEMINI_API_KEY`.
- For Python deployment errors, check Railway logs and locally run:
  `python -m py_compile bot.py`
  or
  `python -m py_compile dashboard/app.py`.
- For an Internal Server Error, the Railway traceback is needed to identify the
  failing Flask route/template.

DAYZ SETUP:
- Select the correct Discord server first.
- Open Game Integrations -> DayZ.
- Configure Nitrado and FTPS/admin-log information required by the integration.
- Configure feeds, economy, shop, factions and statistics from the DayZ
  dashboard tabs.
- Player-location features require location information in the DayZ admin logs.
- DayZ uses the shared DayZ Discord Bot economy.
"""


def _pirate_live_commands():
    """Return a compact list of slash commands actually registered right now."""
    lines = []

    def walk(command, prefix=""):
        name = f"{prefix} {command.name}".strip()
        description = getattr(command, "description", "") or "No description"
        lines.append(f"/{name} — {description}")
        for child in getattr(command, "commands", []) or []:
            walk(child, name)

    try:
        for command in bot.tree.get_commands():
            walk(command)
    except Exception:
        pass

    return "\n".join(lines[:200])


def _pirate_gemini_extract_text(payload):
    if not isinstance(payload, dict):
        return ""

    candidates = payload.get("candidates", []) or []
    if not candidates:
        return ""

    content = candidates[0].get("content", {}) or {}
    parts = content.get("parts", []) or []

    chunks = []
    for part in parts:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())

    return "\n".join(chunks).strip()


def _pirate_history_key(message):
    return (str(message.guild.id), str(message.author.id))


def _pirate_history_for(message):
    return _pirate_ai_history.setdefault(_pirate_history_key(message), [])


def _pirate_remember(message, role, text):
    history = _pirate_history_for(message)
    history.append({
        "role": role,
        "parts": [{"text": str(text)[:1900]}],
    })

    max_entries = PIRATE_AI_MEMORY_TURNS * 2
    if len(history) > max_entries:
        del history[:-max_entries]


_roast_ai_last_used = {}
_roast_ai_guild_last_used = {}


def _pirate_roast_gif_url():
    """Find a reaction GIF without requiring an external API key.

    Tenor's public HTML changes frequently, so retain a known direct GIF as
    a fallback instead of silently omitting the reaction when scraping fails.
    """
    fallback_gif = "https://media.giphy.com/media/3o6ZsXjFZqROc7t3xy/giphy.gif"
    req = urllib.request.Request(
        "https://tenor.com/search/gaming-funny-reaction-meme-gifs",
        headers={"User-Agent": "Mozilla/5.0 (compatible; PiratesBot/1.0)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            page = response.read().decode("utf-8", errors="replace")
        # Tenor may HTML/JSON-escape slashes and may serve WebP as well as GIF.
        page = page.replace("\\/", "/").replace("\\\\", "\\")
        matches = re.findall(
            r'https?://media\.tenor\.com/[^"\\\s<>]+?\.(?:gif|webp|png)',
            page,
            flags=re.IGNORECASE,
        )
        urls = list(dict.fromkeys(matches))
        if urls:
            return random.choice(urls)
        print("Pirates AI Roast GIF lookup returned no image URLs; using fallback GIF.")
    except Exception as error:
        print(f"Pirates AI Roast GIF lookup error; using fallback GIF: {error}")
    return fallback_gif
def _pirate_roast_gemini_request(message_text, tone="savage"):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    tone_instructions = {
        "light": "Keep it gentle, cheeky and friendly.",
        "savage": "Make it sharp, witty and savage, but still playful.",
        "chaotic": "Use absurd, unpredictable pirate-flavoured comedy.",
    }
    system_text = (
        "You write one short playful roast in a Discord gaming server. "
        "Roast only the wording or harmless situation in the supplied message, "
        "never the person's identity, race, ethnicity, nationality, religion, "
        "sex, gender, sexuality, disability, health, body, age, or other sensitive trait. "
        "No threats, slurs, sexual humiliation, self-harm jokes, or encouragement of harassment. "
        "Do not make claims about the person. Keep it one sentence, under 35 words, "
        "funny rather than cruel. Do not mention that you are an AI. "
        + tone_instructions.get(str(tone).lower(), tone_instructions["savage"])
    )
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": [{"role": "user", "parts": [{"text": message_text}]}],
        "generationConfig": {"maxOutputTokens": 90, "temperature": 1.0},
    }).encode("utf-8")
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{PIRATE_AI_MODEL}:generateContent"
    )
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8", errors="replace"))
    answer = _pirate_gemini_extract_text(payload)
    if not answer:
        raise RuntimeError("Gemini returned no roast.")
    return answer[:450]


def _pirate_gemini_request(question, command_list, history):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    system_text = (
        PIRATE_BOT_KNOWLEDGE
        + "\n\nLIVE REGISTERED DAYZ DISCORD BOT COMMANDS:\n"
        + (command_list or "No live command list was available.")
    )

    contents = list(history[-(PIRATE_AI_MEMORY_TURNS * 2):])
    contents.append({
        "role": "user",
        "parts": [{"text": question}],
    })

    body = json.dumps({
        "systemInstruction": {
            "parts": [{"text": system_text}]
        },
        "contents": contents,
        "generationConfig": {
            "maxOutputTokens": 500,
        },
    }).encode("utf-8")

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{PIRATE_AI_MODEL}:generateContent"
    )

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "x-goog-api-key": GEMINI_API_KEY,
            "Content-Type": "application/json",
            "User-Agent": "DayZDiscordBot-Gemini-Helper/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = json.loads(
                response.read().decode("utf-8", errors="replace")
            )
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:900]
        raise RuntimeError(
            f"Gemini API HTTP {error.code}: {detail}"
        ) from error

    answer = _pirate_gemini_extract_text(payload)
    if not answer:
        raise RuntimeError(
            "Gemini returned no text response"
        )

    return answer[:1900]


def _pirate_helper_fallback(question):
    """Basic DayZ Discord Bot help if Gemini is temporarily unavailable."""
    q = question.casefold()

    matches = [
        (("balance", "wallet", "how much money"), "`/balance` shows your wallet and bank."),
        (("send money", "pay someone", "give money"), "Use `/pay member:@User amount:500`."),
        (("blackjack",), "Use `/blackjack bet:500`."),
        (("roulette",), "Use `/roulette amount:500 choice:red`."),
        (("slots", "slot machine"), "Use `/slots bet:500`."),
        (("daily",), "Use `/daily`."),
        (("earn money", "work"), "Use `/work`."),
        (("jobs", "job list", "career"), "Use `/jobs`, then `/choosejob job:<job id>`."),
        (("dayz link", "link dayz"), "Use `/dz link gamertag:YourGamertag`."),
        (("whereami", "where am i", "coordinates"), "For DayZ use `/dz whereami`."),
        (("dayz stats",), "Use `/dz stats`."),
        (("buy", "shop", "purchase"), "For the DayZ shop use `/buy item:<key> quantity:1`."),
        (("force link",), "Admins can use `/force link game:DayZ member:@User gamertag:<name> guid:<optional>`."),
        (("dashboard", "website"), "Dashboard: https://amusing-inspiration-production-eab1.up.railway.app/"),
    ]

    for keywords, answer in matches:
        if any(keyword in q for keyword in keywords):
            return f"☠️ **DayZ Helper**\n{answer}"

    return (
        "☠️ **DayZ Helper**\n"
        "I couldn't match that to a built-in DayZ Discord Bot help answer. "
        "Please try asking again in a moment."
    )


async def process_pirate_ai_helper(message):
    content = str(message.content or "").strip()

    # Trigger on DayZ; retain Pirate as a backwards-compatible alias.
    match = re.match(r"(?is)^(?:dayz|pirate)\b[\s,:-]*(.*)$", content)
    if not match:
        return False

    if (
        PIRATE_AI_CHANNEL_IDS
        and str(message.channel.id) not in PIRATE_AI_CHANNEL_IDS
    ):
        return False

    question = match.group(1).strip()

    # Handle Xbox requests directly using the user's linked account instead
    # of asking Gemini to guess at private/live Xbox data.
    if question and await _pirate_try_xbox_request(
        message,
        question
    ):
        return True

    if not question:
        await message.reply(
            "☠️ **Pirate**\n"
            "Ahoy! Ask me anything. For example:\n"
            "`DayZ tell me a joke`\n"
            "`DayZ what command starts blackjack?`",
            mention_author=False,
        )
        return True

    question = question[:PIRATE_AI_MAX_QUESTION]

    user_key = _pirate_history_key(message)
    now = time.monotonic()
    last_used = _pirate_ai_last_used.get(user_key, 0.0)
    remaining = PIRATE_AI_COOLDOWN - (now - last_used)

    if remaining > 0:
        await message.reply(
            f"☠️ Give me **{max(1, int(remaining))}s** before asking again.",
            mention_author=False,
            delete_after=6,
        )
        return True

    _pirate_ai_last_used[user_key] = now

    history = list(_pirate_history_for(message))
    answer = ""
    gemini_succeeded = False

    async with message.channel.typing():
        if GEMINI_API_KEY:
            try:
                answer = await asyncio.to_thread(
                    _pirate_gemini_request,
                    question,
                    _pirate_live_commands(),
                    history,
                )
                gemini_succeeded = bool(answer.strip())
            except Exception as error:
                # Log the real error in Railway, but do not send an extra
                # "full AI unavailable" message if another answer succeeded.
                print(f"Pirate Gemini Helper error: {error}")

        if not gemini_succeeded:
            answer = _pirate_helper_fallback(question)

    if gemini_succeeded:
        _pirate_remember(message, "user", question)
        _pirate_remember(message, "model", answer)

    # One incoming Pirate message = exactly one Discord reply.
    await message.reply(
        answer,
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )

    return True


# =========================================================
# MESSAGE EVENT
# =========================================================

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    guild_id = str(message.guild.id)

    data = load_json(
        MODERATION_FILE,
        {
            "guilds": {}
        }
    )

    moderation = (
        data.get("guilds", {})
        .get(guild_id, {})
    )

    automod = moderation.get(
        "automod",
        {}
    )

    if (
        moderation.get("enabled")
        and automod.get("enabled")
    ):
        content_lower = message.content.lower()
        should_delete = False
        reason = ""

        discord_invite_regex = re.compile(
            r"(?:https?://)?(?:www\.)?"
            r"(?:discord(?:app)?\.com/invite|discord\.gg)/\S+",
            re.IGNORECASE
        )

        invite_match = discord_invite_regex.search(
            message.content
        )

        # Discord invite filter
        if (
            automod.get("anti_discord_links")
            and invite_match
        ):
            detected_invite = (
                invite_match.group(0)
                .lower()
                .replace("https://", "")
                .replace("http://", "")
                .replace("www.", "")
                .rstrip("/")
            )

            allowed_invites = [
                str(invite)
                .lower()
                .replace("https://", "")
                .replace("http://", "")
                .replace("www.", "")
                .rstrip("/")
                for invite in automod.get(
                    "allowed_discord_invites",
                    []
                )
            ]

            if detected_invite not in allowed_invites:
                should_delete = True
                reason = (
                    "That Discord invite is not allowed."
                )

        # Banned word filter
        if automod.get("word_filter"):
            banned_words = automod.get(
                "banned_words",
                []
            )

            for banned_word in banned_words:
                banned_word = str(
                    banned_word
                ).strip().lower()

                if (
                    banned_word
                    and banned_word in content_lower
                ):
                    should_delete = True
                    reason = (
                        "That message contains "
                        "a filtered word or phrase."
                    )
                    break

        # Basic spam filter
        if (
            automod.get("anti_spam")
            and len(message.content) > 1200
        ):
            should_delete = True
            reason = (
                "That message was detected as spam."
            )

        if should_delete:
            try:
                await message.delete()

                warning = await message.channel.send(
                    f"{message.author.mention} ⚠️ {reason}"
                )

                await asyncio.sleep(4)
                await warning.delete()

            except discord.Forbidden:
                pass

            except discord.NotFound:
                pass

            return

    # Optional AI Roast Mode: restricted to the configured channel and per-server settings.
    roast_root = _read_config(ROAST_AI_FILE, {"guilds": {}})
    roast_settings = (
        roast_root.get("guilds", {}).get(guild_id, {})
        if isinstance(roast_root, dict) else {}
    )
    if (
        isinstance(roast_settings, dict)
        and roast_settings.get("enabled")
        and (str(roast_settings.get("channel_id", "*")).lower() in {"*", "all", ""} or str(message.channel.id) == str(roast_settings.get("channel_id", "")))
        and not message.author.bot
        and not message.webhook_id
        and not message.content.startswith(("!", "/"))
        and not re.match(r"(?is)^(?:dayz|pirate)\b", message.content)
        and str(message.author.id) not in set(map(str, roast_settings.get("excluded_user_ids", [])))
    ):
        chance = max(5, min(100, int(roast_settings.get("chance", 25) or 25)))
        if (
            GEMINI_API_KEY
            and len(message.content.strip()) >= 3
            and random.randint(1, 100) <= chance
        ):
            try:
                async with message.channel.typing():
                    roast = await asyncio.to_thread(
                        _pirate_roast_gemini_request,
                        message.content[:700],
                        roast_settings.get("tone", "savage"),
                    )
                roast = re.sub(r"@(everyone|here)", lambda match: "@" + chr(8203) + match.group(1), roast, flags=re.IGNORECASE)
                roast = re.sub(r"<@!?\d+>", "[user]", roast)
                if roast.strip():
                    roast_message = await message.reply(
                        roast[:450],
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    if roast_settings.get("include_gif"):
                        gif_url = await asyncio.to_thread(_pirate_roast_gif_url)
                        if gif_url:
                            gif_embed = discord.Embed()
                            gif_embed.set_image(url=gif_url)
                            await roast_message.reply(
                                embed=gif_embed,
                                mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
            except Exception as error:
                print(f"Pirates AI Roast error: {error}")

    # Pirate AI Helper — only messages beginning with `Pirate`.
    if await process_pirate_ai_helper(message):
        return

    # Update activity tracking
    activity = load_activity()
    uid = str(message.author.id)

    activity.setdefault(
        uid,
        {
            "messages": 0
        }
    )

    activity[uid]["messages"] += 1
    save_activity(activity)

    # Repost the configured sticky message
    await process_sticky_message(message)

    # Allow prefix commands to continue working
    await bot.process_commands(message)


sticky_locks = {}


async def process_sticky_message(
    message: discord.Message
):
    if not message.guild:
        return

    data = load_json(
        STICKY_FILE,
        {
            "guilds": {}
        }
    )

    guild_data = (
        data.get("guilds", {})
        .get(str(message.guild.id), {})
    )

    channels = guild_data.get(
        "channels",
        {}
    )

    sticky = channels.get(
        str(message.channel.id)
    )

    if not sticky or not sticky.get(
        "enabled",
        False
    ):
        return

    channel_id = message.channel.id

    if sticky_locks.get(channel_id):
        return

    sticky_locks[channel_id] = True

    try:
        old_message_id = sticky.get(
            "message_id"
        )

        if old_message_id:
            try:
                old_message = await message.channel.fetch_message(
                    int(old_message_id)
                )

                await old_message.delete()

            except (
                discord.NotFound,
                discord.Forbidden,
                ValueError
            ):
                pass

        sticky_message = await message.channel.send(
            sticky.get(
                "message",
                "📌 This is a sticky message."
            )
        )

        sticky["message_id"] = str(
            sticky_message.id
        )

        save_json(
            STICKY_FILE,
            data
        )

    finally:
        sticky_locks[channel_id] = False

# =========================================================
# CUSTOM DASHBOARD TICKET SYSTEM
# =========================================================

DEFAULT_TICKET_DATA = {
    "enabled": True,
    "ticket_channel": "",
    "panel_message_id": "",
    "selection_type": "buttons",
    "option_count": 0,
    "panel": {
        "title": "🎟 Open a Ticket",
        "description": "Select the type of ticket you want to open.",
        "color": "991111",
        "placeholder": "Choose a ticket type...",
        "footer": "DayZ Discord Bot Support",
        "image_url": "",
        "thumbnail_url": ""
    },
    "settings": {
        "close_message": "🔒 This ticket is now being closed.",
        "delete_after_close": True
    },
    "options": []
}


def load_ticket_settings(guild_id=None) -> dict:
    try:
        if guild_id is not None:
            data = _guild_feature_read(TICKET_FILE, guild_id, {})
        else:
            with open(TICKET_FILE, "r", encoding="utf-8") as file:
                data = json.load(file)
                if isinstance(data, dict) and "guilds" in data:
                    data = {}
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}

    if not isinstance(data, dict):
        data = {}

    data.setdefault("enabled", True)
    data.setdefault("ticket_channel", "")
    data.setdefault("panel_message_id", "")
    data.setdefault("selection_type", "buttons")
    data.setdefault("option_count", 0)
    data.setdefault("panel", {})
    data.setdefault("settings", {})
    data.setdefault("options", [])

    panel = data["panel"]
    panel.setdefault("title", "🎟 Open a Ticket")
    panel.setdefault(
        "description",
        "Select the type of ticket you want to open."
    )
    panel.setdefault("color", "991111")
    panel.setdefault("placeholder", "Choose a ticket type...")
    panel.setdefault("footer", "DayZ Discord Bot Support")
    panel.setdefault("image_url", "")
    panel.setdefault("thumbnail_url", "")

    settings = data["settings"]
    settings.setdefault(
        "close_message",
        "🔒 This ticket is now being closed."
    )
    settings.setdefault("delete_after_close", True)

    if not isinstance(data["options"], list):
        data["options"] = []

    return data


def save_ticket_settings(data: dict, guild_id=None) -> None:
    gid = str(guild_id or data.get("guild_id", "")).strip()
    if gid.isdigit():
        _guild_feature_write(TICKET_FILE, gid, data)
        return
    with open(TICKET_FILE, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=4, ensure_ascii=False)


def clean_ticket_channel_name(value: str) -> str:
    value = str(value or "").lower().strip()
    value = re.sub(r"[^a-z0-9-]", "-", value)
    value = re.sub(r"-+", "-", value)
    return value.strip("-")[:90] or "ticket"


def ticket_button_style(value: str):
    styles = {
        "blue": discord.ButtonStyle.primary,
        "green": discord.ButtonStyle.success,
        "red": discord.ButtonStyle.danger,
        "grey": discord.ButtonStyle.secondary,
        "gray": discord.ButtonStyle.secondary
    }

    return styles.get(
        str(value).lower(),
        discord.ButtonStyle.secondary
    )


def active_ticket_options(guild_id):
    data = load_ticket_settings(guild_id)

    return [
        (index, option)
        for index, option in enumerate(
            data.get("options", [])
        )
        if option.get("enabled", True)
    ]
  
async def create_dashboard_ticket(
    interaction: discord.Interaction,
    option_index: int
):
    # Discord requires component interactions to be acknowledged quickly.
    # Creating categories/channels can take longer than the interaction window.
    if not interaction.response.is_done():
        await interaction.response.defer(
            ephemeral=True,
            thinking=True
        )

    guild_id = interaction.guild_id
    ticket_data = load_ticket_settings(guild_id)
    options = ticket_data.get("options", [])

    if option_index < 0 or option_index >= len(options):
        await interaction.followup.send(
            "❌ This ticket option no longer exists.",
            ephemeral=True
        )
        return

    option = options[option_index]

    if not option.get("enabled", True):
        await interaction.followup.send(
            "❌ This ticket option is currently disabled.",
            ephemeral=True
        )
        return

    guild = interaction.guild
    user = interaction.user

    if guild is None:
        await interaction.followup.send(
            "❌ Tickets can only be opened inside a server.",
            ephemeral=True
        )
        return

    ticket_type = clean_ticket_channel_name(
        option.get("name", f"ticket-{option_index + 1}")
    )

    ticket_topic = (
        f"pirates-ticket:"
        f"{option_index}:"
        f"{user.id}"
    )

    existing_ticket = discord.utils.find(
        lambda channel: (
            isinstance(channel, discord.TextChannel)
            and channel.topic == ticket_topic
        ),
        guild.text_channels
    )

    if existing_ticket:
        await interaction.followup.send(
            f"❌ You already have this ticket open: "
            f"{existing_ticket.mention}",
            ephemeral=True
        )
        return

    category = None

    category_id = str(
        option.get("category_id", "")
    ).strip()

    if category_id.isdigit():
        possible_category = guild.get_channel(
            int(category_id)
        )

        if isinstance(
            possible_category,
            discord.CategoryChannel
        ):
            category = possible_category

    if category is None:
        category_name = str(
            option.get("category_name", "Tickets")
        ).strip() or "Tickets"

        category = discord.utils.get(
            guild.categories,
            name=category_name
        )

        if category is None:
            try:
                category = await guild.create_category(
                    category_name,
                    reason="DayZ Discord Bot ticket category"
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    "❌ I cannot create the ticket category. "
                    "Give DayZ Discord Bot **Manage Channels** permission.",
                    ephemeral=True
                )
                return
            except discord.HTTPException as error:
                print(f"Ticket category creation error: {error}")
                await interaction.followup.send(
                    "❌ Discord would not let me create the ticket category. "
                    "Please try again.",
                    ephemeral=True
                )
                return

    bot_member = guild.me

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=False
        ),
        user: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True
        )
    }

    if bot_member is not None:
        overwrites[bot_member] = (
            discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
                manage_messages=True
            )
        )

    staff_role = None

    staff_role_id = str(
        option.get("staff_role_id", "")
    ).strip()

    if staff_role_id.isdigit():
        staff_role = guild.get_role(
            int(staff_role_id)
        )

    if staff_role is not None:
        overwrites[staff_role] = (
            discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_messages=True
            )
        )

    # Ticket channels are always named from the member who opened them.
    username = clean_ticket_channel_name(
        getattr(user, "name", None)
        or getattr(user, "display_name", None)
        or f"user-{user.id}"
    )

    channel_name = clean_ticket_channel_name(
        f"{username}-ticket"
    )

    if discord.utils.get(guild.text_channels, name=channel_name):
        channel_name = clean_ticket_channel_name(
            f"{username}-ticket-{str(user.id)[-4:]}"
        )

    try:
        channel = await guild.create_text_channel(
            name=channel_name,
            category=category,
            topic=ticket_topic,
            overwrites=overwrites,
            reason=(
                f"{option.get('name', 'Ticket')} "
                f"opened by {user}"
            )
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ I cannot create the ticket channel. "
            "Give DayZ Discord Bot **Manage Channels** permission and make sure "
            "its role can access the selected ticket category.",
            ephemeral=True
        )
        return
    except discord.HTTPException as error:
        print(f"Ticket channel creation error: {error}")
        await interaction.followup.send(
            "❌ Discord would not let me create the ticket channel. "
            "Please try again.",
            ephemeral=True
        )
        return

    opening_message = str(
        option.get(
            "opening_message",
            "Welcome {user}. Please explain how we can help."
        )
    )

    opening_message = opening_message.replace(
        "{user}",
        user.mention
    )

    opening_message = opening_message.replace(
        "{type}",
        str(option.get("name", "Ticket"))
    )

    embed = discord.Embed(
        title=(
            f"{option.get('emoji', '🎟')} "
            f"{option.get('name', 'Ticket')}"
        ),
        description=opening_message,
        colour=parse_colour(
            option.get("embed_color", "991111")
        )
    )

    embed.add_field(
        name="Opened by",
        value=user.mention,
        inline=True
    )

    embed.add_field(
        name="Ticket type",
        value=str(
            option.get("name", "Ticket")
        ),
        inline=True
    )

    embed.set_footer(
        text="Use the button below when the ticket is resolved."
    )

    mentions = [user.mention]

    if staff_role is not None:
        mentions.append(staff_role.mention)

    await channel.send(
        content=" ".join(mentions),
        embed=embed,
        view=CloseTicketView()
    )

    await interaction.followup.send(
        f"✅ Your ticket was created: "
        f"{channel.mention}",
        ephemeral=True
    )
class TicketButton(discord.ui.Button):
    def __init__(
        self,
        guild_id,
        option_index: int,
        option: dict,
        row: int
    ):
        super().__init__(
            label=str(
                option.get(
                    "name",
                    f"Ticket {option_index + 1}"
                )
            )[:80],
            emoji=option.get("emoji") or None,
            style=ticket_button_style(
                option.get("button_color", "grey")
            ),
            custom_id=f"pirates:ticket:{guild_id}:{option_index}",
            row=row
        )

        self.option_index = option_index

    async def callback(
        self,
        interaction: discord.Interaction
    ):
        try:
            await create_dashboard_ticket(
                interaction,
                self.option_index
            )
        except Exception as error:
            print(f"Ticket button error: {error}")
            if interaction.response.is_done():
                await interaction.followup.send(
                    "❌ I could not open that ticket. Check the bot's "
                    "Manage Channels permission and try again.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "❌ I could not open that ticket. Check the bot's "
                    "Manage Channels permission and try again.",
                    ephemeral=True
                )


class TicketButtonsView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)
        self.guild_id = str(guild_id)

        enabled_options = active_ticket_options(self.guild_id)

        for display_index, (
            option_index,
            option
        ) in enumerate(enabled_options[:25]):

            row = display_index // 5

            self.add_item(
                TicketButton(
                    guild_id=self.guild_id,
                    option_index=option_index,
                    option=option,
                    row=row
                )
            )


class TicketDropdown(discord.ui.Select):
    def __init__(self, guild_id):
        self.guild_id = str(guild_id)
        ticket_data = load_ticket_settings(self.guild_id)
        panel = ticket_data.get("panel", {})

        dropdown_options = []

        for option_index, option in active_ticket_options(self.guild_id):
            dropdown_options.append(
                discord.SelectOption(
                    label=str(
                        option.get(
                            "name",
                            f"Ticket {option_index + 1}"
                        )
                    )[:100],
                    value=str(option_index),
                    description=str(
                        option.get(
                            "description",
                            "Open this ticket"
                        )
                    )[:100],
                    emoji=option.get("emoji") or None
                )
            )

        if not dropdown_options:
            dropdown_options.append(
                discord.SelectOption(
                    label="No ticket options configured",
                    value="none",
                    description=(
                        "Configure ticket options "
                        "from the dashboard"
                    ),
                    emoji="⚠️"
                )
            )

        super().__init__(
            placeholder=str(
                panel.get(
                    "placeholder",
                    "Choose a ticket type..."
                )
            )[:150],
            min_values=1,
            max_values=1,
            options=dropdown_options[:25],
            custom_id=f"pirates:ticket_dropdown:{self.guild_id}"
        )

    async def callback(
        self,
        interaction: discord.Interaction
    ):
        selected_value = self.values[0]

        if selected_value == "none":
            await interaction.response.send_message(
                "❌ No ticket options are configured.",
                ephemeral=True
            )
            return

        try:
            await create_dashboard_ticket(
                interaction,
                int(selected_value)
            )
        except Exception as error:
            print(f"Ticket dropdown error: {error}")
            if interaction.response.is_done():
                await interaction.followup.send(
                    "❌ I could not open that ticket. Check the bot's "
                    "Manage Channels permission and try again.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "❌ I could not open that ticket. Check the bot's "
                    "Manage Channels permission and try again.",
                    ephemeral=True
                )


class TicketDropdownView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)
        self.guild_id = str(guild_id)
        self.add_item(TicketDropdown(self.guild_id))


class CloseTicketButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Close Ticket",
            emoji="🔒",
            style=discord.ButtonStyle.danger,
            custom_id="pirates:close_ticket"
        )

    async def callback(
        self,
        interaction: discord.Interaction
    ):
        channel = interaction.channel

        if not isinstance(
            channel,
            discord.TextChannel
        ):
            await interaction.response.send_message(
                "❌ This button only works in ticket channels.",
                ephemeral=True
            )
            return

        if not (
            channel.topic
            and channel.topic.startswith(
                "pirates-ticket:"
            )
        ):
            await interaction.response.send_message(
                "❌ This is not a DayZ Discord Bot ticket channel.",
                ephemeral=True
            )
            return

        ticket_data = load_ticket_settings(interaction.guild_id)
        settings = ticket_data.get("settings", {})

        close_message = str(
            settings.get(
                "close_message",
                "🔒 This ticket is now being closed."
            )
        )

        delete_after_close = settings.get(
            "delete_after_close",
            True
        )

        await interaction.response.send_message(
            close_message
        )

        if delete_after_close:
            await asyncio.sleep(3)

            try:
                await channel.delete(
                    reason=(
                        "DayZ Discord Bot ticket closed by "
                        f"{interaction.user}"
                    )
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    "❌ I do not have permission "
                    "to delete this channel.",
                    ephemeral=True
                )

        else:
            closed_name = clean_ticket_channel_name(
                f"closed-{channel.name}"
            )

            try:
                await channel.edit(
                    name=closed_name,
                    reason=(
                        "DayZ Discord Bot ticket closed by "
                        f"{interaction.user}"
                    )
                )

                for member, overwrite in (
                    channel.overwrites.items()
                ):
                    if isinstance(member, discord.Member):
                        if member.id != interaction.guild.me.id:
                            overwrite.send_messages = False

                            await channel.set_permissions(
                                member,
                                overwrite=overwrite
                            )

            except discord.Forbidden:
                await interaction.followup.send(
                    "❌ I do not have permission "
                    "to lock this channel.",
                    ephemeral=True
                )


class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(CloseTicketButton())
# =========================================================
# AUTO ANNOUNCEMENTS
# =========================================================

@tasks.loop(minutes=1)
async def auto_announcement_loop():
    data = load_json(
        ANNOUNCEMENTS_FILE,
        {
            "guilds": {}
        }
    )

    changed = False
    current_time = datetime.now(
        timezone.utc
    ).timestamp()

    for guild_id, guild_data in data.get(
        "guilds",
        {}
    ).items():
        if not guild_data.get(
            "enabled",
            False
        ):
            continue

        for announcement in guild_data.get(
            "announcements",
            []
        ):
            if not announcement.get(
                "enabled",
                False
            ):
                continue

            interval = max(
                60,
                int(
                    announcement.get(
                        "interval",
                        3600
                    )
                )
            )

            last_sent = float(
                announcement.get(
                    "last_sent",
                    0
                )
            )

            if (
                current_time - last_sent
                < interval
            ):
                continue

            try:
                guild = bot.get_guild(
                    int(guild_id)
                )

                if not guild:
                    continue

                channel = guild.get_channel(
                    int(
                        announcement.get(
                            "channel_id",
                            0
                        )
                    )
                )

                if not channel:
                    continue

                await channel.send(
                    announcement.get(
                        "message",
                        "📢 Announcement"
                    )
                )

                announcement["last_sent"] = (
                    current_time
                )

                changed = True

            except (
                TypeError,
                ValueError,
                discord.Forbidden,
                discord.HTTPException
            ):
                continue

    if changed:
        save_json(
            ANNOUNCEMENTS_FILE,
            data
        )


@auto_announcement_loop.before_loop
async def before_auto_announcements():
    await bot.wait_until_ready()
    # =========================================================
# REMINDER COMMAND
# =========================================================

@tree.command(
    name="remindme",
    description="Create a personal reminder"
)
@app_commands.describe(
    minutes="How many minutes until the reminder",
    message="What should I remind you about?"
)
async def remindme(
    interaction: discord.Interaction,
    minutes: app_commands.Range[int, 1, 10080],
    message: str
):
    reminder_data = load_json(
        REMINDERS_FILE,
        {
            "reminders": []
        }
    )

    reminders = reminder_data.setdefault(
        "reminders",
        []
    )

    reminder_id = secrets.token_hex(8)

    due_at = (
        time.time()
        + minutes * 60
    )

    reminders.append({
        "id": reminder_id,
        "guild_id": (
            str(interaction.guild.id)
            if interaction.guild
            else None
        ),
        "channel_id": str(
            interaction.channel_id
        ),
        "user_id": str(
            interaction.user.id
        ),
        "message": message[:1000],
        "due_at": due_at
    })

    save_json(
        REMINDERS_FILE,
        reminder_data
    )

    await interaction.response.send_message(
        (
            f"⏰ I will remind you in "
            f"**{minutes} minute"
            f"{'s' if minutes != 1 else ''}**.\n"
            f"**Reminder:** {message[:1000]}"
        ),
        ephemeral=True
    )
    # =========================================================
# REMINDER LOOP
# =========================================================

@tasks.loop(seconds=30)
async def reminder_loop():
    reminder_data = load_json(
        REMINDERS_FILE,
        {
            "reminders": []
        }
    )

    reminders = reminder_data.get(
        "reminders",
        []
    )

    current_time = time.time()
    remaining_reminders = []
    changed = False

    for reminder in reminders:
        due_at = float(
            reminder.get(
                "due_at",
                0
            )
        )

        if due_at > current_time:
            remaining_reminders.append(
                reminder
            )
            continue

        try:
            channel = bot.get_channel(
                int(
                    reminder.get(
                        "channel_id",
                        0
                    )
                )
            )

            if channel is None:
                changed = True
                continue

            await channel.send(
                (
                    f"<@{reminder.get('user_id')}> ⏰ "
                    f"**Reminder:** "
                    f"{reminder.get('message', 'No reminder text.')}"
                )
            )

            changed = True

        except (
            TypeError,
            ValueError,
            discord.Forbidden,
            discord.HTTPException
        ):
            changed = True

    if changed:
        reminder_data["reminders"] = (
            remaining_reminders
        )

        save_json(
            REMINDERS_FILE,
            reminder_data
        )


@reminder_loop.before_loop
async def before_reminder_loop():
    await bot.wait_until_ready()
# =========================================================
# ROLE MANAGER COMMANDS
# =========================================================

@tree.command(
    name="roleadd",
    description="Admin: Add a role to a member"
)
@app_commands.checks.has_permissions(
    manage_roles=True
)
@app_commands.describe(
    user="Member receiving the role",
    role="Role to add"
)
async def roleadd(
    interaction: discord.Interaction,
    user: discord.Member,
    role: discord.Role
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    bot_member = interaction.guild.me

    if bot_member is None:
        await interaction.response.send_message(
            "❌ I could not check my role permissions.",
            ephemeral=True
        )
        return

    if role.is_default():
        await interaction.response.send_message(
            "❌ The @everyone role cannot be assigned.",
            ephemeral=True
        )
        return

    if role >= bot_member.top_role:
        await interaction.response.send_message(
            "❌ I cannot manage that role. Move my bot role above it.",
            ephemeral=True
        )
        return

    if role in user.roles:
        await interaction.response.send_message(
            f"❌ {user.mention} already has {role.mention}.",
            ephemeral=True
        )
        return

    try:
        await user.add_roles(
            role,
            reason=(
                f"Role added by "
                f"{interaction.user}"
            )
        )

        await interaction.response.send_message(
            f"✅ Added {role.mention} to {user.mention}."
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I do not have permission to add that role.",
            ephemeral=True
        )


@tree.command(
    name="roleremove",
    description="Admin: Remove a role from a member"
)
@app_commands.checks.has_permissions(
    manage_roles=True
)
@app_commands.describe(
    user="Member losing the role",
    role="Role to remove"
)
async def roleremove(
    interaction: discord.Interaction,
    user: discord.Member,
    role: discord.Role
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "❌ This command can only be used in a server.",
            ephemeral=True
        )
        return

    bot_member = interaction.guild.me

    if bot_member is None:
        await interaction.response.send_message(
            "❌ I could not check my role permissions.",
            ephemeral=True
        )
        return

    if role.is_default():
        await interaction.response.send_message(
            "❌ The @everyone role cannot be removed.",
            ephemeral=True
        )
        return

    if role >= bot_member.top_role:
        await interaction.response.send_message(
            "❌ I cannot manage that role. Move my bot role above it.",
            ephemeral=True
        )
        return

    if role not in user.roles:
        await interaction.response.send_message(
            f"❌ {user.mention} does not have {role.mention}.",
            ephemeral=True
        )
        return

    try:
        await user.remove_roles(
            role,
            reason=(
                f"Role removed by "
                f"{interaction.user}"
            )
        )

        await interaction.response.send_message(
            f"✅ Removed {role.mention} from {user.mention}."
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I do not have permission to remove that role.",
            ephemeral=True
        )
# ------------------- ECONOMY EMBEDS -------------------
def economy_embed(interaction: discord.Interaction, title: str, description: str = "", colour=None):
    """Consistent Pirates Bot styling for economy and casino responses."""
    embed = discord.Embed(
        title=f"🏴‍☠️ {title}",
        description=description or None,
        colour=colour or discord.Color.from_rgb(151, 35, 35)
    )
    if interaction.guild:
        embed.set_author(
            name=interaction.guild.name,
            icon_url=interaction.guild.icon.url if interaction.guild.icon else None
        )
    embed.set_footer(
        text=f"Pirates Bot • {interaction.user.display_name}",
        icon_url=interaction.user.display_avatar.url
    )
    return embed


# ------------------- ECONOMY -------------------
@tree.command(name="balance", description="Check balance")
async def balance(interaction: discord.Interaction):
    users = get_bank(interaction.guild_id)
    u = users.get(str(interaction.user.id), {"wallet": 0, "bank": 0})
    await interaction.response.send_message(embed=economy_embed(
        interaction, "Your Balance",
        f"💵 **Wallet**\n` ${u['wallet']:,} `\n\n🏦 **Bank**\n` ${u['bank']:,} `\n\n💰 **Total**\n` ${u['wallet'] + u['bank']:,} `",
        discord.Color.gold()
    ))

@tree.command(name="work", description="Work to earn money")
@app_commands.checks.cooldown(1, 600)
async def work(interaction: discord.Interaction):
    config = _guild_economy_settings(interaction.guild_id)
    work_config = config.get("work", {})
    minimum = max(0, int(work_config.get("min_reward", 10) or 10))
    maximum = max(minimum, int(work_config.get("max_reward", 100) or 100))
    earn = random.randint(minimum, maximum)
    update_bank(interaction.guild_id, interaction.user.id, earn)
    await interaction.response.send_message(embed=economy_embed(interaction, "Work Complete", f"🛠 You earned **${earn:,}**."))

@tree.command(name="daily", description="Claim daily reward")
@app_commands.checks.cooldown(1, 86400)
async def daily(interaction: discord.Interaction):
    config = _guild_economy_settings(interaction.guild_id)
    reward = max(
        0,
        int(config.get("daily", {}).get("reward", DAILY_REWARD) or DAILY_REWARD)
    )
    update_bank(
        interaction.guild_id,
        interaction.user.id,
        reward
    )
    await interaction.response.send_message(embed=economy_embed(interaction, "Daily Reward", f"🎁 You received **${reward:,}**.", discord.Color.green()))

@tree.command(name="deposit")
async def deposit(interaction: discord.Interaction, amount: int):
    users = get_bank(interaction.guild_id)
    uid = str(interaction.user.id)
    if amount > users.get(uid, {}).get("wallet", 0):
        return await interaction.response.send_message("❌ Not enough money")
    update_bank(interaction.guild_id, interaction.user.id, -amount)
    update_bank(interaction.guild_id, interaction.user.id, amount, bank=True)
    await interaction.response.send_message(embed=economy_embed(interaction, "Deposit Successful", f"🏦 Deposited **${amount:,}** into your bank."))

@tree.command(name="withdraw")
async def withdraw(interaction: discord.Interaction, amount: int):
    users = get_bank(interaction.guild_id)
    uid = str(interaction.user.id)
    if amount > users.get(uid, {}).get("bank", 0):
        return await interaction.response.send_message("❌ Not enough in bank")
    update_bank(interaction.guild_id, interaction.user.id, -amount, bank=True)
    update_bank(interaction.guild_id, interaction.user.id, amount)
    await interaction.response.send_message(embed=economy_embed(interaction, "Withdrawal Successful", f"💸 Withdrew **${amount:,}** from your bank."))

@tree.command(name="slots")
@app_commands.checks.cooldown(1, 30)
async def slots(interaction: discord.Interaction, bet: int):
    users = get_bank(interaction.guild_id)
    if bet > users.get(str(interaction.user.id), {}).get("wallet", 0):
        return await interaction.response.send_message("❌ Not enough money")

    emojis = ["🍒","🍋","🍊","🍇","💎"]
    result = [random.choice(emojis) for _ in range(3)]
    update_bank(interaction.guild_id, interaction.user.id, -bet)

    if len(set(result)) == 1:
        win = bet * 5
        update_bank(interaction.guild_id, interaction.user.id, win)
        msg = f"{''.join(result)} 🎉 Won ${win}"
    elif len(set(result)) == 2:
        win = bet * 2
        update_bank(interaction.guild_id, interaction.user.id, win)
        msg = f"{''.join(result)} 👍 Won ${win}"
    else:
        msg = f"{''.join(result)} ❌ Lost ${bet}"

    await interaction.response.send_message(embed=economy_embed(interaction, "Slots", msg, discord.Color.gold()))
    
    # =========================================================
# ADMIN ECONOMY COMMANDS
# =========================================================

ACCOUNT_CHOICES = [
    app_commands.Choice(
        name="Cash / Wallet",
        value="wallet"
    ),
    app_commands.Choice(
        name="Bank",
        value="bank"
    )
]


@tree.command(
    name="addmoney",
    description="Admin: Add money to a member"
)
@app_commands.checks.has_permissions(
    administrator=True
)
@app_commands.describe(
    user="Member receiving the money",
    amount="Amount of money to add",
    account="Choose cash or bank"
)
@app_commands.choices(
    account=ACCOUNT_CHOICES
)
async def addmoney(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: int,
    account: app_commands.Choice[str]
):
    if amount <= 0:
        await interaction.response.send_message(
            "❌ The amount must be greater than zero.",
            ephemeral=True
        )
        return

    users = get_bank(interaction.guild_id)
    user_id = str(user.id)

    users.setdefault(
        user_id,
        {
            "wallet": 0,
            "bank": 0,
            "last_daily": None
        }
    )

    account_key = account.value
    users[user_id][account_key] = (
        users[user_id].get(account_key, 0)
        + amount
    )

    save_bank(
        interaction.guild_id,
        users
    )

    account_name = (
        "cash"
        if account_key == "wallet"
        else "bank"
    )

    await interaction.response.send_message(
        f"✅ Added **${amount:,}** to "
        f"{user.mention}'s **{account_name}**."
    )


@tree.command(
    name="add-money-role",
    description="Admin: add money to every member with a selected role"
)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.guild_only()
@app_commands.describe(
    role="Discord role whose members will receive money",
    amount="Amount to add to each member",
    account="Choose cash/wallet or bank"
)
@app_commands.choices(account=ACCOUNT_CHOICES)
async def addmoneyrole(
    interaction: discord.Interaction,
    role: discord.Role,
    amount: app_commands.Range[int, 1, 2000000000],
    account: app_commands.Choice[str]
):
    if role.is_default():
        return await interaction.response.send_message("❌ You cannot distribute money to the @everyone role.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        members = [member async for member in interaction.guild.fetch_members(limit=None)]
    except (discord.Forbidden, discord.HTTPException):
        return await interaction.followup.send("I couldn't retrieve the full server member list, so no money was added. Check the bot's Server Members Intent and permissions.", ephemeral=True)
    recipients = [member for member in members if role in member.roles]
    if not recipients:
        return await interaction.followup.send(f"No members currently have {role.mention}. No balances were changed.", ephemeral=True)
    users = get_bank(interaction.guild_id)
    account_key = account.value
    for member in recipients:
        uid = str(member.id)
        users.setdefault(uid, {"wallet": 0, "bank": 0, "last_daily": None})
        users[uid][account_key] = int(users[uid].get(account_key, 0) or 0) + int(amount)
    save_bank(interaction.guild_id, users)
    account_name = "wallet" if account_key == "wallet" else "bank"
    await interaction.followup.send(
        f"✅ Added **${amount:,}** to the **{account_name}** of **{len(recipients)}** member(s) with {role.mention}.",
        ephemeral=True,
    )


@tree.command(
    name="removemoney",
    description="Admin: Remove money from a member"
)
@app_commands.checks.has_permissions(
    administrator=True
)
@app_commands.describe(
    user="Member losing the money",
    amount="Amount of money to remove",
    account="Choose cash or bank"
)
@app_commands.choices(
    account=ACCOUNT_CHOICES
)
async def removemoney(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: int,
    account: app_commands.Choice[str]
):
    if amount <= 0:
        await interaction.response.send_message(
            "❌ The amount must be greater than zero.",
            ephemeral=True
        )
        return

    users = get_bank(interaction.guild_id)
    user_id = str(user.id)

    users.setdefault(
        user_id,
        {
            "wallet": 0,
            "bank": 0,
            "last_daily": None
        }
    )

    account_key = account.value
    current_balance = users[user_id].get(
        account_key,
        0
    )

    removed_amount = min(
        amount,
        current_balance
    )

    users[user_id][account_key] = max(
        0,
        current_balance - amount
    )

    save_bank(
        interaction.guild_id,
        users
    )

    account_name = (
        "cash"
        if account_key == "wallet"
        else "bank"
    )

    await interaction.response.send_message(
        f"✅ Removed **${removed_amount:,}** from "
        f"{user.mention}'s **{account_name}**."
    )

@tree.command(
    name="economywipe",
    description="Admin: Reset a member's entire economy balance"
)
@app_commands.checks.has_permissions(
    administrator=True
)
@app_commands.describe(
    user="Member whose economy data will be reset"
)
async def economywipe(
    interaction: discord.Interaction,
    user: discord.Member
):
    users = get_bank(interaction.guild_id)
    user_id = str(user.id)

    users[user_id] = {
        "wallet": 0,
        "bank": 0,
        "last_daily": None
    }

    save_bank(
        interaction.guild_id,
        users
    )

    await interaction.response.send_message(
        f"🗑️ {user.mention}'s economy data was reset.\n"
        f"**Cash:** $0\n"
        f"**Bank:** $0"
    )
# ------------------- REACTION ROLES -------------------
@tree.command(name="setreactionrole")
async def setreactionrole(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message_id: str,
    emoji: str,
    role: discord.Role
):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Admin only", ephemeral=True)

    roles = get_reaction_roles()
    gid = str(interaction.guild.id)
    roles.setdefault(gid, {}).setdefault(message_id, {})[emoji] = role.id
    update_reaction_roles(roles)

    await interaction.response.send_message("✅ Reaction role set")

# ------------------- FLAG TRANSLATOR -------------------
# React to a message with one of these flags to post a translation in the same server channel.
FLAG_TRANSLATIONS = {
    "🇫🇷": ("FR", "French"),
    "🇩🇪": ("DE", "German"),
    "🇪🇸": ("ES", "Spanish"),
    "🇮🇹": ("IT", "Italian"),
    "🇵🇹": ("PT-PT", "Portuguese"),
    "🇧🇷": ("PT-BR", "Brazilian Portuguese"),
    "🇬🇧": ("EN-GB", "English (UK)"),
    "🇺🇸": ("EN-US", "English (US)"),
    "🇳🇱": ("NL", "Dutch"),
    "🇵🇱": ("PL", "Polish"),
    "🇷🇺": ("RU", "Russian"),
    "🇺🇦": ("UK", "Ukrainian"),
    "🇯🇵": ("JA", "Japanese"),
    "🇨🇳": ("ZH-HANS", "Chinese (Simplified)"),
    "🇰🇷": ("KO", "Korean"),
    "🇹🇷": ("TR", "Turkish"),
    "🇸🇦": ("AR", "Arabic"),
}

TRANSLATION_COOLDOWN = {}


def _gemini_translate_sync(
    text: str,
    target_code: str,
    target_name: str
) -> dict:
    if not GEMINI_API_KEY:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured on the bot service."
        )

    instruction = (
        "You are a translation engine for a Discord bot. "
        f"Translate the supplied message into {target_name} "
        f"(language code {target_code}). "
        "Preserve usernames, URLs, emoji, line breaks and formatting where possible. "
        "Return ONLY the translated message. "
        "Do not explain the translation and do not add quotation marks."
    )

    request_body = json.dumps({
        "systemInstruction": {
            "parts": [{"text": instruction}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [{"text": text}]
            }
        ],
        "generationConfig": {
            "maxOutputTokens": 1200
        }
    }).encode("utf-8")

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{PIRATE_AI_MODEL}:generateContent"
    )

    api_request = urllib.request.Request(
        url,
        data=request_body,
        method="POST",
        headers={
            "x-goog-api-key": GEMINI_API_KEY,
            "Content-Type": "application/json",
            "User-Agent": "DayZDiscordBot-Gemini-Translator/1.0"
        }
    )

    try:
        with urllib.request.urlopen(api_request, timeout=30) as response:
            result = json.loads(
                response.read().decode("utf-8", errors="replace")
            )
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Gemini translation returned HTTP {error.code}: "
            f"{details[:300]}"
        ) from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError(
            f"Gemini translation connection failed: {error}"
        ) from error

    translated_text = _pirate_gemini_extract_text(result).strip()

    if not translated_text:
        raise RuntimeError("Gemini returned no translation.")

    return {
        "text": translated_text,
        "detected_source_language": "AUTO"
    }


async def translate_reacted_message(payload) -> bool:
    emoji = str(payload.emoji)
    language = FLAG_TRANSLATIONS.get(emoji)
    if language is None or payload.guild_id is None:
        return False

    if bot.user and payload.user_id == bot.user.id:
        return True

    target_code, target_name = language
    cooldown_key = (payload.user_id, payload.message_id, target_code)
    now = time.monotonic()
    if now - TRANSLATION_COOLDOWN.get(cooldown_key, 0) < 10:
        return True
    TRANSLATION_COOLDOWN[cooldown_key] = now

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(payload.channel_id)
        except discord.HTTPException:
            return True

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return True

    source_text = str(message.content or "").strip()
    if not source_text:
        return True

    # Keep requests and Discord embeds at a safe size.
    source_text = source_text[:4000]

    guild = bot.get_guild(payload.guild_id)
    member = guild.get_member(payload.user_id) if guild else None
    if member is None and guild is not None:
        try:
            member = await guild.fetch_member(payload.user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            member = None

    if member is None:
        return True

    try:
        translated = await asyncio.to_thread(
            _gemini_translate_sync,
            source_text,
            target_code,
            target_name
        )

        translated_text = str(translated.get("text", "")).strip()
        detected = str(
            translated.get("detected_source_language", "Unknown")
        ).upper()

        embed = discord.Embed(
            title=f"{emoji} Translation to {target_name}",
            description=translated_text[:4096],
            colour=discord.Color.blurple()
        )
        embed.add_field(
            name="Original message",
            value=source_text[:1024],
            inline=False
        )
        embed.set_footer(
            text=f"Translated with Gemini • #{getattr(channel, 'name', 'channel')}"
        )

        embed.set_author(
            name=f"Requested by {member.display_name}",
            icon_url=member.display_avatar.url
        )

        # Post the translation directly under the original message in the server.
        await message.reply(
            embed=embed,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none()
        )
    except Exception as error:
        print(f"Translator error: {error}")
        try:
            await message.reply(
                content="❌ Translation failed temporarily. Please try again in a moment.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=15
            )
        except discord.HTTPException:
            pass

    # Remove the user's flag so they can request the same translation again.
    try:
        await message.remove_reaction(payload.emoji, member)
    except (discord.Forbidden, discord.HTTPException):
        pass

    return True


@bot.event
async def on_raw_reaction_add(payload):
    # Translator and reaction roles intentionally share this single event handler.
    await translate_reacted_message(payload)

    all_roles = get_reaction_roles()
    role_id = None
    if "roles" in all_roles:
        if str(all_roles.get("message_id", "")) == str(payload.message_id):
            for item in all_roles.get("roles", []):
                if str(item.get("emoji")) == str(payload.emoji):
                    role_id = item.get("role_id")
                    break
    else:
        guild_roles = all_roles.get(str(payload.guild_id), {})
        role_id = guild_roles.get(str(payload.message_id), {}).get(str(payload.emoji))
    if not role_id:
        return
    guild = bot.get_guild(payload.guild_id)
    if guild is None:
        return
    member = guild.get_member(payload.user_id)
    if member is None or member.bot:
        return
    role = guild.get_role(int(role_id)) if str(role_id).isdigit() else None
    if role:
        await member.add_roles(role)

@bot.event
async def on_raw_reaction_remove(payload):
    all_roles = get_reaction_roles()
    role_id = None
    if "roles" in all_roles:
        if str(all_roles.get("message_id", "")) == str(payload.message_id):
            for item in all_roles.get("roles", []):
                if str(item.get("emoji")) == str(payload.emoji):
                    role_id = item.get("role_id")
                    break
    else:
        guild_roles = all_roles.get(str(payload.guild_id), {})
        role_id = guild_roles.get(str(payload.message_id), {}).get(str(payload.emoji))
    if not role_id:
        return
    guild = bot.get_guild(payload.guild_id)
    member = guild.get_member(payload.user_id)
    role = guild.get_role(int(role_id)) if str(role_id).isdigit() else None
    if role:
        await member.remove_roles(role)

# ------------------- WELCOME -------------------
@bot.event
async def on_member_join(member):
    data = get_welcome_settings().get(str(member.guild.id))
    if not data:
        return
    channel = member.guild.get_channel(data["channel"])
    if not channel:
        return

    msg = data["message"].replace("{user}", member.mention).replace("{server}", member.guild.name)
    if data.get("image"):
        embed = discord.Embed(description=msg, color=discord.Color.green())
        embed.set_image(url=data["image"])
        await channel.send(embed=embed)
    else:
        await channel.send(msg)

# ------------------- ERROR HANDLER (ADDED) -------------------
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message(
            f"⏳ Try again in {int(error.retry_after)}s",
            ephemeral=True
        )
    elif isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "❌ You do not have permission",
            ephemeral=True
        )
    else:
        raise error
        # ------------------- PAY -------------------
@tree.command(name="pay", description="Pay another member")
@app_commands.describe(member="Member", amount="Amount")
async def pay(interaction: discord.Interaction, member: discord.Member, amount: int):
    users = get_bank(interaction.guild_id)
    payer = str(interaction.user.id)

    if amount <= 0:
        return await interaction.response.send_message("❌ Invalid amount")

    if amount > users.get(payer, {}).get("wallet", 0):
        return await interaction.response.send_message("❌ Not enough money")

    update_bank(interaction.guild_id, interaction.user.id, -amount)
    update_bank(interaction.guild_id, member.id, amount)

    await interaction.response.send_message(
        f"💸 {interaction.user.mention} paid {member.mention} ${amount}"
    )

# ------------------- ROB -------------------
@tree.command(name="rob", description="Rob another member")
@app_commands.checks.cooldown(1, 900)  # 15 min cooldown
@app_commands.describe(member="Member")
async def rob(interaction: discord.Interaction, member: discord.Member):
    if member.bot:
        return await interaction.response.send_message("❌ You can't rob bots")

    users = get_bank(interaction.guild_id)
    victim_wallet = users.get(str(member.id), {}).get("wallet", 0)

    if victim_wallet <= 0:
        return await interaction.response.send_message("❌ They have no money")

    robbed = random.randint(10, min(50, victim_wallet))
    update_bank(interaction.guild_id, member.id, -robbed)
    update_bank(interaction.guild_id, interaction.user.id, robbed)

    await interaction.response.send_message(
        f"🦹 {interaction.user.mention} robbed {member.mention} for ${robbed}"
    )

# Money rankings are included in the DayZ /leaderboard category command.

# ------------------- BLACKJACK -------------------
class BlackjackView(discord.ui.View):
    def __init__(self, user, bet, guild_id):
        super().__init__(timeout=120)
        self.user = user
        self.bet = bet
        self.guild_id = guild_id
        self.player = [random.randint(1, 11), random.randint(1, 11)]
        self.dealer = [random.randint(1, 11), random.randint(1, 11)]

    def value(self, hand):
        return sum(hand)

    async def update(self, interaction):
        await interaction.response.edit_message(
            embed=economy_embed(interaction, "Blackjack", f"🃏 **Your hand:** {self.player} ({self.value(self.player)})\n🂠 **Dealer shows:** {self.dealer[0]}\n\nChoose **Hit** or **Stand**."),
            view=self
        )

    @discord.ui.button(label="Hit", style=discord.ButtonStyle.green)
    async def hit(self, interaction: discord.Interaction, _):
        if interaction.user != self.user:
            return
        self.player.append(random.randint(1, 11))
        if self.value(self.player) > 21:
            update_bank(self.guild_id, self.user.id, -self.bet)
            await interaction.response.edit_message(
                embed=economy_embed(interaction, "Blackjack • Bust", f"💥 You went over 21 and lost **${self.bet:,}**.\n**Final hand:** {self.player} ({self.value(self.player)})", discord.Color.red()),
                view=None
            )
            self.stop()
        else:
            await self.update(interaction)

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.red)
    async def stand(self, interaction: discord.Interaction, _):
        if interaction.user != self.user:
            return
        while self.value(self.dealer) < 17:
            self.dealer.append(random.randint(1, 11))

        p, d = self.value(self.player), self.value(self.dealer)

        if d > 21 or p > d:
            update_bank(self.guild_id, self.user.id, self.bet * 2)
            msg = f"🎉 You won ${self.bet}\nDealer: {self.dealer} ({d})"
        elif p == d:
            msg = f"🤝 Draw\nDealer: {self.dealer} ({d})"
        else:
            update_bank(self.guild_id, self.user.id, -self.bet)
            msg = f"❌ You lost ${self.bet}\nDealer: {self.dealer} ({d})"

        await interaction.response.edit_message(embed=economy_embed(interaction, "Blackjack • Result", msg, discord.Color.gold()), view=None)
        self.stop()

@tree.command(name="blackjack", description="Play blackjack")
@app_commands.checks.cooldown(1, 45)
@app_commands.describe(bet="Bet")
async def blackjack(interaction: discord.Interaction, bet: int):
    economy_config = _guild_economy_settings(interaction.guild_id)
    game_config = economy_config.get("blackjack", {})
    min_bet = max(1, int(game_config.get("min_bet", 10) or 10))
    max_bet = max(min_bet, int(game_config.get("max_bet", 1000) or 1000))

    if bet < min_bet or bet > max_bet:
        return await interaction.response.send_message(
            f"❌ Blackjack bets must be between ${min_bet:,} and ${max_bet:,}.",
            ephemeral=True
        )

    users = get_bank(interaction.guild_id)
    if bet > users.get(str(interaction.user.id), {}).get("wallet", 0):
        return await interaction.response.send_message("❌ Not enough money")

    view = BlackjackView(interaction.user, bet, interaction.guild_id)
    await interaction.response.send_message(
        embed=economy_embed(interaction, "Blackjack", f"🃏 **Your hand:** {view.player} ({sum(view.player)})\n🂠 **Dealer shows:** {view.dealer[0]}\n\nChoose **Hit** or **Stand**."),
        view=view
    )

# ------------------- ROULETTE -------------------
@tree.command(name="roulette", description="Play roulette")
@app_commands.checks.cooldown(1, 60)
@app_commands.describe(amount="Bet", choice="Red / Black / Green / 0-36")
async def roulette(interaction: discord.Interaction, amount: int, choice: str):
    economy_config = _guild_economy_settings(interaction.guild_id)
    game_config = economy_config.get("roulette", {})
    min_bet = max(1, int(game_config.get("min_bet", 10) or 10))
    max_bet = max(min_bet, int(game_config.get("max_bet", 1000) or 1000))

    if amount < min_bet or amount > max_bet:
        return await interaction.response.send_message(
            f"❌ Roulette bets must be between ${min_bet:,} and ${max_bet:,}.",
            ephemeral=True
        )

    users = get_bank(interaction.guild_id)
    if amount > users.get(str(interaction.user.id), {}).get("wallet", 0):
        return await interaction.response.send_message("❌ Not enough money")

    colors = {i: "red" if i % 2 == 0 else "black" for i in range(1, 37)}
    colors[0] = "green"
    winning = random.randint(0, 36)

    update_bank(interaction.guild_id, interaction.user.id, -amount)

    if choice.lower() in colors.values() and colors[winning] == choice.lower():
        win = amount * 2
        update_bank(interaction.guild_id, interaction.user.id, win)
        msg = f"🎡 {winning} ({colors[winning]}) — Won ${win}"
    elif choice.isdigit() and int(choice) == winning:
        win = amount * 36
        update_bank(interaction.guild_id, interaction.user.id, win)
        msg = f"🎯 Exact hit! Won ${win}"
    else:
        msg = f"🎡 {winning} ({colors[winning]}) — Lost ${amount}"

    await interaction.response.send_message(embed=economy_embed(interaction, "Roulette", msg, discord.Color.gold()))

# ------------------- WELCOME COMMANDS -------------------
@tree.command(name="setwelcome")
async def setwelcome(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: str,
    image_url: str = None
):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Admin only", ephemeral=True)

    data = _guild_feature_read(WELCOME_FILE, interaction.guild.id, {})
    data.update({
        "guild_id": str(interaction.guild.id),
        "enabled": True,
        "channel": str(channel.id),
        "message": message,
        "image": image_url
    })
    _guild_feature_write(WELCOME_FILE, interaction.guild.id, data)
    await interaction.response.send_message("✅ Welcome message set")

@tree.command(name="removewelcome")
async def removewelcome(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Admin only", ephemeral=True)

    _guild_feature_write(WELCOME_FILE, interaction.guild.id, {})
    await interaction.response.send_message("✅ Welcome removed")

# ------------------- REMOVE ALL MESSAGES -------------------
@tree.command(name="removeallmsgs", description="Delete all messages in a channel")
async def removeallmsgs(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Admin only", ephemeral=True)

    await interaction.response.send_message(f"🧹 Clearing {channel.mention}...")
    await channel.purge()
    await interaction.followup.send("✅ Done!")
    
# ------------------- AUTO ROLE SYSTEM -------------------
def get_auto_roles():
    return load_json("autoroles.json", {})

def update_auto_roles(data):
    save_json("autoroles.json", data)

@tree.command(name="setautorole", description="Set a role to give automatically to new members")
@app_commands.describe(role="Role to assign automatically")
async def setautorole(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admin only", ephemeral=True)

    data = get_auto_roles()
    data[str(interaction.guild.id)] = role.id
    update_auto_roles(data)
    await interaction.response.send_message(f"✅ Auto role set to {role.name}")

@tree.command(name="removeautorole", description="Remove the auto role")
async def removeautorole(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admin only", ephemeral=True)

    data = get_auto_roles()
    data.pop(str(interaction.guild.id), None)
    update_auto_roles(data)
    await interaction.response.send_message("✅ Auto role removed")
# ------------------- EVENT: APPLY AUTO ROLE -------------------
@bot.event
async def on_member_join(member):
    # Dashboard audit log: keep this in the final active on_member_join handler.
    save_guild_log(
        member.guild.id,
        "member_join",
        {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "joined_at": member.joined_at.isoformat() if member.joined_at else None,
            "created_at": member.created_at.isoformat(),
            "bot": member.bot
        }
    )

    # Load this guild's welcome configuration from the persistent per-guild store.
    welcome_data = _guild_feature_read(WELCOME_FILE, member.guild.id, {})
    if not welcome_data:
        print(f"[WELCOME] No saved welcome settings for guild {member.guild.id}")
    elif not welcome_data.get("enabled", True):
        print(f"[WELCOME] Disabled for guild {member.guild.id}")
    else:
        channel_value = welcome_data.get("channel") or welcome_data.get("channel_id") or ""
        channel = None
        if str(channel_value).isdigit():
            channel_id = int(channel_value)
            channel = member.guild.get_channel(channel_id)
            # Cache misses can happen after reconnects; fetch the configured
            # channel from Discord instead of silently dropping the greeting.
            if channel is None:
                try:
                    channel = await bot.fetch_channel(channel_id)
                except discord.NotFound:
                    print(f"[WELCOME] Configured channel {channel_id} does not exist")
                except discord.Forbidden:
                    print(f"[WELCOME] Bot cannot access configured channel {channel_id}")
                except discord.HTTPException as error:
                    print(f"[WELCOME] Could not fetch channel {channel_id}: {error}")

        if channel is None:
            print(f"[WELCOME] No usable channel for guild {member.guild.id}; configured value={channel_value!r}")
        else:
            content = str(welcome_data.get("message") or "Welcome {user} to {server}!")
            content = content.replace("{user}", member.mention).replace("{server}", member.guild.name)
            image_url = welcome_data.get("banner_url") or welcome_data.get("image_url") or welcome_data.get("image")
            try:
                if image_url:
                    embed = discord.Embed(description=content, color=discord.Color.red())
                    embed.set_image(url=image_url)
                    await channel.send(embed=embed)
                else:
                    await channel.send(content)
                print(f"[WELCOME] Sent greeting for member {member.id} in guild {member.guild.id} to channel {channel.id}")
            except discord.Forbidden as error:
                print(f"[WELCOME] Missing send/embed permissions in channel {getattr(channel, 'id', channel_value)}: {error}")
            except discord.HTTPException as error:
                print(f"[WELCOME] Discord rejected greeting in guild {member.guild.id}: {error}")

            dm_settings = welcome_data.get("dm", {})
            if dm_settings.get("enabled"):
                try:
                    dm_text = str(dm_settings.get("message", content)).replace("{user}", member.name).replace("{server}", member.guild.name)
                    await member.send(dm_text)
                except discord.Forbidden:
                    print(f"[WELCOME] Could not DM member {member.id}; their DMs are closed")
                except discord.HTTPException as error:
                    print(f"[WELCOME] DM failed for member {member.id}: {error}")

    # Apply auto role
    autoroles = get_auto_roles()
    role_id = autoroles.get(str(member.guild.id))
    if role_id:
        role = member.guild.get_role(role_id)
        if role:
            try:
                await member.add_roles(role)
            except Exception as e:
                print(f"Failed to add auto role: {e}")
                
# ------------------- ADMIN ECONOMY MANAGEMENT -------------------
@tree.command(name="money", description="Admin: Add, remove, or reset money for a member")
@app_commands.describe(
    member="The member to modify",
    action="Action to perform: add, remove, or reset",
    amount="Amount to add or remove (ignored if reset)"
)
async def money(interaction: discord.Interaction, member: discord.Member, action: str, amount: int = 0):
    # Check if admin
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admin only", ephemeral=True)
    
    users = get_bank(interaction.guild_id)
    user_id = str(member.id)
    if user_id not in users:
        users[user_id] = {"wallet": 0, "bank": 0, "last_daily": None}

    action = action.lower()
    if action == "add":
        users[user_id]["wallet"] += amount
        update_bank(interaction.guild_id, member.id, 0)  # Save changes to file
        await interaction.response.send_message(f"✅ Added ${amount} to {member.mention}'s wallet.")
    elif action == "remove":
        users[user_id]["wallet"] -= amount
        if users[user_id]["wallet"] < 0:
            users[user_id]["wallet"] = 0
        update_bank(interaction.guild_id, member.id, 0)  # Save changes to file
        await interaction.response.send_message(f"✅ Removed ${amount} from {member.mention}'s wallet.")
    elif action == "reset":
        users[user_id]["wallet"] = 0
        users[user_id]["bank"] = 0
        update_bank(interaction.guild_id, member.id, 0)  # Save changes to file
        await interaction.response.send_message(f"✅ Reset {member.mention}'s wallet and bank to $0.")
    else:
        await interaction.response.send_message("❌ Invalid action! Use `add`, `remove`, or `reset`.", ephemeral=True)
    
    # Save only this Discord server's balances.
    save_bank(
        interaction.guild_id,
        users
    )

# ------------------- VIEW OTHER USER BALANCE -------------------
@tree.command(name="balanceof", description="View another member's wallet and bank balance")
@app_commands.describe(member="The member to check")
async def balanceof(interaction: discord.Interaction, member: discord.Member):
    users = get_bank(interaction.guild_id)
    data = users.get(str(member.id), {"wallet": 0, "bank": 0})

    await interaction.response.send_message(
        f"💰 **{member.display_name}'s Balance**\n"
        f"Wallet: **${data['wallet']}**\n"
        f"Bank: **${data['bank']}**"
    )
# ------------------- DASHBOARD LIVE APPLY -------------------
def _guild_economy_settings(guild_id):
    """Load economy settings from the selected Discord server's dashboard file."""
    gid = str(guild_id or "").strip()
    defaults = {
        "work": {"min_reward": 10, "max_reward": 100, "cooldown": 600},
        "crime": {"success_chance": 50, "min_reward": 50, "max_reward": 250, "fail_loss": 50, "cooldown": 900},
        "rob": {"success_chance": 40, "min_reward": 10, "max_reward": 100, "fail_loss": 50, "cooldown": 900},
        "blackjack": {"min_bet": 10, "max_bet": 1000, "cooldown": 45},
        "roulette": {"min_bet": 10, "max_bet": 1000, "cooldown": 60},
        "daily": {"reward": DAILY_REWARD, "cooldown": 86400},
        "weekly": {"reward": 2500, "cooldown": 604800},
        "bank": {"max_storage": 1000000, "interest_rate": 0, "interest_cooldown": 86400},
    }
    if not gid.isdigit():
        return defaults
    path = os.path.join(BOT_CONFIG_DIR, "guild_data", gid, "economy.json")
    settings = _read_config(path, {})
    if not isinstance(settings, dict):
        settings = {}
    for section, values in defaults.items():
        current = settings.get(section)
        if not isinstance(current, dict):
            current = {}
        settings[section] = {**values, **current}
    return settings


def _read_config(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {} if default is None else default


def _write_config(path, data):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=4, ensure_ascii=False)


def _find_text_channel(channel_id):
    value = str(channel_id or "").strip()
    if not value.isdigit():
        return None
    channel = bot.get_channel(int(value))
    return channel if isinstance(channel, discord.TextChannel) else None


def _find_guild_text_channel(guild_id, channel_id):
    """Return a text channel only if it belongs to the requested Discord guild."""
    guild_value = str(guild_id or "").strip()
    channel_value = str(channel_id or "").strip()

    if not guild_value.isdigit() or not channel_value.isdigit():
        return None

    guild = bot.get_guild(int(guild_value))
    if guild is None:
        return None

    channel = guild.get_channel(int(channel_value))
    return channel if isinstance(channel, discord.TextChannel) else None


async def _send_or_edit(channel, config, message_key, *, content=None, embed=None, view=None):
    message = None
    message_id = str(config.get(message_key, "")).strip()
    if message_id.isdigit():
        try:
            message = await channel.fetch_message(int(message_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    if message:
        await message.edit(content=content, embed=embed, view=view)
    else:
        message = await channel.send(content=content, embed=embed, view=view)
        config[message_key] = str(message.id)
    return message



async def apply_dashboard_feature(feature, guild_id=None):
    if feature == "dayz":
        if not str(guild_id or "").isdigit():
            raise RuntimeError("A valid Discord server is required.")

        config = _dz_servers().get(str(guild_id))
        if not isinstance(config, dict):
            raise RuntimeError("No DayZ settings are saved for this Discord server.")

        if config.get("enabled"):
            # Applying settings must not wait for remote Nitrado/FTPS calls.
            # The background monitor performs the first connection attempt and
            # records any connection error in dayz_state.json without making
            # the dashboard request time out or falsely report that saving failed.
            if not dayz_log_loop.is_running():
                dayz_log_loop.start()
                print("DayZ log monitor started.")

            guild = bot.get_guild(int(guild_id))
            return {
                "message": (
                    "DayZ settings saved and live monitoring enabled for "
                    f"{guild.name if guild else guild_id}. "
                    "The background monitor is checking the Nitrado admin logs."
                )
            }

        return {"message": "DayZ settings saved for this server (integration disabled)."}

    if feature == "rules":
        data = _guild_feature_read(RULES_FILE, guild_id, {"menu": {}, "sections": {}})
        menu = data.setdefault("menu", {})
        if not data.get("sections"):
            raise RuntimeError("Add at least one rules section first.")
        channel = _find_guild_text_channel(guild_id, menu.get("channel_id"))
        if not channel:
            raise RuntimeError("Choose a valid rules channel.")
        embed = discord.Embed(
            title=menu.get("title", "🏴‍☠️ Pirates Server Rules"),
            description=menu.get("description", "Choose a rules section below."),
            colour=parse_colour(menu.get("color", "991111"))
        )
        if menu.get("thumbnail_url"): embed.set_thumbnail(url=menu["thumbnail_url"])
        if menu.get("image_url"): embed.set_image(url=menu["image_url"])
        if menu.get("footer"): embed.set_footer(text=menu["footer"])
        await _send_or_edit(channel, menu, "message_id", embed=embed, view=RulesMenuView(guild_id))
        _guild_feature_write(RULES_FILE, guild_id, data)
        return {"message": f"Rules menu updated in #{channel.name}"}

    if feature == "embeds":
        data = _guild_feature_read(EMBED_FILE, guild_id, {})
        channel = _find_guild_text_channel(guild_id, data.get("channel_id"))
        if not channel: raise RuntimeError("Choose a valid embed channel.")
        embed = discord.Embed(
            title=data.get("title") or None,
            description=data.get("description") or None,
            colour=parse_colour(data.get("color", "ff0000"))
        )
        if data.get("thumbnail"): embed.set_thumbnail(url=data["thumbnail"])
        if data.get("image"): embed.set_image(url=data["image"])
        if data.get("footer"): embed.set_footer(text=data["footer"])
        await _send_or_edit(channel, data, "message_id", embed=embed)
        _guild_feature_write(EMBED_FILE, guild_id, data)
        return {"message": f"Embed updated in #{channel.name}"}

    if feature == "tickets":
        data = load_ticket_settings(guild_id)

        if not data.get("enabled", True):
            raise RuntimeError(
                "The ticket system is currently disabled."
            )

        channel = _find_text_channel(
            data.get("ticket_channel")
        )

        if not channel:
            raise RuntimeError(
                "Choose a valid ticket panel channel."
            )

        enabled_options = active_ticket_options(guild_id)

        if not enabled_options:
            raise RuntimeError(
                "Create at least one enabled ticket option."
            )

        if len(enabled_options) > 25:
            raise RuntimeError(
                "Discord allows a maximum of 25 ticket options."
            )

        panel = data.get("panel", {})

        embed = discord.Embed(
            title=panel.get(
                "title",
                "🎟 Open a Ticket"
            ),
            description=panel.get(
                "description",
                "Select the type of ticket you want to open."
            ),
            colour=parse_colour(
                panel.get("color", "991111")
            )
        )

        footer = str(
            panel.get("footer", "")
        ).strip()

        image_url = str(
            panel.get("image_url", "")
        ).strip()

        thumbnail_url = str(
            panel.get("thumbnail_url", "")
        ).strip()

        if footer:
            embed.set_footer(text=footer)

        if image_url:
            embed.set_image(url=image_url)

        if thumbnail_url:
            embed.set_thumbnail(url=thumbnail_url)

        selection_type = str(
            data.get("selection_type", "buttons")
        ).lower()

        if selection_type == "dropdown":
            ticket_view = TicketDropdownView(guild_id)
        else:
            ticket_view = TicketButtonsView(guild_id)

        await _send_or_edit(
            channel,
            data,
            "panel_message_id",
            embed=embed,
            view=ticket_view
        )

        data["guild_id"] = str(channel.guild.id)
        data["option_count"] = len(
            data.get("options", [])
        )

        save_ticket_settings(data)

        return {
            "message": (
                f"Ticket panel updated in "
                f"#{channel.name}"
            )
        }

    if feature == "reaction_roles":
        data = _guild_feature_read(REACTION_ROLE_FILE, guild_id, {"roles": []})
        channel = _find_guild_text_channel(guild_id, data.get("channel_id"))
        if not channel: raise RuntimeError("Choose a valid reaction-role channel.")
        lines = ["React below to receive a role:"]
        for item in data.get("roles", []):
            role = channel.guild.get_role(int(item.get("role_id"))) if str(item.get("role_id", "")).isdigit() else None
            lines.append(f"{item.get('emoji', '🎭')} — {role.mention if role else 'Configured role'}")
        message = await _send_or_edit(channel, data, "message_id", content="\n".join(lines))
        for item in data.get("roles", []):
            if item.get("emoji"):
                try: await message.add_reaction(item["emoji"])
                except discord.HTTPException: pass
        data["guild_id"] = str(channel.guild.id)
        _guild_feature_write(REACTION_ROLE_FILE, guild_id, data)
        return {"message": f"Reaction roles updated in #{channel.name}"}

    if feature == "welcome":
        data = _guild_feature_read(WELCOME_FILE, guild_id, {})

        if not data.get("enabled", False):
            return {
                "message": "Welcome system saved for this server (currently disabled)."
            }

        channel = _find_guild_text_channel(
            guild_id,
            data.get("channel") or data.get("channel_id")
        )

        if not channel:
            raise RuntimeError(
                "Choose a valid welcome channel in this Discord server."
            )

        data["guild_id"] = str(guild_id)

        preview = str(
            data.get(
                "message",
                "Welcome {user} to {server}!"
            )
        )
        preview = (
            preview
            .replace("{user}", bot.user.mention)
            .replace("{server}", channel.guild.name)
        )

        embed = discord.Embed(
            title="👋 Welcome preview",
            description=preview,
            colour=discord.Color.red()
        )

        image = (
            data.get("banner_url")
            or data.get("image_url")
        )
        if image:
            embed.set_image(url=image)

        await _send_or_edit(
            channel,
            data,
            "preview_message_id",
            embed=embed
        )
        _guild_feature_write(
            WELCOME_FILE,
            guild_id,
            data
        )

        return {
            "message": f"Welcome settings applied in #{channel.name}"
        }

    if feature == "moderation":
        data = _guild_feature_read(MODERATION_FILE, guild_id, {})
        channel = _find_guild_text_channel(guild_id, data.get("log_channel"))
        if not channel: raise RuntimeError("Choose a valid moderation log channel.")
        automod = data.get("automod", {})
        description = (
            f"**Enabled:** {data.get('enabled', False)}\n"
            f"**Anti-spam:** {automod.get('anti_spam', False)}\n"
            f"**Anti-links:** {automod.get('anti_links', False)}\n"
            f"**Word filter:** {automod.get('word_filter', False)}"
        )
        embed = discord.Embed(title="🛡 Moderation settings updated", description=description, colour=discord.Color.red())
        await _send_or_edit(channel, data, "status_message_id", embed=embed)
        data["guild_id"] = str(channel.guild.id)
        _guild_feature_write(MODERATION_FILE, guild_id, data)
        return {"message": f"Moderation settings applied for {channel.guild.name}"}

    if feature == "polls":
        data = _guild_feature_read(POLL_FILE, guild_id, {})
        channel = _find_guild_text_channel(guild_id, data.get("channel_id"))
        if not channel:
            raise RuntimeError("Choose a valid poll channel.")

        question = str(data.get("question", "")).strip()
        if not question:
            raise RuntimeError("Enter a poll question.")

        colour = parse_colour(data.get("color", "5865F2"), 0x5865F2)
        embed = discord.Embed(
            title=data.get("title") or "📊 Poll",
            description=f"**{question}**",
            colour=colour
        )
        embed.add_field(name="✅ Yes", value="0", inline=True)
        embed.add_field(name="❌ No", value="0", inline=True)
        if data.get("footer"):
            embed.set_footer(text=str(data["footer"]))

        # A new poll is intentionally posted each time so old votes are not erased.
        message = await channel.send(embed=embed, view=PollView(question))
        data["message_id"] = str(message.id)
        data["guild_id"] = str(channel.guild.id)
        _guild_feature_write(POLL_FILE, guild_id, data)
        return {"message": f"Poll published in #{channel.name}", "message_id": str(message.id)}

    if feature == "giveaways":
        data = _guild_feature_read(GIVEAWAY_FILE, guild_id, {})
        channel = _find_guild_text_channel(guild_id, data.get("channel_id"))
        if not channel:
            raise RuntimeError("Choose a valid giveaway channel.")

        prize = str(data.get("prize", "")).strip()
        if not prize:
            raise RuntimeError("Enter a giveaway prize.")

        try:
            duration = max(10, int(data.get("duration_seconds", 3600)))
        except (TypeError, ValueError):
            duration = 3600

        colour = parse_colour(data.get("color", "F1C40F"), 0xF1C40F)
        embed = discord.Embed(
            title=data.get("title") or "🎉 Giveaway",
            description=(
                f"**Prize:** {prize}\n"
                f"**Winners:** {max(1, int(data.get('winner_count', 1)))}\n"
                f"**Ends in:** {duration} seconds\n\n"
                "Press the button below to enter!"
            ),
            colour=colour
        )
        if data.get("image_url"):
            embed.set_image(url=str(data["image_url"]))
        if data.get("footer"):
            embed.set_footer(text=str(data["footer"]))

        view = GiveawayView(
            duration,
            prize,
            winner_count=max(1, int(data.get("winner_count", 1)))
        )
        message = await channel.send(embed=embed, view=view)
        view.message = message
        data["message_id"] = str(message.id)
        data["guild_id"] = str(channel.guild.id)
        _guild_feature_write(GIVEAWAY_FILE, guild_id, data)
        return {"message": f"Giveaway started in #{channel.name}", "message_id": str(message.id)}

    if feature == "settings":
        data = _read_config(DASHBOARD_FILE, {})
        status_text = str(data.get("status", "DayZ Discord Bot"))
        await bot.change_presence(activity=discord.Game(name=status_text))
        return {"message": "Bot presence updated"}

    if feature == "economy":
        if not str(guild_id or "").isdigit():
            raise RuntimeError("A valid Discord server is required.")
        _guild_feature_read(ECONOMY_FILE, guild_id, {})
        guild = bot.get_guild(int(guild_id))
        return {
            "message": (
                "Economy settings saved for "
                f"{guild.name if guild else guild_id}"
            )
        }

    return {"message": "Settings applied"}




# ------------------- DAYZ DISCORD BOT HELP SETUP -------------------
PIRATES_HELP_IMAGE = os.path.join(
    BASE_DIR,
    "assets",
    "help",
    "pirates_bot_help.png"
)

PIRATES_DASHBOARD_URL = (
    "https://amusing-inspiration-production-eab1.up.railway.app/"
)


class PiratesHelpView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

        self.add_item(
            discord.ui.Button(
                label="Open DayZ Discord Bot Dashboard",
                emoji="🖥️",
                style=discord.ButtonStyle.link,
                url=PIRATES_DASHBOARD_URL,
            )
        )


help_group = app_commands.Group(
    name="help",
    description="DayZ Discord Bot help and setup tools"
)


@help_group.command(
    name="setup",
    description="Admin: Post the DayZ Discord Bot help guide"
)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(
    channel="Channel to post the help guide in; leave blank for this channel"
)
async def help_setup(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None
):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "❌ Use this command inside a Discord server.",
            ephemeral=True,
        )

    target = channel or interaction.channel

    if not isinstance(target, discord.TextChannel):
        return await interaction.response.send_message(
            "❌ Choose a normal Discord text channel.",
            ephemeral=True,
        )

    permissions = target.permissions_for(interaction.guild.me)
    if not permissions.view_channel or not permissions.send_messages:
        return await interaction.response.send_message(
            f"❌ I cannot send messages in {target.mention}.",
            ephemeral=True,
        )

    if not os.path.isfile(PIRATES_HELP_IMAGE):
        return await interaction.response.send_message(
            "❌ The DayZ Discord Bot help image is missing from "
            "`assets/help/pirates_bot_help.png`.",
            ephemeral=True,
        )

    await interaction.response.defer(ephemeral=True)

    image_file = discord.File(
        PIRATES_HELP_IMAGE,
        filename="pirates_bot_help.png"
    )

    embed = discord.Embed(
        title="☠️ DayZ Discord Bot Help Centre",
        description=(
            "Everything you need to get started with DayZ Discord Bot.\n\n"
            "Use the guide below for commands, game integrations and "
            "dashboard setup."
        ),
        colour=0xB8860B,
    )
    embed.set_image(url="attachment://pirates_bot_help.png")
    embed.set_footer(text="DayZ Discord Bot • Rule the server. Command the seas.")

    message = await target.send(
        embed=embed,
        file=image_file,
        view=PiratesHelpView(),
    )

    await interaction.followup.send(
        f"✅ Help guide posted in {target.mention}.\n"
        f"[Jump to message]({message.jump_url})",
        ephemeral=True,
    )


tree.add_command(help_group)


    # ------------------- READY -------------------


# =========================================================
# FONT / TEXT STYLE COMMAND
# =========================================================

_FONT_ASCII_LOWER = "abcdefghijklmnopqrstuvwxyz"
_FONT_ASCII_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_FONT_DIGITS = "0123456789"


def _font_range(start: int, count: int) -> str:
    return "".join(chr(start + index) for index in range(count))


FONT_STYLES = {
    "bold": {
        "label": "Bold",
        "lower": _font_range(0x1D41A, 26),
        "upper": _font_range(0x1D400, 26),
        "digits": _font_range(0x1D7CE, 10),
    },
    "italic": {
        "label": "Italic",
        "lower": _font_range(0x1D44E, 26),
        "upper": _font_range(0x1D434, 26),
        "digits": _FONT_DIGITS,
    },
    "bold_italic": {
        "label": "Bold Italic",
        "lower": _font_range(0x1D482, 26),
        "upper": _font_range(0x1D468, 26),
        "digits": _FONT_DIGITS,
    },
    "sans": {
        "label": "Sans Serif",
        "lower": _font_range(0x1D5BA, 26),
        "upper": _font_range(0x1D5A0, 26),
        "digits": _font_range(0x1D7E2, 10),
    },
    "sans_bold": {
        "label": "Sans Bold",
        "lower": _font_range(0x1D5EE, 26),
        "upper": _font_range(0x1D5D4, 26),
        "digits": _font_range(0x1D7EC, 10),
    },
    "sans_italic": {
        "label": "Sans Italic",
        "lower": _font_range(0x1D622, 26),
        "upper": _font_range(0x1D608, 26),
        "digits": _FONT_DIGITS,
    },
    "sans_bold_italic": {
        "label": "Sans Bold Italic",
        "lower": _font_range(0x1D656, 26),
        "upper": _font_range(0x1D63C, 26),
        "digits": _FONT_DIGITS,
    },
    "monospace": {
        "label": "Monospace",
        "lower": _font_range(0x1D68A, 26),
        "upper": _font_range(0x1D670, 26),
        "digits": _font_range(0x1D7F6, 10),
    },
    "double": {
        "label": "Double Struck",
        "lower": _font_range(0x1D552, 26),
        "upper": _font_range(0x1D538, 26),
        "digits": _font_range(0x1D7D8, 10),
    },
    "fraktur": {
        "label": "Fraktur",
        "lower": _font_range(0x1D51E, 26),
        "upper": _font_range(0x1D504, 26),
        "digits": _FONT_DIGITS,
    },
    "bold_fraktur": {
        "label": "Bold Fraktur",
        "lower": _font_range(0x1D586, 26),
        "upper": _font_range(0x1D56C, 26),
        "digits": _FONT_DIGITS,
    },
    "script": {
        "label": "Script",
        "lower": _font_range(0x1D4B6, 26),
        "upper": _font_range(0x1D49C, 26),
        "digits": _FONT_DIGITS,
    },
    "bold_script": {
        "label": "Bold Script",
        "lower": _font_range(0x1D4EA, 26),
        "upper": _font_range(0x1D4D0, 26),
        "digits": _FONT_DIGITS,
    },
    "fullwidth": {
        "label": "Fullwidth",
        "lower": _font_range(0xFF41, 26),
        "upper": _font_range(0xFF21, 26),
        "digits": _font_range(0xFF10, 10),
    },
    "circled": {
        "label": "Circled",
        "lower": _font_range(0x24D0, 26),
        "upper": _font_range(0x24B6, 26),
        "digits": "⓪①②③④⑤⑥⑦⑧⑨",
    },
}


_FONT_EXCEPTIONS = {
    "script": {
        "B": "ℬ", "E": "ℰ", "F": "ℱ", "H": "ℋ", "I": "ℐ",
        "L": "ℒ", "M": "ℳ", "R": "ℛ",
        "e": "ℯ", "g": "ℊ", "o": "ℴ",
    },
    "fraktur": {
        "C": "ℭ", "H": "ℌ", "I": "ℑ", "R": "ℜ", "Z": "ℨ",
    },
    "double": {
        "C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ",
        "R": "ℝ", "Z": "ℤ",
    },
    "italic": {
        "h": "ℎ",
    },
}


def pirates_apply_font_style(text: str, style_key: str) -> str:
    style = FONT_STYLES.get(style_key)
    if not style:
        return text

    translation = {}

    for source, target in zip(_FONT_ASCII_LOWER, style["lower"]):
        translation[source] = target

    for source, target in zip(_FONT_ASCII_UPPER, style["upper"]):
        translation[source] = target

    for source, target in zip(_FONT_DIGITS, style["digits"]):
        translation[source] = target

    translation.update(_FONT_EXCEPTIONS.get(style_key, {}))

    return "".join(
        translation.get(character, character)
        for character in str(text)
    )


@bot.tree.command(
    name="font",
    description="Change your message into a different Unicode text style"
)
@app_commands.describe(
    style="Choose the font/text style",
    message="The message you want to restyle"
)
@app_commands.choices(
    style=[
        app_commands.Choice(name="Bold", value="bold"),
        app_commands.Choice(name="Italic", value="italic"),
        app_commands.Choice(name="Bold Italic", value="bold_italic"),
        app_commands.Choice(name="Sans Serif", value="sans"),
        app_commands.Choice(name="Sans Bold", value="sans_bold"),
        app_commands.Choice(name="Sans Italic", value="sans_italic"),
        app_commands.Choice(name="Sans Bold Italic", value="sans_bold_italic"),
        app_commands.Choice(name="Monospace", value="monospace"),
        app_commands.Choice(name="Double Struck", value="double"),
        app_commands.Choice(name="Fraktur", value="fraktur"),
        app_commands.Choice(name="Bold Fraktur", value="bold_fraktur"),
        app_commands.Choice(name="Script", value="script"),
        app_commands.Choice(name="Bold Script", value="bold_script"),
        app_commands.Choice(name="Fullwidth", value="fullwidth"),
        app_commands.Choice(name="Circled", value="circled"),
    ]
)
async def font_command(
    interaction: discord.Interaction,
    style: app_commands.Choice[str],
    message: str
):
    message = str(message or "").strip()

    if not message:
        await interaction.response.send_message(
            "❌ Enter a message to restyle.",
            ephemeral=True
        )
        return

    if len(message) > 1000:
        await interaction.response.send_message(
            "❌ Keep the message under 1,000 characters.",
            ephemeral=True
        )
        return

    styled = pirates_apply_font_style(
        message,
        style.value
    )

    if len(styled) > 1900:
        styled = styled[:1900]

    embed = discord.Embed(
        title=f"✍️ {style.name}",
        description=styled,
        colour=discord.Colour.dark_red()
    )
    embed.add_field(
        name="Copyable text",
        value=f"```{styled}```"[:1024],
        inline=False
    )
    embed.set_footer(
        text="DayZ Discord Bot • Font Generator"
    )

    await interaction.response.send_message(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none()
    )




# =========================================================
# ADMIN MEMBER MODERATION SLASH COMMANDS
# =========================================================

async def _pirates_send_mod_reply(
    interaction: discord.Interaction,
    message: str
):
    """Reply safely even if another handler has already deferred."""
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def _pirates_can_moderate_member(
    interaction: discord.Interaction,
    member: discord.Member
):
    if interaction.guild is None:
        return False, "❌ This command can only be used inside a Discord server."

    if member.id == interaction.user.id:
        return False, "❌ You cannot use this moderation command on yourself."

    if member.id == interaction.guild.owner_id:
        return False, "❌ The server owner cannot be moderated."

    bot_member = interaction.guild.me
    if bot_member is None:
        return False, "❌ I could not determine my server permissions."

    if member.top_role >= bot_member.top_role:
        return (
            False,
            "❌ I cannot moderate that member. Move the DayZ Discord Bot role above "
            "their highest role."
        )

    # Administrators cannot moderate peers/superiors unless they own the guild.
    actor = interaction.user
    if (
        isinstance(actor, discord.Member)
        and actor.id != interaction.guild.owner_id
        and member.top_role >= actor.top_role
    ):
        return False, "❌ You cannot moderate a member with an equal or higher role."

    return True, ""


@bot.tree.command(
    name="ban-member",
    description="Ban a member from the Discord server."
)
@app_commands.describe(
    member="Member to ban",
    reason="Reason for the ban"
)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.guild_only()
async def ban_member_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    allowed, error = _pirates_can_moderate_member(interaction, member)
    if not allowed:
        await _pirates_send_mod_reply(interaction, error)
        return

    reason = str(reason).strip()[:450] or "No reason provided"

    try:
        await member.ban(
            reason=f"{reason} | Moderator: {interaction.user}"
        )
        save_guild_log(
            interaction.guild.id,
            "member_ban",
            {
                "user_id": str(member.id),
                "user_name": str(member),
                "display_name": member.display_name,
                "moderator_id": str(interaction.user.id),
                "moderator_name": str(interaction.user),
                "reason": reason
            }
        )
        await _pirates_send_mod_reply(
            interaction,
            f"🔨 **{member}** has been banned.\n**Reason:** {reason}"
        )
    except discord.Forbidden:
        await _pirates_send_mod_reply(
            interaction,
            "❌ I do not have permission to ban that member. Check my role position."
        )
    except discord.HTTPException as error:
        await _pirates_send_mod_reply(
            interaction,
            f"❌ Discord could not ban that member: {error}"
        )


@bot.tree.command(
    name="remove-member",
    description="Remove (kick) a member from the Discord server."
)
@app_commands.describe(
    member="Member to remove",
    reason="Reason for removing the member"
)
@app_commands.checks.has_permissions(kick_members=True)
@app_commands.guild_only()
async def remove_member_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    allowed, error = _pirates_can_moderate_member(interaction, member)
    if not allowed:
        await _pirates_send_mod_reply(interaction, error)
        return

    reason = str(reason).strip()[:450] or "No reason provided"

    try:
        member_data = {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "moderator_id": str(interaction.user.id),
            "moderator_name": str(interaction.user),
            "reason": reason
        }
        await member.kick(
            reason=f"{reason} | Moderator: {interaction.user}"
        )
        save_guild_log(
            interaction.guild.id,
            "member_kick",
            member_data
        )
        await _pirates_send_mod_reply(
            interaction,
            f"👢 **{member}** has been removed from the server.\n**Reason:** {reason}"
        )
    except discord.Forbidden:
        await _pirates_send_mod_reply(
            interaction,
            "❌ I do not have permission to remove that member. Check my role position."
        )
    except discord.HTTPException as error:
        await _pirates_send_mod_reply(
            interaction,
            f"❌ Discord could not remove that member: {error}"
        )


@bot.tree.command(
    name="timeout-member",
    description="Temporarily timeout a member."
)
@app_commands.describe(
    member="Member to timeout",
    minutes="Timeout length in minutes",
    reason="Reason for the timeout"
)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.guild_only()
async def timeout_member_command(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    allowed, error = _pirates_can_moderate_member(interaction, member)
    if not allowed:
        await _pirates_send_mod_reply(interaction, error)
        return

    reason = str(reason).strip()[:450] or "No reason provided"
    until = discord.utils.utcnow() + timedelta(minutes=int(minutes))

    try:
        await member.timeout(
            until,
            reason=f"{reason} | Moderator: {interaction.user}"
        )
        save_guild_log(
            interaction.guild.id,
            "member_timeout",
            {
                "user_id": str(member.id),
                "user_name": str(member),
                "display_name": member.display_name,
                "moderator_id": str(interaction.user.id),
                "moderator_name": str(interaction.user),
                "minutes": int(minutes),
                "until": until.isoformat(),
                "reason": reason
            }
        )
        await _pirates_send_mod_reply(
            interaction,
            f"⏳ **{member}** has been timed out for **{minutes} minute(s)**."
            f"\n**Reason:** {reason}"
        )
    except discord.Forbidden:
        await _pirates_send_mod_reply(
            interaction,
            "❌ I do not have permission to timeout that member. Check my role position."
        )
    except discord.HTTPException as error:
        await _pirates_send_mod_reply(
            interaction,
            f"❌ Discord could not timeout that member: {error}"
        )


@bot.tree.command(
    name="warn-member",
    description="Warn a member and record the warning in DayZ Discord Bot logs."
)
@app_commands.describe(
    member="Member to warn",
    reason="Reason for the warning"
)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.guild_only()
async def warn_member_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    allowed, error = _pirates_can_moderate_member(interaction, member)
    if not allowed:
        await _pirates_send_mod_reply(interaction, error)
        return

    reason = str(reason).strip()[:450]
    if not reason:
        await _pirates_send_mod_reply(
            interaction,
            "❌ Enter a reason for the warning."
        )
        return

    save_guild_log(
        interaction.guild.id,
        "member_warn",
        {
            "user_id": str(member.id),
            "user_name": str(member),
            "display_name": member.display_name,
            "moderator_id": str(interaction.user.id),
            "moderator_name": str(interaction.user),
            "reason": reason
        }
    )

    dm_status = ""
    try:
        await member.send(
            f"⚠️ You have been warned in **{interaction.guild.name}**."
            f"\n**Reason:** {reason}"
        )
        dm_status = "\n📨 The member was also notified by DM."
    except (discord.Forbidden, discord.HTTPException):
        dm_status = "\nℹ️ I could not DM the member, but the warning was recorded."

    await _pirates_send_mod_reply(
        interaction,
        f"⚠️ **{member}** has been warned."
        f"\n**Reason:** {reason}"
        f"{dm_status}"
    )


@ban_member_command.error
async def ban_member_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        await _pirates_send_mod_reply(
            interaction,
            "❌ You need the **Ban Members** permission to use this command."
        )
        return
    await _pirates_send_mod_reply(interaction, f"❌ Command failed: {error}")


@remove_member_command.error
async def remove_member_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        await _pirates_send_mod_reply(
            interaction,
            "❌ You need the **Kick Members** permission to use this command."
        )
        return
    await _pirates_send_mod_reply(interaction, f"❌ Command failed: {error}")


@timeout_member_command.error
async def timeout_member_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        await _pirates_send_mod_reply(
            interaction,
            "❌ You need the **Moderate Members** permission to use this command."
        )
        return
    await _pirates_send_mod_reply(interaction, f"❌ Command failed: {error}")


@warn_member_command.error
async def warn_member_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        await _pirates_send_mod_reply(
            interaction,
            "❌ You need the **Moderate Members** permission to use this command."
        )
        return
    await _pirates_send_mod_reply(interaction, f"❌ Command failed: {error}")



@bot.event
async def on_ready():
    # Start Lavalink from the bot's primary ready hook so the connection
    # cannot be missed by a separately registered listener.
    await _connect_lavalink(bot)

    if not getattr(
        bot,
        "_persistent_views_registered",
        False
    ):
        for guild in bot.guilds:
            bot.add_view(RulesMenuView(guild.id))
        bot.add_view(CloseTicketView())

        # Register persistent ticket views separately for every Discord server.
        # Guild-specific custom IDs prevent one server's ticket panel from
        # reading another server's ticket options after a restart.
        for guild in bot.guilds:
            ticket_data = load_ticket_settings(guild.id)

            selection_type = str(
                ticket_data.get(
                    "selection_type",
                    "buttons"
                )
            ).lower()

            enabled_options = active_ticket_options(guild.id)

            if enabled_options:
                if selection_type == "dropdown":
                    bot.add_view(TicketDropdownView(guild.id))
                else:
                    bot.add_view(TicketButtonsView(guild.id))

        bot._persistent_views_registered = True

    await tree.sync()

    if not auto_announcement_loop.is_running():
        auto_announcement_loop.start()
        
    if not reminder_loop.is_running():
        reminder_loop.start()

    if not dayz_log_loop.is_running():
        dayz_log_loop.start()

    start_dayz_reset_loop(bot)

    print(f"✅ Logged in as {bot.user}")
    print(
        f"✅ Connected to "
        f"{len(bot.guilds)} servers"
    )


# ------------------- DAYZ ADMIN WIPE COMMANDS -------------------
class _DayZWipeConfirmView(discord.ui.View):
    def __init__(self, interaction, wipe_type):
        super().__init__(timeout=30)
        self.requester_id = interaction.user.id
        self.guild_id = interaction.guild_id
        self.wipe_type = wipe_type
        self.done = False

    async def interaction_check(self, interaction):
        if interaction.user.id != self.requester_id or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only the administrator who started this wipe can confirm it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm wipe", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.done:
            return await interaction.response.send_message("This wipe has already been handled.", ephemeral=True)
        self.done = True
        button.disabled = True
        self.cancel.disabled = True
        await interaction.response.edit_message(content="Applying the confirmed wipe…", view=self)
        try:
            if self.wipe_type in {"pvp", "everyone"}:
                root = _dz_stats()
                server = root.setdefault("servers", {}).setdefault(str(self.guild_id), {"players": {}, "positions": {}})
                for record in server.setdefault("players", {}).values():
                    for key in ("kills", "deaths", "streak", "best_streak", "death_streak", "best_death_streak", "longest_kill"):
                        record[key] = 0
                    record["weapons"] = {}
                _write_config(DAYZ_STATS_FILE, root)
                dayz_features.wipe_pvp_data(self.guild_id)
            if self.wipe_type in {"economy", "everyone"}:
                users = get_bank(self.guild_id)
                for record in users.values():
                    record["wallet"] = 0
                    record["bank"] = 0
                save_bank(self.guild_id, users)
        except Exception as exc:
            await interaction.edit_original_response(content=f"❌ The wipe could not be completed: {str(exc)[:300]}", view=None)
            return
        labels = {"pvp": "PvP kills, deaths, K/D and weapon totals", "economy": "Discord wallet and bank balances", "everyone": "PvP statistics and Discord wallet/bank balances"}
        await interaction.edit_original_response(content=f"✅ Wipe complete: **{labels[self.wipe_type]}** reset for this Discord server. PvE deaths, playtime and DayZ in-game data were not changed.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.done = True
        await interaction.response.edit_message(content="Wipe cancelled. No data was changed.", view=None)


wipe_group = app_commands.Group(name="wipe", description="Administrator-only DayZ stats and Discord economy resets")

async def _start_dayz_wipe(interaction, wipe_type, description):
    if not interaction.guild or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Only Discord administrators can use wipe commands.", ephemeral=True)
    view = _DayZWipeConfirmView(interaction, wipe_type)
    await interaction.response.send_message(
        f"⚠️ **Confirm {description}?** This affects everyone in this Discord server. Press Confirm wipe within 30 seconds to continue.",
        view=view, ephemeral=True
    )

@wipe_group.command(name="pvp", description="Reset everyone's PvP statistics")
async def wipe_pvp_command(interaction: discord.Interaction):
    await _start_dayz_wipe(interaction, "pvp", "the PvP statistics wipe")

@wipe_group.command(name="economy", description="Reset everyone's Discord wallet and bank money")
async def wipe_economy_command(interaction: discord.Interaction):
    await _start_dayz_wipe(interaction, "economy", "the Discord economy wipe")

@wipe_group.command(name="everyone", description="Reset everyone's PvP stats and Discord economy")
async def wipe_everyone_command(interaction: discord.Interaction):
    await _start_dayz_wipe(interaction, "everyone", "the full PvP and Discord economy wipe")

bot.tree.add_command(wipe_group)


TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing from your .env file."
    )

print("STARTING DISCORD BOT...")

Thread(target=run_web, daemon=True).start()
bot.run(TOKEN)


