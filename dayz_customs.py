"""Firework-linked DayZ custom build catalogue and rental state helpers."""
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()
_MAX_OBJECTS = 5000
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError, TypeError):
        return default


def _write(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def validate_layout(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise ValueError("The uploaded file is not valid JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("Objects"), list):
        raise ValueError('The JSON must contain an "Objects" array.')
    objects = payload["Objects"]
    if not objects or len(objects) > _MAX_OBJECTS:
        raise ValueError(f"Upload between 1 and {_MAX_OBJECTS} objects.")
    clean = []
    for index, item in enumerate(objects):
        if not isinstance(item, dict):
            raise ValueError(f"Object {index + 1} is not a JSON object.")
        name = str(item.get("name", "")).strip()
        pos = item.get("pos")
        ypr = item.get("ypr", [0, 0, 0])
        if not name or len(name) > 160 or not isinstance(pos, list) or len(pos) != 3 or not isinstance(ypr, list) or len(ypr) != 3:
            raise ValueError(f"Object {index + 1} has invalid name, pos or ypr fields.")
        try:
            pos = [float(v) for v in pos]
            ypr = [float(v) for v in ypr]
            scale = float(item.get("scale", 1.0))
        except (TypeError, ValueError):
            raise ValueError(f"Object {index + 1} contains non-numeric placement data.")
        if not all(-100000 <= v <= 100000 for v in pos + ypr) or not 0.01 <= scale <= 100:
            raise ValueError(f"Object {index + 1} contains out-of-range placement data.")
        clean.append({
            "name": name, "pos": pos, "ypr": ypr, "scale": scale,
            "enableCEPersistency": bool(item.get("enableCEPersistency", False)),
            "customString": str(item.get("customString", ""))[:500],
        })
    return {"Objects": clean}


def _catalog(root, guild_id, server_id):
    return root.setdefault("guilds", {}).setdefault(str(guild_id), {}).setdefault(
        "servers", {}).setdefault(str(server_id), {"categories": [], "customs": [], "locations": [], "purchases": []})


def load_catalog(path, guild_id, server_id):
    root = _read(path, {"guilds": {}})
    return json.loads(json.dumps(_catalog(root, guild_id, server_id)))


def save_custom(path, guild_id, server_id, custom):
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        custom_id = str(custom.get("id") or secrets.token_urlsafe(9))
        name = str(custom.get("name", "")).strip()[:100]
        category = str(custom.get("category", "")).strip()[:80]
        if not name or not category:
            raise ValueError("A custom name and category are required.")
        if not _SAFE_ID.fullmatch(custom_id):
            raise ValueError("Invalid custom identifier.")
        layout = validate_layout(custom.get("layout"))
        prices = custom.get("prices", {})
        clean_prices = {}
        for days in range(1, 8):
            raw = prices.get(str(days), prices.get(days, 0)) if isinstance(prices, dict) else 0
            clean_prices[str(days)] = max(0, int(raw or 0))
        permanent = max(0, int(custom.get("permanent_price", 0) or 0))
        mode = str(custom.get("mode", "both")).lower()
        if mode not in {"rental", "permanent", "both"}:
            raise ValueError("Choose rental, permanent or both.")
        if mode in {"rental", "both"} and not any(clean_prices.values()):
            raise ValueError("Set at least one rental price.")
        if mode in {"permanent", "both"} and permanent < 1:
            raise ValueError("Set a positive permanent price.")
        if not any(str(value).casefold() == category.casefold() for value in data["categories"]):
            data["categories"].append(category)
        existing = next((x for x in data["customs"] if x.get("id") == custom_id), None)
        record = {"id": custom_id, "name": name, "category": category,
                  "layout": layout, "prices": clean_prices, "permanent_price": permanent,
                  "mode": mode, "enabled": bool(custom.get("enabled", True)),
                  "photo_data": str(custom.get("photo_data", ""))[:2800000], "updated_at": time.time()}
        if existing:
            data["customs"] = [record if x.get("id") == custom_id else x for x in data["customs"]]
        else:
            data["customs"].append(record)
        _write(path, root)
        return record


def delete_custom(path, guild_id, server_id, custom_id):
    """Permanently remove a saved custom unless active orders still depend on it."""
    custom_id = str(custom_id or "").strip()
    if not custom_id:
        raise ValueError("Missing custom ID.")
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        custom = next((item for item in data.get("customs", [])
                       if str(item.get("id")) == custom_id), None)
        if custom is None:
            return False
        active_orders = [
            order for order in data.get("purchases", [])
            if str(order.get("custom_id")) == custom_id
            and order.get("status") == "active"
            and (order.get("expires_at") is None or float(order.get("expires_at", 0)) > time.time())
        ]
        if active_orders:
            raise ValueError(
                f"Cannot delete this custom while {len(active_orders)} active order(s) use it. Remove those orders first."
            )
        data["customs"] = [
            item for item in data.get("customs", [])
            if str(item.get("id")) != custom_id
        ]
        _write(path, root)
        return True


def record_firework(path, guild_id, server_id, player, player_guid, position, recorded_at=None):
    player = str(player or "").strip()[:64]
    guid = str(player_guid or "").strip()[:96]
    if not player or not guid or not isinstance(position, dict):
        return None
    try:
        xyz = {key: round(float(position[key]), 2) for key in ("x", "y", "z")}
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= xyz["x"] <= 20000 and 0 <= xyz["z"] <= 20000 and -100 <= xyz["y"] <= 2000):
        return None
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        stamp = float(recorded_at or time.time())
        # Coalesce duplicate log lines for the same player/position for 90 seconds.
        for location in reversed(data["locations"][-100:]):
            if (location.get("player_guid") == guid and
                location.get("position") == xyz and stamp - float(location.get("recorded_at", 0)) < 90):
                return location
        location = {"id": secrets.token_urlsafe(10), "player": player,
                    "player_guid": guid, "position": xyz, "recorded_at": stamp}
        data["locations"].append(location)
        data["locations"] = data["locations"][-500:]
        _write(path, root)
        return location



def save_location(path, guild_id, server_id, user_id, location_id):
    """Keep a member-owned reusable copy of one detected firework location."""
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        source = next((item for item in data.get("locations", [])
                       if str(item.get("id")) == str(location_id)), None)
        if not source:
            source = next((item for item in data.get("saved_locations", [])
                           if str(item.get("id")) == str(location_id)
                           and str(item.get("user_id")) == str(user_id)), None)
        if not source:
            raise ValueError("That firework location is no longer available.")
        saved = data.setdefault("saved_locations", [])
        existing = next((item for item in saved
                         if str(item.get("user_id")) == str(user_id)
                         and str(item.get("source_id")) == str(location_id)), None)
        if existing:
            return existing
        record = {"id": secrets.token_urlsafe(10), "source_id": str(location_id),
                  "user_id": str(user_id), "player": str(source.get("player", "")),
                  "player_guid": str(source.get("player_guid", "")),
                  "position": dict(source.get("position") or {}),
                  "recorded_at": float(source.get("recorded_at", time.time())),
                  "saved_at": time.time()}
        saved.append(record)
        _write(path, root)
        return record

def purchase(path, guild_id, server_id, user_id, player_guid, location_id, custom_id, term, now=None):
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        location = next((x for x in data["locations"] if x.get("id") == location_id), None)
        if not location:
            location = next((x for x in data.get("saved_locations", [])
                             if x.get("id") == location_id and str(x.get("user_id")) == str(user_id)), None)
        if not location or str(location.get("player_guid")) != str(player_guid):
            raise ValueError("That firework location is not linked to your Xbox account.")
        custom = next((x for x in data["customs"] if x.get("id") == custom_id and x.get("enabled")), None)
        if not custom:
            raise ValueError("That custom is no longer available.")
        term = str(term).lower()
        if term == "permanent":
            if custom["mode"] not in {"permanent", "both"}:
                raise ValueError("Permanent purchases are disabled for this custom.")
            price, expires = int(custom["permanent_price"]), None
        else:
            try:
                days = int(term)
            except ValueError:
                raise ValueError("Choose 1–7 days or permanent.")
            if days < 1 or days > 7 or custom["mode"] not in {"rental", "both"}:
                raise ValueError("That rental duration is unavailable.")
            price, expires = int(custom["prices"].get(str(days), 0)), float(now or time.time()) + days * 86400
        if price <= 0:
            raise ValueError("That purchase option is not priced.")
        pos = location["position"]
        # A location can only have one active custom, regardless of purchaser.
        current = [p for p in data["purchases"] if p.get("status") == "active" and p.get("location_id") == location_id
                   and (p.get("expires_at") is None or float(p.get("expires_at", 0)) > float(now or time.time()))]
        if current:
            raise ValueError("A custom is already active at this firework location.")
        purchase_record = {"id": secrets.token_hex(6).upper(), "user_id": str(user_id),
            "player_guid": str(player_guid), "location_id": location_id, "custom_id": custom_id,
            "custom_name": custom["name"], "position": pos, "term": term, "price": price,
            "created_at": float(now or time.time()), "expires_at": expires, "status": "active"}
        data["purchases"].append(purchase_record)
        _write(path, root)
        return purchase_record


def active_objects(path, guild_id, server_id, now=None):
    data = load_catalog(path, guild_id, server_id)
    now = float(now or time.time())
    customs = {x.get("id"): x for x in data.get("customs", [])}
    objects = []
    for order in data.get("purchases", []):
        if order.get("status") != "active" or (order.get("expires_at") is not None and float(order["expires_at"]) <= now):
            continue
        custom = customs.get(order.get("custom_id"))
        if not custom:
            continue
        anchor = [order["position"][key] for key in ("x", "y", "z")]
        source = custom["layout"]["Objects"]
        # Anchor the layout's lowest object to the player's logged Y position,
        # so the build sits at foot/ground level instead of inheriting an
        # arbitrary height from whichever object happens to be first in the file.
        origin = source[0]["pos"]
        ground_y = min(float(obj["pos"][1]) for obj in source)

        # Treat the first exported object as the layout's root/orientation
        # reference. Its YPR yaw defines the original build's forward direction.
        # Aim that direction from the layout centre towards the firework/player
        # anchor, then apply one rigid horizontal rotation to every object.
        # This works for arbitrary layouts without assuming that world +Z is
        # their front, and preserves all relative positions and per-object tilt.
        centre_x = sum(float(obj["pos"][0]) for obj in source) / len(source)
        centre_z = sum(float(obj["pos"][2]) for obj in source) / len(source)
        to_player_x = float(anchor[0]) - centre_x
        to_player_z = float(anchor[2]) - centre_z
        target_heading = math.atan2(to_player_x, to_player_z) if (abs(to_player_x) + abs(to_player_z)) > 1e-6 else math.radians(float(source[0].get("ypr", [0.0, 0.0, 0.0])[0]))
        source_heading = math.radians(float(source[0].get("ypr", [0.0, 0.0, 0.0])[0]))
        rotation_delta = target_heading - source_heading
        cos_yaw, sin_yaw = math.cos(rotation_delta), math.sin(rotation_delta)

        for obj in source:
            dx = float(obj["pos"][0]) - float(origin[0])
            dz = float(obj["pos"][2]) - float(origin[2])
            rotated_x = dx * cos_yaw + dz * sin_yaw
            rotated_z = -dx * sin_yaw + dz * cos_yaw
            world_pos = [anchor[0] + rotated_x,
                         anchor[1] + (float(obj["pos"][1]) - ground_y),
                         anchor[2] + rotated_z]
            source_ypr = obj.get("ypr", [0.0, 0.0, 0.0])
            # Apply the layout's overall facing direction without flattening
            # each object's own yaw, pitch or roll. DayZ Editor exports can
            # contain individually tilted/rotated pieces (roof panels, ramps,
            # shelves, etc.); replacing their YPR with one shared value breaks
            # those placements.
            world_ypr = [
                float(source_ypr[0]) + math.degrees(rotation_delta),
                float(source_ypr[1]),
                float(source_ypr[2]),
            ]
            objects.append({"name": obj["name"],
                "pos": [round(value, 3) for value in world_pos],
                "ypr": [round(value, 3) for value in world_ypr], "scale": obj["scale"],
                # Non-persistent: expiry is enforced by regenerating the active mission spawn file.
                "enableCEPersistency": False, "customString": obj.get("customString", "")})
    return {"Objects": objects}

def write_active_spawner(config, guild_id, server_id, path, dayz_shop, dayz_sources, dayz_rotator):
    """Replace the Customs DPP file with active purchases and verify Nitrado read-back."""
    import posixpath
    settings = config.get("json_rotator", {}) if isinstance(config, dict) else {}
    if not isinstance(settings, dict):
        settings = {}
    config_path, custom_directory = dayz_shop._resolve_remote_delivery_paths(config, settings)
    filename = "dpp_pirate_customs.json"
    remote_path = posixpath.join(custom_directory, filename)
    mission_path = "custom/" + filename
    gameplay = dayz_rotator.validate_json_text(dayz_sources._api_download_file(config, config_path), "cfggameplay.json")
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    worlds = gameplay.setdefault("WorldsData", {})
    if not isinstance(worlds, dict):
        raise ValueError("cfggameplay.json WorldsData must be an object.")
    refs = worlds.setdefault("objectSpawnersArr", [])
    if not isinstance(refs, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    new_reference = mission_path not in [str(value) for value in refs]
    if new_reference:
        worlds["objectSpawnersArr"] = list(refs) + [mission_path]
    payload = active_objects(path, guild_id, server_id)
    spawner_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    dayz_sources._api_write_file(config, remote_path, spawner_text)
    verified = dayz_rotator.validate_json_text(dayz_sources._api_download_file(config, remote_path), filename)
    if not isinstance(verified, dict) or verified.get("Objects") != payload["Objects"]:
        raise RuntimeError("Nitrado did not retain the Customs spawner file; delivery was not confirmed.")
    if new_reference:
        gameplay_text = json.dumps(gameplay, ensure_ascii=False, indent=4) + "\n"
        dayz_sources._api_write_file(config, config_path, gameplay_text)
        checked = dayz_rotator.validate_json_text(dayz_sources._api_download_file(config, config_path), "cfggameplay.json")
        checked_refs = checked.get("WorldsData", {}).get("objectSpawnersArr", []) if isinstance(checked, dict) else []
        if mission_path not in checked_refs:
            raise RuntimeError("Nitrado did not retain the Customs spawner reference.")
    return len(payload["Objects"])

def has_due_expiry(path, guild_id, server_id, now=None):
    now = float(now or time.time())
    data = load_catalog(path, guild_id, server_id)
    return any(p.get("status") == "active" and p.get("expires_at") is not None
               and float(p.get("expires_at", 0)) <= now for p in data.get("purchases", []))


def mark_expired(path, guild_id, server_id, now=None):
    now = float(now or time.time())
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        changed = False
        for purchase in data.get("purchases", []):
            if purchase.get("status") == "active" and purchase.get("expires_at") is not None and float(purchase.get("expires_at", 0)) <= now:
                purchase["status"] = "expired"
                purchase["expired_at"] = now
                changed = True
        if changed:
            _write(path, root)
        return changed


def deactivate_purchase(path, guild_id, server_id, purchase_id):
    with _LOCK:
        root = _read(path, {"guilds": {}})
        data = _catalog(root, guild_id, server_id)
        for purchase in data.get("purchases", []):
            if purchase.get("id") == purchase_id:
                purchase["status"] = "failed"
                _write(path, root)
                return True
        return False
