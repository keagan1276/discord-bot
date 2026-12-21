"""Event-based DayZ vehicle rentals.

Only events.xml and cfgeventspawns.xml are modified. Purchases are tagged with
XML comments so an administrator can identify and manually remove each spawn.
"""
import copy
import json
import os
import posixpath
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET

_LOCK = threading.RLock()


def _xml(raw):
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    return ET.fromstring(raw, parser=parser)


def _number(node, tag, delta):
    child = node.find(tag)
    if child is None:
        raise ValueError(f"events.xml event is missing <{tag}>")
    value = int(child.text or "0") + delta
    if value < 0:
        raise ValueError(f"events.xml <{tag}> would become negative")
    child.text = str(value)


def _child_for(event, classname):
    children = event.find("children")
    if children is None:
        raise ValueError("The rental event has no <children> block")
    for child in children.findall("child"):
        if child.get("type", "").casefold() == classname.casefold():
            return child
    raise ValueError(f"Event does not contain child type {classname}")


def _event_for(root, event_name):
    return next((e for e in root.findall("event") if e.get("name") == event_name), None)


def _event_template(template):
    values = template.get("event_xml") or {}
    event = ET.Element("event", {"name": str(values.get("event_name") or "")})
    if not event.get("name"):
        raise ValueError("Rental template is missing its event name")
    for tag in ("nominal", "min", "max", "lifetime", "restock", "saferadius",
                "distanceradius", "cleanupradius"):
        value = str(values.get(tag, "")).strip()
        if value or tag in {"nominal", "min", "max"}:
            ET.SubElement(event, tag).text = value or "0"
    flags = ET.SubElement(event, "flags", {
        "deletable": "1" if template.get("deletable") else "0",
        "init_random": "1" if template.get("init_random") else "0",
        "remove_damaged": "1" if template.get("remove_damaged") else "0",
    })
    for tag in ("position", "limit", "active"):
        value = str(values.get(tag, "")).strip()
        if value:
            ET.SubElement(event, tag).text = value
    children = ET.SubElement(event, "children")
    ET.SubElement(children, "child", {
        "lootmax": str(values.get("child_lootmax", "0") or "0"),
        "lootmin": str(values.get("child_lootmin", "0") or "0"),
        "max": str(values.get("child_max", "0") or "0"),
        "min": str(values.get("child_min", "0") or "0"),
        "type": str(template.get("classname") or values.get("child_type") or ""),
    })
    return event


def _serialize(root):
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"

def _add_spawn_entry(spawns_text, event_name, marker, x, z, angle):
    """Insert one tagged position without reserializing or reordering existing XML."""
    root = _xml(spawns_text)
    if root.tag != "eventposdef":
        raise ValueError("cfgeventspawns.xml must have an <eventposdef> root")
    escaped_name = str(event_name).replace("&", "&amp;").replace('"', "&quot;")
    for opening in re.finditer(r"<event\b[^>]*>", spawns_text, re.IGNORECASE):
        tag_text = opening.group(0)
        try:
            node = ET.fromstring(tag_text[:-1] + " />")
        except ET.ParseError:
            continue
        if node.get("name") != event_name:
            continue
        if tag_text.rstrip().endswith("/>"):
            replacement = (tag_text.rstrip()[:-2] + ">\n"
                           + "    <!-- " + marker + " -->\n"
                           + f'    <pos x="{x}" z="{z}" a="{angle}" />\n'
                           + "</event>")
            return spawns_text[:opening.start()] + replacement + spawns_text[opening.end():]
        closing = re.search(r"</event\s*>", spawns_text[opening.end():], re.IGNORECASE)
        if not closing:
            raise ValueError(f"Spawn event {event_name} has no closing </event> tag")
        close_start = opening.end() + closing.start()
        line_start = spawns_text.rfind("\n", 0, close_start) + 1
        closing_indent = re.match(r"[ \t]*", spawns_text[line_start:close_start]).group(0)
        child_indent = closing_indent + "  "
        insertion = (f"{child_indent}<!-- {marker} -->\n"
                     f'{child_indent}<pos x="{x}" z="{z}" a="{angle}" />\n')
        return spawns_text[:close_start] + insertion + spawns_text[close_start:]
    root_close = re.search(r"</eventposdef\s*>", spawns_text, re.IGNORECASE)
    if not root_close:
        raise ValueError("cfgeventspawns.xml has no closing </eventposdef> tag")
    insertion = (f'  <event name="{escaped_name}">\n'
                 f"    <!-- {marker} -->\n"
                 f'    <pos x="{x}" z="{z}" a="{angle}" />\n'
                 f"  </event>\n")
    return spawns_text[:root_close.start()] + insertion + spawns_text[root_close.start():]


