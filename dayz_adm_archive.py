"""Persistent archive of completed DayZ ADM sessions."""
import datetime
import json
import os
import re
import tempfile

_TIMESTAMP_RE = re.compile(
    r"(20\\d{2})[.\\-/](\\d{2})[.\\-/](\\d{2})[ T](\\d{2}):(\\d{2}):(\\d{2})"
)


def _parse_timestamp(value):
    if not value:
        return None
    match = _TIMESTAMP_RE.search(str(value))
    if not match:
        return None
    try:
        return datetime.datetime(*map(int, match.groups()), tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def _start_from_filename(filename):
    match = re.search(r"(20\\d{2})-(\\d{2})-(\\d{2})_(\\d{2})-(\\d{2})-(\\d{2})", filename)
    if not match:
        return None
    try:
        return datetime.datetime(*map(int, match.groups()), tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def _safe_profile(profile_id):
    value = re.sub(r"[^A-Za-z0-9_-]", "_", str(profile_id or "legacy-default"))[:80]
    return value or "legacy-default"


def archive_completed_logs(root_dir, guild_id, profile_id, logs, active_filename):
    """Save finished sessions only; an already archived filename is never overwritten."""
    folder = os.path.join(root_dir, "adm_archive", str(guild_id), _safe_profile(profile_id))
    os.makedirs(folder, exist_ok=True)
    archived = []
    for filename, raw in logs:
        if filename == active_filename or not str(filename).casefold().endswith(".adm"):
            continue
        safe_name = os.path.basename(str(filename))
        if safe_name != str(filename) or safe_name in {"", ".", ".."}:
            continue
        target = os.path.join(folder, safe_name)
        if os.path.exists(target):
            continue
        start = _start_from_filename(safe_name)
        stamps = [_parse_timestamp(line) for line in str(raw).splitlines()]
        stamps = [stamp for stamp in stamps if stamp]
        finish = stamps[-1] if stamps else None
        # The filename timestamp is the server session start marker. If the
        # log includes a later timestamp, that is the recorded finish time.
        if start is None:
            start = stamps[0] if stamps else None
        metadata = {
            "filename": safe_name,
            "date": (start or finish).date().isoformat() if (start or finish) else None,
            "started_at": start.isoformat() if start else None,
            "finished_at": finish.isoformat() if finish else None,
            "size_bytes": len(str(raw).encode("utf-8")),
        }
        fd, temp_path = tempfile.mkstemp(prefix=".adm-", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="") as handle:
                handle.write(str(raw))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
            meta_path = target + ".json"
            with open(meta_path, "w", encoding="utf-8") as handle:
                json.dump(metadata, handle, indent=2)
            archived.append(metadata)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
    return archived


def list_archived_logs(root_dir, guild_id, profile_id):
    folder = os.path.join(root_dir, "adm_archive", str(guild_id), _safe_profile(profile_id))
    if not os.path.isdir(folder):
        return []
    result = []
    for filename in os.listdir(folder):
        if not filename.casefold().endswith(".adm"):
            continue
        path = os.path.join(folder, filename)
        metadata = {}
        try:
            with open(path + ".json", "r", encoding="utf-8") as handle:
                metadata = json.load(handle)
        except (OSError, ValueError):
            pass
        if not metadata:
            start = _start_from_filename(filename)
            metadata = {
                "filename": filename,
                "date": start.date().isoformat() if start else None,
                "started_at": start.isoformat() if start else None,
                "finished_at": None,
                "size_bytes": os.path.getsize(path),
            }
        result.append(metadata)
    return sorted(result, key=lambda item: (item.get("started_at") or "", item.get("filename") or ""), reverse=True)


def archived_file_path(root_dir, guild_id, profile_id, filename):
    filename = os.path.basename(str(filename or ""))
    if not filename or filename != str(filename) or not filename.casefold().endswith(".adm"):
        return None
    folder = os.path.join(root_dir, "adm_archive", str(guild_id), _safe_profile(profile_id))
    path = os.path.join(folder, filename)
    return path if os.path.isfile(path) else None
