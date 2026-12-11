"""Nitrado DayZ admin-log readers.

The Nitrado REST API is the preferred source. FTPS is retained as a fallback
for services where API file access is unavailable or temporarily failing.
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


def fetch_logs_api(config):
    """List and download all .ADM files through Nitrado's file-server API."""
    configured = str(config.get("admin_log_path", "")).strip().rstrip("/")
    if not configured:
        raise RuntimeError("Admin log path is not configured.")
    if configured.lower().endswith(".adm"):
        directory = posixpath.dirname(configured) or "/"
        wanted = posixpath.basename(configured).casefold()
    else:
        directory = configured
        wanted = None

    query = urllib.parse.urlencode({"dir": directory})
    listing = _api_json(config, f"file_server/list?{query}")
    entries = listing.get("entries")
    if not isinstance(entries, list):
        raise RuntimeError("Nitrado API file listing did not contain an entries list.")

    paths = []
    for entry in entries:
        remote_path = _entry_remote_path(entry, directory)
        filename = posixpath.basename(remote_path).casefold()
        if filename.endswith(".adm") and (wanted is None or filename == wanted):
            paths.append(remote_path)
    paths = sorted(set(paths), key=str.casefold)
    if not paths:
        raise RuntimeError(f"Nitrado API found no .ADM files in {directory}.")

    logs = []
    for remote_path in paths:
        raw = _api_download_file(config, remote_path)
        logs.append((posixpath.basename(remote_path), raw))
        print(
            "DayZ admin log source: Nitrado API; "
            f"file={posixpath.basename(remote_path)}; "
            f"downloaded_bytes={len(raw.encode('utf-8'))}"
        )
    return logs


def fetch_logs_ftps(config):
    """Download .ADM files over FTPS as a secondary source."""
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
        entries = ftp.nlst(directory)
        candidates = sorted({
            posixpath.join(directory, posixpath.basename(str(entry).rstrip("/")))
            for entry in entries
            if posixpath.basename(str(entry).rstrip("/")).lower().endswith(".adm")
            and (wanted is None or posixpath.basename(str(entry).rstrip("/")).casefold() == wanted)
        }, key=lambda path: posixpath.basename(path).casefold())
        if not candidates:
            raise RuntimeError(f"FTPS found no .ADM files in {directory}.")
        logs = []
        for path in candidates:
            buffer = io.BytesIO()
            try:
                modified = ftp.sendcmd(f"MDTM {path}").split()[-1]
            except ftplib.all_errors:
                modified = "unavailable"
            try:
                size = ftp.size(path)
            except ftplib.all_errors:
                size = None
            ftp.retrbinary(f"RETR {path}", buffer.write)
            raw = buffer.getvalue().decode("utf-8", errors="replace")
            logs.append((posixpath.basename(path), raw))
            print(
                "DayZ admin log source: FTPS backup; "
                f"file={posixpath.basename(path)}; "
                f"remote_size={size if size is not None else 'unavailable'}; "
                f"downloaded_bytes={len(buffer.getvalue())}; modified_utc={modified}"
            )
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


def fetch_dayz_logs(config):
    """Prefer Nitrado API; transparently use FTPS when API reading fails."""
    try:
        return fetch_logs_api(config)
    except Exception as api_error:
        print(f"DayZ Nitrado API log read failed; trying FTPS backup: {api_error}")
        try:
            logs = fetch_logs_ftps(config)
        except Exception as ftps_error:
            raise RuntimeError(
                f"Nitrado API unavailable ({api_error}); FTPS backup unavailable ({ftps_error})"
            ) from ftps_error
        print("DayZ log source selected: FTPS backup.")
        return logs