def _remove_spawn_entry(spawns_text, order_id, event_name=None, x=None, z=None):
    """Remove one tagged rental spawn, falling back to its saved coordinates."""
    root = _xml(spawns_text)
    if root.tag != "eventposdef":
        raise ValueError("cfgeventspawns.xml must have an <eventposdef> root")

    # Match the exact order marker anywhere in the file, then its next position.
    for comment in re.finditer(r"<!--[\s\S]*?-->", spawns_text):
        if re.search(r"\bOrder\s*:\s*" + re.escape(str(order_id)) + r"\b",
                     comment.group(0), re.IGNORECASE):
            # The generated marker and its <pos> are adjacent children. Do not
            # let whitespace matching jump across XML tags into another spawn.
            pos = re.match(r"[ \t\r\n]*<pos\b[^>]*/>", spawns_text[comment.end():], re.IGNORECASE)
            if not pos:
                raise ValueError(f"Rental order {order_id} has a marker but no following position")
            start = spawns_text.rfind("\n", 0, comment.start()) + 1
            end = comment.end() + pos.end()
            if end < len(spawns_text) and spawns_text[end] == "\n":
                end += 1
            updated = spawns_text[:start] + spawns_text[end:]
            _xml(updated)
            return updated

    # Legacy fallback: locate the saved coordinates under any event, but only
    # remove a position immediately preceded by a Pirate Man rental marker.
    if x is not None and z is not None:
        matches = []
        for opening in re.finditer(r"<event\b[^>]*>", spawns_text, re.IGNORECASE):
            try:
                attrs = ET.fromstring(opening.group(0)[:-1] + " />").attrib
            except ET.ParseError:
                continue
            closing = re.search(r"</event\s*>", spawns_text[opening.end():], re.IGNORECASE)
            if not closing:
                continue
            block_start = opening.end()
            block_end = block_start + closing.start()
            block = spawns_text[block_start:block_end]
            for pos in re.finditer(r"<pos\b[^>]*/>", block, re.IGNORECASE):
                try:
                    node = ET.fromstring(pos.group(0))
                    same_x = abs(float(node.get("x")) - float(x)) < 0.02
                    same_z = abs(float(node.get("z")) - float(z)) < 0.02
                except (ET.ParseError, TypeError, ValueError):
                    continue
                if not (same_x and same_z):
                    continue
                absolute_start = block_start + pos.start()
                preceding = spawns_text[:absolute_start]
                marker = re.search(
                    r"<!--[ \t]*Purchased by:[\s\S]*?-->[ \t\r\n]*$",
                    preceding, re.IGNORECASE
                )
                if marker:
                    matches.append({
                        "start": marker.start(),
                        "end": block_start + pos.end(),
                        "event_name": attrs.get("name", ""),
                    })

        preferred = [m for m in matches if event_name and m["event_name"] == str(event_name)]
        selected = preferred if len(preferred) == 1 else matches
        if len(selected) == 1:
            start, end = selected[0]["start"], selected[0]["end"]
            start = spawns_text.rfind("\n", 0, start) + 1
            if end < len(spawns_text) and spawns_text[end] == "\n":
                end += 1
            updated = spawns_text[:start] + spawns_text[end:]
            _xml(updated)
            return updated
        if len(selected) > 1:
            raise ValueError(
                f"Rental order {order_id} marker is missing and multiple rental "
                "spawn entries match its saved coordinates; refusing ambiguous cleanup"
            )
    raise ValueError(
        f"Rental spawn for order {order_id} was not found in any event; "
        "checked all rental markers and saved coordinates"
    )


