"""Parse DayZ vanilla admin-log records into normalized feed events."""
import hashlib
import re
import time

_NUMBER = r"-?\d+(?:\.\d+)?"
_ID = r"[^,)\s]+"

# Vanilla ADM vectors are printed as <X, Z, height>; the bot stores the
# third component as Y (height) and the second as Z (map north/south).
_KILL = re.compile(
    rf'Player\s+"(?P<victim>[^"]+)"\s*\(.*?\bid=(?P<victim_id>{_ID})'
    rf'.*?\bpos=<(?P<vx>{_NUMBER}),\s*(?P<vz>{_NUMBER}),\s*(?P<vy>{_NUMBER})>'
    rf'.*?\bkilled by\s+(?:Player\s+)?'
    rf'"(?P<killer>[^"]+)"\s*\(.*?\bid=(?P<killer_id>{_ID})'
    rf'.*?\bpos=<(?P<kx>{_NUMBER}),\s*(?P<kz>{_NUMBER}),\s*(?P<ky>{_NUMBER})>'
    rf'(?:.*?\bwith\s+(?P<weapon>.+?)\s+from\s+(?P<distance>{_NUMBER})\s+meters)?',
    re.IGNORECASE,
)
_DEATH = re.compile(
    rf'Player\s+"(?P<victim>[^"]+)".*?\bid=(?P<victim_id>{_ID})'
    rf'.*?\bpos=<(?P<vx>{_NUMBER}),\s*(?P<vz>{_NUMBER}),\s*(?P<vy>{_NUMBER})>'
    rf'.*?(?P<reason>killed by (?!Player)[^,]+|committed suicide|bled out|died\.)',
    re.IGNORECASE,
)
_HIT = re.compile(
    rf'Player\s+"(?P<victim>[^"]+)".*?\bid=(?P<victim_id>{_ID})'
    rf'.*?\bpos=<(?P<vx>{_NUMBER}),\s*(?P<vz>{_NUMBER}),\s*(?P<vy>{_NUMBER})>'
    rf'.*?\[HP:\s*(?P<hp>{_NUMBER})\]\s*hit by\s+(?P<attacker>.+?)'
    rf'(?:\s+into\s+(?P<hitzone>.+?)\s+for\s+(?P<damage>{_NUMBER})\s+damage'
    rf'(?:\s+\((?P<ammo>[^)]+)\))?'
    rf'(?:\s+with\s+(?P<weapon>.+?)\s+from\s+(?P<distance>{_NUMBER})\s+meters)?'
    rf')?$',
    re.IGNORECASE,
)
_POSITION = re.compile(
    rf'Player\s+"(?P<name>[^"]+)"\s*\(id=(?P<guid>{_ID})[,\s]+'
    rf'pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>',
    re.IGNORECASE,
)
_CONNECTION = re.compile(
    r'Player\s+"(?P<name>[^"]+)".*?\b(?P<status>is connected|has been disconnected)\b',
    re.IGNORECASE,
)

_PLACEMENT = re.compile(
    rf'Player\s+"(?P<name>[^"]+)"\s*\(.*?\bid=(?P<guid>{_ID}).*?'
    rf'pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\)\s*'
    rf'placed\s+(?P<item>.+?)\s*$',
    re.IGNORECASE,
)
_BUILD_ACTION = re.compile(
    rf'Player\s+"(?P<name>[^"]+)"\s*\(.*?\bid=(?P<guid>{_ID}).*?'
    rf'pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\)\s*'
    rf'(?P<action>built|dismantled|destroyed|raised|lowered)\s+(?P<item>.+?)\s*$',
    re.IGNORECASE,
)

def _event_id(line):
    return hashlib.sha256(line.strip().encode("utf-8", errors="replace")).hexdigest()


def _position(x, z, y):
    return {"x": float(x), "z": float(z), "y": float(y)}


