"""Safe, deterministic helpers for the optional DayZ JSON event rotator."""
import json
import posixpath
import random
import re
import os
import dayz_sources


def normalize_nitrado_status(value):
    """Normalize Nitrado's status variants to a stable internal vocabulary."""
    status = str(value or "").strip().casefold().replace("-", "_")
    aliases = {
        "running": "started",
        "online": "started",
        "offline": "stopped",
        "shutting down": "shutting_down",
        "scheduled restart": "scheduled_restart",
    }
    return aliases.get(status, status)


def nitrado_status_is_online(value):
    """Return whether a Nitrado status means the game server is online."""
    return normalize_nitrado_status(value) == "started"


def nitrado_restart_detected(previous, current):
    """Detect a server return even when polling missed the intermediate downtime."""
    previous = previous if isinstance(previous, dict) else {}
    current = current if isinstance(current, dict) else {}
    previous_status = normalize_nitrado_status(previous.get("status"))
    current_status = normalize_nitrado_status(current.get("status"))
    if not previous_status or current_status != "started":
        return False
    if previous_status != "started":
        return True
    previous_change = str(previous.get("last_status_change") or "").strip()
    current_change = str(current.get("last_status_change") or "").strip()
    # Nitrado can move through downtime between polls. A changed status marker
    # while the server is started is evidence of a restart even if no offline
    # state was sampled.
    return bool(previous_change and current_change and previous_change != current_change)


ROTATION_SETTLE_DELAY_SECONDS = 2 * 60


def nitrado_reset_starting(previous, current):
    """Recognize Nitrado status transitions that announce an imminent restart."""
    previous = previous if isinstance(previous, dict) else {}
    current = current if isinstance(current, dict) else {}
    previous_status = normalize_nitrado_status(previous.get("status"))
    current_status = normalize_nitrado_status(current.get("status"))
    pre_reset_statuses = {
        "stopping", "restarting", "rebooting", "shutting_down",
        "stopped", "scheduled_restart", "installing", "reinstalling",
    }
    return previous_status == "started" and current_status in pre_reset_statuses


def queue_rotation_after_reset(state, reset_at, delay=ROTATION_SETTLE_DELAY_SECONDS):
    """Queue rotation immediately after Nitrado reports the reset has started."""
    state["pending_rotation"] = True
    state["pending_rotation_at"] = float(reset_at) + delay
    state["last_reset_detected_at"] = float(reset_at)
    return state["pending_rotation_at"]


def rotation_due(state, now):
    """Initial activation runs immediately; later rotations wait for the next reset window."""
    state = state if isinstance(state, dict) else {}
    if not state.get("initialized"):
        return True
    if not state.get("pending_rotation"):
        return False
    try:
        due_at = float(state.get("pending_rotation_at", 0) or 0)
    except (TypeError, ValueError):
        due_at = 0
    return bool(due_at and float(now) >= due_at)


def record_rotation_success(state, now):
    """Persist a verified rotation and clear its pending reset schedule."""
    state["initialized"] = True
    state["active"] = True
    state["last_run_at"] = float(now)
    state["pending_rotation"] = False
    state.pop("pending_rotation_at", None)
    state.pop("pending_reset_file", None)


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
    remaining = [name for name in state.get("remaining", []) if name in selected]
    remaining = list(dict.fromkeys(remaining))
    cycle_completed = not remaining
    if cycle_completed:
        remaining = list(selected)
        rng.shuffle(remaining)
    chosen = remaining[:count]
    state["remaining"] = remaining[count:]
    state["last_selected"] = list(chosen)
    state["cycle"] = int(state.get("cycle", 0) or 0) + (1 if cycle_completed else 0)
    return chosen, state


def _spawner_container(gameplay):
    """Return the actual DayZ WorldsData object, with legacy top-level support."""
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    worlds = gameplay.get("WorldsData")
    if isinstance(worlds, dict):
        return worlds
    # Keep compatibility with older tests/config variants, but prefer the
    # documented Xbox cfggameplay.json WorldsData.objectSpawnersArr location.
    return gameplay


