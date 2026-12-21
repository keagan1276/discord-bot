"""Nitrado DayZ admin-log readers.

The File Server API is primary. FTPS is retained as a fallback.
"""
import ftplib
import io
import json
import posixpath
import urllib.error
import urllib.parse
import urllib.request


def _api_json(config, path):
    token = str(config.get("nitrado_api_token", "")).strip()
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not token:
        raise RuntimeError("Nitrado API token is not configured.")
    if not service_id.isdigit():
        raise RuntimeError("Nitrado service ID is not configured.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    request = urllib.request.Request(
        f"{base}/services/{service_id}/gameservers/{path.lstrip('/')}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Nitrado API HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Nitrado API connection failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Nitrado API returned an unexpected response.")
    if str(payload.get("status", "success")).casefold() not in {"success", "ok"}:
        raise RuntimeError(str(payload.get("message") or "Nitrado API request failed."))
    data = payload.get("data", payload)
    return data if isinstance(data, dict) else {}


def _entry_remote_path(entry, directory):
    if not isinstance(entry, dict):
        return ""
    value = (
        entry.get("path")
        or entry.get("file")
        or entry.get("filename")
        or entry.get("name")
    )
    if not value or not isinstance(value, str):
        return ""
    value = value.strip()
    if not value:
        return ""
    if value.startswith("/"):
        return posixpath.normpath(value)
    if "/" in value:
        return posixpath.normpath("/" + value).lstrip("/")
    return posixpath.normpath(posixpath.join(directory, value))


def _api_download_file(config, remote_path):
    encoded = urllib.parse.urlencode({"file": remote_path})
    response = _api_json(config, f"file_server/download?{encoded}")
    token_data = response.get("token") or {}
    download_url = token_data.get("url")
    download_token = token_data.get("token")
    if not download_url or not download_token:
        raise RuntimeError("Nitrado API did not return a valid file download token.")
    separator = "&" if "?" in download_url else "?"
    url = f"{download_url}{separator}{urllib.parse.urlencode({'token': download_token})}"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/octet-stream", "User-Agent": "PiratesBot-DayZ/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=35) as downloaded:
            return downloaded.read().decode("utf-8", errors="replace")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Nitrado API file download failed: {exc}") from exc


def _modified_sort_value(entry):
    """Parse Nitrado's modified_at/mtime metadata into a UTC timestamp."""
    import datetime
    if not isinstance(entry, dict):
        return None
    for key in ("modified_at", "modified", "last_modified", "mtime", "timestamp"):
        value = entry.get(key)
        if value in (None, ""):
            continue
        try:
            if isinstance(value, (int, float)):
                return float(value)
            value = str(value).strip()
            try:
                return float(value)
            except ValueError:
                parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.timezone.utc)
                return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _filename_timestamp(filename):
    """Fallback to the timestamp embedded in a DayZ session filename."""
    import datetime
    import re
    match = re.search(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})", filename)
    if not match:
        return None
    try:
        return datetime.datetime.strptime(match.group(1), "%Y-%m-%d_%H-%M-%S").replace(
            tzinfo=datetime.timezone.utc
        ).timestamp()
    except ValueError:
        return None


def _latest_adm_path(entries, directory):
    candidates = []
    for entry in entries:
        path = _entry_remote_path(entry, directory)
        if not path or not posixpath.basename(path).casefold().endswith(".adm"):
            continue
        modified = _modified_sort_value(entry)
        fallback = _filename_timestamp(posixpath.basename(path))
        candidates.append((fallback if fallback is not None else (modified if modified is not None else float("-inf")), path))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], posixpath.basename(item[1]).casefold()))[1]


