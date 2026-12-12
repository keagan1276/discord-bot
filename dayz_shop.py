"""DayZ Xbox shop catalogue and persistent order queue."""
import json
import os
import secrets
import threading
from pathlib import Path

import discord
from discord import app_commands

_LOCK = threading.RLock()

CATALOG = {
    "Weapons": [
        ("M4-A1", "M4A1"), ("AKM", "AKM"), ("AK-74", "AK74"),
        ("AKS-74U", "AKS74U"), ("SKS", "SKS"), ("Mosin 91/30", "Mosin9130"),
        ("SVD", "SVD"), ("VSS", "VSS"), ("FAL", "FAL"),
        ("MP5-K", "MP5K"), ("UMP-45", "UMP45"), ("Vaiga", "Vaiga"),
        ("MP-133", "MP133Shotgun"), ("Mlock-91", "Mlock19"),
        ("FNX-45", "FNX45"), ("Colt 1911", "Colt1911"),
        ("CR-75", "CR75"), ("IJ-70", "IJ70"), ("MK II", "MKII"),
        ("Magnum", "Magnum"), ("Desert Eagle", "Deagle"),
        ("Repeater", "Repeater"), ("BK-18", "Izh18"),
    ],
    "Ammunition": [
        ("5.56x45mm", "Ammo_556x45"), ("7.62x39mm", "Ammo_762x39"),
        ("7.62x54mmR", "Ammo_762x54"), (".308 Winchester", "Ammo_308Win"),
        ("9x19mm", "Ammo_9x19"), (".45 ACP", "Ammo_45ACP"),
        ("12ga Buckshot", "Ammo_12gaPellets"), ("12ga Slug", "Ammo_12gaSlug"),
        (".22 LR", "Ammo_22"), (".357 Magnum", "Ammo_357"),
        ("5.45x39mm", "Ammo_545x39"), ("7.62x51mm", "Ammo_762x51"),
    ],
    "Medical": [
        ("Bandage Dressing", "BandageDressing"), ("Saline Bag IV", "SalineBagIV"),
        ("Morphine Auto-Injector", "Morphine"), ("Epinephrine Auto-Injector", "Epinephrine"),
        ("Tetracycline Antibiotics", "TetracyclineAntibiotics"),
        ("Charcoal Tablets", "CharcoalTablets"), ("Painkiller Tablets", "PainkillerTablets"),
        ("Disinfectant Alcohol", "DisinfectantAlcohol"), ("Blood Test Kit", "BloodTestKit"),
        ("Blood Bag", "BloodBagFull"), ("IV Start Kit", "IVStartKit"),
        ("First Aid Kit", "FirstAidKit"), ("Vitamin Bottle", "VitaminBottle"),
        ("Splint", "Splint"),
    ],
    "Food & Drink": [
        ("Apple", "Apple"), ("Pear", "Pear"), ("Plum", "Plum"),
        ("Tomato", "Tomato"), ("Green Pepper", "GreenBellPepper"),
        ("Zucchini", "Zucchini"), ("Pumpkin", "Pumpkin"),
        ("Baked Beans", "BakedBeansCan"), ("Spaghetti", "SpaghettiCan"),
        ("Tactical Bacon", "TacticalBaconCan"), ("Sardines", "SardinesCan"),
        ("Tuna", "TunaCan"), ("Peaches", "PeachesCan"),
        ("Cola", "SodaCan_Cola"), ("Pipsi", "SodaCan_Pipsi"),
        ("Spite", "SodaCan_Spite"), ("Kvass", "SodaCan_Kvass"),
        ("Water Bottle", "WaterBottle"), ("Canteen", "Canteen"),
    ],
    "Clothing & Gear": [
        ("Plate Carrier", "PlateCarrierVest"), ("Ballistic Helmet", "BallisticHelmet_Black"),
        ("Tactical Helmet", "TacticalHelmet"), ("Combat Boots", "CombatBoots_Black"),
        ("Tactical Gloves", "TacticalGloves_Black"), ("Assault Backpack", "AssaultBag_Black"),
        ("Mountain Backpack", "MountainBag_Blue"), ("Hunting Backpack", "HuntingBag"),
        ("Field Backpack", "FieldBackpack_Black"), ("M65 Jacket", "M65Jacket_Black"),
        ("Cargo Pants", "CargoPants_Black"), ("Gorka Jacket", "GorkaEJacket_Black"),
        ("Gorka Pants", "GorkaPants_Black"),
    ],
    "Building Supplies": [
        ("Fence Kit", "FenceKit"), ("Watchtower Kit", "WatchtowerKit"),
        ("Territory Flag Kit", "TerritoryFlagKit"), ("Wooden Crate", "WoodenCrate"),
        ("Blue Barrel", "Barrel_Blue"), ("Green Barrel", "Barrel_Green"),
        ("Sea Chest", "SeaChest"), ("Metal Wire", "MetalWire"),
        ("Nails", "Nail"), ("Planks", "Plank"), ("Pliers", "Pliers"),
        ("Shovel", "Shovel"), ("Hatchet", "Hatchet"),
        ("Combination Lock", "CombinationLock"), ("4-Digit Lock", "CombinationLock4"),
    ],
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

def _guild(data, guild_id):
    return data.setdefault("guilds", {}).setdefault(str(guild_id), {"items": {}, "orders": []})

def add_item(path, guild_id, category, classname, price):
    if category not in CATALOG:
        raise ValueError("Unknown item category.")
    label = next((name for name, code in CATALOG[category] if code == classname), None)
    if label is None:
        raise ValueError("That classname is not in the vanilla catalogue for this category.")
    price = int(price)
    if not 1 <= price <= 2_000_000_000:
        raise ValueError("Price must be between 1 and 2,000,000,000 coins.")
    with _LOCK:
        data = _read(path)
        item = {"classname": classname, "name": label, "category": category, "price": price, "enabled": True}
        _guild(data, guild_id)["items"][classname] = item
        _write(path, data)
    return dict(item)

def list_items(path, guild_id, category=None):
    items = _guild(_read(path), guild_id).get("items", {})
    result = [dict(item) for item in items.values() if item.get("enabled", True)]
    if category:
        result = [item for item in result if item.get("category") == category]
    return sorted(result, key=lambda item: (item["category"], item["name"]))

def create_order(path, guild_id, user_id, item, x, y, z):
    x, y, z = float(x), float(y), float(z)
    if not (0 <= x <= 20000 and 0 <= z <= 20000 and -100 <= y <= 2000):
        raise ValueError("Coordinates are outside the accepted Livonia map/height range.")
    order = {
        "id": secrets.token_hex(5), "user_id": str(user_id),
        "classname": item["classname"], "item_name": item["name"],
        "category": item["category"], "price": int(item["price"]),
        "position": [round(x, 2), round(y, 2), round(z, 2)], "status": "queued",
    }
    with _LOCK:
        data = _read(path)
        _guild(data, guild_id).setdefault("orders", []).append(order)
        _write(path, data)
    return dict(order)

def list_orders(path, guild_id, status=None):
    orders = _guild(_read(path), guild_id).get("orders", [])
    return [dict(order) for order in orders if status is None or order.get("status") == status]

def cancel_order(path, guild_id, order_id):
    with _LOCK:
        data = _read(path)
        for order in _guild(data, guild_id).setdefault("orders", []):
            if str(order.get("id")) == str(order_id):
                if order.get("status") != "queued":
                    raise ValueError("Only queued orders can be cancelled.")
                order["status"] = "cancelled"
                _write(path, data)
                return dict(order)
    raise ValueError("Order not found.")

def build_spawner_payload(orders):
    objects = []
    for order in orders:
        if order.get("status") != "queued":
            continue
        pos = order.get("position")
        if not isinstance(pos, list) or len(pos) != 3:
            raise ValueError("A queued order has invalid coordinates.")
        objects.append({
            "name": order["classname"], "pos": [float(v) for v in pos],
            "ypr": [0.0, 0.0, 0.0], "scale": 1.0,
            "enableCEPersistency": True,
        })
    return {"Objects": objects}

def register_commands(bot, shop_path, queue_path, balance_fn, debit_fn, credit_fn):
    categories = list(CATALOG)

    def admin(interaction):
        return bool(interaction.guild and interaction.user.guild_permissions.administrator)

    class PriceModal(discord.ui.Modal):
        def __init__(self, category, classname):
            super().__init__(title="Set item price")
            self.category, self.classname = category, classname
            self.price = discord.ui.TextInput(label="Price in coins", placeholder="e.g. 500", max_length=10)
            self.add_item(self.price)

        async def on_submit(self, interaction):
            if not admin(interaction):
                return await interaction.response.send_message("Only admins can add shop items.", ephemeral=True)
            try:
                item = add_item(shop_path, interaction.guild_id, self.category, self.classname, int(self.price.value))
            except (ValueError, TypeError) as exc:
                return await interaction.response.send_message(f"Could not add item: {exc}", ephemeral=True)
            await interaction.response.send_message(
                f"Added {item['name']} ({item['classname']}) for {item['price']:,} coins.",
                ephemeral=True,
            )

    class CoordinateModal(discord.ui.Modal):
        def __init__(self, item):
            super().__init__(title="Enter delivery coordinates")
            self.item = item
            self.x = discord.ui.TextInput(label="Map X", placeholder="e.g. 7500", max_length=12)
            self.y = discord.ui.TextInput(label="Height Y", placeholder="e.g. 120", max_length=12)
            self.z = discord.ui.TextInput(label="Map Z", placeholder="e.g. 8500", max_length=12)
            for field in (self.x, self.y, self.z):
                self.add_item(field)

        async def on_submit(self, interaction):
            try:
                pos = [float(field.value.strip()) for field in (self.x, self.y, self.z)]
                if not (0 <= pos[0] <= 20000 and -100 <= pos[1] <= 2000 and 0 <= pos[2] <= 20000):
                    raise ValueError("Coordinates are outside the accepted Livonia map/height range.")
                if int(balance_fn(interaction.guild_id, interaction.user.id)) < int(self.item["price"]):
                    return await interaction.response.send_message("You do not have enough coins in your wallet.", ephemeral=True)
            except (ValueError, TypeError) as exc:
                return await interaction.response.send_message(f"Check your coordinates: {exc}", ephemeral=True)
            view = ConfirmPurchase(interaction.user.id, interaction.guild_id, self.item, pos)
            await interaction.response.send_message(
                f"Confirm purchase: {self.item['name']} for {self.item['price']:,} coins at X {pos[0]:g}, Y {pos[1]:g}, Z {pos[2]:g}.",
                view=view, ephemeral=True,
            )

    class ConfirmPurchase(discord.ui.View):
        def __init__(self, owner_id, guild_id, item, pos):
            super().__init__(timeout=60)
            self.owner_id, self.guild_id, self.item, self.pos = owner_id, guild_id, item, pos
            self.finished = False

        async def interaction_check(self, interaction):
            if interaction.user.id != self.owner_id:
                await interaction.response.send_message("This confirmation belongs to another player.", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="Confirm purchase", style=discord.ButtonStyle.success)
        async def confirm(self, interaction, button):
            if self.finished:
                return await interaction.response.send_message("This order has already been handled.", ephemeral=True)
            self.finished = True
            if not debit_fn(self.guild_id, self.owner_id, self.item["price"]):
                return await interaction.response.edit_message(content="Insufficient wallet balance. No order was placed.", view=None)
            try:
                order = create_order(queue_path, self.guild_id, self.owner_id, self.item, *self.pos)
            except Exception as exc:
                credit_fn(self.guild_id, self.owner_id, self.item["price"])
                return await interaction.response.edit_message(content=f"Order save failed; coins refunded. {str(exc)[:180]}", view=None)
            await interaction.response.edit_message(
                content=f"Order {order['id']} saved for {self.item['name']} at X {self.pos[0]:g}, Y {self.pos[1]:g}, Z {self.pos[2]:g}. Delivery publishing is not enabled yet.",
                view=None,
            )

        @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            self.finished = True
            await interaction.response.edit_message(content="Purchase cancelled. No coins were taken.", view=None)

    class ItemSelect(discord.ui.Select):
        def __init__(self, category, mode, owner_id):
            self.category, self.mode, self.owner_id = category, mode, owner_id
            source = CATALOG[category]
            if mode == "buy":
                enabled = {item["classname"] for item in list_items(shop_path, owner_id_guild[0], category)}
                source = [(label, code) for label, code in source if code in enabled]
            options = [discord.SelectOption(label=label, value=code, description=code) for label, code in source]
            super().__init__(placeholder="Choose a DayZ item…", min_values=1, max_values=1, options=options or [discord.SelectOption(label="No items for sale", value="none")], disabled=not bool(options))

        async def callback(self, interaction):
            if interaction.user.id != self.owner_id:
                return await interaction.response.send_message("This menu belongs to another user.", ephemeral=True)
            code = self.values[0]
            if code == "none":
                return await interaction.response.send_message("There are no items for sale in this category.", ephemeral=True)
            if self.mode == "admin":
                await interaction.response.send_modal(PriceModal(self.category, code))
            else:
                item = next((item for item in list_items(shop_path, interaction.guild_id, self.category) if item["classname"] == code), None)
                if item:
                    await interaction.response.send_modal(CoordinateModal(item))
                else:
                    await interaction.response.send_message("That item is no longer available.", ephemeral=True)

    class CategorySelect(discord.ui.Select):
        def __init__(self, mode, owner_id):
            self.mode, self.owner_id = mode, owner_id
            options = [discord.SelectOption(label=name, value=name) for name in categories]
            super().__init__(placeholder="Choose an item type…", min_values=1, max_values=1, options=options)

        async def callback(self, interaction):
            if interaction.user.id != self.owner_id:
                return await interaction.response.send_message("This menu belongs to another user.", ephemeral=True)
            owner_id_guild[0] = interaction.guild_id
            view = discord.ui.View(timeout=120)
            view.add_item(ItemSelect(self.values[0], self.mode, self.owner_id))
            await interaction.response.edit_message(content=f"{self.values[0]}: choose an item.", view=view)

    owner_id_guild = [None]
    shop = app_commands.Group(name="shop", description="Manage the DayZ item shop")

    @shop.command(name="add", description="Add a vanilla DayZ item and set its price")
    async def shop_add(interaction: discord.Interaction):
        if not admin(interaction):
            return await interaction.response.send_message("Only admins can manage the shop.", ephemeral=True)
        view = discord.ui.View(timeout=120)
        view.add_item(CategorySelect("admin", interaction.user.id))
        await interaction.response.send_message("Choose an item type to add:", view=view, ephemeral=True)

    @shop.command(name="list", description="List items currently for sale")
    async def shop_list(interaction: discord.Interaction):
        items = list_items(shop_path, interaction.guild_id)
        if not items:
            return await interaction.response.send_message("The shop is empty. An admin can use /shop add.", ephemeral=True)
        lines = [f"{i['name']} — {i['category']} — {i['price']:,} coins" for i in items]
        await interaction.response.send_message("\n".join(lines)[:4000], ephemeral=True)

    @shop.command(name="orders", description="View queued shop orders")
    async def shop_orders(interaction: discord.Interaction):
        if not admin(interaction):
            return await interaction.response.send_message("Only admins can view queued orders.", ephemeral=True)
        orders = list_orders(queue_path, interaction.guild_id, "queued")
        if not orders:
            return await interaction.response.send_message("There are no queued shop orders.", ephemeral=True)
        lines = [f"{o['id']} — {o['item_name']} — {o['price']:,} coins — X {o['position'][0]:g}, Y {o['position'][1]:g}, Z {o['position'][2]:g}" for o in orders[-20:]]
        await interaction.response.send_message("\n".join(lines)[:4000], ephemeral=True)

    @shop.command(name="cancel", description="Cancel a queued order and refund the player")
    async def shop_cancel(interaction: discord.Interaction, order_id: str):
        if not admin(interaction):
            return await interaction.response.send_message("Only admins can cancel orders.", ephemeral=True)
        try:
            order = cancel_order(queue_path, interaction.guild_id, order_id.strip())
            credit_fn(interaction.guild_id, order["user_id"], order["price"])
        except ValueError as exc:
            return await interaction.response.send_message(str(exc), ephemeral=True)
        await interaction.response.send_message(f"Order {order['id']} cancelled and {order['price']:,} coins refunded.", ephemeral=True)

    @bot.tree.command(name="buy", description="Buy a DayZ item and enter delivery coordinates")
    @app_commands.guild_only()
    async def buy_item(interaction: discord.Interaction):
        owner_id_guild[0] = interaction.guild_id
        view = discord.ui.View(timeout=120)
        view.add_item(CategorySelect("buy", interaction.user.id))
        await interaction.response.send_message("Choose the type of DayZ item:", view=view, ephemeral=True)

    bot.tree.add_command(shop)
