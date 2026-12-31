"""DayZ Xbox shop catalogue and persistent order queue."""
import asyncio
import json
import os
import posixpath
import secrets
import threading
from pathlib import Path

import discord
from discord import app_commands
import dayz_sources
import dayz_rotator

_LOCK = threading.RLock()

def _load_catalog():
    """Load the union of vanilla item catalogues across all four official maps."""
    catalog_path = Path(__file__).with_name("dayz_shop_catalog.json")
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    categories = payload.get("categories", {})
    return {
        str(category): [
            (str(item.get("name", item.get("classname", "Item"))), str(item["classname"]))
            for item in entries
            if isinstance(item, dict) and item.get("purchasable", True) and str(item.get("classname", "")).strip()
        ]
        for category, entries in categories.items()
        if isinstance(entries, list)
    }


CATALOG = _load_catalog()
_CATALOG_PAYLOAD = json.loads(Path(__file__).with_name("dayz_shop_catalog.json").read_text(encoding="utf-8"))
CATALOG_META = {
    str(item["classname"]): dict(item)
    for entries in _CATALOG_PAYLOAD.get("categories", {}).values()
    for item in entries
    if isinstance(item, dict) and str(item.get("classname", "")).strip()
}
PURCHASABLE_CLASSNAMES = {
    classname for classname, meta in CATALOG_META.items()
    if meta.get("purchasable", True)
}
def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"guilds": {}}
    except (OSError, ValueError, TypeError):
        return {"guilds": {}}

def _write(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)

def _guild(data, guild_id, server_id=None):
    guild = data.setdefault("guilds", {}).setdefault(str(guild_id), {"settings": {}, "items": {}})
    if server_id is None:
        return guild
    server_id = str(server_id)
    profiles = guild.setdefault("profiles", {})
    if server_id == "legacy-default" and server_id not in profiles:
        legacy = {key: guild[key] for key in ("settings", "items", "orders") if key in guild}
        if legacy:
            profiles[server_id] = legacy
    return profiles.setdefault(server_id, {"settings": {}, "items": {}, "orders": []})


def _normalise_item(raw):
    item = dict(raw or {})
    item.setdefault("key", item.get("classname", item.get("class_name", "")))
    item.setdefault("classname", item.get("class_name", item.get("key", "")))
    item.setdefault("name", item.get("display_name", item.get("classname", "Item")))
    item.setdefault("category", "General")
    item.setdefault("description", "")
    item.setdefault("price", 0)
    item.setdefault("stock", -1)
    item.setdefault("enabled", True)
    item.setdefault("who_can_buy", "everyone")
    return item


def get_shop(path, guild_id, server_id=None):
    data = _read(path)
    guild = _guild(data, guild_id, server_id)
    raw_items = guild.get("items", {})
    if isinstance(raw_items, list):
        items = {_normalise_item(item)["key"]: _normalise_item(item) for item in raw_items}
    else:
        items = {str(key): _normalise_item(item) for key, item in raw_items.items()}
    items = {
        key: item for key, item in items.items()
        if str(item.get("type", "single")).lower() in {"single", "pack"}
    }
    guild["items"] = items
    guild.setdefault("settings", {}).setdefault("enabled", False)
    return {"settings": dict(guild["settings"]), "items": [dict(item) for item in items.values()]}