def fetch_logs_api(config):
    """Download only the newest discoverable .ADM session file via Nitrado."""
    configured = str(config.get("admin_log_path", "")).strip().rstrip("/")
    if not configured:
        raise RuntimeError("Admin log path is not configured.")

    instance_root = str(
        config.get("nitrado_file_root", "/games/ni9706689_1/noftp")
    ).strip().rstrip("/")
    configured_is_file = configured.lower().endswith(".adm")
    relative_directory = (
        posixpath.dirname(configured) if configured_is_file else configured
    ) or "."
    directories = list(dict.fromkeys((
        relative_directory,
        posixpath.join(instance_root, relative_directory.lstrip("/")),
    )))

    # Collect both normal listings and recursive searches. Some Nitrado
    # instances return incomplete directory listings but do return search hits.
    paths_by_name = {}
    modified_by_name = {}
    errors = []
    for directory in directories:
        try:
            query = urllib.parse.urlencode({"dir": directory})
            listing = _api_json(config, f"file_server/list?{query}")
            entries = listing.get("entries")
            if not isinstance(entries, list):
                raise RuntimeError("Nitrado API file listing did not contain an entries list.")
            discovered = list(entries)
            for pattern in ("*.ADM", "*.adm"):
                search_query = urllib.parse.urlencode({
                    "dir": directory,
                    "search": pattern,
                })
                try:
                    search_result = _api_json(
                        config, f"file_server/list?{search_query}"
                    )
                    search_entries = search_result.get("entries")
                    if isinstance(search_entries, list):
                        discovered.extend(search_entries)
                except Exception as exc:
                    errors.append(f"{directory} search {pattern}: {exc}")

            for entry in discovered:
                remote_path = _entry_remote_path(entry, directory)
                filename = posixpath.basename(remote_path)
                if not filename.casefold().endswith(".adm"):
                    continue
                # Prefer the Web Interface's absolute /games/... path when
                # both path forms expose the same filename.
                existing = paths_by_name.get(filename.casefold())
                if existing is None or remote_path.startswith(instance_root + "/"):
                    paths_by_name[filename.casefold()] = remote_path
                    modified_by_name[filename.casefold()] = _modified_sort_value(entry)
        except Exception as exc:
            errors.append(f"{directory}: {exc}")

    if not paths_by_name:
        detail = "; ".join(errors) if errors else "no .ADM entries returned"
        raise RuntimeError(
            "Nitrado API found no .ADM files in the configured or Web Interface "
            f"directory ({detail})."
        )

    logs = []
    ordered_paths = sorted(
        paths_by_name.values(),
        key=lambda path: (
            _filename_timestamp(posixpath.basename(path)) or modified_by_name.get(posixpath.basename(path).casefold()) or float("-inf"),
            posixpath.basename(path).casefold(),
        ),
    )
    # The newest ADM file may be almost empty immediately after a restart.
    # Read a short recent window so the previous session can supply the last
    # known player positions and disconnect records.
    recent_paths = ordered_paths[-10:]
    for remote_path in recent_paths:
        raw = _api_download_file(config, remote_path)
        filename = posixpath.basename(remote_path)
        logs.append((filename, raw))
        print(
            "DayZ admin log source: Nitrado File Server API; "
            f"file={filename}; downloaded_bytes={len(raw.encode('utf-8'))}"
        )
    print(f"DayZ Nitrado File Server API downloaded {len(logs)} recent .ADM file(s).")
    return logs

