"""Persistent DayZ event offers and member event orders."""
import json, os, secrets, threading
from pathlib import Path
from datetime import datetime, timezone

_LOCK = threading.RLock()
MAPS = ("Chernarus", "Livonia", "Sakhal", "Nasdara")
DURATIONS = ("one_reset", "1_hour", "6_hours", "12_hours", "24_hours", "manual")

def _read(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"guilds": {}}
    except (OSError, ValueError, TypeError):
        return {"guilds": {}}

def _write(path, value):
    target = Path(path); target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)

def _guild(data, guild_id):
    return data.setdefault("guilds", {}).setdefault(str(guild_id), {"offers": [], "orders": []})

def get_events(path, guild_id):
    guild = _guild(_read(path), guild_id)
    return {"offers": [dict(x) for x in guild.get("offers", [])], "orders": [dict(x) for x in guild.get("orders", [])]}

def save_offer(path, guild_id, payload):
    name = str(payload.get("name", "")).strip()
    try: price = int(payload.get("price", 0))
    except (TypeError, ValueError): raise ValueError("Price must be a whole number of coins.")
    duration = str(payload.get("duration", "manual"))
    if not name or len(name) > 100: raise ValueError("Enter an event offer name (up to 100 characters).")
    if price < 1 or price > 2_000_000_000: raise ValueError("Price must be between 1 and 2,000,000,000 coins.")
    if duration not in DURATIONS: raise ValueError("Choose a supported event duration.")
    maps = payload.get("maps", list(MAPS))
    if not isinstance(maps, list): raise ValueError("Map availability must be a list.")
    maps = list(dict.fromkeys(str(x) for x in maps if str(x) in MAPS))
    if not maps: raise ValueError("Choose at least one supported map.")
    fulfilment = str(payload.get("fulfilment", "admin")).lower()
    if fulfilment not in {"admin", "xml_review"}: fulfilment = "admin"
    offer = {"id": str(payload.get("id") or secrets.token_hex(5)), "name": name,
        "description": str(payload.get("description", "")).strip()[:500], "price": price,
        "duration": duration, "maps": maps, "fulfilment": fulfilment,
        "enabled": bool(payload.get("enabled", True)), "updated_at": datetime.now(timezone.utc).isoformat()}
    with _LOCK:
        data = _read(path); offers = _guild(data, guild_id).setdefault("offers", [])
        index = next((i for i, x in enumerate(offers) if x.get("id") == offer["id"]), None)
        if index is None: offers.append(offer)
        else: offers[index] = offer
        _write(path, data)
    return dict(offer)

def delete_offer(path, guild_id, offer_id):
    with _LOCK:
        data = _read(path); guild = _guild(data, guild_id); before = len(guild.setdefault("offers", []))
        guild["offers"] = [x for x in guild["offers"] if str(x.get("id")) != str(offer_id)]
        if len(guild["offers"]) == before: raise ValueError("Event offer not found.")
        _write(path, data)

def create_order(path, guild_id, user_id, offer_id, map_name, location=""):
    if map_name not in MAPS: raise ValueError("Choose a supported DayZ map.")
    with _LOCK:
        data = _read(path); guild = _guild(data, guild_id)
        offer = next((x for x in guild.get("offers", []) if str(x.get("id")) == str(offer_id) and x.get("enabled")), None)
        if not offer: raise ValueError("That event offer is no longer available.")
        if map_name not in offer.get("maps", MAPS): raise ValueError("That offer is not available on the selected map.")
        order = {"id": secrets.token_hex(5), "offer_id": offer["id"], "user_id": str(user_id),
            "name": offer["name"], "price": int(offer["price"]), "duration": offer["duration"],
            "map": map_name, "location": str(location).strip()[:160], "fulfilment": offer.get("fulfilment", "admin"),
            "status": "queued", "created_at": datetime.now(timezone.utc).isoformat(),
            "note": "Purchase received; awaiting administrator fulfilment."}
        guild.setdefault("orders", []).append(order); _write(path, data)
        return dict(order)

def update_order(path, guild_id, order_id, status, note=""):
    if status not in {"preparing", "active", "completed", "expired", "cancelled"}: raise ValueError("Unsupported event order status.")
    with _LOCK:
        data = _read(path); guild = _guild(data, guild_id)
        order = next((x for x in guild.setdefault("orders", []) if str(x.get("id")) == str(order_id)), None)
        if not order: raise ValueError("Event order not found.")
        transitions = {
            "queued": {"preparing", "cancelled"},
            "preparing": {"active", "cancelled"},
            "active": {"completed", "expired"},
            "completed": set(), "expired": set(), "cancelled": set(),
        }
        current = str(order.get("status", "queued"))
        if status not in transitions.get(current, set()):
            raise ValueError(f"An event order cannot move from {current} to {status}.")
        order["status"] = status; order["note"] = str(note).strip()[:500]
        order["updated_at"] = datetime.now(timezone.utc).isoformat(); _write(path, data)
        return dict(order)
