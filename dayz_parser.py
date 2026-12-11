"""Parse DayZ admin-log records into normalized feed events.

This module deliberately has no Discord, Nitrado, or application dependencies so
its supported log formats can be regression-tested independently.
"""
import hashlib
import re
import time

_NUMBER = r"-?\d+(?:\.\d+)?"
_ID = r"[^,)\s]+"

# Nitrado/DayZ builds have emitted both "killed by Player \"name\"" and
# "killed by \"name\"" variants. Keep the optional Player token.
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
    rf')?_POSITION = re.compile(
    rf'Player\s+"(?P<name>[^"]+)"\s*\(id=(?P<guid>{_ID})[,\s]+'
    rf'pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>',
    re.IGNORECASE,
)
_CONNECTION = re.compile(
    r'Player\s+"(?P<name>[^"]+)".*?\b(?P<status>is connected|has been disconnected)\b',
    re.IGNORECASE,
)


def _event_id(line):
    return hashlib.sha256(line.strip().encode("utf-8", errors="replace")).hexdigest()


def parse_admin_log(raw):
    events = []
    positions = {}
    for original_line in str(raw or "").splitlines():
        line = original_line.strip()
        if not line:
            continue

        position_match = _POSITION.search(line)
        position = None
        if position_match:
            group = position_match.groupdict()
            position = {
                "x": float(group["x"]),
                "z": float(group["z"]),
                "y": float(group["y"]),
            }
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
                rf'Player\s+"(?P<name>[^"]+)"(?:\s*\(id=(?P<guid>[^,)\s]+).*?pos=<(?P<x>{_NUMBER}),\s*(?P<z>{_NUMBER}),\s*(?P<y>{_NUMBER})>\))?',
                attacker_raw, re.IGNORECASE,
            )
            attacker = attacker_match.groupdict() if attacker_match else {}
            events.append({
                "id": _event_id(line), "type": "hit",
                "victim": group["victim"], "victim_guid": group["victim_id"],
                "attacker": attacker.get("name") or attacker_raw[:96],
                "attacker_guid": attacker.get("guid") or "",
                "position": {"x": float(group["vx"]), "z": float(group["vz"]), "y": float(group["vy"])},
                "attacker_pos": ({"x": float(attacker["x"]), "z": float(attacker["z"]), "y": float(attacker["y"])} if attacker.get("x") is not None else None),
                "hitzone": (group.get("hitzone") or "Unknown").strip(),
                "damage": float(group["damage"]) if group.get("damage") else None,
                "ammo": (group.get("ammo") or "").strip(),
                "weapon": (group.get("weapon") or "").strip(),
                "distance": float(group["distance"]) if group.get("distance") else None,
                "hp": float(group["hp"]), "raw": line,
            })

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
                "weapon": (group.get("weapon") or "Unknown").strip(),
                "distance": float(group.get("distance") or 0),
                "killer_pos": {
                    "x": float(group["kx"]),
                    "z": float(group["kz"]),
                    "y": float(group["ky"]),
                },
                "victim_pos": {
                    "x": float(group["vx"]),
                    "z": float(group["vz"]),
                    "y": float(group["vy"]),
                },
                "raw": line,
            })
            continue

        death = _DEATH.search(line)
        if death:
            group = death.groupdict()
            events.append({
                    "id": _event_id(line),
                    "type": "pve_death",
                    "victim": group["victim"],
                    "victim_guid": group["victim_id"],
                    "reason": group["reason"],
                    "victim_pos": {
                        "x": float(group["vx"]),
                        "z": float(group["vz"]),
                        "y": float(group["vy"]),
                    },
                    "raw": line,
                })

    return events, positions
,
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


def _event_id(line):
    return hashlib.sha256(line.strip().encode("utf-8", errors="replace")).hexdigest()


def parse_admin_log(raw):
    events = []
    positions = {}
    for original_line in str(raw or "").splitlines():
        line = original_line.strip()
        if not line:
            continue

        position_match = _POSITION.search(line)
        position = None
        if position_match:
            group = position_match.groupdict()
            position = {
                "x": float(group["x"]),
                "z": float(group["z"]),
                "y": float(group["y"]),
            }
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
                "weapon": (group.get("weapon") or "Unknown").strip(),
                "distance": float(group.get("distance") or 0),
                "killer_pos": {
                    "x": float(group["kx"]),
                    "z": float(group["kz"]),
                    "y": float(group["ky"]),
                },
                "victim_pos": {
                    "x": float(group["vx"]),
                    "z": float(group["vz"]),
                    "y": float(group["vy"]),
                },
                "raw": line,
            })
            continue

        death = _DEATH.search(line)
        if death:
            group = death.groupdict()
            # Infected deaths are PvE activity and are intentionally not fed.
            if "infected" not in group["reason"].casefold():
                events.append({
                    "id": _event_id(line),
                    "type": "death",
                    "victim": group["victim"],
                    "victim_guid": group["victim_id"],
                    "reason": group["reason"],
                    "victim_pos": {
                        "x": float(group["vx"]),
                        "z": float(group["vz"]),
                        "y": float(group["vy"]),
                    },
                    "raw": line,
                })

    return events, positions
