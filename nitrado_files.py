"""Safe upload helpers for the Nitrado gameserver File Server API."""
import json
import posixpath
import urllib.error
import urllib.parse
import urllib.request


def remote_directory(config, folder):
    """Resolve a user-entered folder beneath the configured Nitrado noftp root."""
    folder = str(folder or "").strip().replace("\\", "/")
    if not folder or folder.startswith("/") or "\x00" in folder:
        raise ValueError("Enter a folder path relative to the Nitrado server files.")
    parts = folder.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Folder paths cannot contain empty, '.' or '..' sections.")
    root = str(config.get("nitrado_file_root", "/games/ni9706689_1/noftp")).strip().rstrip("/")
    if not root.startswith("/") or ".." in root.split("/"):
        raise RuntimeError("The configured Nitrado file root is invalid.")
    return posixpath.normpath(posixpath.join(root, *parts))


def safe_filename(filename):
    filename = str(filename or "").strip()
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or len(filename) > 180
    ):
        raise ValueError("Use a valid filename without folder paths (maximum 180 characters).")
    return filename


def _api_json(config, service_id, endpoint, method="GET", params=None):
    token = str(config.get("nitrado_api_token", "")).strip()
    if not token:
        raise RuntimeError("Nitrado API token is not configured in the DayZ dashboard.")
    if not str(service_id).isdigit():
        raise RuntimeError("Nitrado service ID is missing or invalid in the DayZ dashboard.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    url = f"{base}/services/{service_id}/gameservers/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "PiratesBot-DayZ/1.0",
    }
    data = None
    if method.upper() == "GET" and params:
        url += "?" + urllib.parse.urlencode(params)
    elif params:
        data = urllib.parse.urlencode(params).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        raise RuntimeError(f"Nitrado File Server API returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not reach the Nitrado File Server API: {exc}") from exc
    if not isinstance(payload, dict) or str(payload.get("status", "success")).casefold() not in {"success", "ok"}:
        message = payload.get("message", "Nitrado returned an unexpected response.") if isinstance(payload, dict) else "Nitrado returned an unexpected response."
        raise RuntimeError(str(message)[:240])
    data_payload = payload.get("data", payload)
    return data_payload if isinstance(data_payload, dict) else {}


def target_exists(config, service_id, folder, filename):
    """Confirm the target folder exists and report whether the file already exists."""
    directory = remote_directory(config, folder)
    filename = safe_filename(filename)
    listing = _api_json(config, service_id, "file_server/list", params={"dir": directory})
    entries = listing.get("entries")
    if not isinstance(entries, list):
        raise RuntimeError("Nitrado did not return a valid folder listing.")
    exists = any(
        isinstance(entry, dict)
        and str(entry.get("name") or posixpath.basename(str(entry.get("path") or ""))).casefold() == filename.casefold()
        and str(entry.get("type", "file")).casefold() != "dir"
        for entry in entries
    )
    return directory, exists




def list_directories(config, service_id, relative_folder=""):
    """List nested destination folders beneath the configured Nitrado file root."""
    relative_folder = str(relative_folder or "").strip().replace("\\", "/").strip("/")
    if relative_folder:
        root_directory = remote_directory(config, relative_folder)
        root_label = relative_folder
    else:
        root_directory = str(config.get("nitrado_file_root", "/games/ni9706689_1/noftp")).strip().rstrip("/")
        if not root_directory.startswith("/") or ".." in root_directory.split("/"):
            raise RuntimeError("The configured Nitrado file root is invalid.")
        root_label = ""

    found = []

    def walk(directory, relative, depth):
        listing = _api_json(config, service_id, "file_server/list", params={"dir": directory})
        entries = listing.get("entries")
        if not isinstance(entries, list):
            raise RuntimeError("Nitrado did not return a valid folder listing.")
        children = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type", "")).casefold() not in {"dir", "directory", "folder"}:
                continue
            name = str(entry.get("name") or posixpath.basename(str(entry.get("path") or ""))).strip()
            if name and name not in {".", ".."} and "/" not in name and "\\" not in name:
                children.append(name)
        for name in sorted(set(children), key=str.casefold):
            child_relative = f"{relative}/{name}" if relative else name
            found.append(child_relative)
            if depth < 4:
                walk(posixpath.join(directory, name), child_relative, depth + 1)

    walk(root_directory, root_label, 1)
    return sorted(set(found), key=lambda value: (value.count("/"), value.casefold()))


def ensure_directory(config, service_id, folder):
    """Create missing path components beneath the configured Nitrado file root."""
    folder = str(folder or "").strip().replace("\\", "/")
    if not folder or folder.startswith("/") or "\x00" in folder:
        raise ValueError("Enter a folder path relative to the Nitrado server files.")
    parts = folder.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Folder paths cannot contain empty, '.' or '..' sections.")

    root = str(config.get("nitrado_file_root", "/games/ni9706689_1/noftp")).strip().rstrip("/")
    if not root.startswith("/") or ".." in root.split("/"):
        raise RuntimeError("The configured Nitrado file root is invalid.")

    current = root
    for part in parts:
        listing = _api_json(config, service_id, "file_server/list", params={"dir": current})
        entries = listing.get("entries")
        if not isinstance(entries, list):
            raise RuntimeError("Nitrado did not return a valid parent-folder listing.")
        exists = any(
            isinstance(entry, dict)
            and str(entry.get("type", "")).casefold() in {"dir", "directory", "folder"}
            and (
                str(entry.get("name") or "").casefold() == part.casefold()
                or posixpath.basename(str(entry.get("path") or "")).casefold() == part.casefold()
            )
            for entry in entries
        )
        if not exists:
            _api_json(
                config,
                service_id,
                "file_server/mkdir",
                method="POST",
                params={"path": current, "name": part},
            )
        current = posixpath.join(current, part)

    return current

def upload_file(config, service_id, folder, filename, content):
    """Upload raw bytes using Nitrado's short-lived upload token.

    Keep failures separated by stage so permission errors identify whether
    Nitrado rejected folder access, token creation, or the actual byte upload.
    """
    try:
        directory = ensure_directory(config, service_id, folder)
    except Exception as exc:
        raise RuntimeError(f"Nitrado folder access/check failed: {exc}") from exc

    filename = safe_filename(filename)
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ValueError("The attached file is empty or could not be read.")

    try:
        token_data = _api_json(
            config,
            service_id,
            "file_server/upload",
            method="POST",
            params={"path": directory, "file": filename},
        )
    except Exception as exc:
        raise RuntimeError(
            f"Nitrado rejected the upload-token request (File Server upload permission): {exc}"
        ) from exc

    upload_token = token_data.get("token") or {}
    upload_url = upload_token.get("url")
    upload_secret = upload_token.get("token")
    if not upload_url or not upload_secret:
        raise RuntimeError("Nitrado did not return a valid file upload token.")

    request = urllib.request.Request(
        str(upload_url),
        data=bytes(content),
        headers={
            "Content-Type": "application/binary",
            "token": str(upload_secret),
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(
                    f"Nitrado issued an upload token, but the file transfer returned HTTP {response.status}."
                )
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Nitrado issued an upload token, but the file transfer returned HTTP {exc.code}."
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"Nitrado issued an upload token, but the file transfer failed: {exc}"
        ) from exc
    return posixpath.join(directory, filename)