def save_shop(path, guild_id, settings, items, server_id=None):
    clean = {}
    for raw in items:
        item = _normalise_item(raw)
        key = str(item.get("key", "")).strip()
        classname = str(item.get("classname", "")).strip()
        if not key:
            raise ValueError("Every shop item needs an item key.")
        item_type = str(item.get("type", "single")).lower()
        if item_type not in {"single", "pack"}:
            raise ValueError("Only single items and fixed-content packs are supported.")
        components = []
        if item_type == "pack":
            raw_components = item.get("components", [])
            if not isinstance(raw_components, list) or not raw_components:
                raise ValueError(f"Pack '{key}' needs at least one component.")
            for component in raw_components:
                component = dict(component or {})
                component_class = str(component.get("classname", "")).strip()
                component_name = str(component.get("name", component_class)).strip()
                try:
                    quantity = int(component.get("quantity", 1))
                except (TypeError, ValueError):
                    raise ValueError("Pack component quantities must be whole numbers.")
                if not component_class or not component_name or quantity < 1 or quantity > 99:
                    raise ValueError("Each pack component needs a catalogue item and quantity from 1 to 99.")
                if component_class in CATALOG_META and component_class not in PURCHASABLE_CLASSNAMES:
                    raise ValueError(f"{component_class} is a CE entity/world object and cannot be bought as an item.")
                components.append({"classname": component_class[:120], "name": component_name[:100], "quantity": quantity})
            classname = "PACK"
        elif item_type == "single" and not classname:
            raise ValueError("Every shop item needs an item key and DayZ class name.")
        elif item_type == "single" and classname in CATALOG_META and classname not in PURCHASABLE_CLASSNAMES:
            raise ValueError(f"{classname} is a CE entity/world object and cannot be bought as an item.")
        item["type"] = item_type
        item["components"] = components
        item["key"] = key[:100]
        item["classname"] = classname[:120]
        item["name"] = str(item.get("name", key)).strip()[:100]
        item["category"] = str(item.get("category", "General")).strip()[:80] or "General"
        item["price"] = int(item.get("price", 0))
        item["stock"] = int(item.get("stock", -1))
        if item["price"] < 1 or item["price"] > 2_000_000_000:
            raise ValueError("Item prices must be between 1 and 2,000,000,000 coins.")
        if item["stock"] < -1:
            raise ValueError("Stock must be -1 (unlimited) or zero and above.")
        item["enabled"] = bool(item.get("enabled", True))
        item["who_can_buy"] = "admin" if str(item.get("who_can_buy", "everyone")).lower() == "admin" else "everyone"
        clean[key] = item
    with _LOCK:
        data = _read(path)
        guild = _guild(data, guild_id, server_id)
        guild["settings"] = dict(settings or {})
        guild["items"] = clean
        _write(path, data)
    return get_shop(path, guild_id, server_id)


def list_items(path, guild_id, category=None, user_is_admin=False, server_id=None):
    items = get_shop(path, guild_id, server_id)["items"]
    result = [
        item for item in items
        if item.get("enabled", True) and int(item.get("stock", -1)) != 0 and (item.get("who_can_buy", "everyone") != "admin" or user_is_admin)
    ]
    if category:
        result = [item for item in result if item.get("category") == category]
    return sorted(result, key=lambda item: (item["category"].casefold(), item["name"].casefold()))