def gameplay_with_managed_files(gameplay, managed_paths):
    """Return a copy of cfggameplay with managed custom JSON paths appended."""
    result = json.loads(json.dumps(gameplay))
    container = _spawner_container(result)
    entries = container.setdefault("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    clean = []
    for path in managed_paths:
        path = safe_remote_path(path)
        if not path.lower().endswith(".json"):
            raise ValueError("Only JSON files can be added to objectSpawnersArr.")
        clean.append(path)
    container["objectSpawnersArr"] = list(dict.fromkeys(
        [str(item) for item in entries if str(item) not in clean] + clean
    ))
    return result


def remove_managed_files(gameplay, managed_paths):
    """Remove only exact paths owned by the rotator."""
    result = json.loads(json.dumps(gameplay))
    container = _spawner_container(result)
    entries = container.get("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    managed = {safe_remote_path(path) for path in managed_paths}
    container["objectSpawnersArr"] = [item for item in entries if str(item) not in managed]
    return result

def remove_rotator_entries(gameplay):
    """Remove stale bot-generated rotator JSON references, preserving all other entries."""
    result = json.loads(json.dumps(gameplay))
    container = _spawner_container(result)
    entries = container.get("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")
    kept = []
    for item in entries:
        normalized = str(item).replace("\\", "/")
        basename = normalized.rsplit("/", 1)[-1]
        if basename.casefold().startswith("dpp_rotator_") and basename.casefold().endswith(".json"):
            continue
        kept.append(item)
    container["objectSpawnersArr"] = kept
    return result


def uploaded_library_dir(guild_id):
    """Persistent bot-side storage shared by dashboard uploads and rotations."""
    root = os.getenv("DAYZ_DATA_DIR", "/data/dayz_data")
    if not str(guild_id).isdigit():
        raise ValueError("A valid Discord server ID is required.")
    path = os.path.join(root, "rotator_uploads", str(guild_id))
    os.makedirs(path, exist_ok=True)
    return path


def list_uploaded_json_files(guild_id):
    """List valid JSON files uploaded through the dashboard."""
    folder = uploaded_library_dir(guild_id)
    result = []
    for name in sorted(os.listdir(folder), key=str.casefold):
        if not name.lower().endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
        validate_json_text(raw, name)
        result.append({"name": name, "size": os.path.getsize(path)})
    return result


def save_uploaded_json_file(guild_id, filename, raw):
    """Validate and atomically save a dashboard-uploaded JSON file."""
    name = os.path.basename(str(filename or "").strip())
    if not name or name != str(filename).strip() or not name.lower().endswith(".json"):
        raise ValueError("Upload a .json file with a simple filename.")
    if len(name) > 120 or any(ord(ch) < 32 for ch in name):
        raise ValueError("The JSON filename is too long or contains invalid characters.")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("The uploaded JSON file is empty.")
    if len(raw.encode("utf-8")) > 5 * 1024 * 1024:
        raise ValueError("Each JSON file must be 5 MB or smaller.")
    validate_json_text(raw, name)
    folder = uploaded_library_dir(guild_id)
    target = os.path.join(folder, name)
    temporary = target + ".uploading"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(raw)
    os.replace(temporary, target)
    return {"name": name, "size": os.path.getsize(target)}


def read_uploaded_json_file(guild_id, filename):
    name = os.path.basename(str(filename or "").strip())
    if not name or name != str(filename).strip() or not name.lower().endswith(".json"):
        raise ValueError("Invalid uploaded JSON filename.")
    path = os.path.join(uploaded_library_dir(guild_id), name)
    if not os.path.isfile(path):
        raise ValueError(f"Uploaded JSON file not found: {name}")
    with open(path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    validate_json_text(raw, name)
    return raw


def list_json_files(config, directory):
    """Find JSON files in the selected folder, including Nitrado's noftp path."""
    directory = safe_remote_path(directory)
    instance_root = str(
        config.get("nitrado_file_root", "/games/ni9706689_1/noftp")
    ).strip().rstrip("/")
    config_directory = posixpath.dirname(str(
        config.get("json_rotator", {}).get(
            "config_file", "dayzxb/config/cfggameplay.json"
        )
    ).replace("\\", "/"))

    # Nitrado may expose the same server folder either relative to noftp or
    # through its absolute Web Interface path. Also make the common "custom"
    # shortcut resolve beside cfggameplay.json.
    candidates = [directory]
    if "/" not in directory and config_directory:
        candidates.append(posixpath.join(config_directory, directory))
    # The server's confirmed Nitrado File Browser location. Older saved
    # dashboard settings used the generic "custom" value, so include the
    # actual mission custom folder as a compatibility lookup.
    if directory == "custom":
        candidates.append("dayzxb_missions/dayzOffline.enoch/custom")

    candidates.extend((
        posixpath.join(instance_root, directory),
        posixpath.join(instance_root, config_directory, directory)
        if config_directory else "",
    ))

    # Ask Nitrado for its own file-browser bookmarks. These are the server's
    # authoritative navigation roots and can differ from the FTP/noftp path.
    bookmark_paths = []
    try:
        bookmarks = dayz_sources._api_file_bookmarks(config)
        for bookmark in bookmarks:
            if isinstance(bookmark, str):
                value = bookmark
            elif isinstance(bookmark, dict):
                value = (
                    bookmark.get("path") or bookmark.get("directory")
                    or bookmark.get("dir") or bookmark.get("remote_path")
                )
            else:
                value = None
            value = str(value or "").strip().replace("\\", "/").rstrip("/")
            if value:
                bookmark_paths.append(value)
        print(
            "DayZ Nitrado file-server bookmarks: "
            f"count={len(bookmark_paths)}; paths={bookmark_paths[:20]!r}"
        )
    except Exception as exc:
        print(f"DayZ Nitrado file-server bookmarks unavailable: {exc}")

    # Probe the configured folder and its parents, plus the API's filesystem
    # roots. All operations here are GET/list requests only.
    parent = directory
    while "/" in parent:
        parent = posixpath.dirname(parent)
        if parent:
            candidates.append(parent)
    candidates.extend(("/", ".", instance_root))
    candidates.extend(bookmark_paths)
    for bookmark_path in bookmark_paths:
        candidates.append(posixpath.join(bookmark_path, directory.lstrip("/")))
    candidates = list(dict.fromkeys(
        item.strip("/") if item and not item.startswith("/") else item
        for item in candidates if item
    ))

    files = {}
    errors = []
    for candidate in candidates:
        try:
            entries = dayz_sources._api_list_files(config, candidate)
        except Exception as exc:
            errors.append(f"{candidate}: {exc}")
            continue
        sample = [
            {
                "keys": sorted(entry.keys()) if isinstance(entry, dict) else [],
                "name": str((entry or {}).get("name", ""))[:160] if isinstance(entry, dict) else "",
                "path": str((entry or {}).get("path", ""))[:240] if isinstance(entry, dict) else "",
                "type": str((entry or {}).get("type", ""))[:40] if isinstance(entry, dict) else "",
            }
            for entry in entries[:3]
        ]
        print(
            "DayZ JSON rotator folder probe: "
            f"directory={directory!r}; candidate={candidate!r}; "
            f"entry_count={len(entries)}; sample={sample!r}"
        )
        for entry in entries:
            path = dayz_sources._entry_remote_path(entry, candidate)
            if not path or not path.lower().endswith(".json"):
                continue
            if posixpath.normpath(posixpath.dirname(path)) != posixpath.normpath(candidate):
                continue
            name = posixpath.basename(path)
            if not name.lower().startswith("dpp_rotator_"):
                files[name] = path

        # Some Nitrado servers return an empty normal listing for a folder
        # while the recursive search endpoint still finds its contents.
        try:
            search_entries = dayz_sources._api_search_files(config, candidate, "*.json")
            search_hits = []
            for entry in search_entries:
                path = dayz_sources._entry_remote_path(entry, candidate)
                if not path or not path.lower().endswith(".json"):
                    continue
                if posixpath.normpath(posixpath.dirname(path)) != posixpath.normpath(candidate):
                    continue
                name = posixpath.basename(path)
                if not name.lower().startswith("dpp_rotator_"):
                    files[name] = path
                    search_hits.append(name)
            print(
                "DayZ JSON rotator recursive search: "
                f"candidate={candidate!r}; hit_count={len(search_hits)}; "
                f"sample={search_hits[:10]!r}"
            )
        except Exception as exc:
            print(
                "DayZ JSON rotator recursive search unavailable: "
                f"candidate={candidate!r}; error={str(exc)[:240]}"
            )

    if not files and errors and len(errors) == len(candidates):
        raise RuntimeError(
            "Could not read the custom JSON folder. Checked: "
            + "; ".join(errors[:3])
        )
    return [
        {"name": name, "path": path}
        for name, path in sorted(files.items(), key=lambda item: item[0].casefold())
    ]


def _group_key(group, index):
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(group.get("name") or f"group_{index + 1}")).strip("_")
    return (value or f"group_{index + 1}")[:30].lower() + f"_{index + 1}"


def execute_rotation(config, state, guild_id=None):
    """Rotate each enabled event group independently and persist paused group cursors."""
    import copy
    import time
    import dayz_shop

    settings = config.get("json_rotator", {})
    if not isinstance(settings, dict) or not settings.get("enabled"):
        return {"ok": False, "message": "The JSON rotator is disabled."}

    groups = settings.get("groups", [])
    if not isinstance(groups, list):
        groups = []
    active_groups = [
        (index, group) for index, group in enumerate(groups)
        if isinstance(group, dict) and group.get("enabled")
    ]
    if not active_groups:
        # A deliberately fully-paused setup is a valid state: leave the live
        # config untouched and keep every group's saved cursor exactly as-is.
        return {
            "ok": True,
            "config_file": settings.get("config_file", ""),
            "managed_paths": list((state or {}).get("managed_paths", [])),
            "selected": {},
            "announcements": [],
            "verified": True,
            "paused": True,
            "message": "All event groups are paused; no files or group positions were changed.",
            "active_groups": [],
            "active_file_count": 0,
        }

    config_path, remote_custom_directory = dayz_shop._resolve_remote_delivery_paths(config, settings)
    current_gameplay = dayz_sources._api_download_file(config, config_path)
    gameplay = validate_json_text(current_gameplay, "cfggameplay.json")
    if not isinstance(gameplay, dict):
        raise ValueError("cfggameplay.json must contain a JSON object.")
    worlds = gameplay.get("WorldsData")
    if not isinstance(worlds, dict):
        raise ValueError("cfggameplay.json WorldsData must be an object.")
    if not isinstance(worlds.get("objectSpawnersArr", []), list):
        raise ValueError("WorldsData.objectSpawnersArr must be an array.")
    if not guild_id:
        raise ValueError("The Discord server ID is required to load its uploaded JSON library.")

    # Stage cursor changes separately. A group's position is committed only after
    # every upload and the cfggameplay.json read-back have been verified.
    next_state = copy.deepcopy(state if isinstance(state, dict) else {})
    group_states = next_state.setdefault("group_states", {})
    if not isinstance(group_states, dict):
        group_states = {}
        next_state["group_states"] = group_states

    if settings.get("backup_enabled") and not next_state.get("backup_created"):
        backup_path = config_path + ".pirates-original"
        backup_directory = posixpath.dirname(backup_path)
        backup_name = posixpath.basename(backup_path)
        backup_entries = dayz_sources._api_list_files(config, backup_directory)
        backup_exists = any(
            posixpath.basename(dayz_sources._entry_remote_path(entry, backup_directory)) == backup_name
            for entry in backup_entries
        )
        if not backup_exists:
            dayz_sources._api_write_file(config, backup_path, current_gameplay)
            saved_backup = dayz_sources._api_download_file(config, backup_path)
            validate_json_text(saved_backup, "Original cfggameplay.json backup")
            if saved_backup.strip() != current_gameplay.strip():
                raise RuntimeError("The original cfggameplay.json backup could not be verified.")
        next_state["backup_path"] = backup_path
        next_state["backup_created"] = True

    available_names = {item["name"] for item in list_uploaded_json_files(guild_id)}
    # Remove every stale bot rotator reference, including entries left behind
    # when the saved state was reset. Non-rotator custom JSON paths are untouched.
    gameplay_without_old = remove_rotator_entries(
        remove_managed_files(gameplay, next_state.get("managed_paths", []))
    )
    managed_paths = []
    selected_by_group = {}
    announcements = []
    rng = random.SystemRandom() if settings.get("random_without_repeats") else _OrderedRandom()
    rotation_stamp = format(time.time_ns(), "x")

    for index, group in active_groups:
        group_id = str(group.get("id") or _group_key(group, index))
        group_cursor = group_states.setdefault(group_id, {})
        selected = selected_group_files(group, available_names)
        if not selected:
            raise ValueError(
                f'Event group "{group.get("name") or group_id}" has no available selected JSON files. '
                "Check its file selection in the dashboard."
            )
        chosen, updated_cursor = choose_rotation_files(
            group, selected, group_cursor, rng=rng
        )
        group_states[group_id] = updated_cursor
        group_name = str(group.get("name") or f"Group {index + 1}")
        group_results = []
        for file_index, source_name in enumerate(chosen, start=1):
            raw = read_uploaded_json_file(guild_id, source_name)
            validate_json_text(raw, source_name)
            safe_group_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", group_id).strip("_")[:24] or f"group_{index + 1}"
            output_name = f"dpp_rotator_{safe_group_id}_{rotation_stamp}_{file_index}.json"
            remote_output_path = posixpath.join(remote_custom_directory, output_name)
            mission_path = "custom/" + output_name
            dayz_sources._api_write_file(config, remote_output_path, raw)
            saved_file = dayz_sources._api_download_file(config, remote_output_path)
            validate_json_text(saved_file, output_name)
            if saved_file.strip() != raw.strip():
                raise RuntimeError(f"Nitrado did not retain the rotated file {remote_output_path}.")
            managed_paths.append(mission_path)
            group_results.append({"source": source_name, "active_file": output_name})
        selected_by_group[group_name] = group_results
        announcements.append(f"{group_name}: " + ", ".join(chosen))

    updated = gameplay_with_managed_files(gameplay_without_old, managed_paths)
    gameplay_text = json.dumps(updated, indent=4, ensure_ascii=False) + "\n"
    dayz_sources._api_write_file(config, config_path, gameplay_text)
    saved_gameplay = validate_json_text(
        dayz_sources._api_download_file(config, config_path), "cfggameplay.json"
    )
    saved_worlds = saved_gameplay.get("WorldsData", {}) if isinstance(saved_gameplay, dict) else {}
    saved_spawners = saved_worlds.get("objectSpawnersArr", []) if isinstance(saved_worlds, dict) else []
    expected_spawners = updated.get("WorldsData", {}).get("objectSpawnersArr", [])
    if not isinstance(saved_spawners, list) or saved_spawners != expected_spawners:
        raise RuntimeError(
            f"Nitrado did not retain the rotator entries in cfggameplay.json at {config_path}."
        )
    active_rotator_entries = [
        item for item in saved_spawners
        if str(item).replace("\\", "/").rsplit("/", 1)[-1].startswith("dpp_rotator_")
    ]
    if active_rotator_entries != managed_paths:
        raise RuntimeError("Nitrado cfggameplay.json does not contain exactly the selected active group files.")

    # The new cfggameplay.json is now verified. Remove only the exact
    # dpp_rotator_*.json files previously owned by this rotator from custom/.
    cleanup_failed = []
    for old_path in dict.fromkeys(state.get("managed_paths", [])):
        try:
            old_name = posixpath.basename(str(old_path).replace("\\", "/"))
            if old_name.startswith("dpp_rotator_") and old_name.lower().endswith(".json"):
                dayz_sources._api_delete_file(
                    config, posixpath.join(remote_custom_directory, old_name)
                )
        except Exception as cleanup_error:
            cleanup_failed.append(f"{old_path}: {str(cleanup_error)[:180]}")
    # Also find orphaned files from earlier bot rotations whose names were
    # not present in the saved state (for example after a state reset). Only
    # inspect this exact output directory and only delete our unique prefix.
    active_names = {
        posixpath.basename(str(path).replace("\\", "/"))
        for path in managed_paths
    }
    try:
        entries = dayz_sources._api_list_files(config, remote_custom_directory)
        seen_orphans = set()
        for entry in entries:
            remote_path = dayz_sources._entry_remote_path(entry, remote_custom_directory)
            if not remote_path:
                continue
            if posixpath.normpath(posixpath.dirname(remote_path)) != posixpath.normpath(remote_custom_directory):
                continue
            name = posixpath.basename(remote_path)
            if (
                name.casefold().startswith("dpp_rotator_")
                and name.casefold().endswith(".json")
                and name not in active_names
                and name not in seen_orphans
            ):
                seen_orphans.add(name)
                mission_path = "custom/" + name
                try:
                    dayz_sources._api_delete_file(config, remote_path)
                except Exception as cleanup_error:
                    cleanup_failed.append(
                        f"{mission_path}: {str(cleanup_error)[:180]}"
                    )
    except Exception as scan_error:
        # A failed/incomplete listing must never trigger broad deletion.
        cleanup_failed.append(
            f"orphan scan: {str(scan_error)[:180]}"
        )

    next_state["cleanup_pending_paths"] = list(dict.fromkeys(cleanup_failed))

    next_state["managed_paths"] = managed_paths
    next_state["last_selected"] = selected_by_group
    next_state["last_run_at"] = time.time()
    next_state["group_states"] = group_states
    state.clear()
    state.update(next_state)

    return {
        "ok": True,
        "config_file": config_path,
        "managed_paths": managed_paths,
        "selected": selected_by_group,
        "announcements": announcements if settings.get("announcements_enabled") else [],
        "backup_path": state.get("backup_path"),
        "verified": True,
        "active_groups": [str(group.get("name") or f"Group {index + 1}") for index, group in active_groups],
        "active_file_count": len(managed_paths),
    }




def audit_nitrado_files(config):
    """Read-only audit of DayZ mission JSON/config files on the live Nitrado server."""
    import re
    import xml.etree.ElementTree as ET

    settings = config.get("json_rotator", {}) if isinstance(config, dict) else {}
    if not isinstance(settings, dict):
        settings = {}
    custom_dir = safe_remote_path(
        settings.get("custom_directory", "dayzxb_missions/dayzOffline.enoch/custom")
    )
    discovered = list_json_files(config, custom_dir)
    absolute_custom = next(
        (str(item.get("path")) for item in discovered
         if isinstance(item, dict) and str(item.get("path", "")).startswith("/")),
        "",
    )
    if not absolute_custom:
        raise RuntimeError(
            "Nitrado connection worked, but the configured DayZ custom folder could not be resolved. "
            "Check JSON Rotator > Custom Directory in the dashboard."
        )

    remote_custom_dir = posixpath.dirname(absolute_custom)
    marker = "/dayzxb_missions/"
    if marker not in remote_custom_dir:
        raise RuntimeError("Nitrado returned a custom folder outside the expected DayZ mission directory.")
    server_root = remote_custom_dir.split(marker, 1)[0]
    config_relative = safe_remote_path(
        settings.get("config_file", "dayzxb/config/cfggameplay.json")
    )
    gameplay_path = posixpath.join(server_root, config_relative)

    directories = [server_root, remote_custom_dir, posixpath.dirname(gameplay_path)]
    try:
        bookmarks = dayz_sources._api_file_bookmarks(config)
    except Exception:
        bookmarks = []
    for bookmark in bookmarks:
        if isinstance(bookmark, str):
            path = bookmark
        elif isinstance(bookmark, dict):
            path = bookmark.get("path") or bookmark.get("directory") or bookmark.get("dir")
        else:
            path = ""
        path = str(path or "").strip().replace("\\", "/").rstrip("/")
        if path and (path.startswith(server_root + "/") or path == server_root):
            directories.append(path)
    directories = list(dict.fromkeys(directories))

    found = {}
    scan_errors = []
    for directory in directories:
        for pattern in ("*.json", "*.xml", "*.cfg"):
            try:
                entries = dayz_sources._api_search_files(config, directory, pattern)
            except Exception as exc:
                scan_errors.append(f"{directory} ({pattern}): {str(exc)[:160]}")
                continue
            for entry in entries:
                path = dayz_sources._entry_remote_path(entry, directory)
                if not path:
                    continue
                lower = path.casefold()
                if lower.endswith(".json") or lower.endswith(".xml") or lower.endswith(".cfg"):
                    found[path] = path

    # Explicitly include known config paths even if Nitrado's recursive search omits them.
    found[gameplay_path] = gameplay_path
    server_cfg_candidates = [
        posixpath.join(server_root, "dayzxb", "serverDZ.cfg"),
        posixpath.join(server_root, "serverDZ.cfg"),
    ]
    for path in server_cfg_candidates:
        found.setdefault(path, path)

    results = []
    issues = []
    contents = {}
    for path in sorted(found, key=str.casefold):
        name = posixpath.basename(path)
        try:
            raw = dayz_sources._api_download_file(config, path)
            contents[path] = raw
        except Exception as exc:
            # Missing guessed config paths are warnings; discovered file failures are errors.
            if path in {gameplay_path, *server_cfg_candidates}:
                issues.append({"severity": "warning", "file": name, "detail": f"Could not read this expected config path: {str(exc)[:180]}"})
            else:
                issues.append({"severity": "error", "file": name, "detail": f"Could not download file: {str(exc)[:180]}"})
            continue

        if name.casefold().endswith(".json"):
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, (dict, list)):
                    issues.append({"severity": "warning", "file": name, "detail": "Valid JSON, but the top-level value is not an object or array."})
                results.append({"file": name, "path": path, "status": "passed", "kind": "JSON"})
            except json.JSONDecodeError as exc:
                issues.append({"severity": "error", "file": name, "detail": f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"})
                results.append({"file": name, "path": path, "status": "failed", "kind": "JSON"})
        elif name.casefold().endswith(".xml"):
            try:
                ET.fromstring(raw)
                results.append({"file": name, "path": path, "status": "passed", "kind": "XML"})
            except ET.ParseError as exc:
                issues.append({"severity": "error", "file": name, "detail": f"Invalid XML: {str(exc)[:180]}"})
                results.append({"file": name, "path": path, "status": "failed", "kind": "XML"})
        elif name.casefold().endswith(".cfg"):
            results.append({"file": name, "path": path, "status": "read", "kind": "CFG"})

    gameplay_raw = contents.get(gameplay_path)
    if gameplay_raw is not None:
        try:
            gameplay = json.loads(gameplay_raw)
            if not isinstance(gameplay, dict):
                raise ValueError("Top-level JSON value must be an object.")
            worlds = gameplay.get("WorldsData")
            if not isinstance(worlds, dict):
                issues.append({"severity": "error", "file": posixpath.basename(gameplay_path), "detail": "Missing or invalid WorldsData object."})
            else:
                spawners = worlds.get("objectSpawnersArr", [])
                if not isinstance(spawners, list):
                    issues.append({"severity": "error", "file": posixpath.basename(gameplay_path), "detail": "WorldsData.objectSpawnersArr must be an array."})
                else:
                    known_names = {
                        posixpath.basename(path).casefold()
                        for path in contents
                    }
                    for reference in spawners:
                        ref = str(reference).replace("\\", "/")
                        if not ref.lower().endswith(".json"):
                            issues.append({"severity": "warning", "file": posixpath.basename(gameplay_path), "detail": f"Spawner reference is not a JSON file: {ref[:120]}"})
                        elif posixpath.basename(ref).casefold() not in known_names:
                            issues.append({"severity": "warning", "file": posixpath.basename(gameplay_path), "detail": f"Spawner file was not found in the scanned folders: {ref[:140]}"})
        except Exception as exc:
            issues.append({"severity": "error", "file": posixpath.basename(gameplay_path), "detail": f"Gameplay config validation failed: {str(exc)[:180]}"})

    server_cfg = next((raw for path, raw in contents.items()
                       if posixpath.basename(path).casefold() == "serverdz.cfg"), None)
    base_damage = "not found"
    if server_cfg is not None:
        matches = re.findall(r"(?im)^\s*disableBaseDamage\s*=\s*([01])\s*;", server_cfg)
        if matches:
            base_damage = "disabled" if matches[-1] == "1" else "enabled"
            if len(matches) > 1:
                issues.append({"severity": "warning", "file": "serverDZ.cfg", "detail": "disableBaseDamage is set more than once; the last matching value was reported."})
        else:
            issues.append({"severity": "warning", "file": "serverDZ.cfg", "detail": "disableBaseDamage was not found in the scanned serverDZ.cfg."})
    else:
        issues.append({"severity": "warning", "file": "serverDZ.cfg", "detail": "serverDZ.cfg was not found in the scanned Nitrado folders."})

    return {
        "scanned_count": len(results),
        "passed_count": sum(1 for item in results if item["status"] == "passed"),
        "failed_count": sum(1 for item in results if item["status"] == "failed"),
        "issues": issues[:40],
        "files": results[:80],
        "scan_warnings": scan_errors[:8],
        "base_damage": base_damage,
        "gameplay_path": gameplay_path,
        "read_only": True,
    }


class _OrderedRandom:
    """Random-compatible helper that keeps the initial pool in its saved order."""
    @staticmethod
    def shuffle(values):
        return None



def delete_group_files(config, state, group_id):
    """Immediately detach and delete only the active Nitrado JSON files for one event group."""
    import copy
    import dayz_shop

    group_id = str(group_id or "").strip()
    if not group_id:
        raise ValueError("An event group ID is required.")
    safe_group_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", group_id).strip("_")[:24] or "group"
    prefix = f"dpp_rotator_{safe_group_id}_"
    settings = config.get("json_rotator", {})
    config_path, remote_custom_directory = dayz_shop._resolve_remote_delivery_paths(config, settings)

    gameplay_raw = dayz_sources._api_download_file(config, config_path)
    gameplay = validate_json_text(gameplay_raw, "cfggameplay.json")
    container = _spawner_container(gameplay)
    entries = container.get("objectSpawnersArr", [])
    if not isinstance(entries, list):
        raise ValueError("cfggameplay.json objectSpawnersArr must be an array.")

    # Only remove paths whose generated filename carries this group's unique ID.
    referenced = [
        str(item) for item in entries
        if posixpath.basename(str(item).replace("\\", "/")).startswith(prefix)
        and posixpath.basename(str(item).replace("\\", "/")).lower().endswith(".json")
    ]
    next_gameplay = copy.deepcopy(gameplay)
    next_container = _spawner_container(next_gameplay)
    next_container["objectSpawnersArr"] = [
        item for item in entries if str(item) not in set(referenced)
    ]
    if referenced:
        updated_text = json.dumps(next_gameplay, indent=4, ensure_ascii=False) + "\n"
        dayz_sources._api_write_file(config, config_path, updated_text)
        verified = validate_json_text(
            dayz_sources._api_download_file(config, config_path), "cfggameplay.json"
        )
        verified_entries = _spawner_container(verified).get("objectSpawnersArr", [])
        if any(str(item) in set(referenced) for item in verified_entries):
            raise RuntimeError("Nitrado did not remove the deleted event's spawn references.")

    paths = set(referenced)
    for path in (state or {}).get("managed_paths", []):
        normalized = str(path).replace("\\", "/")
        name = posixpath.basename(normalized)
        if name.startswith(prefix) and name.lower().endswith(".json"):
            paths.add(normalized)

    # Discover orphaned files from an earlier state save, but only in the rotator's
    # configured custom folder and only with this group's unique filename prefix.
    listing = dayz_sources._api_list_files(config, remote_custom_directory)
    for entry in listing:
        remote_path = dayz_sources._entry_remote_path(entry, remote_custom_directory)
        if not remote_path:
            continue
        if posixpath.normpath(posixpath.dirname(remote_path)) != posixpath.normpath(remote_custom_directory):
            continue
        name = posixpath.basename(remote_path)
        if name.startswith(prefix) and name.lower().endswith(".json"):
            paths.add("custom/" + name)

    remaining_cleanup = []
    for path in sorted(paths):
        name = posixpath.basename(path.replace("\\", "/"))
        if not name.startswith(prefix) or not name.lower().endswith(".json"):
            continue
        try:
            dayz_sources._api_delete_file(config, posixpath.join(remote_custom_directory, name))
        except Exception as exc:
            remaining_cleanup.append(f"custom/{name}: {str(exc)[:180]}")

    state["managed_paths"] = [
        path for path in (state or {}).get("managed_paths", [])
        if not posixpath.basename(str(path).replace("\\", "/")).startswith(prefix)
    ]
    state["cleanup_pending_paths"] = list(dict.fromkeys(
        list(state.get("cleanup_pending_paths", [])) + remaining_cleanup
    ))
    state.get("group_states", {}).pop(group_id, None)
    state["pending_rotation"] = False
    state.pop("pending_rotation_at", None)
    return {
        "ok": True,
        "group_id": group_id,
        "removed_references": len(referenced),
        "deleted_files": len(paths) - len(remaining_cleanup),
        "cleanup_pending": remaining_cleanup,
    }


def cleanup_pending_files(config, state):
    """Retry deletion of old rotator files that Nitrado could not remove earlier."""
    pending = list((state or {}).get("cleanup_pending_paths", []))
    if not pending:
        return []
    import dayz_shop
    settings = config.get("json_rotator", {})
    _config_path, remote_custom_directory = dayz_shop._resolve_remote_delivery_paths(config, settings)
    remaining = []
    for old_path in pending:
        old_name = posixpath.basename(str(old_path).replace("\\\\", "/"))
        if not old_name.startswith("dpp_rotator_") or not old_name.lower().endswith(".json"):
            continue
        try:
            dayz_sources._api_delete_file(config, posixpath.join(remote_custom_directory, old_name))
        except Exception as exc:
            remaining.append(f"{old_path}: {str(exc)[:180]}")
    state["cleanup_pending_paths"] = remaining
    return remaining


def restore_original(config, state):
    """Restore the exact original cfggameplay.json backup when configured."""
    backup_path = str(state.get("backup_path") or "").strip()
    config_path = safe_remote_path(config.get("json_rotator", {}).get(
        "config_file", "dayzxb/config/cfggameplay.json"
    ))
    if not backup_path:
        raise ValueError("No original cfggameplay.json backup is recorded.")
    original = dayz_sources._api_download_file(config, backup_path)
    validate_json_text(original, "Original cfggameplay.json backup")
    dayz_sources._api_write_file(config, config_path, original)
    restored = dayz_sources._api_download_file(config, config_path)
    validate_json_text(restored, "Restored cfggameplay.json")
    if restored.strip() != original.strip():
        raise RuntimeError(f"Nitrado did not verify the restored cfggameplay.json at {config_path}.")
    state["managed_paths"] = []
    state["restored_at"] = __import__("time").time()
    return {"ok": True, "config_file": config_path, "backup_path": backup_path}