def add_purchase(events_text, spawns_text, template, purchase, registry):
    """Return updated XML strings and registry; does not perform remote I/O."""
    events = _xml(events_text)
    _xml(spawns_text)
    source_event_name = str((template.get("event_xml") or {}).get("event_name", ""))
    classname = str(template.get("classname", ""))
    order_id = str(purchase["order_id"])
    # Give every rental its own Central Economy event. Sharing an existing
    # vehicle event makes it impossible to expire one rented vehicle without
    # affecting ordinary vehicles spawned by that same event.
    event_prefix = (
        re.sub(r"[^A-Za-z0-9_]", "", source_event_name).strip("_")
        or re.sub(r"[^A-Za-z0-9_]", "", classname).strip("_")
        or "Event"
    )
    event_name = event_prefix + "_RENTAL_" + re.sub(r"[^A-Za-z0-9_]", "", order_id)[:32]
    if _event_for(events, event_name) is not None:
        raise ValueError(f"Rental event {event_name} already exists")
    source_event = _event_for(events, source_event_name)
    if source_event is not None:
        event = copy.deepcopy(source_event)
        event.set("name", event_name)
    else:
        event = _event_template(template)
        event.set("name", event_name)
    for tag in ("nominal", "min", "max"):
        node = event.find(tag)
        if node is None:
            node = ET.SubElement(event, tag)
        node.text = "1"
    child = _child_for(event, classname)
    child.set("min", "1")
    child.set("max", "1")
    flags = event.find("flags")
    if flags is None:
        flags = ET.SubElement(event, "flags")
    # Keep the rental alive while active; expiry changes this to a one-second
    # deletable event and leaves it present for a Central Economy cleanup cycle.
    flags.set("deletable", "1")
    lifetime = event.find("lifetime")
    if lifetime is None:
        lifetime = ET.SubElement(event, "lifetime")
    lifetime.text = "31536000"
    active_node = event.find("active")
    if active_node is None:
        active_node = ET.SubElement(event, "active")
    active_node.text = "1"
    events.append(event)
    key = str(purchase.get("server_id", "")) + "|" + event_name + "|" + classname.casefold()
    registry.setdefault("baselines", {})[key] = {
        "event_created": True, "nominal": 0, "min": 0, "max": 0,
        "child_min": 0, "child_max": 0,
    }

    comment_name = str(purchase.get("buyer_name", "Unknown player")).replace("--", "- -").rstrip("-")[:64]
    marker = f"Purchased by: {comment_name} | Order: {order_id}"
    if order_id in spawns_text:
        raise ValueError("This rental order already has a spawn entry")
    updated_spawns_text = _add_spawn_entry(
        spawns_text, event_name, marker, purchase["x"], purchase["z"], purchase.get("angle", 0)
    )
    purchase["event_key"] = key
    purchase["source_event_name"] = source_event_name
    purchase["event_name"] = event_name
    purchase["classname"] = classname
    purchase["isolated_event"] = True
    purchase["active"] = True
    registry.setdefault("purchases", []).append(purchase)
    return _serialize(events), updated_spawns_text, registry