def parse_admin_log(raw):
    events = []
    positions = {}
    recent_hits = {}
    for original_line in str(raw or "").splitlines():
        line = original_line.strip()
        if not line:
            continue

        position_match = _POSITION.search(line)
        position = None
        if position_match:
            group = position_match.groupdict()
            position = _position(group["x"], group["z"], group["y"])
            positions[group["guid"]] = {
                "name": group["name"],
                "guid": group["guid"],
                **position,
                "updated_at": time.time(),
            }

        placement = _PLACEMENT.search(line)
        if placement:
            group = placement.groupdict()
            events.append({
                "id": _event_id(line), "type": "placement",
                "player": group["name"], "player_guid": group["guid"],
                "item": group["item"].strip(),
                "position": _position(group["x"], group["z"], group["y"]),
                "raw": line,
            })

        build_action = _BUILD_ACTION.search(line)
        if build_action:
            group = build_action.groupdict()
            events.append({
                "id": _event_id(line), "type": "build",
                "player": group["name"], "player_guid": group["guid"],
                "action": group["action"].lower(), "item": group["item"].strip(),
                "position": _position(group["x"], group["z"], group["y"]),
                "raw": line,
            })

        connection = _CONNECTION.search(line)
        if connection:
            identity = re.search(r"\bid=([^,)\s]+)", line, re.IGNORECASE)
            guid = identity.group(1) if identity else ""
            if guid and guid.casefold() != "unknown":
                status = (
                    "leave"
                    if "disconnected" in connection.group("status").casefold()
                    else "join"
                )
                events.append({
                    "id": _event_id(line),
                    "type": status,
                    "player": connection.group("name"),
                    "player_guid": guid,
                    "position": position,
                    "raw": line,
                })

        hit = _HIT.search(line)
        if hit:
            group = hit.groupdict()
            attacker_raw = (group.get("attacker") or "").strip()
            attacker_match = re.match(
                rf'(?:Player\s+)?"(?P<name>[^"]+)"(?:\s*\(id=(?P<guid>[^,)\s]+).*?pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\))?',
                attacker_raw,
                re.IGNORECASE,
            )
            attacker = attacker_match.groupdict() if attacker_match else {}
            events.append({
                "id": _event_id(line),
                "type": "hit",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "attacker": attacker.get("name") or attacker_raw[:96],
                "attacker_guid": attacker.get("guid") or "",
                "position": _position(group["vx"], group["vz"], group["vy"]),
                "attacker_pos": (
                    _position(attacker["x"], attacker["z"], attacker["y"])
                    if attacker.get("x") is not None else None
                ),
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "ammo": (group.get("ammo") or "").strip(),
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (group.get("ammo") or "").strip()
                ),
                "distance": float(group["distance"]) if group.get("distance") else None,
                "hp": float(group["hp"]),
                "raw": line,
            })
            recent_hits[group["victim_id"]] = {
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "weapon": (group.get("weapon") or "").strip(),
                "ammo": (group.get("ammo") or "").strip(),
                "distance": float(group["distance"]) if group.get("distance") else None,
            }

        kill = _KILL.search(line)
        if kill:
            group = kill.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "kill",
                "killer": group["killer"],
                "killer_guid": group["killer_id"],
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("ammo") or "").strip()
                    or "Unknown"
                ),
                "distance": float(group.get("distance") or recent_hits.get(group["victim_id"], {}).get("distance") or 0),
                "killer_pos": _position(group["kx"], group["kz"], group["ky"]),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                # A hit record may omit weapon or distance. Do not let
                # empty hit metadata overwrite values parsed from the kill line.
                **{
                    key: value
                    for key, value in recent_hits.get(group["victim_id"], {}).items()
                    if value is not None and value != ""
                },
                "raw": line,
            })
            recent_hits.pop(group["victim_id"], None)
            continue

        death = _DEATH.search(line)
        if death:
            group = death.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "pve_death",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "reason": group["reason"].strip(),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                "raw": line,
            })

    return events, positions
