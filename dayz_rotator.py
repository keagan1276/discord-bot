"""Safe, deterministic helpers for the optional DayZ JSON event rotator."""
import json
import posixpath
import random
import re


def safe_remote_path(value):
    """Normalize a server path and reject traversal or control characters."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw or any(ord(char) < 32 for char in raw):
        raise ValueError("A valid remote path is required.")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("Remote paths must be relative to the configured server folder.")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Remote path traversal is not allowed.")
    return "/".join(parts)


def validate_json_text(raw, label="JSON file"):
    """Parse JSON and return normalized text without changing its structure."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(value, (dict, list)):
        raise ValueError(f"{label} must contain a JSON object or array.")
    return value


def selected_group_files(group, available_files):
    """Return only explicitly selected, currently available JSON basenames."""
    available = {posixpath.basename(str(name)): str(name) for name in available_files}
    selected = group.get("selected_files", []) if isinstance(group, dict) else []
    if not isinstance(selected, list):
        return []
    result = []
    for name in selected:
        basename = posixpath.basename(str(name).strip())
        if basename == str(name).strip() and basename.lower().endswith(".json") and basename in available:
            result.append(available[basename])
    return list(dict.fromkeys(result))


def choose_rotation_files(group, available_files, state=None, rng=None):
    """Pick the configured number without repeats until a group's cycle is exhausted."""
    state = state if isinstance(state, dict) else {}
    rng = rng or random.SystemRandom()
    selected = selected_group_files(group, available_files)
    if not selected:
        raise ValueError("Select at least one available JSON file for this event group.")
    try:
        count = int(group.get("active_count", 2))
    except (TypeError, ValueError):
        count = 2
    count = max(1, min(count, len(selected)))
    pool_key = str(group.get("id") or group.get("name") or "default")
    remaining = [name for name in state.get("remaining", []) if name in selected]
    if len(set(remaining)) != len(remaining):
        remaining = list(dict.fromkeys(remaining))
    if not remaining:
        remaining = list(selected)
        rng.shuffle(remaining)
    chosen = remaining[:count]
    state["remaining"] = remaining[count:]
    state["last_selected"] = list(chosen)
    state["cycle"] = int(state.get("cycle", 0) or 0) + (1 if not state["remaining"] else 0)
    return chosen, state


def gameplay_with_managed_files(gameplay, managed_paths):
    """Return a copy of cfggameplay with managed custom JSON paths appended."""
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    result = json.loads(json.dumps(gameplay))
    entries = result.setdefault("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    clean = []
    for path in managed_paths:
        path = safe_remote_path(path)
        if not path.lower().endswith(".json"):
            raise ValueError("Only JSON files can be added to objectSpawnersArr.")
        clean.append(path)
    result["objectSpawnersArr"] = list(dict.fromkeys(
        [str(item) for item in entries if str(item) not in clean] + clean
    ))
    return result


def remove_managed_files(gameplay, managed_paths):
    """Remove only exact paths owned by the rotator."""
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    result = json.loads(json.dumps(gameplay))
    entries = result.get("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    managed = {safe_remote_path(path) for path in managed_paths}
    result["objectSpawnersArr"] = [item for item in entries if str(item) not in managed]
    return result