def expire_purchase(events_text, spawns_text, purchase, registry):
    """Remove one rental, or reconcile it if an admin already removed both XML entries."""
    events = _xml(events_text)
    order_id = str(purchase["order_id"])
    event_name = str(purchase["event_name"])
    key = str(purchase["event_key"])
    event = _event_for(events, event_name)

    if purchase.get("isolated_event"):
        if event is None:
            raise ValueError(f"Rental event {event_name} is missing from events.xml")
        marker_found = bool(re.search(
            r"<!--[\s\S]*?\bOrder\s*:\s*" + re.escape(order_id) + r"\b[\s\S]*?-->",
            spawns_text, re.IGNORECASE
        ))
        if not marker_found:
            raise ValueError(f"Rental spawn marker for order {order_id} is missing")
        # Remove the spawn immediately on the reset consuming the final paid reset.
        # Keep a zero-count event temporarily so Central Economy can clean up
        # the already-spawned vehicle during this restart cycle.
        updated_spawns_text = _remove_spawn_entry(
            spawns_text, order_id, event_name, purchase.get("x"), purchase.get("z")
        )
        child = _child_for(event, purchase["classname"])
        for tag in ("nominal", "min", "max"):
            node = event.find(tag)
            if node is None:
                node = ET.SubElement(event, tag)
            node.text = "0"
        child.set("min", "0")
        child.set("max", "0")
        flags = event.find("flags")
        if flags is None:
            flags = ET.SubElement(event, "flags")
        flags.set("deletable", "1")
        lifetime = event.find("lifetime")
        if lifetime is None:
            lifetime = ET.SubElement(event, "lifetime")
        lifetime.text = "1"
        active_node = event.find("active")
        if active_node is None:
            active_node = ET.SubElement(event, "active")
        # Keep the isolated event enabled so Central Economy continues to
        # process and expire its existing entity; zero counts prevent respawns.
        active_node.text = "1"
        purchase["active"] = False
        purchase["cleanup_pending"] = True
        purchase["cleanup_pending_restart_id"] = ""
        registry.get("baselines", {}).pop(key, None)
        return _serialize(events), updated_spawns_text, registry

    try:
        updated_spawns_text = _remove_spawn_entry(
            spawns_text, order_id, event_name, purchase.get("x"), purchase.get("z")
        )
    except ValueError as exc:
        # An administrator may have manually removed an expired rental's event
        # and its tagged spawn. Only reconcile when BOTH are absent. If either
        # XML side remains, keep failing rather than hiding a partial cleanup.
        if event is None and "was not found in any event" in str(exc):
            active_count = sum(
                1 for row in registry.get("purchases", [])
                if row.get("event_key") == key and row.get("active")
                and str(row.get("order_id")) != order_id
            )
            purchase["active"] = False
            if active_count == 0:
                registry.get("baselines", {}).pop(key, None)
            return events_text, spawns_text, registry
        raise

    baseline = registry.get("baselines", {}).get(key)
    if not baseline:
        raise ValueError(f"Missing baseline for event {key}")
    if event is None:
        raise ValueError(f"Event {event_name} is missing from events.xml")
    child = _child_for(event, purchase["classname"])
    active_count = sum(1 for row in registry.get("purchases", [])
                       if row.get("event_key") == key and row.get("active") and row.get("order_id") != order_id)
    if active_count == 0:
        if baseline.get("event_created"):
            events.remove(event)
        else:
            for tag in ("nominal", "min", "max"):
                node = event.find(tag)
                if node is not None:
                    node.text = str(baseline[tag])
            child.set("min", str(baseline["child_min"]))
            child.set("max", str(baseline["child_max"]))
        registry.get("baselines", {}).pop(key, None)
    else:
        for tag in ("nominal", "min", "max"):
            _number(event, tag, -1)
        child.set("min", str(max(0, int(child.get("min", "0")) - 1)))
        child.set("max", str(max(0, int(child.get("max", "0")) - 1)))
    purchase["active"] = False
    return _serialize(events), updated_spawns_text, registry