,
    re.IGNORECASE,
)
_BUILD_ACTION = re.compile(
    rf'Player\s+"(?P<name>[^"]+)"\s*\(.*?\bid=(?P<guid>{_ID}).*?'
    rf'pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\)\s*'
    rf'(?P<action>built|dismantled|destroyed|raised|lowered)\s+(?P<item>.+?)\s*

def _event_id(line):
    return hashlib.sha256(line.strip().encode("utf-8", errors="replace")).hexdigest()


def _position(x, z, y):
    return {"x": float(x), "z": float(z), "y": float(y)}


def parse_admin_log(raw):
    events = []
    positions = {}
    recent_hits = {}
    for original_line in str(raw or "").splitlines():
        line = original_line.strip()
        if not line:
            continue

        position_match = _POSITION.search(line)
        position = None
        if position_match:
            group = position_match.groupdict()
            position = _position(group["x"], group["z"], group["y"])
            positions[group["guid"]] = {
                "name": group["name"],
                "guid": group["guid"],
                **position,
                "updated_at": time.time(),
            }

        connection = _CONNECTION.search(line)
        if connection:
            identity = re.search(r"\bid=([^,)\s]+)", line, re.IGNORECASE)
            guid = identity.group(1) if identity else ""
            if guid and guid.casefold() != "unknown":
                status = (
                    "leave"
                    if "disconnected" in connection.group("status").casefold()
                    else "join"
                )
                events.append({
                    "id": _event_id(line),
                    "type": status,
                    "player": connection.group("name"),
                    "player_guid": guid,
                    "position": position,
                    "raw": line,
                })

        hit = _HIT.search(line)
        if hit:
            group = hit.groupdict()
            attacker_raw = (group.get("attacker") or "").strip()
            attacker_match = re.match(
                rf'(?:Player\s+)?"(?P<name>[^"]+)"(?:\s*\(id=(?P<guid>[^,)\s]+).*?pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\))?',
                attacker_raw,
                re.IGNORECASE,
            )
            attacker = attacker_match.groupdict() if attacker_match else {}
            events.append({
                "id": _event_id(line),
                "type": "hit",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "attacker": attacker.get("name") or attacker_raw[:96],
                "attacker_guid": attacker.get("guid") or "",
                "position": _position(group["vx"], group["vz"], group["vy"]),
                "attacker_pos": (
                    _position(attacker["x"], attacker["z"], attacker["y"])
                    if attacker.get("x") is not None else None
                ),
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "ammo": (group.get("ammo") or "").strip(),
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (group.get("ammo") or "").strip()
                ),
                "distance": float(group["distance"]) if group.get("distance") else None,
                "hp": float(group["hp"]),
                "raw": line,
            })
            recent_hits[group["victim_id"]] = {
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "weapon": (group.get("weapon") or "").strip(),
                "ammo": (group.get("ammo") or "").strip(),
                "distance": float(group["distance"]) if group.get("distance") else None,
            }

        kill = _KILL.search(line)
        if kill:
            group = kill.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "kill",
                "killer": group["killer"],
                "killer_guid": group["killer_id"],
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("ammo") or "").strip()
                    or "Unknown"
                ),
                "distance": float(group.get("distance") or recent_hits.get(group["victim_id"], {}).get("distance") or 0),
                "killer_pos": _position(group["kx"], group["kz"], group["ky"]),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                # A hit record may omit weapon or distance. Do not let
                # empty hit metadata overwrite values parsed from the kill line.
                **{
                    key: value
                    for key, value in recent_hits.get(group["victim_id"], {}).items()
                    if value is not None and value != ""
                },
                "raw": line,
            })
            recent_hits.pop(group["victim_id"], None)
            continue

        death = _DEATH.search(line)
        if death:
            group = death.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "pve_death",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "reason": group["reason"].strip(),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                "raw": line,
            })

    return events, positions