def fetch_logs_ftps(config):
    """Download up to ten recent .ADM session files over FTPS."""
    host = str(config.get("ftp_host", "")).strip()
    username = str(config.get("ftp_username", "")).strip()
    password = str(config.get("ftp_password", ""))
    configured_path = str(config.get("admin_log_path", "")).strip()
    if not all((host, username, password, configured_path)):
        raise RuntimeError("FTPS backup credentials or admin log path are not configured.")

    clean_path = configured_path.rstrip("/")
    directory = (
        posixpath.dirname(clean_path) or "."
        if clean_path.lower().endswith(".adm")
        else clean_path
    )
    wanted = posixpath.basename(clean_path).casefold() if clean_path.lower().endswith(".adm") else None
    ftp = ftplib.FTP_TLS(timeout=25)
    try:
        ftp.connect(host, int(config.get("ftp_port", 21) or 21))
        ftp.login(username, password)
        ftp.prot_p()
        # Nitrado's FTP front end can expose a different listing depending on
        # whether the path is addressed relatively or absolutely. Prefer MLSD
        # (which returns structured directory entries), then merge NLST results
        # from both path forms and a CWD-based listing.
        entries = []
        listing_methods = []
        path_variants = list(dict.fromkeys((directory, "/" + directory.lstrip("/"))))
        for remote_dir in path_variants:
            try:
                structured = list(ftp.mlsd(remote_dir))
                if structured:
                    entries.extend(name for name, _facts in structured)
                    listing_methods.append("MLSD:" + remote_dir)
            except Exception:
                pass
            try:
                listed = ftp.nlst(remote_dir)
                if listed:
                    entries.extend(listed)
                    listing_methods.append("NLST:" + remote_dir)
            except ftplib.all_errors:
                pass
        try:
            original_dir = ftp.pwd()
            ftp.cwd(directory)
            try:
                listed = ftp.nlst()
                if listed:
                    entries.extend(listed)
                    listing_methods.append("CWD/NLST:" + directory)
            finally:
                ftp.cwd(original_dir)
        except Exception:
            pass

        candidates = set()
        for entry in entries:
            name = posixpath.basename(str(entry).rstrip("/"))
            if not name.casefold().endswith(".adm"):
                continue
            if wanted is not None and name.casefold() != wanted:
                continue
            candidates.add(posixpath.join(directory, name))
        if not candidates:
            try:
                current_dir = ftp.pwd()
            except Exception:
                current_dir = "unavailable"
            raise RuntimeError(
                f"FTPS found no .ADM files in {directory}; "
                f"listing_methods={listing_methods or ['none']}; ftp_pwd={current_dir}."
            )
        ordered_paths = sorted(
            candidates,
            key=lambda path: (_filename_timestamp(posixpath.basename(path)) or float("-inf"), posixpath.basename(path).casefold()),
        )
        recent_paths = ordered_paths[-10:]
        print(
            f"DayZ FTPS directory scan: directory={directory}; "
            f"listing_methods={listing_methods}; adm_files={len(candidates)}; downloading_recent={len(recent_paths)}"
        )
        logs = []
        for remote_path in recent_paths:
            modified = "unavailable"
            try:
                modified = ftp.sendcmd(f"MDTM {remote_path}").split()[-1]
            except ftplib.all_errors:
                pass
            try:
                size = ftp.size(remote_path)
            except ftplib.all_errors:
                size = None
            buffer = io.BytesIO()
            ftp.retrbinary(f"RETR {remote_path}", buffer.write)
            raw_bytes = buffer.getvalue()
            filename = posixpath.basename(remote_path)
            raw = raw_bytes.decode("utf-8", errors="replace")
            print(
                "DayZ admin log source: FTPS backup; "
                f"file={filename}; remote_size={size if size is not None else 'unavailable'}; "
                f"downloaded_bytes={len(raw_bytes)}; modified_utc={modified}"
            )
            logs.append((filename, raw))
        print(f"DayZ FTPS backup downloaded {len(logs)} recent .ADM file(s) from {directory}.")
        return logs
    except ftplib.all_errors as exc:
        raise RuntimeError(f"FTPS backup failed: {exc}") from exc
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass

def _extract_admin_log_text(value):
    """Extract plain-text admin log content from Nitrado's admin_logs response."""
    candidates = []

    def visit(item, key=""):
        if isinstance(item, str):
            if key.casefold() in {"content", "text", "log", "logs", "admin_log", "admin_logs", "message"}:
                candidates.append(item)
            elif "AdminLog started" in item or ("Player \"" in item and "\\n" in item):
                candidates.append(item)
        elif isinstance(item, list):
            for child in item:
                visit(child, key)
        elif isinstance(item, dict):
            for child_key, child in item.items():
                visit(child, str(child_key))

    visit(value)
    for candidate in candidates:
        text_value = candidate.strip()
        if "AdminLog started" in text_value or (
            "Player \"" in text_value and any(token in text_value for token in (" is connected", " died", " killed by", " is connecting"))
        ):
            return text_value
    return None


def fetch_logs_admin_api(config):
    """Try Nitrado's dedicated gameserver admin-logs endpoint."""
    payload = _api_json(config, "admin_logs")
    raw = _extract_admin_log_text(payload)
    if not raw:
        # Keep the response opaque in logs: never print player identifiers or log contents.
        data = payload.get("admin_logs") or payload.get("logs")
        shape = type(data).__name__ if data is not None else ", ".join(sorted(payload.keys()))
        raise RuntimeError(
            f"Nitrado admin_logs endpoint returned no readable plain-text log (response shape: {shape})."
        )
    print(
        "DayZ admin log source: Nitrado admin_logs API; "
        f"downloaded_bytes={len(raw.encode('utf-8'))}"
    )
    return [("nitrado-admin-logs.ADM", raw)]