def find_event_xml(config, dayz_sources):
    """Discover DayZ's event and event-spawn XMLs from this server's Nitrado file tree."""
    # Paths are resolved and saved when the admin selects/saves the map on the
    # connection page. They are profile-scoped, so another map/server cannot
    # accidentally reuse them. Re-check both files before every XML operation.
    saved_events = str(config.get("dayz_event_xml_path", "")).strip()
    saved_spawns = str(config.get("dayz_event_spawns_xml_path", "")).strip()
    if saved_events and saved_spawns:
        try:
            dayz_sources._api_download_file(config, saved_events)
            dayz_sources._api_download_file(config, saved_spawns)
            return saved_events, saved_spawns
        except Exception:
            # A mission update or map change may have moved the files; rediscover.
            pass
    roots = []
    log_path = str(config.get("admin_log_path", "")).strip().replace("\\", "/")
    if log_path:
        roots.append(posixpath.dirname(log_path) if log_path.lower().endswith(".adm") else log_path)
    for key in ("nitrado_file_root", "nitrado_mission_path", "mission_path", "dayz_mission_path"):
        value = str(config.get(key, "")).strip().replace("\\", "/")
        if value:
            roots.append(value.rstrip("/"))

    bookmark_error = ""
    try:
        bookmarks = dayz_sources._api_file_bookmarks(config)
    except Exception as exc:
        bookmarks = []
        bookmark_error = str(exc)
    for item in bookmarks:
        if isinstance(item, str) and item.strip():
            roots.append(item.strip().rstrip("/"))
        elif isinstance(item, dict):
            for key in ("path", "directory", "dir", "full_path", "location", "name"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and ("/" in value or key != "name"):
                    roots.append(value.strip().rstrip("/"))
                    break

    # Search from the server-provided roots and Nitrado's own filesystem roots.
    # Do not bake one customer's mission name or folder structure into the public bot.
    roots.extend(["/games", "games", "/"])
    roots = list(dict.fromkeys(root for root in roots if root))
    candidates = {"events.xml": set(), "cfgeventspawns.xml": set()}
    search_errors = []
    for root in roots:
        for pattern in ("events.xml", "cfgeventspawns.xml", "*.xml"):
            try:
                entries = dayz_sources._api_search_files(config, root, pattern)
            except Exception as exc:
                search_errors.append(f"{root} [{pattern}]: {exc}")
                continue
            for entry in entries:
                path = dayz_sources._entry_remote_path(entry, root).replace("\\", "/")
                if not path:
                    continue
                basename = posixpath.basename(path).casefold()
                if basename in candidates:
                    candidates[basename].add(posixpath.normpath(path))

    events = sorted(candidates["events.xml"])
    spawns = sorted(candidates["cfgeventspawns.xml"])
    if len(events) == 1 and len(spawns) == 1:
        return events[0], spawns[0]

    # The normal DayZ layout places events.xml in <mission>/db and
    # cfgeventspawns.xml directly in <mission>. Pair only this exact layout;
    # a shared Nitrado server root is not enough to associate two maps.
    pairs = []
    for event_path in events:
        event_dir = posixpath.dirname(event_path)
        if posixpath.basename(event_dir).casefold() != "db":
            continue
        mission_dir = posixpath.dirname(event_dir)
        expected_spawn = posixpath.join(mission_dir, "cfgeventspawns.xml")
        if expected_spawn in candidates["cfgeventspawns.xml"]:
            pairs.append((event_path, expected_spawn, posixpath.basename(mission_dir).casefold()))

    selected_map = str(config.get("map_name") or config.get("dayz_map") or "").strip().casefold()
    aliases = {
        "chernarusplus": ("chernarusplus", "chernarus", "chernarus plus", "cherno"),
        "chernarus+": ("chernarusplus", "chernarus", "chernarus plus", "cherno"),
        "livonia": ("enoch", "livonia"),
        "enoch": ("enoch", "livonia"),
        "sakhal": ("sakhal",),
        "nasdara": ("nasdara", "badlands"),
        "badlands": ("nasdara", "badlands"),
        "badlands (nasdara)": ("nasdara", "badlands"),
        "namalsk": ("namalsk",),
        "deerisle": ("deerisle", "deer isle"),
        "panthera": ("panthera",),
        "esseker": ("esseker",),
    }
    map_tokens = aliases.get(selected_map, (selected_map,) if selected_map else ())
    matching = []
    for event_path, spawn_path, mission_name in pairs:
        mission_tokens = aliases.get(mission_name, (mission_name,))
        if not selected_map or any(token in selected_map for token in mission_tokens) or any(
            token in mission_name for token in map_tokens
        ):
            matching.append((event_path, spawn_path))
    if len(matching) == 1:
        return matching[0]
    pair_text = "; ".join(f"{event_path} + {spawn_path}" for event_path, spawn_path, _ in pairs[:8])
    if not pairs:
        raise RuntimeError("No complete DayZ mission XML pair was found. events.xml and cfgeventspawns.xml must belong to the same mission folder.")
    raise RuntimeError(
        "Could not match the selected DayZ map to exactly one mission XML pair. "
        + ("Selected map: " + selected_map + ". " if selected_map else "")
        + "Found: " + pair_text
        + ". Check the Map selection on the DayZ connection page; no other map's files were changed."
    )

    found = (
        "events.xml: " + (", ".join(events[:8]) or "not found")
        + "; cfgeventspawns.xml: " + (", ".join(spawns[:8]) or "not found")
    )
    details = []
    if bookmark_error:
        details.append("bookmark lookup: " + bookmark_error)
    if search_errors:
        details.append("search errors: " + " | ".join(search_errors[:5]))
    raise RuntimeError(
        "Could not uniquely discover this server's DayZ events.xml and cfgeventspawns.xml. "
        + found + ". Search roots: " + ", ".join(roots[:12])
        + (". " + " ; ".join(details) if details else "")
    )


def _write_verified(config, paths, before, after, dayz_sources):
    backups = {path: before[path] for path in paths}
    written = []
    try:
        for path in paths:
            dayz_sources._api_write_file(config, path, after[path])
            written.append(path)
            if dayz_sources._api_download_file(config, path) != after[path]:
                raise RuntimeError(f"Nitrado read-back verification failed for {posixpath.basename(path)}")
    except Exception:
        for path in reversed(written):
            try:
                dayz_sources._api_write_file(config, path, backups[path])
            except Exception as rollback_error:
                raise RuntimeError(f"XML update failed and rollback of {path} also failed: {rollback_error}")
        raise


def purchase_remote(config, template, purchase, registry, state_path, dayz_sources):
    with _LOCK:
        paths = find_event_xml(config, dayz_sources)
        before = {paths[0]: dayz_sources._api_download_file(config, paths[0]),
                  paths[1]: dayz_sources._api_download_file(config, paths[1])}
        events, spawns, updated = add_purchase(before[paths[0]], before[paths[1]], template, purchase, registry)
        after = {paths[0]: events, paths[1]: spawns}
        _write_verified(config, paths, before, after, dayz_sources)
        updated.setdefault("xml_paths", {})[str(purchase["order_id"])] = list(paths)
        _save_state(state_path, updated)
        record_log(
            state_path, purchase.get("guild_id"), purchase.get("server_id"),
            purchase.get("order_id"), purchase.get("buyer_name"),
            purchase.get("event_name") or (template.get("event_xml") or {}).get("event_name"),
            "purchase_created", "success",
            "Rental purchased; both event and spawn XML files were written and read-back verified.",
            {"files_verified": [posixpath.basename(path) for path in paths],
             "x": purchase.get("x"), "z": purchase.get("z"),
             "resets_purchased": purchase.get("resets_remaining")},
        )
        return purchase


def _save_state(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
    os.replace(temp, path)


def load_state(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {"purchases": [], "baselines": {}}
    except (OSError, ValueError):
        return {"purchases": [], "baselines": {}}


def record_log(path, guild_id, server_id, order_id="", buyer_name="", event_name="",
               action="info", status="info", message="", details=None):
    """Append a bounded, durable audit entry for the Rental Logs dashboard."""
    with _LOCK:
        state = load_state(path)
        logs = state.setdefault("audit_logs", [])
        logs.append({
            "timestamp": time.time(), "guild_id": str(guild_id or ""),
            "server_id": str(server_id or "legacy-default"),
            "order_id": str(order_id or ""),
            "buyer_name": str(buyer_name or "Unknown player")[:100],
            "event_name": str(event_name or "")[:120],
            "action": str(action or "info")[:80], "status": str(status or "info")[:24],
            "message": str(message or "")[:1000],
            "details": details if isinstance(details, dict) else {},
        })
        state["audit_logs"] = logs[-1500:]
        _save_state(path, state)


def list_logs(path, guild_id, server_id=None, limit=250):
    state = load_state(path)
    rows = [
        row for row in state.get("audit_logs", [])
        if isinstance(row, dict) and str(row.get("guild_id")) == str(guild_id)
        and (not server_id or str(row.get("server_id")) == str(server_id))
    ]
    rows.sort(key=lambda row: float(row.get("timestamp", 0) or 0), reverse=True)
    return rows[:max(1, min(int(limit or 250), 1000))]


def _expiry_snapshot(events_text, spawns_text, purchase, registry):
    """Return compact before/after facts for the rental cleanup audit log."""
    event_name = str(purchase.get("event_name", ""))
    classname = str(purchase.get("classname", ""))
    order_id = str(purchase.get("order_id", ""))
    events = _xml(events_text)
    event = _event_for(events, event_name)
    event_data = None
    if event is not None:
        children = event.find("children")
        child = next((node for node in children.findall("child")
                      if node.get("type", "").casefold() == classname.casefold()), None) if children is not None else None
        event_data = {
            "nominal": event.findtext("nominal"),
            "min": event.findtext("min"),
            "max": event.findtext("max"),
            "child_min": child.get("min") if child is not None else None,
            "child_max": child.get("max") if child is not None else None,
        }
    marker_present = bool(re.search(
            r"<!--[\s\S]*?\bOrder\s*:\s*" + re.escape(order_id) + r"\b[\s\S]*?-->",
        spawns_text, re.IGNORECASE
    ))
    key = str(purchase.get("event_key", ""))
    baseline = copy.deepcopy((registry.get("baselines") or {}).get(key))
    return {
        "event_present": event is not None,
        "event_counts": event_data,
        "rental_spawn_marker_present": marker_present,
        "baseline": baseline,
    }


def expire_after_reset(config, registry, state_path, dayz_sources, restart_id, guild_id="", server_id=""):
    """Decrement each rental once per restart marker and clean expired spawns."""
    with _LOCK:
        marker_key = str(guild_id) + "|" + str(server_id or config.get("id") or "legacy-default")
        markers = registry.setdefault("last_restart_by_server", {})
        if markers.get(marker_key) == restart_id:
            return {"expired": [], "skipped": True}
        server_key = str(server_id or config.get("id") or "legacy-default")
        active = [p for p in registry.get("purchases", [])
                  if p.get("active") and str(p.get("guild_id")) == str(guild_id)
                  and str(p.get("server_id")) == server_key]
        pending_cleanup = [p for p in registry.get("purchases", [])
                           if p.get("cleanup_pending")
                           and str(p.get("guild_id")) == str(guild_id)
                           and str(p.get("server_id")) == server_key]
        if not active and not pending_cleanup:
            markers[marker_key] = restart_id
            _save_state(state_path, registry)
            return {"expired": [], "skipped": False}
        # Prefer the exact XML pair saved with each purchase. Re-discovering
        # at expiry can select a different mission after a map/path change.
        saved_pairs = []
        for purchase in active + pending_cleanup:
            pair = (registry.get("xml_paths") or {}).get(str(purchase.get("order_id")))
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(
                isinstance(value, str) and value.strip() for value in pair
            ):
                saved_pairs.append(tuple(pair))
            else:
                saved_pairs.append(None)
        valid_pairs = {pair for pair in saved_pairs if pair}
        if len(valid_pairs) > 1:
            raise RuntimeError(
                "Active rentals for this server point to different saved mission XML pairs; "
                "refusing to combine cleanup across missions."
            )
        paths = list(next(iter(valid_pairs))) if valid_pairs and all(saved_pairs) else find_event_xml(config, dayz_sources)
        # Verify the saved pair is still readable. Only legacy purchases without
        # saved paths use discovery; stale saved paths fail safely for inspection.
        before = {paths[0]: dayz_sources._api_download_file(config, paths[0]),
                  paths[1]: dayz_sources._api_download_file(config, paths[1])}
        events_text, spawns_text = before[paths[0]], before[paths[1]]
        expired = []
        expiry_details = {}
        activated = []
        decremented = []
        finalized = []
        for purchase in pending_cleanup:
            armed_restart = str(purchase.get("cleanup_pending_restart_id") or "")
            if not armed_restart or armed_restart == str(restart_id):
                continue
            event = _event_for(_xml(events_text), str(purchase.get("event_name", "")))
            if event is None:
                raise ValueError(f"Pending rental cleanup event {purchase.get('event_name')} is missing")
            # Spawn marker was removed when the paid rental expired. This
            # pass only removes the temporary cleanup event.
            marker_present = bool(re.search(
                r"<!--[\\s\\S]*?\\bOrder\\s*:\\s*" + re.escape(str(purchase.get("order_id"))) + r"\\b[\\s\\S]*?-->",
                spawns_text, re.IGNORECASE
            ))
            if marker_present:
                spawns_text = _remove_spawn_entry(
                    spawns_text, purchase.get("order_id"), purchase.get("event_name"),
                    purchase.get("x"), purchase.get("z")
                )
            events_root = _xml(events_text)
            event = _event_for(events_root, str(purchase.get("event_name", "")))
            if event is not None:
                events_root.remove(event)
            events_text = _serialize(events_root)
            purchase["cleanup_pending"] = False
            purchase["cleanup_finalized"] = True
            purchase["cleanup_finalized_restart_id"] = str(restart_id)
            finalized.append(purchase)

        for purchase in active:
            # The first reset after purchase is the activation reset: the vehicle
            # spawns in and remains available for its full cycle. Later resets
            # consume the purchased duration.
            if not purchase.get("started", False):
                purchase["started"] = True
                purchase["started_at_reset"] = str(restart_id)
                activated.append(purchase)
                continue
            purchase["resets_remaining"] = max(0, int(purchase.get("resets_remaining", 0)) - 1)
            decremented.append(purchase)
            if purchase["resets_remaining"] == 0:
                cleanup_before = _expiry_snapshot(events_text, spawns_text, purchase, registry)
                try:
                    events_text, spawns_text, registry = expire_purchase(
                        events_text, spawns_text, purchase, registry
                    )
                    if purchase.get("cleanup_pending"):
                        purchase["cleanup_pending_restart_id"] = str(restart_id)
                    cleanup_after = _expiry_snapshot(events_text, spawns_text, purchase, registry)
                    expiry_details[str(purchase.get("order_id"))] = {
                        "before": cleanup_before,
                        "after": cleanup_after,
                        "event_removed": cleanup_before["event_present"] and not cleanup_after["event_present"],
                        "spawn_marker_removed": cleanup_before["rental_spawn_marker_present"] and not cleanup_after["rental_spawn_marker_present"],
                        "cleanup_mode": (
                            "cleanup_armed_for_central_economy"
                            if purchase.get("cleanup_pending")
                            else "event_and_spawn_already_absent_reconciled"
                            if not cleanup_before["event_present"] and not cleanup_before["rental_spawn_marker_present"]
                            else "event_removed"
                            if cleanup_before["event_present"] and not cleanup_after["event_present"]
                            else "baseline_restored"
                            if cleanup_before["event_present"] and cleanup_after["event_present"]
                            else "spawn_removed_event_retained"
                        ),
                    }
                except Exception as cleanup_error:
                    record_log(
                        state_path, guild_id, server_id, purchase.get("order_id"),
                        purchase.get("buyer_name"), purchase.get("event_name"),
                        "expiry_cleanup", "failed",
                        f"Rental expiry cleanup failed: {cleanup_error}",
                        {"restart_id": str(restart_id),
                         "files": [posixpath.basename(path) for path in paths]},
                    )
                    raise
                expired.append(purchase["order_id"])
        _write_verified(config, paths, before, {paths[0]: events_text, paths[1]: spawns_text}, dayz_sources)
        for purchase in activated:
            record_log(state_path, guild_id, server_id, purchase.get("order_id"),
                purchase.get("buyer_name"), purchase.get("event_name"), "activated", "success",
                "First reset detected; rental activated and full purchased duration remains.",
                {"restart_id": str(restart_id), "resets_remaining": purchase.get("resets_remaining")})
        for purchase in decremented:
            if purchase.get("order_id") not in expired:
                record_log(state_path, guild_id, server_id, purchase.get("order_id"),
                    purchase.get("buyer_name"), purchase.get("event_name"), "reset_counted", "success",
                    "Server reset counted against this rental.",
                    {"restart_id": str(restart_id), "resets_remaining": purchase.get("resets_remaining")})
        for purchase in active:
            if purchase.get("order_id") in expired:
                record_log(state_path, guild_id, server_id, purchase.get("order_id"),
                    purchase.get("buyer_name"), purchase.get("event_name"), "expired", "success",
                    "Rental spawn was removed on its final paid reset; its zero-count event remains temporarily for Central Economy vehicle cleanup.",
                    {"restart_id": str(restart_id),
                     "files_verified": [posixpath.basename(path) for path in paths],
                     "xml_paths": list(paths),
                     "cleanup": expiry_details.get(str(purchase.get("order_id")), {})})
        for purchase in finalized:
            record_log(state_path, guild_id, server_id, purchase.get("order_id"),
                purchase.get("buyer_name"), purchase.get("event_name"), "expiry_finalized", "success",
                "Rental cleanup event and tagged spawn were removed after a full Central Economy cleanup restart.",
                {"restart_id": str(restart_id),
                 "files_verified": [posixpath.basename(path) for path in paths],
                 "xml_paths": list(paths)})
        markers[marker_key] = restart_id
        _save_state(state_path, registry)
        return {"expired": expired, "skipped": False}