def create_order(shop_path, queue_path, guild_id, user_id, item, x, y, z, user_is_admin=False, server_id=None):
    x, y, z = float(x), float(y), float(z)
    if not (0 <= x <= 20000 and 0 <= z <= 20000 and -100 <= y <= 2000):
        raise ValueError("Coordinates are outside the accepted DayZ map/height range.")
    with _LOCK:
        shop_data = _read(shop_path)
        guild_shop = _guild(shop_data, guild_id, server_id)
        if not guild_shop.get("settings", {}).get("enabled", False):
            raise ValueError("The DayZ shop is currently closed.")
        items = guild_shop.get("items", {})
        if isinstance(items, list):
            items = {_normalise_item(v)["key"]: _normalise_item(v) for v in items}
            guild_shop["items"] = items
        current = items.get(str(item.get("key", item.get("classname", ""))))
        if not current or not current.get("enabled", True):
            raise ValueError("That item is no longer available.")
        if current.get("who_can_buy", "everyone") == "admin" and not user_is_admin:
            raise ValueError("This item is restricted to server administrators.")
        stock = int(current.get("stock", -1))
        if stock == 0:
            raise ValueError("That item has just sold out.")
        if stock > 0:
            current["stock"] = stock - 1
        queue_data = _read(queue_path)
        guild_queue = _guild(queue_data, guild_id, server_id)
        order = {
            "id": secrets.token_hex(5), "user_id": str(user_id),
            "item_key": str(current.get("key", "")),
            "classname": str(current.get("classname", current.get("class_name", ""))),
            "item_name": str(current.get("name", current.get("display_name", "Item"))),
            "category": str(current.get("category", "General")),
            "type": str(current.get("type", "single")),
            "components": [dict(component) for component in current.get("components", [])],
            "price": int(current["price"]),
            "position": [round(x, 2), round(y, 2), round(z, 2)],
            "status": "queued",
            "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        }
        guild_queue.setdefault("orders", []).append(order)
        _write(shop_path, shop_data)
        try:
            _write(queue_path, queue_data)
        except Exception:
            if stock > 0:
                current["stock"] = stock
                _write(shop_path, shop_data)
            raise
    return dict(order)


def list_orders(path, guild_id, status=None, server_id=None):
    orders = _guild(_read(path), guild_id, server_id).get("orders", [])
    return [dict(order) for order in orders if status is None or order.get("status") == status]


def update_order(path, guild_id, order_id, status, server_id=None):
    if status not in {"delivered", "cancelled"}:
        raise ValueError("Unsupported order status.")
    with _LOCK:
        data = _read(path)
        for order in _guild(data, guild_id, server_id).setdefault("orders", []):
            if str(order.get("id")) == str(order_id):
                if order.get("status") != "queued":
                    raise ValueError("This order has already been handled.")
                order["status"] = status
                _write(path, data)
                return dict(order)
    raise ValueError("Order not found.")


def restock_item(path, guild_id, item_key, server_id=None):
    with _LOCK:
        data = _read(path)
        items = _guild(data, guild_id, server_id).get("items", {})
        if isinstance(items, list):
            items = {_normalise_item(v)["key"]: _normalise_item(v) for v in items}
            _guild(data, guild_id, server_id)["items"] = items
        item = items.get(str(item_key))
        if item and int(item.get("stock", -1)) >= 0:
            item["stock"] = int(item.get("stock", 0)) + 1
            _write(path, data)

def delete_order(path, guild_id, order_id, server_id=None):
    """Permanently remove one order record without changing wallet or stock."""
    with _LOCK:
        data = _read(path)
        orders = _guild(data, guild_id, server_id).setdefault("orders", [])
        for index, order in enumerate(orders):
            if str(order.get("id")) == str(order_id):
                removed = dict(orders.pop(index))
                _write(path, data)
                return removed
    raise ValueError("Order not found.")


def _resolve_remote_delivery_paths(config, settings):
    """Resolve configured mission paths to Nitrado's actual absolute File Server paths."""
    custom_directory = dayz_rotator.safe_remote_path(
        settings.get("custom_directory", "dayzxb_missions/dayzOffline.enoch/custom")
    )
    discovered = dayz_rotator.list_json_files(config, custom_directory)
    existing_path = next(
        (str(item.get("path", "")) for item in discovered
         if isinstance(item, dict) and str(item.get("path", "")).startswith("/")),
        "",
    )
    if not existing_path:
        raise RuntimeError(
            "Couldn't resolve the real Nitrado custom folder. No existing JSON file path was returned."
        )
    remote_custom_directory = posixpath.dirname(existing_path)
    marker = "/dayzxb_missions/"
    if marker not in remote_custom_directory:
        raise RuntimeError(
            "Nitrado returned a custom folder outside the expected DayZ mission directory."
        )
    server_root = remote_custom_directory.split(marker, 1)[0]
    config_relative = dayz_rotator.safe_remote_path(
        settings.get("config_file", "dayzxb/config/cfggameplay.json")
    )
    configured_path = posixpath.join(server_root, config_relative)
    configured_directory = posixpath.dirname(configured_path)
    config_name = posixpath.basename(config_relative)

    # Verify the configured cfggameplay path against Nitrado's actual directory
    # listings. The mission JSON folder and cfggameplay folder are not always
    # under the same branch of ftproot on Xbox servers.
    candidate_directories = [
        configured_directory,
        posixpath.join(server_root, "dayzxb", "config"),
        posixpath.join(server_root, "dayzxb_missions", "dayzOffline.enoch"),
        posixpath.dirname(remote_custom_directory),
    ]
    try:
        bookmarks = dayz_sources._api_file_bookmarks(config)
    except Exception:
        bookmarks = []
    for bookmark in bookmarks:
        if isinstance(bookmark, str):
            candidate = bookmark
        elif isinstance(bookmark, dict):
            candidate = bookmark.get("path") or bookmark.get("directory") or bookmark.get("dir")
        else:
            candidate = ""
        candidate = str(candidate or "").strip().replace("\\\\", "/").rstrip("/")
        if candidate.startswith(server_root + "/"):
            candidate_directories.append(candidate)

    checked = []
    for directory in dict.fromkeys(candidate_directories):
        if not directory:
            continue
        try:
            entries = dayz_sources._api_list_files(config, directory)
        except Exception:
            continue
        checked.append(directory)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_name = str(entry.get("name") or posixpath.basename(str(entry.get("path") or "")))
            if entry_name.casefold() == config_name.casefold():
                path = dayz_sources._entry_remote_path(entry, directory)
                if path.startswith(server_root + "/"):
                    return path, remote_custom_directory

    raise RuntimeError(
        "Couldn't find cfggameplay.json in the configured Nitrado folders. "
        "Checked: " + ", ".join(checked[:8])
    )


def prepare_delivery(config, queue_path, guild_id, order, server_id=None):
    """Append an order to the permanent shop spawner JSON and register it once."""
    settings = config.get("json_rotator", {}) if isinstance(config, dict) else {}
    if not isinstance(settings, dict):
        settings = {}
    config_path, custom_directory = _resolve_remote_delivery_paths(config, settings)
    order_id = str(order.get("id", "")).strip()
    if not order_id or not order_id.isalnum():
        raise ValueError("The order has an invalid ID.")

    filename = "dpp_shop_spawner.json"
    remote_path = posixpath.join(custom_directory, filename)
    mission_path = "custom/" + filename

    raw_gameplay = dayz_sources._api_download_file(config, config_path)
    gameplay = dayz_rotator.validate_json_text(raw_gameplay, "cfggameplay.json")
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    worlds = gameplay.setdefault("WorldsData", {})
    if not isinstance(worlds, dict):
        raise ValueError("cfggameplay.json WorldsData must be an object.")
    spawners = worlds.setdefault("objectSpawnersArr", [])
    if not isinstance(spawners, list):
        raise ValueError("WorldsData.objectSpawnersArr must be an array.")

    # The permanent reference is added once and deliberately never removed.
    config_changed = mission_path not in [str(value) for value in spawners]
    if config_changed:
        worlds["objectSpawnersArr"] = list(spawners) + [mission_path]

    # Read the existing permanent spawner file before appending. Never replace
    # pending purchases with a fresh one-order payload.
    entries = dayz_sources._api_list_files(config, custom_directory)
    file_exists = any(
        isinstance(entry, dict)
        and str(entry.get("name") or posixpath.basename(str(entry.get("path") or ""))).casefold() == filename.casefold()
        for entry in entries
    )
    if file_exists:
        current = dayz_rotator.validate_json_text(
            dayz_sources._api_download_file(config, remote_path), filename
        )
        if not isinstance(current, dict) or not isinstance(current.get("Objects", []), list):
            raise ValueError("The permanent shop spawner JSON must contain an Objects array.")
        objects = list(current.get("Objects", []))
    else:
        objects = []

    payload = build_spawner_payload([order])
    if not payload["Objects"]:
        raise ValueError("This order contains no spawnable objects.")
    objects.extend(payload["Objects"])

    # Write the custom JSON first. If the config reference is new, register it
    # only after the file is safely in place.
    spawner_text = json.dumps({"Objects": objects}, ensure_ascii=False, indent=2) + "\n"
    dayz_sources._api_write_file(config, remote_path, spawner_text)

    # A successful upload-token response is not proof that Nitrado persisted
    # the file. Read the exact remote path back before acknowledging the order.
    written_spawner = dayz_rotator.validate_json_text(
        dayz_sources._api_download_file(config, remote_path), filename
    )
    if not isinstance(written_spawner, dict) or written_spawner.get("Objects") != objects:
        raise RuntimeError(
            f"Nitrado did not retain the shop spawner JSON at {remote_path}; "
            "the order has not been confirmed for delivery."
        )

    if config_changed:
        gameplay_text = json.dumps(gameplay, ensure_ascii=False, indent=4) + "\n"
        dayz_sources._api_write_file(config, config_path, gameplay_text)
        written_gameplay = dayz_rotator.validate_json_text(
            dayz_sources._api_download_file(config, config_path), "cfggameplay.json"
        )
        written_worlds = written_gameplay.get("WorldsData", {}) if isinstance(written_gameplay, dict) else {}
        written_spawners = written_worlds.get("objectSpawnersArr", []) if isinstance(written_worlds, dict) else []
        if not isinstance(written_spawners, list) or mission_path not in [str(value) for value in written_spawners]:
            raise RuntimeError(
                f"Nitrado did not retain the shop reference in cfggameplay.json at {config_path}; "
                "the order has not been confirmed for delivery."
            )

    print(
        "DayZ shop JSON verified: "
        f"order_id={order_id}; spawner={remote_path}; "
        f"objects={len(objects)}; gameplay={config_path}; "
        f"reference={'present' if mission_path in [str(value) for value in worlds.get('objectSpawnersArr', [])] else 'missing'}"
    )

    with _LOCK:
        queue_data = _read(queue_path)
        orders = _guild(queue_data, guild_id, server_id).setdefault("orders", [])
        saved = next((entry for entry in orders if str(entry.get("id")) == order_id), None)
        if not saved or saved.get("status") != "queued":
            raise ValueError("Queued order could not be found.")
        saved["spawner_path"] = mission_path
        saved["remote_spawner_path"] = remote_path
        saved["prepared_at"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
        _write(queue_path, queue_data)
    return {"spawner_path": mission_path, "remote_spawner_path": remote_path}


def finalize_deliveries(config, queue_path, guild_id, server_id=None):
    """Clear the permanent shop spawner after restart; keep its gameplay reference."""
    queued = [
        order for order in list_orders(queue_path, guild_id, status="queued", server_id=server_id)
        if order.get("spawner_path") == "custom/dpp_shop_spawner.json"
    ]
    if not queued:
        return {"delivered": [], "removed_paths": []}
    settings = config.get("json_rotator", {}) if isinstance(config, dict) else {}
    if not isinstance(settings, dict):
        settings = {}
    _config_path, custom_directory = _resolve_remote_delivery_paths(config, settings)
    remote_path = posixpath.join(custom_directory, "dpp_shop_spawner.json")

    # The server has already loaded this file for the restart. Empty its
    # Objects array for the next batch, but leave the cfggameplay entry intact.
    dayz_sources._api_write_file(
        config, remote_path, json.dumps({"Objects": []}, indent=2) + "\n"
    )
    delivered = [
        update_order(queue_path, guild_id, order["id"], "delivered", server_id=server_id)
        for order in queued
    ]
    return {"delivered": delivered, "removed_paths": []}


def build_spawner_payload(orders):
    objects = []
    for order in orders:
        if order.get("status") != "queued":
            continue
        pos = order.get("position")
        if not isinstance(pos, list) or len(pos) != 3:
            raise ValueError("A queued order has invalid coordinates.")
        contents = order.get("components") or [{"classname": order["classname"], "quantity": 1}]
        for component in contents:
            for _ in range(max(1, min(int(component.get("quantity", 1)), 99))):
                objects.append({
                    "name": component["classname"], "pos": [float(v) for v in pos],
                    "ypr": [0.0, 0.0, 0.0], "scale": 1.0,
                    "enableCEPersistency": True,
                })
    return {"Objects": objects}


def register_commands(bot, shop_path, queue_path, balance_fn, debit_fn, credit_fn, config_fn=None, position_fn=None):
    def is_admin(interaction):
        return bool(interaction.guild and interaction.user.guild_permissions.administrator)

    class CoordinateModal(discord.ui.Modal):
        def __init__(self, item, position=None):
            super().__init__(title="Delivery location")
            self.item = item
            position = position if isinstance(position, dict) else {}
            self.x = discord.ui.TextInput(label="Map X", placeholder="Latest linked position", default=str(position.get("x", "")), max_length=12)
            self.y = discord.ui.TextInput(label="Height Y", placeholder="Latest linked position", default=str(position.get("y", "")), max_length=12)
            self.z = discord.ui.TextInput(label="Map Z", placeholder="Latest linked position", default=str(position.get("z", "")), max_length=12)
            for field in (self.x, self.y, self.z):
                self.add_item(field)

        async def on_submit(self, interaction):
            try:
                pos = [float(field.value.strip()) for field in (self.x, self.y, self.z)]
                if not (0 <= pos[0] <= 20000 and -100 <= pos[1] <= 2000 and 0 <= pos[2] <= 20000):
                    raise ValueError("Coordinates are outside the accepted DayZ map/height range.")
                if int(balance_fn(interaction.guild_id, interaction.user.id)) < int(self.item["price"]):
                    return await interaction.response.send_message("You do not have enough coins in your wallet.", ephemeral=True)
            except (ValueError, TypeError) as exc:
                return await interaction.response.send_message(f"Check your details: {exc}", ephemeral=True)
            view = ConfirmPurchase(interaction.user.id, interaction.guild_id, self.item, pos)
            await interaction.response.send_message(
                f"Confirm **{self.item['name']}** for **{self.item['price']:,} coins** at X {pos[0]:g}, Y {pos[1]:g}, Z {pos[2]:g}.",
                view=view, ephemeral=True,
            )

    class ConfirmPurchase(discord.ui.View):
        def __init__(self, owner_id, guild_id, item, pos):
            super().__init__(timeout=60)
            self.owner_id, self.guild_id, self.item, self.pos = owner_id, guild_id, item, pos
            self.finished = False

        async def interaction_check(self, interaction):
            if interaction.user.id != self.owner_id:
                await interaction.response.send_message("This purchase belongs to another player.", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="Confirm purchase", style=discord.ButtonStyle.success)
        async def confirm(self, interaction, button):
            if self.finished:
                return await interaction.response.send_message("This purchase has already been handled.", ephemeral=True)
            self.finished = True
            # Nitrado file operations can outlast Discord's initial interaction window.
            await interaction.response.defer()
            price = int(self.item["price"])
            if not debit_fn(self.guild_id, self.owner_id, price):
                return await interaction.edit_original_response(content="Insufficient wallet balance. No order was placed.", view=None)
            order = None
            try:
                order = create_order(shop_path, queue_path, self.guild_id, self.owner_id, self.item, *self.pos, user_is_admin=interaction.user.guild_permissions.administrator)
                if not callable(config_fn):
                    raise RuntimeError("Automatic JSON delivery is not configured for this server.")
                await asyncio.to_thread(prepare_delivery, config_fn(self.guild_id), queue_path, self.guild_id, order)
            except Exception as exc:
                if order:
                    try:
                        update_order(queue_path, self.guild_id, order["id"], "cancelled")
                        restock_item(shop_path, self.guild_id, order.get("item_key", ""))
                    except Exception as cleanup_error:
                        print(f"DayZ shop failed-order cleanup error: {cleanup_error}")
                credit_fn(self.guild_id, self.owner_id, price)
                return await interaction.edit_original_response(content=f"Order failed; your coins were refunded. {str(exc)[:160]}", view=None)
            await interaction.edit_original_response(
                content=f"✅ Order **{order['id']}** placed for **{order['item_name']}**. **{price:,} coins** deducted. Queued for the next server restart at X {self.pos[0]:g}, Y {self.pos[1]:g}, Z {self.pos[2]:g}.",
                view=None,
            )

        @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            self.finished = True
            await interaction.response.edit_message(content="Purchase cancelled. No coins were taken.", view=None)

    class ItemSelect(discord.ui.Select):
        def __init__(self, category, owner_id, guild_id, owner_is_admin):
            self.category, self.owner_id = category, owner_id
            self.owner_is_admin = owner_is_admin
            source = list_items(shop_path, guild_id, category, owner_is_admin)
            options = [
                discord.SelectOption(
                    label=str(item["name"])[:100],
                    value=str(item["key"])[:100],
                    description=f"{int(item['price']):,} coins · {'Unlimited' if int(item.get('stock', -1)) < 0 else str(item.get('stock', 0)) + ' left'}"[:100],
                ) for item in source[:25]
            ]
            super().__init__(placeholder="Choose an item…", min_values=1, max_values=1,
                             options=options or [discord.SelectOption(label="No items available", value="none")],
                             disabled=not bool(options))

        async def callback(self, interaction):
            if interaction.user.id != self.owner_id:
                return await interaction.response.send_message("This menu belongs to another player.", ephemeral=True)
            key = self.values[0]
            item = next((value for value in list_items(shop_path, interaction.guild_id, self.category, self.owner_is_admin) if value["key"] == key), None)
            if item:
                position = position_fn(interaction.guild_id, interaction.user.id) if callable(position_fn) else None
                await interaction.response.send_modal(CoordinateModal(item, position))
            else:
                await interaction.response.send_message("That item is no longer available.", ephemeral=True)

    class CategorySelect(discord.ui.Select):
        def __init__(self, owner_id, guild_id, owner_is_admin):
            self.owner_id, self.guild_id = owner_id, guild_id
            self.owner_is_admin = owner_is_admin
            items = list_items(shop_path, guild_id, user_is_admin=owner_is_admin)
            names = sorted({str(item["category"]) for item in items}, key=str.casefold)
            options = [discord.SelectOption(label=name[:100], value=name[:100]) for name in names[:25]]
            super().__init__(placeholder="Browse shop categories…", min_values=1, max_values=1,
                             options=options or [discord.SelectOption(label="Shop is empty", value="none")],
                             disabled=not bool(options))

        async def callback(self, interaction):
            if interaction.user.id != self.owner_id:
                return await interaction.response.send_message("This menu belongs to another player.", ephemeral=True)
            if self.values[0] == "none":
                return await interaction.response.send_message("The shop is empty. Check back later.", ephemeral=True)
            view = discord.ui.View(timeout=120)
            view.add_item(ItemSelect(self.values[0], self.owner_id, self.guild_id, self.owner_is_admin))
            await interaction.response.edit_message(content=f"**{self.values[0]}** — choose an item:", view=view)

    @bot.tree.command(name="buy", description="Browse and buy items from the DayZ shop")
    @app_commands.guild_only()
    async def buy_item(interaction: discord.Interaction, item: str):
        shop = get_shop(shop_path, interaction.guild_id)
        if not shop["settings"].get("enabled", False):
            return await interaction.response.send_message("The DayZ shop is currently closed.", ephemeral=True)
        available = list_items(shop_path, interaction.guild_id, user_is_admin=is_admin(interaction))
        selected = next(
            (entry for entry in available if str(entry.get("key", "")).casefold() == item.casefold()),
            None,
        )
        if selected is None:
            return await interaction.response.send_message(
                "That item is no longer available. Run /buy and choose an item from the suggestions.",
                ephemeral=True,
            )
        position = position_fn(interaction.guild_id, interaction.user.id) if callable(position_fn) else None
        await interaction.response.send_modal(CoordinateModal(selected, position))

    @buy_item.autocomplete("item")
    async def buy_item_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not interaction.guild_id:
            return []
        shop = get_shop(shop_path, interaction.guild_id)
        if not shop["settings"].get("enabled", False):
            return []
        query = current.casefold().strip()
        available = list_items(
            shop_path, interaction.guild_id, user_is_admin=is_admin(interaction)
        )
        matches = [
            entry for entry in available
            if not query
            or query in str(entry.get("name", "")).casefold()
            or query in str(entry.get("key", "")).casefold()
            or query in str(entry.get("category", "")).casefold()
        ]
        return [
            app_commands.Choice(
                name=f"{entry['name']} · {int(entry['price']):,} coins"[:100],
                value=str(entry["key"])[:100],
            )
            for entry in matches[:25]
        ]

    @bot.tree.command(name="my-orders", description="View your DayZ shop orders")
    @app_commands.guild_only()
    async def my_orders(interaction: discord.Interaction):
        orders = [o for o in list_orders(queue_path, interaction.guild_id) if o.get("user_id") == str(interaction.user.id)]
        if not orders:
            return await interaction.response.send_message("You have no DayZ shop orders.", ephemeral=True)
        lines = []
        for order in orders[-15:]:
            contents = ", ".join(f"{c.get('quantity', 1)}× {c.get('name', c.get('classname', 'Item'))}" for c in order.get("components", []))
            lines.append(f"**{order['id']}** · {order['item_name']} · {order['price']:,} coins · {order['status']}" + (f"\n  {contents}" if contents else ""))
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @bot.tree.command(name="shop-orders", description="View pending DayZ shop orders (admin)")
    @app_commands.guild_only()
    async def shop_orders(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only administrators can view shop orders.", ephemeral=True)
        orders = list_orders(queue_path, interaction.guild_id, "queued")
        if not orders:
            return await interaction.response.send_message("There are no pending shop orders.", ephemeral=True)
        lines = []
        for order in orders[-15:]:
            contents = ", ".join(f"{c.get('quantity', 1)}× {c.get('name', c.get('classname', 'Item'))}" for c in order.get("components", []))
            lines.append(f"**{order['id']}** · <@{order['user_id']}> · {order['item_name']} · {order['price']:,} coins · X {order['position'][0]:g}, Y {order['position'][1]:g}, Z {order['position'][2]:g}" + (f"\n  {contents}" if contents else ""))
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @bot.tree.command(name="shop-delivered", description="Mark a DayZ shop order as delivered")
    @app_commands.guild_only()
    async def shop_delivered(interaction: discord.Interaction, order_id: str):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only administrators can update shop orders.", ephemeral=True)
        try:
            order = update_order(queue_path, interaction.guild_id, order_id.strip(), "delivered")
        except ValueError as exc:
            return await interaction.response.send_message(str(exc), ephemeral=True)
        await interaction.response.send_message(f"✅ Order {order['id']} marked delivered.", ephemeral=True)

    @bot.tree.command(name="shop-refund", description="Refund a pending DayZ shop order")
    @app_commands.guild_only()
    async def shop_refund(interaction: discord.Interaction, order_id: str):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only administrators can refund shop orders.", ephemeral=True)
        try:
            order = update_order(queue_path, interaction.guild_id, order_id.strip(), "cancelled")
            restock_item(shop_path, interaction.guild_id, order.get("item_key", ""))
            credit_fn(interaction.guild_id, order["user_id"], int(order["price"]))
        except ValueError as exc:
            return await interaction.response.send_message(str(exc), ephemeral=True)
        await interaction.response.send_message(f"💰 Order {order['id']} refunded ({order['price']:,} coins).", ephemeral=True)
