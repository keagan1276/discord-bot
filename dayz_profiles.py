"""Per-Discord-guild DayZ server profile storage and safe legacy migration.

The module keeps each DayZ connection as a stable profile owned by a Discord
community. Secrets remain server-side and are never exposed by the profile
listing helpers.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path

_LOCK = threading.RLock()
LEGACY_PROFILE_ID = "legacy-default"
SECRET_FIELDS = ("nitrado_api_token", "ftp_password", "battleye_rcon_password")


def _read(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"guilds": {}}
    except (OSError, ValueError, TypeError):
        return {"guilds": {}}


def _write(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def _guild(root, guild_id):
    return root.setdefault("guilds", {}).setdefault(str(guild_id), {
        "active_profile_id": None,
        "profiles": {},
    })


def _migrate_legacy(guild, legacy_config):
    profiles = guild.setdefault("profiles", {})
    if profiles:
        return
    if not isinstance(legacy_config, dict) or not legacy_config:
        return
    config = dict(legacy_config)
    config.setdefault("server_name", "DayZ Server")
    config.setdefault("map_name", "Chernarus")
    config.setdefault("map_size", 15360)
    config.setdefault("enabled", False)
    config["id"] = LEGACY_PROFILE_ID
    config.setdefault("created_from", "legacy")
    profiles[LEGACY_PROFILE_ID] = config
    guild["active_profile_id"] = LEGACY_PROFILE_ID


def list_profiles(path, guild_id, legacy_config=None, include_secrets=False):
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        _migrate_legacy(guild, legacy_config)
        _write(path, root)
        active = str(guild.get("active_profile_id") or "")
        result = []
        for profile_id, raw in guild.get("profiles", {}).items():
            profile = dict(raw)
            profile["id"] = str(profile_id)
            profile["active"] = str(profile_id) == active
            if not include_secrets:
                for field in SECRET_FIELDS:
                    profile[field + "_configured"] = bool(profile.get(field))
                    profile.pop(field, None)
            result.append(profile)
        return sorted(result, key=lambda item: (not item.get("active", False), item.get("server_name", "").casefold()))


def get_profile(path, guild_id, profile_id=None, legacy_config=None):
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        _migrate_legacy(guild, legacy_config)
        profiles = guild.get("profiles", {})
        selected = str(profile_id or guild.get("active_profile_id") or "")
        profile = profiles.get(selected)
        if profile is None and not profile_id and profiles:
            selected = next(iter(profiles))
            profile = profiles[selected]
            guild["active_profile_id"] = selected
        _write(path, root)
        if not isinstance(profile, dict):
            return None
        result = dict(profile)
        result["id"] = selected
        result["active"] = selected == str(guild.get("active_profile_id") or "")
        return result


def create_profile(path, guild_id, config):
    if not isinstance(config, dict):
        raise ValueError("A DayZ server profile is required.")
    name = str(config.get("server_name", "")).strip()[:100]
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not name:
        raise ValueError("Enter a name for this DayZ server.")
    if not service_id.isdigit():
        raise ValueError("Enter a valid Nitrado service ID.")
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        profile_id = secrets.token_urlsafe(9)
        profile = dict(config)
        profile.update({"id": profile_id, "server_name": name, "guild_id": str(guild_id)})
        profile.setdefault("enabled", False)
        profile.setdefault("map_name", "Chernarus")
        profile.setdefault("map_size", 15360)
        profile.setdefault("json_rotator", {})
        guild.setdefault("profiles", {})[profile_id] = profile
        # Make the newly added profile the active context so the admin can
        # immediately configure its independent DayZ features.
        guild["active_profile_id"] = profile_id
        _write(path, root)
        return profile_id


def update_profile(path, guild_id, profile_id, config):
    if not isinstance(config, dict):
        raise ValueError("A DayZ server profile is required.")
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        profile = guild.setdefault("profiles", {}).get(str(profile_id))
        if not isinstance(profile, dict):
            raise KeyError("DayZ server profile not found.")
        updated = dict(config)
        for field in SECRET_FIELDS:
            if not str(updated.get(field, "")).strip() and profile.get(field):
                updated[field] = profile[field]
        updated.setdefault("map_name", profile.get("map_name", "Chernarus"))
        updated.setdefault("map_size", profile.get("map_size", 15360))
        updated.setdefault("json_rotator", profile.get("json_rotator", {}))
        updated["id"] = str(profile_id)
        updated["guild_id"] = str(guild_id)
        updated["server_name"] = str(updated.get("server_name", profile.get("server_name", "DayZ Server"))).strip()[:100]
        if not updated["server_name"]:
            raise ValueError("Enter a name for this DayZ server.")
        if not str(updated.get("nitrado_service_id", "")).isdigit():
            raise ValueError("Enter a valid Nitrado service ID.")
        guild["profiles"][str(profile_id)] = updated
        _write(path, root)
        return dict(updated)


def select_profile(path, guild_id, profile_id):
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        if str(profile_id) not in guild.setdefault("profiles", {}):
            raise KeyError("Choose a DayZ server profile belonging to this Discord community.")
        guild["active_profile_id"] = str(profile_id)
        _write(path, root)
        return str(profile_id)


def delete_profile(path, guild_id, profile_id):
    with _LOCK:
        root = _read(path)
        guild = _guild(root, guild_id)
        profiles = guild.setdefault("profiles", {})
        profile_id = str(profile_id)
        if profile_id not in profiles:
            raise KeyError("DayZ server profile not found.")
        if len(profiles) <= 1:
            raise ValueError("A Discord community must keep at least one DayZ server profile.")
        del profiles[profile_id]
        if str(guild.get("active_profile_id") or "") == profile_id:
            guild["active_profile_id"] = next(iter(profiles))
        _write(path, root)
        return guild["active_profile_id"]