def fetch_dayz_logs(config):
    """Use the working File Server API directly, then FTPS backup.

    The dedicated gameserver/admin_logs endpoint returns HTTP 401 for this
    service, so it is intentionally excluded from live polling.
    """
    errors = []
    for source_name, reader in (
        ("Nitrado File Server API", fetch_logs_api),
        ("FTPS backup", fetch_logs_ftps),
    ):
        try:
            logs = reader(config)
            print(f"DayZ log source selected: {source_name}.")
            return logs
        except Exception as exc:
            errors.append(f"{source_name}: {exc}")
            if source_name != "FTPS backup":
                print(f"DayZ {source_name} read failed; trying next source: {exc}")
    raise RuntimeError("All Nitrado log sources failed (" + "; ".join(errors) + ").")



def _api_file_bookmarks(config):
    """Read Nitrado's file-server navigation bookmarks without changing files."""
    response = _api_json(config, "file_server/bookmarks")
    bookmarks = response.get("bookmarks")
    return bookmarks if isinstance(bookmarks, list) else []


def _api_search_files(config, directory, pattern="*.json"):
    """Recursively search one Nitrado file-server directory."""
    query = urllib.parse.urlencode({"dir": directory, "search": pattern})
    response = _api_json(config, f"file_server/list?{query}")
    entries = response.get("entries")
    if not isinstance(entries, list):
        raise RuntimeError("Nitrado API file search did not contain an entries list.")
    return entries


def _api_list_files(config, directory):
    """List one Nitrado File Server API directory."""
    directory = str(directory or "").strip()
    if not directory:
        raise ValueError("A remote directory is required.")
    query = urllib.parse.urlencode({"dir": directory})
    response = _api_json(config, f"file_server/list?{query}")
    entries = response.get("entries")
    if not isinstance(entries, list):
        raise RuntimeError("Nitrado API file listing did not contain an entries list.")
    return entries


def _api_delete_file(config, remote_path):
    """Delete one exact file through Nitrado's gameserver file-server API."""
    remote_path = str(remote_path or "").replace("\\", "/").strip()
    # Nitrado's resolved File Browser paths can be absolute (for example
    # /games/.../noftp/dayzxb_missions/...); upload/list APIs use that same
    # path form. Permit absolute paths while still rejecting traversal.
    if (
        not remote_path
        or any(ord(char) < 32 for char in remote_path)
        or ".." in remote_path.split("/")
    ):
        raise ValueError("A safe remote file path is required.")
    token = str(config.get("nitrado_api_token", "")).strip()
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not token or not service_id.isdigit():
        raise RuntimeError("Nitrado API credentials are not configured.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    query = urllib.parse.urlencode({"path": remote_path})
    request = urllib.request.Request(
        f"{base}/services/{service_id}/gameservers/file_server/delete?{query}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Nitrado file delete failed (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Nitrado file delete request failed: {exc}") from exc
    if not isinstance(payload, dict) or str(payload.get("status", "success")).casefold() not in {"success", "ok"}:
        raise RuntimeError(str((payload or {}).get("message") or "Nitrado file delete failed."))
    return True


def _api_write_file(config, remote_path, content):
    """Upload UTF-8 content through Nitrado's short-lived file-server token."""
    remote_path = str(remote_path or "").replace("\\", "/").strip()
    directory, filename = posixpath.split(remote_path)
    if not directory or not filename or filename in {".", ".."} or ".." in directory.split("/"):
        raise ValueError("A safe remote file path is required.")
    token = str(config.get("nitrado_api_token", "")).strip()
    service_id = str(config.get("nitrado_service_id", "")).strip()
    if not token or not service_id.isdigit():
        raise RuntimeError("Nitrado API credentials are not configured.")
    base = str(config.get("nitrado_api_base", "https://api.nitrado.net")).rstrip("/")
    # Nitrado upload-token requests require the destination directory with a trailing slash.
    directory = directory.rstrip("/") + "/"
    query = urllib.parse.urlencode({"path": directory, "file": filename})
    request = urllib.request.Request(
        f"{base}/services/{service_id}/gameservers/file_server/upload?{query}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Nitrado upload-token request failed (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Nitrado upload-token request failed: {exc}") from exc
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    upload = data.get("token", {}) if isinstance(data, dict) else {}
    upload_url = upload.get("url")
    upload_token = upload.get("token")
    if not upload_url or not upload_token:
        raise RuntimeError("Nitrado did not return a valid file upload token.")
    upload_request = urllib.request.Request(
        upload_url,
        data=str(content).encode("utf-8"),
        headers={
            "Content-Type": "application/binary",
            "token": str(upload_token),
            "User-Agent": "PiratesBot-DayZ/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(upload_request, timeout=35) as response:
            response.read()
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Nitrado file upload failed: {exc}") from exc
    return remote_path