,
    re.IGNORECASE,
)


def _event_id(line):
    return hashlib.sha256(line.strip().encode("utf-8", errors="replace")).hexdigest()


def _position(x, z, y):
    return {"x": float(x), "z": float(z), "y": float(y)}


def parse_admin_log(raw):
    events = []
    positions = {}
    recent_hits = {}
    for original_line in str(raw or "").splitlines():
        line = original_line.strip()
        if not line:
            continue

        position_match = _POSITION.search(line)
        position = None
        if position_match:
            group = position_match.groupdict()
            position = _position(group["x"], group["z"], group["y"])
            positions[group["guid"]] = {
                "name": group["name"],
                "guid": group["guid"],
                **position,
                "updated_at": time.time(),
            }

        connection = _CONNECTION.search(line)
        if connection:
            identity = re.search(r"\bid=([^,)\s]+)", line, re.IGNORECASE)
            guid = identity.group(1) if identity else ""
            if guid and guid.casefold() != "unknown":
                status = (
                    "leave"
                    if "disconnected" in connection.group("status").casefold()
                    else "join"
                )
                events.append({
                    "id": _event_id(line),
                    "type": status,
                    "player": connection.group("name"),
                    "player_guid": guid,
                    "position": position,
                    "raw": line,
                })

        hit = _HIT.search(line)
        if hit:
            group = hit.groupdict()
            attacker_raw = (group.get("attacker") or "").strip()
            attacker_match = re.match(
                rf'(?:Player\s+)?"(?P<name>[^"]+)"(?:\s*\(id=(?P<guid>[^,)\s]+).*?pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\))?',
                attacker_raw,
                re.IGNORECASE,
            )
            attacker = attacker_match.groupdict() if attacker_match else {}
            events.append({
                "id": _event_id(line),
                "type": "hit",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "attacker": attacker.get("name") or attacker_raw[:96],
                "attacker_guid": attacker.get("guid") or "",
                "position": _position(group["vx"], group["vz"], group["vy"]),
                "attacker_pos": (
                    _position(attacker["x"], attacker["z"], attacker["y"])
                    if attacker.get("x") is not None else None
                ),
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "ammo": (group.get("ammo") or "").strip(),
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (group.get("ammo") or "").strip()
                ),
                "distance": float(group["distance"]) if group.get("distance") else None,
                "hp": float(group["hp"]),
                "raw": line,
            })
            recent_hits[group["victim_id"]] = {
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "weapon": (group.get("weapon") or "").strip(),
                "ammo": (group.get("ammo") or "").strip(),
                "distance": float(group["distance"]) if group.get("distance") else None,
            }

        kill = _KILL.search(line)
        if kill:
            group = kill.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "kill",
                "killer": group["killer"],
                "killer_guid": group["killer_id"],
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "weapon": (
                    (group.get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("weapon") or "").strip()
                    or (recent_hits.get(group["victim_id"], {}).get("ammo") or "").strip()
                    or "Unknown"
                ),
                "distance": float(group.get("distance") or recent_hits.get(group["victim_id"], {}).get("distance") or 0),
                "killer_pos": _position(group["kx"], group["kz"], group["ky"]),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                # A hit record may omit weapon or distance. Do not let
                # empty hit metadata overwrite values parsed from the kill line.
                **{
                    key: value
                    for key, value in recent_hits.get(group["victim_id"], {}).items()
                    if value is not None and value != ""
                },
                "raw": line,
            })
            recent_hits.pop(group["victim_id"], None)
            continue

        death = _DEATH.search(line)
        if death:
            group = death.groupdict()
            events.append({
                "id": _event_id(line),
                "type": "pve_death",
                "victim": group["victim"],
                "victim_guid": group["victim_id"],
                "reason": group["reason"].strip(),
                "victim_pos": _position(group["vx"], group["vz"], group["vy"]),
                "raw": line,
            })

    return events, positions
