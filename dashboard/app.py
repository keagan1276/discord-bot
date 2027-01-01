from flask import (
    Flask, render_template, render_template_string, request, redirect, jsonify,
    session, abort, url_for, flash, send_file
)

import json
import base64
import io
import os
import requests
import secrets
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlencode
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired


load_dotenv()


BOT_API_URL = os.getenv("BOT_API_URL", "http://127.0.0.1:10000").rstrip("/")

DASHBOARD_API_KEY = os.getenv(
    "DASHBOARD_API_KEY",
    ""
)


DISCORD_API_URL = "https://discord.com/api/v10"
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.getenv(
    "DISCORD_REDIRECT_URI",
    "http://127.0.0.1:5050/callback"
)
BOT_OWNER_ID = os.getenv("BOT_OWNER_ID", "")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "")

# Discord permission bits.
ADMINISTRATOR_PERMISSION = 1 << 3
MANAGE_GUILD_PERMISSION = 1 << 5


def _bot_api_request(method, endpoint, payload=None, timeout=18):
    """Send an authenticated request from the dashboard to the bot service."""
    if not BOT_API_URL:
        return {"ok": False, "error": "BOT_API_URL is not configured"}

    if not DASHBOARD_API_KEY:
        return {"ok": False, "error": "DASHBOARD_API_KEY is not configured"}

    try:
        response = requests.request(
            method=method,
            url=f"{BOT_API_URL}{endpoint}",
            headers={"X-Dashboard-Key": DASHBOARD_API_KEY},
            json=payload,
            timeout=timeout,
        )
    except requests.RequestException as error:
        print(f"Bot API connection error ({endpoint}): {error}")
        return {"ok": False, "error": str(error)}

    try:
        result = response.json()
    except ValueError:
        result = {
            "ok": False,
            "error": response.text.strip() or "The bot returned an invalid response",
        }

    if not response.ok:
        result.setdefault("ok", False)
        result.setdefault("error", f"Bot API returned HTTP {response.status_code}")
        print(f"Bot API error ({endpoint}): {result.get('error')}")
        return result

    if isinstance(result, dict):
        result.setdefault("ok", True)
    return result


def bot_api_get(endpoint):
    result = _bot_api_request("GET", endpoint, timeout=5)
    if isinstance(result, dict) and result.get("ok") is False:
        return None
    return result


def bot_api_post(endpoint, payload=None):
    return _bot_api_request("POST", endpoint, payload=payload, timeout=18)


def save_and_apply_feature(feature, settings):
    """Save/apply settings only for the Discord server currently selected."""
    guild_id = str(session.get("selected_guild_id", "")).strip()
    payload_settings = settings
    if guild_id and isinstance(settings, dict) and isinstance(settings.get("guilds"), dict):
        payload_settings = settings.get("guilds", {}).get(guild_id, {})
    payload = {"guild_id": guild_id, "settings": payload_settings}
    save_result = bot_api_post(
        f"/api/dashboard/settings/{feature}",
        payload,
    )
    if not isinstance(save_result, dict) or not save_result.get("ok"):
        return save_result or {
            "ok": False,
            "error": f"The bot could not save {feature} settings",
        }

    apply_result = bot_api_post(f"/api/dashboard/apply/{feature}", {"guild_id": guild_id})
    if not isinstance(apply_result, dict):
        return {
            "ok": False,
            "saved": True,
            "apply_ok": False,
            "error": f"{feature} settings were saved, but the bot returned an invalid response while applying them.",
        }
    if not apply_result.get("ok"):
        # The save endpoint succeeded. Keep that fact separate from a failed
        # apply request (for example, a transient 502 from the bot API gateway).
        return {
            **apply_result,
            "ok": False,
            "saved": True,
            "apply_ok": False,
            "error": (
                f"{feature} settings were saved, but applying them failed: "
                f"{apply_result.get('error', 'Unknown bot API error')}"
            ),
        }
    return {**apply_result, "saved": True, "apply_ok": True}


def apply_to_discord(feature):
    """Apply/publish only to the Discord server selected in the dashboard."""
    guild_id = str(session.get("selected_guild_id", "")).strip()
    return bot_api_post(
        f"/api/dashboard/apply/{feature}",
        {"guild_id": guild_id}
    )


BASE_FOLDER = os.path.dirname(os.path.abspath(__file__))

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_FOLDER, "templates"),
    static_folder=os.path.join(BASE_FOLDER, "static")
)

if not FLASK_SECRET_KEY:
    raise RuntimeError(
        "FLASK_SECRET_KEY is missing. Add it to the dashboard .env file."
    )

app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("FLASK_COOKIE_SECURE", "false").lower() == "true",
)


@app.after_request
def inject_discord_selector_script(response):
    """Load the shared Discord selector script on dashboard HTML pages."""
    content_type = response.headers.get("Content-Type", "")
    if "text/html" not in content_type:
        return response

    try:
        html = response.get_data(as_text=True)
        script = '<script src="/static/js/discord-selectors.js"></script>'
        if script not in html and "</body>" in html:
            html = html.replace("</body>", f"{script}</body>")

        feature_for_history = {
            "/rules": "rules",
            "/tickets": "tickets",
            "/embeds": "embeds"
        }.get(request.path)

        if feature_for_history and "</body>" in html:
            history_button = (
                '<a href="/saved-versions/' + feature_for_history + '" '
                'style="position:fixed;right:18px;bottom:18px;z-index:9999;'
                'padding:10px 14px;border-radius:10px;background:#171717;'
                'color:#fff;text-decoration:none;border:1px solid #555;'
                'box-shadow:0 4px 16px rgba(0,0,0,.35)">'
                '💾 Saved Versions</a>'
            )
            if '💾 Saved Versions' not in html:
                html = html.replace("</body>", history_button + "</body>")

        response.set_data(html)
        response.headers["Content-Length"] = len(response.get_data())
    except (UnicodeDecodeError, RuntimeError):
        pass

    return response


def api_json(endpoint, default=None):
    """Fetch JSON from the running Discord bot API."""
    data = bot_api_get(endpoint)
    if data is None:
        return default if default is not None else []
    return data



def discord_user_avatar(user):
    avatar = user.get("avatar")
    user_id = user.get("id")

    if avatar and user_id:
        return (
            f"https://cdn.discordapp.com/avatars/"
            f"{user_id}/{avatar}.png?size=128"
        )

    return "https://cdn.discordapp.com/embed/avatars/0.png"


def guild_icon_url(guild):
    guild_id = guild.get("id")
    icon = guild.get("icon")

    if guild_id and icon:
        return (
            f"https://cdn.discordapp.com/icons/"
            f"{guild_id}/{icon}.png?size=128"
        )

    return ""


def guild_is_manageable(guild):
    if guild.get("owner"):
        return True

    try:
        permissions = int(guild.get("permissions", "0"))
    except (TypeError, ValueError):
        return False

    return bool(
        permissions & ADMINISTRATOR_PERMISSION
        or permissions & MANAGE_GUILD_PERMISSION
    )


def current_user():
    return session.get("discord_user")


def manageable_guilds():
    return session.get("manageable_guilds", [])


def is_bot_owner():
    user = current_user()

    return bool(
        user
        and BOT_OWNER_ID
        and str(user.get("id")) == str(BOT_OWNER_ID)
    )


def can_manage_guild(guild_id):
    return any(
        str(guild.get("id")) == str(guild_id)
        for guild in manageable_guilds()
    )


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped


def owner_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login"))

        if not is_bot_owner():
            abort(403)

        return view(*args, **kwargs)

    return wrapped


@app.context_processor
def inject_auth_context():
    return {
        "current_user": current_user(),
        "selected_guild_id": session.get("selected_guild_id"),
        "is_bot_owner": is_bot_owner(),
        "discord_user_avatar": discord_user_avatar,
        "guild_icon_url": guild_icon_url,
    }


@app.before_request
def protect_dashboard():
    endpoint = request.endpoint or ""

    public_endpoints = {
        "home",
        "dayz_home",
        "what_i_offer_page",
        "dashboard_info_page",
        "member_portal_info_page",
        "ticket_system_page",
        "dayz_tools",
        "dayz_services",
        "dayz_tool",
        "dayz_showcase",
        "dayz_build_request",
        "dayz_help",
        "website_guide",
        "dayz_help_chat",
        "member_portal",
        "admin_dashboard",
        "login",
        "callback",
        "logout",
        "static",
        "invite_bot",
    }

    if endpoint in public_endpoints:
        return None

    # This deployment serves both the public member portal and the admin dashboard.
    # Individual dashboard routes remain protected by the authentication and
    # per-guild permission checks below; do not hide them behind MEMBER_PORTAL_ONLY.

    if not current_user():
        return redirect(
            url_for("login")
        )

    # Owner-only global dashboard settings.
    if (
        endpoint == "settings"
        and not is_bot_owner()
    ):
        abort(403)

    selected_required_endpoints = {
        "dashboard_overview",
        "welcome",
        "tickets",
        "moderation",
        "embeds",
        "reaction_roles",
        "rules",
        "economy",
        "polls",
        "giveaways",
        "jobs",
        "command_settings",
        "sticky_messages",
        "auto_announcements",
        "reminders",
        "role_manager",
        "logs",
        "dayz_rotator",
        "dayz_rentals",
        "dayz_customs_admin",
        "dayz_rental_logs",
        "ai_roast",
        "server_builder",
    }

    if endpoint in selected_required_endpoints:
        selected_guild_id = session.get(
            "selected_guild_id"
        )

        if not selected_guild_id:
            return redirect(
                url_for("servers")
            )

        if not can_manage_guild(
            selected_guild_id
        ):
            session.pop(
                "selected_guild_id",
                None
            )

            return redirect(
                url_for("servers")
            )

    # Protect every API request containing a guild ID.
    guild_id = (
        request.view_args.get("guild_id")
        if request.view_args
        else None
    )

    member_guild_endpoints = {
        "member_shop",
        "member_rentals_page",
        "member_customs_page",
        "member_customs_checkout",
        "member_rental_checkout",
        "member_shop_location",
        "member_bounties_page",
        "member_shop_bounties",
        "member_shop_checkout",
        "member_faction_page",
    }
    if (
        guild_id
        and endpoint not in member_guild_endpoints
        and not can_manage_guild(guild_id)
    ):
        abort(403)

    return None


@app.route("/login")
def login():
    if current_user():
        return redirect(url_for("servers"))

    if not DISCORD_CLIENT_ID or not DISCORD_CLIENT_SECRET:
        return (
            "Discord OAuth is not configured. Add DISCORD_CLIENT_ID and "
            "DISCORD_CLIENT_SECRET to .env.",
            500,
        )

    # OAuth state is a signed, short-lived token rather than a Flask-session
    # value. This avoids losing the CSRF check when mobile browsers drop or
    # partition the session cookie during Discord's cross-site redirect.
    state_serializer = URLSafeTimedSerializer(app.secret_key)
    portal = request.args.get("portal", "admin").strip().lower()
    if portal not in {"admin", "member"}:
        portal = "admin"
    state = state_serializer.dumps(
        {"nonce": secrets.token_urlsafe(32), "portal": portal},
        salt="discord-oauth-state",
    )

    query = urlencode({
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
        "prompt": "none",
    })

    return redirect(f"https://discord.com/oauth2/authorize?{query}")


@app.route("/callback")
def callback():
    returned_state = request.args.get("state", "")
    try:
        state_serializer = URLSafeTimedSerializer(app.secret_key)
        state_payload = state_serializer.loads(
            returned_state,
            salt="discord-oauth-state",
            max_age=600,
        )
        if not isinstance(state_payload, dict) or not state_payload.get("nonce"):
            raise BadSignature("Invalid OAuth state payload")
    except (BadSignature, SignatureExpired):
        abort(400, "Invalid or expired OAuth state.")

    code_value = request.args.get("code")

    if not code_value:
        abort(400, "Discord did not return an authorization code.")

    token_response = requests.post(
        f"{DISCORD_API_URL}/oauth2/token",
        data={
            "client_id": DISCORD_CLIENT_ID,
            "client_secret": DISCORD_CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": DISCORD_REDIRECT_URI,
        },
        headers={
            "Content-Type": "application/x-www-form-urlencoded"
        },
        timeout=10,
    )
    if not token_response.ok:
        # Log Discord's OAuth error code and description, never credentials or
        # the authorization code, so configuration problems can be diagnosed.
        try:
            oauth_error = token_response.json()
        except ValueError:
            oauth_error = {}
        app.logger.error(
            "Discord OAuth token exchange failed: status=%s error=%s description=%s",
            token_response.status_code,
            oauth_error.get("error", "unknown"),
            oauth_error.get("error_description", "No description returned"),
        )
        abort(502, "Discord sign-in failed during token exchange. Please try again or contact support.")

    access_token = token_response.json()["access_token"]

    auth_headers = {
        "Authorization": f"Bearer {access_token}"
    }

    user_response = requests.get(
        f"{DISCORD_API_URL}/users/@me",
        headers=auth_headers,
        timeout=10,
    )
    user_response.raise_for_status()

    guilds_response = requests.get(
        f"{DISCORD_API_URL}/users/@me/guilds",
        headers=auth_headers,
        params={"with_counts": "true"},
        timeout=10,
    )
    guilds_response.raise_for_status()

    user = user_response.json()
    all_user_guilds = guilds_response.json()
    guilds = [guild for guild in all_user_guilds if guild_is_manageable(guild)]

    # Do not store the OAuth access token or full Discord guild objects in
    # Flask's client-side cookie. The member portal only needs IDs for guilds
    # where this bot is installed; keeping the full guild payload can exceed
    # browsers' 4 KB cookie limit and cause an endless login redirect.
    session.clear()
    session["discord_user"] = {
        "id": str(user.get("id")),
        "username": user.get("username"),
        "global_name": user.get("global_name"),
        "avatar": user.get("avatar"),
    }

    if state_payload.get("portal") == "member":
        bot_guilds = bot_api_get("/api/guilds") or []
        bot_guild_ids = {
            str(guild.get("id"))
            for guild in bot_guilds
            if isinstance(guild, dict) and guild.get("id")
        }
        session["member_guild_ids"] = [
            str(guild.get("id"))
            for guild in all_user_guilds
            if isinstance(guild, dict) and str(guild.get("id")) in bot_guild_ids
        ]
        return redirect(url_for("member_shops"))

    # Keep only the fields used by the server picker and permission checks.
    # Full Discord guild payloads can exceed the browser's 4 KB session-cookie limit.
    session["manageable_guilds"] = [
        {
            "id": str(guild.get("id", "")),
            "name": str(guild.get("name", "")),
            "icon": guild.get("icon"),
            "owner": bool(guild.get("owner")),
            "permissions": str(guild.get("permissions", "0")),
        }
        for guild in guilds
        if guild.get("id")
    ]
    session["member_guild_ids"] = [str(guild.get("id")) for guild in all_user_guilds if guild.get("id")]
    return redirect(url_for("servers"))


@app.route("/member-portal")
def member_portal():
    """Entry point for members; preserves their destination through Discord OAuth."""
    if current_user():
        return redirect(url_for("member_shops"))
    return redirect(url_for("login", portal="member"))


@app.route("/admin-dashboard")
def admin_dashboard():
    """Entry point for server administrators; preserves their destination through Discord OAuth."""
    if current_user() and "manageable_guilds" in session:
        selected_guild_id = str(session.get("selected_guild_id", "")).strip()
        if selected_guild_id and can_manage_guild(selected_guild_id):
            return redirect(url_for("dashboard_overview"))
        return redirect(url_for("servers"))

    # A user may already have a member-only session. Re-authenticate through
    # the admin OAuth path so the session receives the guild permissions needed
    # by the server picker, instead of treating the member session as admin.
    if current_user():
        session.clear()
    return redirect(url_for("login", portal="admin"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/servers")
@login_required
def servers():
    bot_guilds = bot_api_get("/api/guilds") or []
    bot_guild_ids = {
        str(guild.get("id"))
        for guild in bot_guilds
    }

    guilds = []

    for guild in manageable_guilds():
        item = dict(guild)
        item["bot_installed"] = str(item.get("id")) in bot_guild_ids
        guilds.append(item)

    return render_template(
        "servers.html",
        guilds=guilds,
        user=current_user(),
    )
    
@app.route("/dashboard")
@login_required
def dashboard_overview():
    """Show the original admin dashboard overview for the selected server."""
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id or not can_manage_guild(guild_id):
        return redirect(url_for("servers"))

    bot_status = bot_api_get("/api/bot-status") or {}
    commands_data = bot_api_get("/api/commands") or {}
    return render_template(
        "index.html",
        bot_status=bot_status,
        commands_data=commands_data,
    )


@app.route("/invite")
def invite_bot():
    """Send an administrator to Discord's proper bot-install flow."""
    client_id = str(DISCORD_CLIENT_ID).strip()
    guild_id = str(request.args.get("guild_id", "")).strip()

    if not client_id.isdigit():
        return (
            "DISCORD_CLIENT_ID is missing or invalid.",
            500
        )

    params = {
        "client_id": client_id,
        "scope": "bot applications.commands",
        # DayZ Discord Bot manages channels, roles, messages, embeds and integrations.
        # Administrator avoids partial installs where dashboard features silently fail.
        "permissions": "8",
    }

    if guild_id.isdigit() and can_manage_guild(guild_id):
        params["guild_id"] = guild_id
        params["disable_guild_select"] = "true"

    return redirect(
        "https://discord.com/oauth2/authorize?"
        + urlencode(params)
    )


@app.route("/refresh-servers")
@login_required
def refresh_servers():
    """
    Discord's guild list is captured at login. Re-authenticate so newly-created
    servers or permission changes appear immediately.
    """
    session.clear()
    return redirect(url_for("login"))



    
    
@app.route("/select-server/<guild_id>")
@login_required
def select_server(guild_id):
    if not can_manage_guild(guild_id):
        flash(
            "Discord no longer reports that you can manage this server. "
            "Refresh your server list and sign in again.",
            "warning",
        )
        return redirect(url_for("servers"))

    bot_guilds = bot_api_get("/api/guilds") or []
    bot_guild_ids = {
        str(guild.get("id"))
        for guild in bot_guilds
        if isinstance(guild, dict)
    }

    if str(guild_id) not in bot_guild_ids:
        flash(
            "DayZ Discord Bot is not connected to that server yet. "
            "Invite the bot, wait a few seconds, then refresh this page.",
            "warning",
        )
        return redirect(url_for("servers"))

    session["selected_guild_id"] = str(guild_id)
    next_path = str(request.args.get("next", "")).strip()
    if next_path in {"/integrations/dayz/shop", "/integrations/dayz/connection"}:
        return redirect(next_path)
    # After selecting a Discord server, open the main admin dashboard.
    # The /welcome route is a separate welcome-message feature, not the dashboard home.
    return redirect(url_for("dashboard_overview"))


@app.route("/owner")
@owner_required
def owner_panel():
    status = bot_api_get("/api/bot-status") or {}
    commands_data = bot_api_get("/api/commands") or {}

    return render_template(
        "owner.html",
        bot_status=status,
        commands_data=commands_data,
    )


@app.route("/api/guilds")
def dashboard_guilds():
    bot_guilds = bot_api_get("/api/guilds") or []
    allowed_ids = {
        str(guild.get("id"))
        for guild in manageable_guilds()
    }

    return jsonify([
        guild
        for guild in bot_guilds
        if str(guild.get("id")) in allowed_ids
    ])


@app.route("/api/guild/<guild_id>/channels")
def dashboard_channels(guild_id):
    return jsonify(api_json(f"/api/guild/{guild_id}/channels", []))


@app.route("/api/guild/<guild_id>/roles")
def dashboard_roles(guild_id):
    return jsonify(api_json(f"/api/guild/{guild_id}/roles", []))

@app.route("/api/guild/<guild_id>/members")
def dashboard_members(guild_id):
    if not can_manage_guild(guild_id):
        abort(403)

    members = bot_api_get(
        f"/api/guild/{guild_id}/members"
    )

    if members is None:
        return jsonify({
            "error": "Could not load server members."
        }), 502

    return jsonify(members)


@app.route(
    "/api/guild/<guild_id>/member-role",
    methods=["POST"]
)
def dashboard_member_role(guild_id):
    if not can_manage_guild(guild_id):
        abort(403)

    payload = request.get_json(
        silent=True
    ) or {}

    try:
        response = requests.post(
            (
                f"{BOT_API_URL}/api/guild/"
                f"{guild_id}/member-role"
            ),
            headers={
                "X-Dashboard-Key": DASHBOARD_API_KEY
            },
            json={
                "member_id": payload.get("member_id"),
                "role_id": payload.get("role_id"),
                "action": payload.get("action")
            },
            timeout=18
        )

        result = response.json()

    except requests.RequestException as error:
        return jsonify({
            "error": str(error)
        }), 502

    except ValueError:
        return jsonify({
            "error": "The bot returned an invalid response."
        }), 502

    return jsonify(result), response.status_code

@app.route("/api/guild/<guild_id>/categories")
def dashboard_categories(guild_id):
    return jsonify(api_json(f"/api/guild/{guild_id}/categories", []))


@app.route("/api/guild/<guild_id>/all")
def dashboard_guild_all(guild_id):
    """Return channels, roles and categories in one request."""
    return jsonify({
        "channels": api_json(f"/api/guild/{guild_id}/channels", []),
        "roles": api_json(f"/api/guild/{guild_id}/roles", []),
        "categories": api_json(f"/api/guild/{guild_id}/categories", [])
    })



LEGACY_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASHBOARD_DATA_DIR = os.getenv(
    "DASHBOARD_DATA_DIR",
    "/dashboard-data" if os.path.isdir("/dashboard-data") else LEGACY_BASE_DIR,
)
os.makedirs(DASHBOARD_DATA_DIR, exist_ok=True)

def _migrate_dashboard_tree(source, destination):
    if not os.path.isdir(source):
        return
    for _root, _dirs, _files in os.walk(source):
        _relative = os.path.relpath(_root, source)
        _target_root = destination if _relative == "." else os.path.join(destination, _relative)
        os.makedirs(_target_root, exist_ok=True)
        for _filename in _files:
            _src = os.path.join(_root, _filename)
            _dst = os.path.join(_target_root, _filename)
            if not os.path.exists(_dst):
                _tmp = _dst + ".migrating"
                import shutil
                shutil.copy2(_src, _tmp)
                os.replace(_tmp, _dst)

if os.path.abspath(DASHBOARD_DATA_DIR) != os.path.abspath(LEGACY_BASE_DIR):
    for _filename in os.listdir(LEGACY_BASE_DIR):
        if _filename.endswith(".json"):
            _legacy_file = os.path.join(LEGACY_BASE_DIR, _filename)
            _persistent_file = os.path.join(DASHBOARD_DATA_DIR, _filename)
            if os.path.isfile(_legacy_file) and not os.path.exists(_persistent_file):
                _tmp_file = _persistent_file + ".migrating"
                import shutil
                shutil.copy2(_legacy_file, _tmp_file)
                os.replace(_tmp_file, _persistent_file)
    for _folder in ("guild_data", "ticket_transcripts"):
        _migrate_dashboard_tree(os.path.join(LEGACY_BASE_DIR, _folder), os.path.join(DASHBOARD_DATA_DIR, _folder))

BASE_DIR = DASHBOARD_DATA_DIR

ECONOMY_FILE = os.path.join(BASE_DIR, "economy.json")
WELCOME_FILE = os.path.join(BASE_DIR, "welcome.json")
TICKET_FILE = os.path.join(BASE_DIR, "ticket.json")
MODERATION_FILE = os.path.join(BASE_DIR, "moderation.json")
DASHBOARD_FILE = os.path.join(BASE_DIR, "dashboard.json")
EMBED_FILE = os.path.join(BASE_DIR, "embeds.json")
REACTION_ROLE_FILE = os.path.join(BASE_DIR, "reaction_roles.json")
RULES_FILE = os.path.join(BASE_DIR, "rules.json")
POLL_FILE = os.path.join(BASE_DIR, "polls.json")
GIVEAWAY_FILE = os.path.join(BASE_DIR, "giveaways.json")
COMMAND_PERMISSIONS_FILE = os.path.join(BASE_DIR, "command_permissions.json")
STICKY_FILE = os.path.join(BASE_DIR, "sticky_messages.json")
ANNOUNCEMENTS_FILE = os.path.join(BASE_DIR,"auto_announcements.json")
REMINDERS_FILE = os.path.join(BASE_DIR,"reminders.json")
ROLE_MANAGER_FILE = os.path.join(BASE_DIR,"role_manager.json")
LOGS_FILE = os.path.join(BASE_DIR, "logs.json")
DASHBOARD_HISTORY_FILE = os.path.join(BASE_DIR, "dashboard_history.json")
PERMISSIONS_FILE = os.path.join(BASE_DIR, "permission_manager.json")
DAYZ_FILE = os.path.join(BASE_DIR, "dayz.json")
TRANSCRIPTS_FOLDER = os.path.join(BASE_DIR, "ticket_transcripts")


# ------------------- PER-SERVER DASHBOARD STORAGE -------------------
SERVER_SCOPED_DASHBOARD_FILES = {
    ECONOMY_FILE, WELCOME_FILE, TICKET_FILE, EMBED_FILE,
    REACTION_ROLE_FILE, RULES_FILE, POLL_FILE, GIVEAWAY_FILE,
}

def guild_feature_path(path, guild_id=None):
    """Return a private dashboard config path for the selected Discord server."""
    if path not in SERVER_SCOPED_DASHBOARD_FILES:
        return path
    gid = str(guild_id or session.get("selected_guild_id", "")).strip()
    if not gid or not gid.isdigit():
        return path
    folder = os.path.join(BASE_DIR, "guild_data", gid)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, os.path.basename(path))


def load_or_create_json(path, default):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as file:
            json.dump(default, file, indent=4, ensure_ascii=False)
        return default.copy()

    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else default.copy()
    except (OSError, json.JSONDecodeError):
        return default.copy()


# =========================================================
# SAVED DASHBOARD VERSIONS
# =========================================================

HISTORY_FEATURES = {"rules", "tickets", "embeds"}
MAX_HISTORY_PER_FEATURE = 100


def _history_root():
    data = load_or_create_json(
        DASHBOARD_HISTORY_FILE,
        {"guilds": {}}
    )
    if not isinstance(data, dict):
        data = {"guilds": {}}
    data.setdefault("guilds", {})
    return data


def _save_history_root(data):
    temporary_file = f"{DASHBOARD_HISTORY_FILE}.tmp"
    with open(temporary_file, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=4, ensure_ascii=False)
    os.replace(temporary_file, DASHBOARD_HISTORY_FILE)


def save_dashboard_snapshot(feature, guild_id, payload, action="save"):
    feature = str(feature).strip().lower()
    guild_id = str(guild_id).strip()

    if feature not in HISTORY_FEATURES or not guild_id:
        return None

    root = _history_root()
    guilds = root.setdefault("guilds", {})
    guild_history = guilds.setdefault(guild_id, {})
    versions = guild_history.setdefault(feature, [])

    if not isinstance(versions, list):
        versions = []
        guild_history[feature] = versions

    snapshot = {
        "id": secrets.token_hex(8),
        "feature": feature,
        "guild_id": guild_id,
        "action": str(action or "save")[:50],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "user_id": str((current_user() or {}).get("id", "")),
        "username": (
            (current_user() or {}).get("global_name")
            or (current_user() or {}).get("username")
            or "Unknown"
        ),
        "data": json.loads(json.dumps(payload))
    }

    versions.append(snapshot)

    if len(versions) > MAX_HISTORY_PER_FEATURE:
        guild_history[feature] = versions[-MAX_HISTORY_PER_FEATURE:]

    _save_history_root(root)
    return snapshot


def get_dashboard_history(feature, guild_id):
    root = _history_root()
    versions = (
        root.get("guilds", {})
        .get(str(guild_id), {})
        .get(str(feature), [])
    )

    if not isinstance(versions, list):
        return []

    return sorted(
        versions,
        key=lambda item: str(item.get("timestamp", "")),
        reverse=True
    )


def get_dashboard_snapshot(feature, guild_id, snapshot_id):
    for snapshot in get_dashboard_history(feature, guild_id):
        if str(snapshot.get("id")) == str(snapshot_id):
            return snapshot
    return None


def _feature_file(feature):
    return {
        "rules": RULES_FILE,
        "tickets": TICKET_FILE,
        "embeds": EMBED_FILE
    }.get(feature)


def _history_feature_label(feature):
    return {
        "rules": "Rules",
        "tickets": "Tickets",
        "embeds": "Embeds"
    }.get(feature, feature.title())


@app.route("/saved-versions/<feature>")
@login_required
def saved_versions(feature):
    feature = str(feature).strip().lower()

    if feature not in HISTORY_FEATURES:
        abort(404)

    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id:
        return redirect(url_for("servers"))

    versions = get_dashboard_history(feature, guild_id)

    return render_template_string(
        """
        {% extends "base.html" %}
        {% block content %}
        <div class="dashboard-page">
            <section class="dashboard-panel">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
                    <div>
                        <h1>💾 {{ label }} Saved Versions</h1>
                        <p>Every saved change is kept here so you can restore an older copy at any time.</p>
                    </div>
                    <a class="button" href="{{ url_for(feature) }}">← Back to {{ label }}</a>
                </div>
            </section>

            <section class="dashboard-panel">
                {% if versions %}
                    {% for version in versions %}
                    <div class="dayz-list-row" style="align-items:flex-start;">
                        <div>
                            <strong>{{ version.timestamp }}</strong>
                            <div>{{ version.action }} • {{ version.username }}</div>
                            <small>ID: {{ version.id }}</small>
                        </div>
                        <form method="post" action="{{ url_for('restore_saved_version', feature=feature, snapshot_id=version.id) }}">
                            <button type="submit">Restore this version</button>
                        </form>
                    </div>
                    {% endfor %}
                {% else %}
                    <p>No saved versions yet. Save changes on the {{ label }} page and they will appear here.</p>
                {% endif %}
            </section>
        </div>
        {% endblock %}
        """,
        versions=versions,
        feature=feature,
        label=_history_feature_label(feature)
    )


@app.route(
    "/saved-versions/<feature>/restore/<snapshot_id>",
    methods=["POST"]
)
@login_required
def restore_saved_version(feature, snapshot_id):
    feature = str(feature).strip().lower()

    if feature not in HISTORY_FEATURES:
        abort(404)

    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id:
        return redirect(url_for("servers"))

    snapshot = get_dashboard_snapshot(
        feature,
        guild_id,
        snapshot_id
    )

    if not snapshot:
        flash("That saved version could not be found.", "warning")
        return redirect(url_for("saved_versions", feature=feature))

    target_file = _feature_file(feature)
    if not target_file:
        abort(404)

    # Save the current version before replacing it.
    current_data = load_or_create_json(target_file, {})
    save_dashboard_snapshot(
        feature,
        guild_id,
        current_data,
        action="automatic backup before restore"
    )

    restored = json.loads(json.dumps(snapshot.get("data", {})))

    with open(target_file, "w", encoding="utf-8") as file:
        json.dump(restored, file, indent=4, ensure_ascii=False)

    apply_result = save_and_apply_feature(feature, restored)

    if apply_result and apply_result.get("ok"):
        save_dashboard_snapshot(
            feature,
            guild_id,
            restored,
            action=f"restored version {snapshot_id}"
        )
        flash(
            f"{_history_feature_label(feature)} version restored and published.",
            "success"
        )
    else:
        flash(
            "The version was restored locally, but Discord publishing failed: "
            + str((apply_result or {}).get("error", "Unknown error")),
            "warning"
        )

    return redirect(url_for(feature))




@app.route("/help-support")
@login_required
def help_support():
    return render_template("help_support.html")


@app.route("/api/help-support/chat", methods=["POST"])
@login_required
def help_support_chat():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Send a valid support message."}), 400

    message = str(payload.get("message", "")).strip()
    history = payload.get("history", [])
    if not message or len(message) > 2000:
        return jsonify({"ok": False, "error": "Your message must be between 1 and 2,000 characters."}), 400

    if not isinstance(history, list):
        history = []
    safe_history = []
    for item in history[-8:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = str(item.get("content", "")).strip()
        if role in {"user", "assistant"} and content:
            safe_history.append({"role": role, "content": content[:1500]})

    result = bot_api_post("/api/dashboard/support-chat", {
        "message": message,
        "history": safe_history,
    })
    if not isinstance(result, dict) or not result.get("ok"):
        return jsonify({
            "ok": False,
            "error": (result or {}).get("error", "Captain Jack is temporarily unavailable. Try again shortly."),
            "discord_url": "https://discord.gg/9eWMEwxruC",
        }), 502
    return jsonify({"ok": True, "reply": str(result.get("reply", "")).strip()})


@app.route("/")
def home():
    """Main public Pirate Man Codes website landing page."""
    return render_template("landing_page.html", year=datetime.now(timezone.utc).year)


@app.route("/dayz")
def dayz_home():
    """Public Pirate Man Codes services homepage, using the What I Offer content."""
    return render_template("dayz_site.html", page="offer", title="Home", year=datetime.now(timezone.utc).year)


DAYZ_WEBSITE_TOOLS = [
    ("Day/Night Calculator", "Configure day and night cycles with a real-time preview.", "SERVER CONFIG"),
    ("XML Validator", "Validate and debug XML with enhanced error detection and line-by-line reports.", "VALIDATION"),
    ("JSON Validator", "Validate, format and minify JSON, with file statistics.", "VALIDATION"),
    ("JSON Splitter", "Split DayZ spawn-object JSON files with live preview and bulk ZIP export.", "JSON TOOLS"),
    ("Events Organizer", "Sort and format events.xml, then download the cleaned file.", "EVENTS"),
    ("Weather Manager", "Customise server weather and generate the matching configuration XML.", "SERVER CONFIG"),
    ("Loadout Generator", "Create custom equipment sets, spawn configurations and player loadouts.", "LOADOUTS"),
    ("Gameplay Generator", "Configure server mechanics, gameplay settings and player experience.", "SERVER CONFIG"),
    ("Messages Generator", "Create custom server messages and player notifications.", "SERVER CONFIG"),
    ("Spawn Point Generator", "Place spawn points on an interactive map and import or export XML.", "MAP TOOLS"),
    ("Loot Exclusion Zone Generator", "Visualise loot positions and export modified mapgrouppos XML.", "LOOT"),
    ("Globals Configurator", "Inspect and configure globals.xml variables.", "SERVER CONFIG"),
    ("INIT.C To ObjectSpawner", "Convert INIT.C SpawnObject functions into Object Spawner JSON.", "CONVERTERS"),
    ("Loot & Proxy Calculator", "Convert SpawnObject code into loot-spawn configuration with proxy objects.", "LOOT"),
    ("Build A Vehicle", "Configure vehicle parts, doors, wheels and inventory cargo.", "VEHICLES"),
    ("SpawnObject Converter", "Convert SpawnObject calls to JSON with map support and random distribution.", "CONVERTERS"),
    ("MapGroupPos Converter", "Convert building positions into cfgeventspawns.xml entries.", "CONVERTERS"),
    ("Event Group Calculator", "Convert SpawnObject entries into configurable event-group XML.", "EVENTS"),
    ("CfgEffect Converter", "Convert visual-effect configuration data.", "CONVERTERS"),
    ("MapGroupPos to SpawnObject", "Convert MapGroupPos XML into SpawnObject format.", "CONVERTERS"),
    ("PRA Converter", "Convert precise coordinates into PRA box-transporter configurations.", "CONVERTERS · UPDATED"),
    ("Ignore List Generator", "Build cfgIgnoreList.xml with guided item selection.", "SERVER CONFIG"),
    ("Object to MapGroupPos Converter", "Convert INIT.C or JSON objects into MapGroupPos XML.", "CONVERTERS"),
    ("SpawnObject Mover", "Transform SpawnObject positions using MapGroupPos or manual coordinates.", "MAP TOOLS"),
    ("SpawnObject Organizer", "Organise and alphabetise SpawnObject entries from init.c.", "ORGANISATION"),
    ("JSON to Init.c Converter", "Convert JSON objects into SpawnObject entries for server init.c.", "CONVERTERS"),
    ("Types Booster", "Increase nominal values in types.xml with multipliers and minimum adjustment.", "TYPES.XML"),
    ("Types Reducer", "Reduce nominal values while preserving minimums.", "TYPES.XML"),
    ("Advanced Types Editor", "Edit types.xml with validation, filtering and session recovery.", "TYPES.XML"),
    ("Lifetime Reducer", "Reduce lifetime values with minimum-lifetime protection.", "TYPES.XML"),
    ("Tier Booster", "Boost nominal values by Tier 1 through Tier 4.", "TYPES.XML"),
    ("Types Organizer", "Organise types.xml, fix vanilla errors and preview changes.", "TYPES.XML"),
    ("Classname Finder", "Find DayZ items by name, type or category and copy XML snippets.", "REFERENCE"),
    ("Underground Areas", "Create and validate cfgundergroundtriggers.json configurations.", "BETA"),
    ("Environment Exclusion Generator", "Visualise territory zones and draw environment exclusion areas.", "MAP TOOLS"),
    ("Territory Zone Creator", "Create and edit territory XML for animal and infected spawn zones.", "MAP TOOLS"),
    ("Spawnable Types Adjuster", "Adjust damage values in spawnabletypes.xml individually or in bulk.", "TYPES.XML"),
    ("Nitrado Settings Generator", "Configure, import and export Nitrado JSON settings.", "SERVER CONFIG"),
    ("Gas Zone Generator", "Draw gas zones and generate cfgeffects JSON.", "BETA"),
    ("MapGroupPos Organizer", "Sort MapGroupPos entries, validate XML and use drag-and-drop ordering.", "ORGANISATION"),
    ("Mission Validator ZIP", "Validate DayZ mission ZIP files for Chernarus, Livonia and Sakhal.", "VALIDATION"),
    ("Weapon Blueprint Generator", "Build weapons with attachments and generate spawnabletypes XML.", "LOADOUTS"),
    ("Build Relocator", "Move DayZ Editor JSON builds with centring and rotation controls.", "MAP TOOLS · NEW"),
    ("Sky Writing Generator", "Create sky writing patterns using DayZ objects and custom scale/rotation.", "CREATIVE"),
    ("SpawnObject Heatmap", "Visualise object placement with interactive maps and clustering.", "MAP TOOLS"),
    ("Vehicle Event Remover", "Remove vehicle spawn points in selected map areas and export cleaned XML.", "EVENTS · NEW"),
    ("Spawnable Duplicate Checker", "Scan cfgspawnabletypes.xml for duplicate entries and conflicts.", "VALIDATION · NEW"),
    ("Airstrike Generator", "Configure airstrikes using an interactive map.", "EVENTS · NEW"),
    ("Bag Fill Generator", "Coming soon: generate custom bag contents.", "COMING SOON"),
    ("SpawnObject Duplicate Checker", "Coming soon: detect duplicate SpawnObject entries.", "COMING SOON"),
    ("Event Conflict Check", "Coming soon: identify conflicting event configurations.", "COMING SOON"),
    ("NPC Generator", "Coming soon: create custom NPC configurations.", "COMING SOON"),
]


@app.route("/tools")
def dayz_tools():
    return redirect(url_for("dayz_services"))


def dayz_tool_slug(name):
    import re
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-")


@app.route("/tool/<path:tool_slug>")
def dayz_tool(tool_slug):
    requested_slug = dayz_tool_slug(tool_slug)
    tool = next((item for item in DAYZ_WEBSITE_TOOLS
                 if dayz_tool_slug(item[0]) == requested_slug), None)
    if tool is None:
        abort(404)
    return render_template("dayz_site.html", page="tools", title=tool[0],
                           tool=tool, tool_slug=requested_slug, year=datetime.now(timezone.utc).year)


@app.route("/what-i-offer")
def what_i_offer_page():
    return redirect(url_for("dayz_home"))


@app.route("/dashboard-info")
def dashboard_info_page():
    return render_template("dayz_site.html", page="dashboard-info", title="Dashboard", year=datetime.now(timezone.utc).year)


@app.route("/member-portal-info")
def member_portal_info_page():
    return render_template("dayz_site.html", page="member-info", title="Member Portal", year=datetime.now(timezone.utc).year)


@app.route("/ticket-system")
def ticket_system_page():
    return render_template("dayz_site.html", page="tickets-info", title="Ticket System", year=datetime.now(timezone.utc).year)


@app.route("/services")
def dayz_services():
    return render_template("dayz_site.html", page="services", title="Services",
                           tools=DAYZ_WEBSITE_TOOLS, year=datetime.now(timezone.utc).year)


@app.route("/showcase")
def dayz_showcase():
    return render_template("dayz_site.html", page="showcase", title="Showcase", year=datetime.now(timezone.utc).year)


@app.route("/help")
def dayz_help():
    return render_template("dayz_site.html", page="help", title="Help", year=datetime.now(timezone.utc).year)


@app.route("/guide")
def website_guide():
    """Public handbook for the Discord bot, admin dashboard and member portal."""
    commands_data = bot_api_get("/api/commands") or {}
    if not isinstance(commands_data, dict):
        commands_data = {}
    commands_data.setdefault("prefix_commands", [])
    commands_data.setdefault("slash_commands", [])
    commands_data.setdefault("total", len(commands_data["prefix_commands"]) + len(commands_data["slash_commands"]))
    return render_template("website_guide.html", commands_data=commands_data)


@app.route("/api/dayz-help/chat", methods=["POST"])
def dayz_help_chat():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Send a valid message."}), 400
    message = str(payload.get("message", "")).strip()
    if not message or len(message) > 2000:
        return jsonify({"ok": False, "error": "Your message must be between 1 and 2,000 characters."}), 400
    history = payload.get("history", [])
    safe_history = []
    if isinstance(history, list):
        for item in history[-8:]:
            if isinstance(item, dict) and item.get("role") in {"user", "assistant"}:
                content = str(item.get("content", "")).strip()
                if content:
                    safe_history.append({"role": item["role"], "content": content[:1500]})
    result = bot_api_post("/api/website/support-chat", {"message": message, "history": safe_history})
    if not isinstance(result, dict) or not result.get("ok"):
        return jsonify({"ok": False, "error": (result or {}).get("error", "The AI guide is temporarily unavailable."), "discord_url": "https://discord.gg/9eWMEwxruC"}), 502
    return jsonify({"ok": True, "reply": str(result.get("reply", "")).strip()})


@app.route("/request", methods=["GET", "POST"])
def dayz_build_request():
    sent = False
    error = None
    options = [
        "XML files",
        "JSON files",
        "Full server build",
        "Custom bases",
        "POI's",
        "Bunkers",
        "Traders"
    ]
    if request.method == "POST":
        customer = request.form.get("customer", "").strip()
        email = request.form.get("email", "").strip()
        project = request.form.get("project", "").strip()
        map_name = request.form.get("map", "Not decided").strip()
        details = request.form.get("details", "").strip()
        if not customer or not email or not project or not details:
            error = "Please complete all required fields."
        elif len(customer) > 100 or len(email) > 200 or len(details) > 6000 or project not in options:
            error = "Some request details are invalid or too long. Please review and try again."
        else:
            import smtplib
            from email.message import EmailMessage
            smtp_host = os.getenv("SMTP_HOST", "").strip()
            smtp_user = os.getenv("SMTP_USER", "").strip()
            smtp_password = os.getenv("SMTP_PASSWORD", "")
            recipient = os.getenv("BUILD_REQUEST_EMAIL", "piratemangamingdayz@gmail.com").strip()
            try:
                if not smtp_host or not smtp_user or not smtp_password:
                    raise RuntimeError("SMTP configuration missing")
                message = EmailMessage()
                message["Subject"] = f"DayZ build request: {project}"
                message["From"] = smtp_user
                message["To"] = recipient
                message["Reply-To"] = email
                message.set_content(
                    f"New Pirate Man Codes DayZ build request\n\n"
                    f"Customer: {customer}\nContact email: {email}\n"
                    f"Project: {project}\nMap: {map_name}\n\nDetails:\n{details}"
                )
                smtp_port = int(os.getenv("SMTP_PORT", "587"))
                with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_password)
                    server.send_message(message)
                sent = True
            except Exception as exc:
                app.logger.warning("Build request email could not be delivered: %s", type(exc).__name__)
                error = "We couldn't send your request just yet. Email delivery needs to be configured; please try again later."
    return render_template("dayz_site.html", page="request", title="Build Request", options=options, sent=sent, error=error, year=datetime.now(timezone.utc).year)


@app.route("/commands")
def commands_page():

    commands_data = bot_api_get(
        "/api/commands"
    )

    if commands_data is None:
        commands_data = {
            "prefix_commands": [],
            "slash_commands": [],
            "total": 0
        }

    return render_template(
        "commands.html",
        commands_data=commands_data
    )
    
    
@app.route("/ai-roast", methods=["GET", "POST"])
def ai_roast():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id:
        return redirect(url_for("servers"))
    if not can_manage_guild(guild_id):
        abort(403)
    if request.method == "POST":
        payload = {
            "enabled": request.form.get("enabled") == "on",
            "channel_id": request.form.get("channel_id", "").strip(),
            "tone": request.form.get("tone", "savage"),
            "cooldown": request.form.get("cooldown", "30"),
            "chance": request.form.get("chance", "25"),
            "include_gif": request.form.get("include_gif") == "on",
            "excluded_user_ids": request.form.get("excluded_user_ids", ""),
        }
        result = bot_api_post(f"/api/dashboard/roast-settings/{guild_id}", payload)
        if isinstance(result, dict) and result.get("ok"):
            flash("AI Roast Mode settings saved for this server.", "success")
        else:
            flash("Could not save AI Roast Mode: " + str((result or {}).get("error", "Bot API unavailable")), "error")
        return redirect(url_for("ai_roast"))
    result = bot_api_get(f"/api/dashboard/roast-settings/{guild_id}") or {}
    settings = result.get("settings", {}) if isinstance(result, dict) else {}
    settings = {
        "enabled": bool(settings.get("enabled", False)),
        "channel_id": str(settings.get("channel_id", "*") or "*"),
        "tone": settings.get("tone", "savage"),
        "cooldown": settings.get("cooldown", 30),
        "chance": settings.get("chance", 25),
        "include_gif": bool(settings.get("include_gif", False)),
        "excluded_user_ids": settings.get("excluded_user_ids", []),
    }
    channels = api_json(f"/api/guild/{guild_id}/channels", [])
    if not isinstance(channels, list):
        channels = []
    return render_template("ai_roast.html", settings=settings, channels=channels,
        ai_configured=bool(result.get("ai_configured", False)) if isinstance(result, dict) else False,
        gif_configured=True)


@app.route("/economy", methods=["GET", "POST"])
def economy():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    economy_path = guild_feature_path(ECONOMY_FILE, guild_id)

    default_economy = {
        "guild_id": guild_id,
        "work": {
            "min_reward": 10,
            "max_reward": 100,
            "cooldown": 600
        },
        "crime": {
            "success_chance": 50,
            "min_reward": 50,
            "max_reward": 250,
            "fail_loss": 50,
            "cooldown": 900
        },
        "rob": {
            "success_chance": 40,
            "min_reward": 10,
            "max_reward": 100,
            "fail_loss": 50,
            "cooldown": 900
        },
        "blackjack": {
            "min_bet": 10,
            "max_bet": 1000,
            "cooldown": 45
        },
        "roulette": {
            "min_bet": 10,
            "max_bet": 1000,
            "cooldown": 60
        },
        "casino_payouts": {
            "crime": {"min_payout": 100, "max_payout": 500},
            "slut": {"min_payout": 75, "max_payout": 400},
            "horse_races": {"min_payout": 200, "max_payout": 1000},
            "coin_flip": {"min_payout": 50, "max_payout": 500}
        },
        "daily": {
            "reward": 500,
            "cooldown": 86400
        },
        "weekly": {
            "reward": 2500,
            "cooldown": 604800
        },
        "bank": {
            "max_storage": 1000000,
            "interest_rate": 0,
            "interest_cooldown": 86400
        }
    }

    economy = load_or_create_json(
        economy_path,
        default_economy
    )

    # Repair partial/older economy files.
    for section, defaults in default_economy.items():
        if section == "guild_id":
            continue
        if not isinstance(economy.get(section), dict):
            economy[section] = {}
        for key, value in defaults.items():
            economy[section].setdefault(key, value)

    economy["guild_id"] = guild_id

    def form_int(name, current, minimum=0):
        raw = request.form.get(name)
        if raw is None or str(raw).strip() == "":
            return int(current)
        try:
            return max(minimum, int(float(raw)))
        except (TypeError, ValueError):
            return int(current)

    if request.method == "POST":
        economy["work"]["min_reward"] = form_int(
            "work_min",
            economy["work"]["min_reward"]
        )
        economy["work"]["max_reward"] = form_int(
            "work_max",
            economy["work"]["max_reward"]
        )
        economy["work"]["cooldown"] = form_int(
            "work_cooldown",
            economy["work"]["cooldown"]
        )

        economy["crime"]["success_chance"] = min(
            100,
            form_int(
                "crime_chance",
                economy["crime"]["success_chance"]
            )
        )
        economy["crime"]["min_reward"] = form_int(
            "crime_min",
            economy["crime"]["min_reward"]
        )
        economy["crime"]["max_reward"] = form_int(
            "crime_max",
            economy["crime"]["max_reward"]
        )
        economy["crime"]["fail_loss"] = form_int(
            "crime_loss",
            economy["crime"]["fail_loss"]
        )
        economy["crime"]["cooldown"] = form_int(
            "crime_cooldown",
            economy["crime"]["cooldown"]
        )

        economy["rob"]["success_chance"] = min(
            100,
            form_int(
                "rob_chance",
                economy["rob"]["success_chance"]
            )
        )
        economy["rob"]["min_reward"] = form_int(
            "rob_min",
            economy["rob"]["min_reward"]
        )
        economy["rob"]["max_reward"] = form_int(
            "rob_max",
            economy["rob"]["max_reward"]
        )
        economy["rob"]["fail_loss"] = form_int(
            "rob_loss",
            economy["rob"]["fail_loss"]
        )
        economy["rob"]["cooldown"] = form_int(
            "rob_cooldown",
            economy["rob"]["cooldown"]
        )

        economy["blackjack"]["min_bet"] = form_int(
            "blackjack_min",
            economy["blackjack"]["min_bet"]
        )
        economy["blackjack"]["max_bet"] = form_int(
            "blackjack_max",
            economy["blackjack"]["max_bet"]
        )
        economy["blackjack"]["cooldown"] = form_int(
            "blackjack_cooldown",
            economy["blackjack"]["cooldown"]
        )

        economy["roulette"]["min_bet"] = form_int(
            "roulette_min",
            economy["roulette"]["min_bet"]
        )
        economy["roulette"]["max_bet"] = form_int(
            "roulette_max",
            economy["roulette"]["max_bet"]
        )
        economy["roulette"]["cooldown"] = form_int(
            "roulette_cooldown",
            economy["roulette"]["cooldown"]
        )

        for game in ("crime", "slut", "horse_races", "coin_flip"):
            payout_settings = economy["casino_payouts"].setdefault(game, {"min_payout": 0, "max_payout": 0})
            payout_settings["min_payout"] = form_int(f"{game}_min_payout", payout_settings.get("min_payout", 0), 0)
            payout_settings["max_payout"] = form_int(f"{game}_max_payout", payout_settings.get("max_payout", 0), 0)
            payout_settings["max_payout"] = max(payout_settings["min_payout"], payout_settings["max_payout"])
        economy["daily"]["reward"] = form_int(
            "daily_reward",
            economy["daily"]["reward"]
        )
        economy["daily"]["cooldown"] = form_int(
            "daily_cooldown",
            economy["daily"]["cooldown"]
        )

        economy["weekly"]["reward"] = form_int(
            "weekly_reward",
            economy["weekly"]["reward"]
        )
        economy["weekly"]["cooldown"] = form_int(
            "weekly_cooldown",
            economy["weekly"]["cooldown"]
        )

        economy["bank"]["max_storage"] = form_int(
            "bank_storage",
            economy["bank"]["max_storage"]
        )
        economy["bank"]["interest_rate"] = form_int(
            "bank_interest",
            economy["bank"]["interest_rate"]
        )
        economy["bank"]["interest_cooldown"] = form_int(
            "bank_interest_cooldown",
            economy["bank"]["interest_cooldown"]
        )

        # Keep min/max pairs valid.
        economy["work"]["max_reward"] = max(
            economy["work"]["min_reward"],
            economy["work"]["max_reward"]
        )
        economy["crime"]["max_reward"] = max(
            economy["crime"]["min_reward"],
            economy["crime"]["max_reward"]
        )
        economy["rob"]["max_reward"] = max(
            economy["rob"]["min_reward"],
            economy["rob"]["max_reward"]
        )
        economy["blackjack"]["max_bet"] = max(
            economy["blackjack"]["min_bet"],
            economy["blackjack"]["max_bet"]
        )
        economy["roulette"]["max_bet"] = max(
            economy["roulette"]["min_bet"],
            economy["roulette"]["max_bet"]
        )

        with open(economy_path, "w", encoding="utf-8") as file:
            json.dump(
                economy,
                file,
                indent=4,
                ensure_ascii=False
            )

        apply_result = save_and_apply_feature(
            "economy",
            economy
        )

        if apply_result and apply_result.get("ok"):
            flash(
                "Economy settings saved for this Discord server.",
                "success"
            )
        else:
            flash(
                "Economy settings saved locally, but bot sync failed: "
                + str(
                    (apply_result or {}).get(
                        "error",
                        "Unknown error"
                    )
                ),
                "warning"
            )

        return redirect(url_for("economy"))

    return render_template(
        "economy.html",
        economy=economy
    )


@app.route("/welcome", methods=["GET", "POST"])
def welcome():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    welcome_path = guild_feature_path(WELCOME_FILE, guild_id)

    default_welcome = {
        "guild_id": guild_id,
        "enabled": False,
        "channel": "",
        "channel_id": "",
        "message": "Welcome {user} to {server}!",
        "image_url": "",
        "banner_url": "",
        "button": {
            "enabled": False,
            "text": "Open Dashboard",
            "url": ""
        },
        "dm": {
            "enabled": False,
            "message": "Welcome to {server}!"
        }
    }

    welcome = load_or_create_json(
        welcome_path,
        default_welcome
    )

    if not isinstance(welcome.get("button"), dict):
        welcome["button"] = {}
    if not isinstance(welcome.get("dm"), dict):
        welcome["dm"] = {}

    for key, value in default_welcome.items():
        if key in {"button", "dm"}:
            continue
        welcome.setdefault(key, value)

    for key, value in default_welcome["button"].items():
        welcome["button"].setdefault(key, value)

    for key, value in default_welcome["dm"].items():
        welcome["dm"].setdefault(key, value)

    welcome["guild_id"] = guild_id

    if request.method == "POST":
        welcome["enabled"] = "enabled" in request.form

        channel_id = str(
            request.form.get(
                "channel",
                request.form.get("channel_id", "")
            )
        ).strip()
        welcome["channel"] = channel_id
        welcome["channel_id"] = channel_id

        welcome["message"] = request.form.get(
            "message",
            welcome.get("message", "")
        )
        welcome["image_url"] = request.form.get(
            "image_url",
            ""
        ).strip()
        welcome["banner_url"] = request.form.get(
            "banner_url",
            ""
        ).strip()

        welcome["button"]["enabled"] = (
            "button_enabled" in request.form
        )
        welcome["button"]["text"] = request.form.get(
            "button_text",
            welcome["button"].get("text", "")
        ).strip()
        welcome["button"]["url"] = request.form.get(
            "button_url",
            ""
        ).strip()

        welcome["dm"]["enabled"] = (
            "dm_enabled" in request.form
        )
        welcome["dm"]["message"] = request.form.get(
            "dm_message",
            welcome["dm"].get("message", "")
        )

        with open(welcome_path, "w", encoding="utf-8") as file:
            json.dump(
                welcome,
                file,
                indent=4,
                ensure_ascii=False
            )

        apply_result = save_and_apply_feature(
            "welcome",
            welcome
        )

        if apply_result and apply_result.get("ok"):
            flash(
                "Welcome settings saved and published for this Discord server.",
                "success"
            )
        else:
            flash(
                "Welcome settings saved, but publishing failed: "
                + str(
                    (apply_result or {}).get(
                        "error",
                        "Unknown error"
                    )
                ),
                "warning"
            )

        return redirect(url_for("welcome"))

    return render_template(
        "welcome.html",
        welcome=welcome
    )


@app.route("/tickets", methods=["GET", "POST"])
def tickets():
    default_ticket = {
        "enabled": True,
        "guild_id": "",
        "ticket_channel": "",
        "panel_message_id": "",
        "selection_type": "buttons",
        "option_count": 0,
        "panel": {
            "title": "🎟 Open a Ticket",
            "description": "Select the type of ticket you want to open.",
            "color": "991111",
            "placeholder": "Choose a ticket type...",
            "footer": "DayZ Discord Bot Support",
            "image_url": "",
            "thumbnail_url": ""
        },
        "settings": {
            "close_message": "🔒 This ticket is now being closed.",
            "delete_after_close": True
        },
        "options": []
    }

    try:
        with open(guild_feature_path(TICKET_FILE), "r", encoding="utf-8") as file:
            ticket = json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        ticket = default_ticket.copy()

    if not isinstance(ticket, dict):
        ticket = default_ticket.copy()

    ticket.setdefault("enabled", True)
    ticket.setdefault("guild_id", "")
    ticket.setdefault("ticket_channel", "")
    ticket.setdefault("panel_message_id", "")
    ticket.setdefault("selection_type", "buttons")
    ticket.setdefault("option_count", 0)
    ticket.setdefault("panel", {})
    ticket.setdefault("settings", {})
    ticket.setdefault("options", [])

    panel = ticket["panel"]
    panel.setdefault("title", "🎟 Open a Ticket")
    panel.setdefault(
        "description",
        "Select the type of ticket you want to open."
    )
    panel.setdefault("color", "991111")
    panel.setdefault("placeholder", "Choose a ticket type...")
    panel.setdefault("footer", "DayZ Discord Bot Support")
    panel.setdefault("image_url", "")
    panel.setdefault("thumbnail_url", "")

    settings = ticket["settings"]
    settings.setdefault(
        "close_message",
        "🔒 This ticket is now being closed."
    )
    settings.setdefault("delete_after_close", True)

    if not isinstance(ticket["options"], list):
        ticket["options"] = []

    # Legacy cleanup: ticket channel names are controlled by bot.py now.
    for option in ticket["options"]:
        if isinstance(option, dict):
            option.pop("channel_prefix", None)

    if request.method == "POST":
        guild_id = str(session.get("selected_guild_id", "")).strip()
        save_dashboard_snapshot(
            "tickets",
            guild_id,
            ticket,
            action="before change"
        )

        ticket["enabled"] = "enabled" in request.form
        ticket["guild_id"] = str(
            session.get("selected_guild_id", "")
        )
        ticket["ticket_channel"] = request.form.get(
            "ticket_channel",
            ""
        ).strip()

        selection_type = request.form.get(
            "selection_type",
            "buttons"
        ).strip().lower()

        if selection_type not in {"buttons", "dropdown"}:
            selection_type = "buttons"

        ticket["selection_type"] = selection_type

        panel["title"] = request.form.get(
            "panel_title",
            "🎟 Open a Ticket"
        ).strip()

        panel["description"] = request.form.get(
            "panel_description",
            "Select the type of ticket you want to open."
        ).strip()

        panel["color"] = request.form.get(
            "panel_color",
            "991111"
        ).replace("#", "").strip()

        panel["placeholder"] = request.form.get(
            "panel_placeholder",
            "Choose a ticket type..."
        ).strip()

        panel["footer"] = request.form.get(
            "panel_footer",
            ""
        ).strip()

        panel["image_url"] = request.form.get(
            "panel_image_url",
            ""
        ).strip()

        panel["thumbnail_url"] = request.form.get(
            "panel_thumbnail_url",
            ""
        ).strip()

        settings["close_message"] = request.form.get(
            "close_message",
            "🔒 This ticket is now being closed."
        ).strip()

        settings["delete_after_close"] = (
            "delete_after_close" in request.form
        )

        try:
            option_count = int(
                request.form.get("option_count", "0")
            )
        except ValueError:
            option_count = 0

        option_count = max(0, min(option_count, 25))

        options = []

        for index in range(option_count):
            name = request.form.get(
                f"option_name_{index}",
                ""
            ).strip()

            if not name:
                continue

            option = {
                "enabled": (
                    f"option_enabled_{index}"
                    in request.form
                ),
                "name": name[:80],
                "emoji": request.form.get(
                    f"option_emoji_{index}",
                    "🎟"
                ).strip(),
                "description": request.form.get(
                    f"option_description_{index}",
                    ""
                ).strip()[:100],
                "button_color": request.form.get(
                    f"option_button_color_{index}",
                    "grey"
                ).strip().lower(),
                "embed_color": request.form.get(
                    f"option_embed_color_{index}",
                    "991111"
                ).replace("#", "").strip(),
                "category_id": request.form.get(
                    f"option_category_id_{index}",
                    ""
                ).strip(),
                "category_name": request.form.get(
                    f"option_category_name_{index}",
                    "Tickets"
                ).strip(),
                "staff_role_id": request.form.get(
                    f"option_staff_role_id_{index}",
                    ""
                ).strip(),
                "opening_message": request.form.get(
                    f"option_opening_message_{index}",
                    (
                        "Welcome {user}. Please explain "
                        "how we can help with your "
                        "{type} ticket."
                    )
                ).strip()
            }

            if option["button_color"] not in {
                "blue",
                "green",
                "red",
                "grey",
                "gray"
            }:
                option["button_color"] = "grey"

            options.append(option)

        ticket["options"] = options
        ticket["option_count"] = len(options)

        for option in ticket["options"]:
            option.pop("channel_prefix", None)

        with open(guild_feature_path(TICKET_FILE), "w", encoding="utf-8") as file:
            json.dump(
                ticket,
                file,
                indent=4,
                ensure_ascii=False
            )

        save_dashboard_snapshot(
            "tickets",
            str(session.get("selected_guild_id", "")).strip(),
            ticket,
            action="saved changes"
        )

        apply_result = save_and_apply_feature("tickets", ticket)

        if apply_result and apply_result.get("ok"):
            flash(
                "Ticket settings saved and published.",
                "success"
            )
        else:
            error_message = (
                apply_result or {}
            ).get(
                "error",
                "Discord could not be updated."
            )

            flash(
                f"Ticket settings saved, but publishing failed: {error_message}",
                "warning"
            )

        return redirect(url_for("tickets"))

    return render_template(
        "tickets.html",
        ticket=ticket
    )


@app.route("/moderation", methods=["GET", "POST"])
def moderation():
    guild_id = str(
        session.get("selected_guild_id", "")
    ).strip()

    if not guild_id:
        return redirect(url_for("servers"))

    default_settings = {
        "enabled": False,
        "log_channel": "",
        "automod": {
            "enabled": False,
            "anti_spam": False,
            "anti_discord_links": False,
            "word_filter": False,
            "banned_words": []
        },
        "warnings": {
            "enabled": True,
            "max_warnings": 3
        },
        "kick": {
            "enabled": False
        },
        "ban": {
            "enabled": False
        },
        "mute": {
            "enabled": False,
            "duration": 10
        }
    }

    try:
        with open(
            MODERATION_FILE,
            "r",
            encoding="utf-8"
        ) as file:
            moderation_data = json.load(file)
    except (
        FileNotFoundError,
        json.JSONDecodeError,
        OSError
    ):
        moderation_data = {}

    if not isinstance(moderation_data, dict):
        moderation_data = {}

    # Convert the old global format into the new per-server format.
    if "guilds" not in moderation_data:
        old_settings = moderation_data

        moderation_data = {
            "guilds": {}
        }

        if old_settings.get("automod"):
            moderation_data["guilds"][guild_id] = old_settings

    guilds = moderation_data.setdefault("guilds", {})

    if not isinstance(guilds, dict):
        guilds = {}
        moderation_data["guilds"] = guilds

    moderation = guilds.setdefault(
        guild_id,
        default_settings.copy()
    )

    if not isinstance(moderation, dict):
        moderation = default_settings.copy()
        guilds[guild_id] = moderation

    moderation.setdefault("enabled", False)
    moderation.setdefault("log_channel", "")
    moderation.setdefault("automod", {})
    moderation.setdefault("warnings", {})
    moderation.setdefault("kick", {})
    moderation.setdefault("ban", {})
    moderation.setdefault("mute", {})

    automod = moderation["automod"]
    automod.setdefault("enabled", False)
    automod.setdefault("anti_spam", False)

    # Migrate the old anti_links setting.
    automod.setdefault(
        "anti_discord_links",
        automod.get("anti_links", False)
    )

    automod.pop("anti_links", None)

    automod.setdefault("word_filter", False)
    automod.setdefault("banned_words", [])
    automod.setdefault("allowed_discord_invites", [])

    if not isinstance(
        automod.get("banned_words"),
        list
    ):
        automod["banned_words"] = []
    
    if not isinstance(
        automod.get("allowed_discord_invites"),
        list
    ):
        automod["allowed_discord_invites"] = []  

    warnings = moderation["warnings"]
    warnings.setdefault("enabled", True)
    warnings.setdefault("max_warnings", 3)

    moderation["kick"].setdefault("enabled", False)
    moderation["ban"].setdefault("enabled", False)

    mute = moderation["mute"]
    mute.setdefault("enabled", False)
    mute.setdefault("duration", 10)

    if request.method == "POST":
        moderation["enabled"] = (
            "enabled" in request.form
        )

        moderation["log_channel"] = request.form.get(
            "log_channel",
            ""
        ).strip()

        automod["enabled"] = (
            "automod" in request.form
        )

        automod["anti_spam"] = (
            "anti_spam" in request.form
        )

        automod["anti_discord_links"] = (
            "anti_discord_links" in request.form
        )

        automod["word_filter"] = (
            "word_filter" in request.form
        )

        banned_words_text = request.form.get(
            "banned_words",
            ""
        )

        # Allow one word per line or comma-separated words.
        raw_words = banned_words_text.replace(
            "\r",
            "\n"
        ).replace(
            ",",
            "\n"
        ).split("\n")

        banned_words = []
        seen_words = set()

        for raw_word in raw_words:
            word = raw_word.strip().lower()

            if not word:
                continue

            if word in seen_words:
                continue

            seen_words.add(word)
            banned_words.append(word[:100])

        automod["banned_words"] = banned_words[:200]
        allowed_invites_text = request.form.get(
            "allowed_discord_invites",
            ""
        )

        raw_invites = allowed_invites_text.replace(
            "\r",
            "\n"
        ).replace(
            ",",
            "\n"
        ).split("\n")

        allowed_invites = []
        seen_invites = set()

        for raw_invite in raw_invites:
            invite = raw_invite.strip().lower()

            if not invite:
                continue

            invite = invite.replace(
                "https://",
                ""
            ).replace(
                "http://",
                ""
            ).replace(
                "www.",
                ""
            ).rstrip("/")

            if invite in seen_invites:
                continue

            if not (
                invite.startswith("discord.gg/")
                or invite.startswith(
                    "discord.com/invite/"
                )
                or invite.startswith(
                    "discordapp.com/invite/"
                )
            ):
                continue

            seen_invites.add(invite)
            allowed_invites.append(invite[:200])

        automod["allowed_discord_invites"] = (
            allowed_invites[:100]
        )

        warnings["enabled"] = (
            "warnings" in request.form
        )

        try:
            warnings["max_warnings"] = max(
                1,
                int(
                    request.form.get(
                        "max_warnings",
                        "3"
                    )
                )
            )
        except ValueError:
            warnings["max_warnings"] = 3

        moderation["kick"]["enabled"] = (
            "kick" in request.form
        )

        moderation["ban"]["enabled"] = (
            "ban" in request.form
        )

        mute["enabled"] = (
            "mute" in request.form
        )

        try:
            mute["duration"] = max(
                1,
                int(
                    request.form.get(
                        "mute_duration",
                        "10"
                    )
                )
            )
        except ValueError:
            mute["duration"] = 10

        guilds[guild_id] = moderation

        with open(
            MODERATION_FILE,
            "w",
            encoding="utf-8"
        ) as file:
            json.dump(
                moderation_data,
                file,
                indent=4,
                ensure_ascii=False
            )

        apply_result = save_and_apply_feature(
            "moderation",
            moderation_data
        )

        if not apply_result.get("ok"):
            flash(
                f"Moderation settings were saved locally, but the bot update failed: "
                f"{apply_result.get('error', 'Unknown error')}",
                "warning"
            )
        else:
            flash(
                "Moderation settings saved for this server.",
                "success"
            )

        return redirect(url_for("moderation"))

    return render_template(
        "moderation.html",
        moderation=moderation,
        banned_words_text="\n".join(
            automod.get("banned_words", [])
        ),
        allowed_invites_text="\n".join(
            automod.get(
                "allowed_discord_invites",
                []
            )
        ),
        selected_guild_id=guild_id
    )
@app.route("/command-settings", methods=["GET", "POST"])
def command_settings():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id:
        return redirect(url_for("servers"))
    commands_data = bot_api_get("/api/commands") or {"prefix_commands": [], "slash_commands": []}
    api_rules = bot_api_get(f"/api/command-permissions/{guild_id}") or {}
    saved_rules = api_rules.get("commands", {}) if isinstance(api_rules, dict) else {}
    channels = api_json(f"/api/guild/{guild_id}/channels", [])
    roles = api_json(f"/api/guild/{guild_id}/roles", [])
    channels = [c for c in channels if c.get("type") in {"text", "news", "public_thread", "private_thread", "forum", "media"}]
    roles = [r for r in roles if str(r.get("id", "")).isdigit()]
    all_commands, seen = [], set()
    for command_type in ("slash_commands", "prefix_commands"):
        for item in commands_data.get(command_type, []):
            name = str(item.get("name", "")).strip()
            key = name.lower()
            if not key or key in seen:
                continue
            seen.add(key)
            all_commands.append({"name": name, "key": key,
                "description": item.get("description", "No description"),
                "type": "slash" if command_type == "slash_commands" else "prefix"})
    protected_staff_commands = {
        "ban", "kick", "mute", "unmute", "timeout", "untimeout", "purge", "clear",
        "warn", "warnings", "clearwarnings", "announce", "announcement", "giveaway",
        "reroll", "embed", "setup", "config", "settings", "reactionrole", "reactionroles",
        "ticketpanel", "sync", "reload", "shutdown", "addmoney", "removemoney",
        "economywipe", "add-money-role", "roleadd", "roleremove",
    }
    if request.method == "POST":
        new_rules = {}
        for command in all_commands:
            key = command["key"]
            access = request.form.get(f"access_{key}", "everyone")
            if access not in {"everyone", "staff", "roles"}:
                access = "everyone"
            if key in protected_staff_commands and access == "everyone":
                access = "staff"
            new_rules[key] = {
                "enabled": request.form.get(f"enabled_{key}") == "on",
                "access": access,
                "role_ids": request.form.getlist(f"roles_{key}"),
                "channel_ids": request.form.getlist(f"channels_{key}"),
            }
        result = bot_api_post(f"/api/command-permissions/{guild_id}", {"commands": new_rules})
        if result and result.get("ok"):
            flash("Command settings saved and applied to the bot for this server.", "success")
        else:
            flash("Could not apply command settings: " + str((result or {}).get("error", "Bot API unavailable")), "error")
        return redirect(url_for("command_settings"))
    member_commands, admin_commands = [], []
    for command in all_commands:
        raw = saved_rules.get(command["key"], {})
        if isinstance(raw, str):
            raw = {"enabled": raw != "disabled", "access": "staff" if raw == "staff" else "everyone"}
        if not isinstance(raw, dict):
            raw = {}
        command["enabled"] = bool(raw.get("enabled", True))
        command["access"] = raw.get("access", "staff" if command["key"] in protected_staff_commands else "everyone")
        command["role_ids"] = [str(v) for v in raw.get("role_ids", [])]
        command["channel_ids"] = [str(v) for v in raw.get("channel_ids", [])]
        command["protected"] = command["key"] in protected_staff_commands
        (admin_commands if command["protected"] else member_commands).append(command)
    member_commands.sort(key=lambda item: item["name"])
    admin_commands.sort(key=lambda item: item["name"])
    return render_template("command_settings.html", member_commands=member_commands,
        admin_commands=admin_commands, channels=channels, roles=roles, selected_guild_id=guild_id)


@app.route("/settings", methods=["GET", "POST"])
def settings():

    with open(DASHBOARD_FILE, "r", encoding="utf-8") as file:
        dashboard = json.load(file)


    if request.method == "POST":

        dashboard["bot_name"] = request.form["bot_name"]
        dashboard["logo"] = request.form["logo"]
        dashboard["title"] = request.form["title"]
        dashboard["subtitle"] = request.form["subtitle"]
        dashboard["status"] = request.form["status"]
        dashboard["servers"] = request.form["servers"]
        dashboard["commands"] = request.form["commands"]
        dashboard["owner"] = request.form["owner"]


        with open(DASHBOARD_FILE, "w", encoding="utf-8") as file:
            json.dump(dashboard, file, indent=4)

        apply_result = save_and_apply_feature("settings", dashboard)


    return render_template(
    "settings.html",
    dashboard=dashboard
)
@app.route(
    "/sticky-messages",
    methods=["GET", "POST"]
)
def sticky_messages():
    guild_id = str(
        session.get(
            "selected_guild_id",
            ""
        )
    ).strip()

    if not guild_id:
        return redirect(
            url_for("servers")
        )

    sticky_data = load_or_create_json(
        STICKY_FILE,
        {
            "guilds": {}
        }
    )

    guilds = sticky_data.setdefault(
        "guilds",
        {}
    )

    guild_settings = guilds.setdefault(
        guild_id,
        {
            "channels": {}
        }
    )

    channels = guild_settings.setdefault(
        "channels",
        {}
    )

    if not isinstance(channels, dict):
        channels = {}
        guild_settings["channels"] = channels

    if request.method == "POST":
        action = request.form.get(
            "action",
            "save"
        ).strip().lower()

        channel_id = request.form.get(
            "channel_id",
            ""
        ).strip()

        if action == "delete":
            if channel_id:
                channels.pop(
                    channel_id,
                    None
                )

                guilds[guild_id] = guild_settings

                with open(
                    STICKY_FILE,
                    "w",
                    encoding="utf-8"
                ) as file:
                    json.dump(
                        sticky_data,
                        file,
                        indent=4,
                        ensure_ascii=False
                    )

                flash(
                    "Sticky message removed.",
                    "success"
                )

            return redirect(
                url_for("sticky_messages")
            )

        message_text = request.form.get(
            "message",
            ""
        ).strip()

        enabled = (
            "enabled"
            in request.form
        )

        if not channel_id:
            flash(
                "Please select a Discord channel.",
                "warning"
            )

            return redirect(
                url_for("sticky_messages")
            )

        if not message_text:
            flash(
                "Please enter a sticky message.",
                "warning"
            )

            return redirect(
                url_for("sticky_messages")
            )

        existing_settings = channels.get(
            channel_id,
            {}
        )

        channels[channel_id] = {
            "enabled": enabled,
            "message": message_text[:2000],
            "message_id": existing_settings.get(
                "message_id"
            )
        }

        guild_settings["channels"] = channels
        guilds[guild_id] = guild_settings

        with open(
            STICKY_FILE,
            "w",
            encoding="utf-8"
        ) as file:
            json.dump(
                sticky_data,
                file,
                indent=4,
                ensure_ascii=False
            )

        flash(
            "Sticky message saved for this server.",
            "success"
        )

        return redirect(
            url_for("sticky_messages")
        )

    return render_template(
        "sticky_messages.html",
        sticky_settings=guild_settings,
        sticky_channels=channels,
        selected_guild_id=guild_id
    )
# =========================================================
# AUTO ANNOUNCEMENTS
# =========================================================

@app.route(
    "/auto-announcements",
    methods=["GET", "POST"]
)
def auto_announcements():
    guild_id = str(
        session.get(
            "selected_guild_id",
            ""
        )
    ).strip()

    if not guild_id:
        return redirect(
            url_for("servers")
        )

    announcements_data = load_or_create_json(
        ANNOUNCEMENTS_FILE,
        {
            "guilds": {}
        }
    )

    guilds = announcements_data.setdefault(
        "guilds",
        {}
    )

    guild_settings = guilds.setdefault(
        guild_id,
        {
            "enabled": True,
            "announcements": []
        }
    )

    guild_settings.setdefault(
        "enabled",
        True
    )

    announcements = guild_settings.setdefault(
        "announcements",
        []
    )

    if not isinstance(announcements, list):
        announcements = []
        guild_settings["announcements"] = announcements

    if request.method == "POST":
        action = request.form.get(
            "action",
            "save"
        ).strip().lower()

        announcement_id = request.form.get(
            "announcement_id",
            ""
        ).strip()

        # Delete announcement
        if action == "delete":
            guild_settings["announcements"] = [
                announcement
                for announcement in announcements
                if str(
                    announcement.get(
                        "id",
                        ""
                    )
                ) != announcement_id
            ]

            guilds[guild_id] = guild_settings

            with open(
                ANNOUNCEMENTS_FILE,
                "w",
                encoding="utf-8"
            ) as file:
                json.dump(
                    announcements_data,
                    file,
                    indent=4,
                    ensure_ascii=False
                )

            flash(
                "Auto announcement deleted.",
                "success"
            )

            return redirect(
                url_for("auto_announcements")
            )

        channel_id = request.form.get(
            "channel_id",
            ""
        ).strip()

        message_text = request.form.get(
            "message",
            ""
        ).strip()

        try:
            interval_minutes = max(
                1,
                int(
                    request.form.get(
                        "interval_minutes",
                        "60"
                    )
                )
            )
        except ValueError:
            interval_minutes = 60

        interval_seconds = (
            interval_minutes * 60
        )

        enabled = (
            "enabled"
            in request.form
        )

        if not channel_id:
            flash(
                "Please select a Discord channel.",
                "warning"
            )

            return redirect(
                url_for("auto_announcements")
            )

        if not message_text:
            flash(
                "Please enter an announcement message.",
                "warning"
            )

            return redirect(
                url_for("auto_announcements")
            )

        existing_announcement = None

        for announcement in announcements:
            if str(
                announcement.get(
                    "id",
                    ""
                )
            ) == announcement_id:
                existing_announcement = announcement
                break

        if existing_announcement:
            existing_announcement.update({
                "enabled": enabled,
                "channel_id": channel_id,
                "message": message_text[:2000],
                "interval": interval_seconds
            })

        else:
            announcements.append({
                "id": secrets.token_hex(8),
                "enabled": enabled,
                "channel_id": channel_id,
                "message": message_text[:2000],
                "interval": interval_seconds,
                "last_sent": 0
            })

        guild_settings["announcements"] = announcements
        guilds[guild_id] = guild_settings

        with open(
            ANNOUNCEMENTS_FILE,
            "w",
            encoding="utf-8"
        ) as file:
            json.dump(
                announcements_data,
                file,
                indent=4,
                ensure_ascii=False
            )

        flash(
            "Auto announcement saved.",
            "success"
        )

        return redirect(
            url_for("auto_announcements")
        )

    return render_template(
        "auto_announcements.html",
        announcement_settings=guild_settings,
        announcements=announcements,
        selected_guild_id=guild_id
    )
# =========================================================
# REMINDERS
# =========================================================

@app.route(
    "/reminders",
    methods=["GET", "POST"]
)
def reminders():
    guild_id = str(
        session.get(
            "selected_guild_id",
            ""
        )
    ).strip()

    if not guild_id:
        return redirect(
            url_for("servers")
        )

    reminder_data = load_or_create_json(
        REMINDERS_FILE,
        {
            "reminders": []
        }
    )

    reminders = reminder_data.setdefault(
        "reminders",
        []
    )

    guild_reminders = [
        reminder
        for reminder in reminders
        if reminder.get("guild_id") == guild_id
    ]

    return render_template(
        "reminders.html",
        reminders=guild_reminders,
        selected_guild_id=guild_id
    )
# =========================================================
# ROLE MANAGER
# =========================================================

@app.route("/role-manager")
def role_manager():
    guild_id = str(
        session.get(
            "selected_guild_id",
            ""
        )
    ).strip()

    if not guild_id:
        return redirect(
            url_for("servers")
        )

    return render_template(
        "role_manager.html",
        selected_guild_id=guild_id
    )
# =========================================================
# LOGS
# =========================================================

@app.route(
    "/logs",
    methods=["GET", "POST"]
)
def logs():
    guild_id = str(
        session.get(
            "selected_guild_id",
            ""
        )
    ).strip()

    if not guild_id:
        return redirect(
            url_for("servers")
        )

    if request.method == "POST":
        action = request.form.get("action", "").strip().lower()
        if action == "clear":
            result = bot_api_post(f"/api/logs/{guild_id}/clear", {})
            if not isinstance(result, dict) or not result.get("ok"):
                flash(
                    (result or {}).get("error", "The bot could not clear this server's logs."),
                    "error"
                )
            else:
                flash("Logs cleared for this server.", "success")
            return redirect(url_for("logs"))

    logs_response = bot_api_get(f"/api/logs/{guild_id}")
    if not isinstance(logs_response, dict) or not logs_response.get("ok"):
        flash(
            (logs_response or {}).get("error", "Could not load logs from the Discord bot."),
            "error"
        )
        guild_logs = []
    else:
        guild_logs = logs_response.get("logs", [])
        if not isinstance(guild_logs, list):
            guild_logs = []

    guild_logs = sorted(
        guild_logs,
        key=lambda item: float(
            item.get(
                "timestamp",
                0
            )
        ),
        reverse=True
    )

    return render_template(
        "logs.html",
        logs=guild_logs,
        selected_guild_id=guild_id
    )
# =========================
# EMBED BUILDER
# =========================

@app.route("/embeds", methods=["GET", "POST"])
def embeds():

    if not os.path.exists(guild_feature_path(EMBED_FILE)):

        embed = {
            "enabled": False,
            "channel_id": "",
            "title": "",
            "description": "",
            "color": "#ff0000",
            "footer": "",
            "thumbnail": "",
            "image": ""
        }

        with open(guild_feature_path(EMBED_FILE), "w", encoding="utf-8") as file:
            json.dump(embed, file, indent=4)

        save_and_apply_feature("embeds", embed)


    with open(guild_feature_path(EMBED_FILE), "r", encoding="utf-8") as file:
        embed = json.load(file)



    if request.method == "POST":
        guild_id = str(session.get("selected_guild_id", "")).strip()
        save_dashboard_snapshot(
            "embeds",
            guild_id,
            embed,
            action="before change"
        )

        embed["enabled"] = "enabled" in request.form

        embed["channel_id"] = request.form.get(
            "channel_id",
            ""
        )

        embed["title"] = request.form.get(
            "title",
            ""
        )

        embed["description"] = request.form.get(
            "description",
            ""
        )

        embed["color"] = request.form.get(
            "color",
            "#ff0000"
        )

        embed["footer"] = request.form.get(
            "footer",
            ""
        )

        embed["thumbnail"] = request.form.get(
            "thumbnail",
            ""
        )

        embed["image"] = request.form.get(
            "image",
            ""
        )


        with open(guild_feature_path(EMBED_FILE), "w", encoding="utf-8") as file:
            json.dump(embed, file, indent=4)

        save_dashboard_snapshot(
            "embeds",
            str(session.get("selected_guild_id", "")).strip(),
            embed,
            action="saved changes"
        )

        apply_result = save_and_apply_feature("embeds", embed)
        if not apply_result.get("ok"):
            flash(
                f"Embed settings were saved locally, but the bot update failed: "
                f"{apply_result.get('error', 'Unknown error')}",
                "warning"
            )


    return render_template(
        "embeds.html",
        embed=embed
    )



@app.route("/reaction-roles", methods=["GET", "POST"])
def reaction_roles():

    if not os.path.exists(guild_feature_path(REACTION_ROLE_FILE)):

        roles = {

            "enabled": False,

            "channel_id": "",

            "message_id": "",

            "roles": []

        }


        with open(guild_feature_path(REACTION_ROLE_FILE), "w", encoding="utf-8") as file:
            json.dump(roles, file, indent=4)


    with open(guild_feature_path(REACTION_ROLE_FILE), "r", encoding="utf-8") as file:
        roles = json.load(file)


    if request.method == "POST":

        roles["enabled"] = "enabled" in request.form

        roles["channel_id"] = request.form.get(
            "channel_id",
            ""
        )

        roles["message_id"] = request.form.get(
            "message_id",
            ""
        )

        emoji = request.form.get(
            "emoji",
            ""
        )

        role_id = request.form.get(
            "role_id",
            ""
        )


        if emoji and role_id:
            roles["roles"].append({
                "emoji": emoji,
                "role_id": role_id
            })


        with open(guild_feature_path(REACTION_ROLE_FILE), "w", encoding="utf-8") as file:
            json.dump(
                roles,
                file,
                indent=4
            )

        apply_result = save_and_apply_feature("reaction_roles", roles)


    return render_template(
        "reaction_roles.html",
        roles=roles
    )
    
    
    
@app.route("/polls", methods=["GET", "POST"])
def polls():
    poll_data = load_or_create_json(guild_feature_path(POLL_FILE), {
        "channel_id": "",
        "title": "📊 Poll",
        "question": "",
        "color": "#5865F2",
        "footer": "",
        "message_id": ""
    })

    if request.method == "POST":
        poll_data["channel_id"] = request.form.get("channel_id", "").strip()
        poll_data["title"] = request.form.get("title", "📊 Poll").strip()
        poll_data["question"] = request.form.get("question", "").strip()
        poll_data["color"] = request.form.get("color", "#5865F2")
        poll_data["footer"] = request.form.get("footer", "").strip()
        poll_data["guild_id"] = str(session.get("selected_guild_id", ""))

        with open(guild_feature_path(POLL_FILE), "w", encoding="utf-8") as file:
            json.dump(poll_data, file, indent=4, ensure_ascii=False)

        result = save_and_apply_feature("polls", poll_data)
        if not result or not result.get("ok"):
            error = (result or {}).get("error", "The bot could not publish the poll.")
            return render_template("polls.html", poll=poll_data, publish_error=error), 400

        return redirect(url_for("polls", published="1"))

    return render_template("polls.html", poll=poll_data)


@app.route("/giveaways", methods=["GET", "POST"])
def giveaways():
    giveaway_data = load_or_create_json(guild_feature_path(GIVEAWAY_FILE), {
        "channel_id": "",
        "title": "🎉 Giveaway",
        "prize": "",
        "duration_seconds": 3600,
        "winner_count": 1,
        "color": "#F1C40F",
        "footer": "",
        "image_url": "",
        "message_id": ""
    })

    if request.method == "POST":
        giveaway_data["channel_id"] = request.form.get("channel_id", "").strip()
        giveaway_data["title"] = request.form.get("title", "🎉 Giveaway").strip()
        giveaway_data["prize"] = request.form.get("prize", "").strip()
        giveaway_data["duration_seconds"] = max(10, int(request.form.get("duration_seconds", 3600)))
        giveaway_data["winner_count"] = max(1, int(request.form.get("winner_count", 1)))
        giveaway_data["color"] = request.form.get("color", "#F1C40F")
        giveaway_data["footer"] = request.form.get("footer", "").strip()
        giveaway_data["image_url"] = request.form.get("image_url", "").strip()
        giveaway_data["guild_id"] = str(session.get("selected_guild_id", ""))

        with open(guild_feature_path(GIVEAWAY_FILE), "w", encoding="utf-8") as file:
            json.dump(giveaway_data, file, indent=4, ensure_ascii=False)

        result = save_and_apply_feature("giveaways", giveaway_data)
        if not result or not result.get("ok"):
            error = (result or {}).get("error", "The bot could not start the giveaway.")
            return render_template(
                "giveaways.html", giveaway=giveaway_data, publish_error=error
            ), 400

        return redirect(url_for("giveaways", published="1"))

    return render_template("giveaways.html", giveaway=giveaway_data)


@app.route("/rules", methods=["GET", "POST"])
def rules():

    if not os.path.exists(guild_feature_path(RULES_FILE)):
        rules_data = {
            "menu": {
                "channel_id": "",
                "title": "🏴‍☠️ Pirates Server Rules",
                "description": "Choose a rules section below.",
                "color": "991111",
                "footer": "DayZ Discord Bot Rules",
                "image_url": "",
                "thumbnail_url": ""
            },
            "sections": {}
        }

        with open(guild_feature_path(RULES_FILE), "w", encoding="utf-8") as file:
            json.dump(
                rules_data,
                file,
                indent=4,
                ensure_ascii=False
            )

    with open(guild_feature_path(RULES_FILE), "r", encoding="utf-8") as file:
        rules_data = json.load(file)

    if request.method == "POST":

        action = request.form.get("action", "save")

        guild_id = str(session.get("selected_guild_id", "")).strip()
        save_dashboard_snapshot(
            "rules",
            guild_id,
            rules_data,
            action=f"before {action}"
        )

        menu = rules_data.setdefault("menu", {})
        sections = rules_data.setdefault("sections", {})

        # -------------------------
        # ADD A NEW RULE SECTION
        # -------------------------

        if action == "add_section":

            section_key = request.form.get(
                "new_section_key",
                ""
            ).strip().lower()

            section_key = section_key.replace(" ", "_")

            if section_key and section_key not in sections:
                sections[section_key] = {
                    "button_label": "New Rules",
                    "button_emoji": "📜",
                    "title": "📜 New Rules",
                    "description": "Add your rules here.",
                    "color": "991111",
                    "button_color": "red",
                    "image_url": "",
                    "thumbnail_url": ""
                }

        # -------------------------
        # DELETE A RULE SECTION
        # -------------------------

        elif action == "delete_section":

            section_key = request.form.get(
                "section_key",
                ""
            )

            sections.pop(section_key, None)

        # -------------------------
        # SAVE ALL SETTINGS
        # -------------------------

        else:

            menu["channel_id"] = request.form.get(
                "menu_channel_id",
                ""
            )

            menu["title"] = request.form.get(
                "menu_title",
                "🏴‍☠️ Pirates Server Rules"
            )

            menu["description"] = request.form.get(
                "menu_description",
                ""
            )

            menu["color"] = request.form.get(
                "menu_color",
                "991111"
            ).replace("#", "")

            menu["footer"] = request.form.get(
                "menu_footer",
                ""
            )

            menu["image_url"] = request.form.get(
                "menu_image_url",
                ""
            )

            menu["thumbnail_url"] = request.form.get(
                "menu_thumbnail_url",
                ""
            )

            for section_key, section in sections.items():

                section["button_label"] = request.form.get(
                    f"{section_key}_button_label",
                    section.get(
                        "button_label",
                        section_key.title()
                    )
                )

                section["button_emoji"] = request.form.get(
                    f"{section_key}_button_emoji",
                    section.get("button_emoji", "")
                )

                section["button_color"] = request.form.get(
                    f"{section_key}_button_color",
                    section.get("button_color", "red")
                ).strip().lower()
                if section["button_color"] not in {"blue", "green", "red", "grey"}:
                    section["button_color"] = "red"

                section["title"] = request.form.get(
                    f"{section_key}_title",
                    section.get(
                        "title",
                        section_key.title()
                    )
                )

                section["description"] = request.form.get(
                    f"{section_key}_description",
                    section.get("description", "")
                )

                section["color"] = request.form.get(
                    f"{section_key}_color",
                    section.get("color", "991111")
                ).replace("#", "")

                section["image_url"] = request.form.get(
                    f"{section_key}_image_url",
                    section.get("image_url", "")
                )

                section["thumbnail_url"] = request.form.get(
                    f"{section_key}_thumbnail_url",
                    section.get("thumbnail_url", "")
                )

        with open(guild_feature_path(RULES_FILE), "w", encoding="utf-8") as file:
            json.dump(
                rules_data,
                file,
                indent=4,
                ensure_ascii=False
            )

        save_dashboard_snapshot(
            "rules",
            str(session.get("selected_guild_id", "")).strip(),
            rules_data,
            action=f"saved {action}"
        )

        save_and_apply_feature("rules", rules_data)
        return redirect("/rules")

    return render_template(
        "rules.html",
        rules=rules_data
    )



# =================== DAYZ DASHBOARD ===================
DAYZ_DEFAULTS={"enabled":False,"guild_id":"","server_name":"My DayZ Server","platform":"xbox","map_name":"Chernarus","map_size":15360,"nitrado_api_base":"https://api.nitrado.net","nitrado_service_id":"","nitrado_api_token":"","ftp_host":"","ftp_port":21,"ftp_username":"","ftp_password":"","admin_log_path":"","poll_interval":60,"killfeed_channel":"","deathfeed_channel":"","pvefeed_channel":"","player_activity_channel":"","bounty_channel":"","leaderboard_enabled":False,"leaderboard_channel":"","leaderboard_interval":5,"leaderboard_title":"DayZ Server Leaderboard","heatmap_feed_enabled":False,"heatmap_feed_channel":"","heatmap_interval":5,"server_status_feed_enabled":False,"server_status_feed_channel":"","server_status_feed_interval":1,"killfeed_title":"☠️ DayZ Killfeed","deathfeed_title":"💀 DayZ Deathfeed","embed_color":"991111","show_weapon":True,"show_distance":True,"show_location":True,"show_hitfeed_location":False,"pay_per_kill_enabled":False,"pay_per_kill":25,"minimum_bounty":100,"maximum_bounty":10000,"maximum_active_bounty":30000,"auto_bounty_enabled":False,"auto_bounty_killstreak":5,"auto_bounty_amount":250,"auto_bounty_increment":100,"auto_bounty_max":5000,"factions":[]}

def load_dayz_settings():
    gid=str(session.get("selected_guild_id",""))
    if not gid:return "",DAYZ_DEFAULTS.copy()
    s=DAYZ_DEFAULTS.copy();s["guild_id"]=gid;remote=bot_api_get(f"/api/dashboard/settings/dayz/{gid}") or {}
    if isinstance(remote,dict) and isinstance(remote.get("settings"),dict):s.update(remote["settings"])
    s.setdefault("dayz_server_id", "legacy-default")
    return gid,s

def save_dayz_settings(s):
    result=save_and_apply_feature("dayz",s)
    if result and result.get("ok"):
        flash(result.get("message","DayZ settings saved."),"success")
    elif result and result.get("saved"):
        flash(
            "DayZ settings were saved, but the bot could not confirm applying them. "
            "They are stored; check the bot service and retry apply. "
            + result.get("error",""),
            "warning",
        )
    else:
        flash(f"DayZ settings could not be saved: {(result or {}).get('error','Unknown error')}","warning")
    return result

def require_dayz_guild():
    gid,s=load_dayz_settings()
    if not gid:return None,None
    if not can_manage_guild(gid):abort(403)
    return gid,s

@app.route("/validators")
@login_required
def file_validators():
    """Client-side JSON and XML validation tools."""
    return render_template("validators.html")


@app.route("/integrations")
def integrations():
    """Show the available dashboard integrations."""
    return render_template("integrations.html")


@app.route("/integrations/dayz")
def dayz_overview():
    gid,s=require_dayz_guild()
    if not gid:return redirect(url_for("servers"))
    return render_template("dayz/overview.html",dayz=s,dayz_tab="overview")

@app.route("/integrations/dayz/connection",methods=["GET","POST"])
def dayz_connection():
    gid,s=require_dayz_guild()
    if not gid:return redirect(url_for("servers"))
    profiles_response = bot_api_get(f"/api/dashboard/dayz/{gid}/servers") or {}
    profiles = profiles_response.get("profiles", []) if isinstance(profiles_response, dict) else []
    if request.method=="POST":
        profile_action = request.form.get("profile_action", "update").strip()
        if profile_action == "select":
            result = bot_api_post(f"/api/dashboard/dayz/{gid}/servers", {
                "action": "select", "profile_id": request.form.get("profile_id", "")
            })
            flash("DayZ server selected." if result.get("ok") else result.get("error", "Could not select that DayZ server."), "success" if result.get("ok") else "warning")
            return redirect(url_for("dayz_connection"))
        s.update({"enabled":"enabled" in request.form,"guild_id":gid,"server_name":request.form.get("server_name","My DayZ Server").strip(),"platform":request.form.get("platform","xbox").strip(),"map_name":request.form.get("map_name","Chernarus").strip(),"nitrado_service_id":request.form.get("nitrado_service_id","").strip(),"nitrado_api_token":request.form.get("nitrado_api_token",""),"ftp_host":request.form.get("ftp_host","").strip(),"ftp_username":request.form.get("ftp_username","").strip(),"ftp_password":request.form.get("ftp_password",""),"admin_log_path":request.form.get("admin_log_path","").strip()})
        for key,default,lo,hi in (("ftp_port",21,1,65535),("poll_interval",60,30,900)):
            try:s[key]=max(lo,min(int(request.form.get(key,default) or default),hi))
            except ValueError:s[key]=default
        map_sizes={"chernarus":15360,"chernarus+":15360,"livonia":12800,"enoch":12800,"sakhal":15360,"nasdara":16384,"badlands":16384,"badlands (nasdara)":16384}
        selected_map=str(s.get("map_name","Livonia")).strip().lower()
        s["map_size"]=map_sizes.get(selected_map,12800)
        mission_folders = {
            "chernarus": "chernarusplus", "chernarus+": "chernarusplus",
            "livonia": "enoch", "enoch": "enoch",
            "sakhal": "sakhal", "nasdara": "nasdara",
            "badlands": "nasdara", "badlands (nasdara)": "nasdara",
        }
        mission_folder = mission_folders.get(selected_map, "enoch")
        # Map selection invalidates the previous mission XML pairing. The bot
        # will rediscover and persist the matching paths for this profile.
        s.pop("dayz_event_xml_path", None)
        s.pop("dayz_event_spawns_xml_path", None)
        rotator_settings = dict(s.get("json_rotator") or {})
        rotator_settings["custom_directory"] = f"dayzxb_missions/dayzOffline.{mission_folder}/custom"
        rotator_settings.setdefault("config_file", "dayzxb/config/cfggameplay.json")
        s["json_rotator"] = rotator_settings
        if profile_action == "create":
            new_profile = dict(s)
            new_profile.pop("id", None)
            new_profile.pop("dayz_server_id", None)
            result = bot_api_post(f"/api/dashboard/dayz/{gid}/servers", {"action": "create", "profile": new_profile})
            if result.get("ok") and result.get("profile_id") and s.get("nitrado_api_token") and s.get("nitrado_service_id"):
                paired = bot_api_post(f"/api/dashboard/dayz/{gid}/servers", {
                    "action": "discover_xml", "profile_id": result["profile_id"]
                })
                if paired.get("ok"):
                    flash("DayZ server profile added; mission XML files paired to the selected map.", "success")
                else:
                    flash("Server profile added, but mission XML pairing failed: " + paired.get("error", "Unknown error"), "warning")
            else:
                flash("DayZ server profile added." if result.get("ok") else result.get("error", "Could not add the DayZ server profile."), "success" if result.get("ok") else "warning")
            return redirect(url_for("dayz_connection"))
        save_result = save_dayz_settings(s)
        profile_id = str(s.get("id") or s.get("dayz_server_id") or "").strip()
        if save_result and save_result.get("ok") and profile_id and s.get("nitrado_api_token") and s.get("nitrado_service_id"):
            discovered = bot_api_post(f"/api/dashboard/dayz/{gid}/servers", {
                "action": "discover_xml", "profile_id": profile_id
            })
            if discovered.get("ok"):
                flash("DayZ map saved and its events.xml / cfgeventspawns.xml files were paired.", "success")
            else:
                flash("Map settings were saved, but the mission XML pairing could not be confirmed: " + discovered.get("error", "Unknown error"), "warning")
        return redirect(url_for("dayz_connection"))
    return render_template("dayz/connection.html",dayz=s,profiles=profiles,dayz_tab="connection")

@app.route("/integrations/dayz/rotator/upload", methods=["POST"])
def dayz_rotator_upload():
    """Dedicated upload endpoint so file uploads cannot be confused with settings saves."""
    gid, settings = require_dayz_guild()
    if not gid:
        return redirect(url_for("servers"))
    uploads = request.files.getlist("json_files")
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if not uploads or not any(item and item.filename for item in uploads):
        message = "Choose at least one JSON file to upload."
        if is_ajax:
            return jsonify({"ok": False, "error": message}), 400
        flash(message, "warning")
        return redirect(url_for("dayz_rotator"))
    import base64
    uploaded_count = 0
    errors = []
    for item in uploads:
        if not item or not item.filename:
            continue
        filename = os.path.basename(item.filename)
        raw_bytes = item.read(5 * 1024 * 1024 + 1)
        if len(raw_bytes) > 5 * 1024 * 1024:
            errors.append(f"{filename}: files must be 5 MB or smaller.")
            continue
        try:
            encoded = base64.b64encode(raw_bytes).decode("ascii")
            result = _bot_api_request(
                "POST", f"/api/dashboard/dayz/{gid}/rotator/files",
                payload={"filename": filename, "content_base64": encoded},
                timeout=45,
            )
            if not result or not result.get("ok"):
                errors.append(f"{filename}: {((result or {}).get('error') or 'Upload failed')[:180]}")
            else:
                uploaded_count += 1
        except Exception as error:
            errors.append(f"{filename}: {str(error)[:180]}")
    if is_ajax:
        return jsonify({"ok": uploaded_count > 0 and not errors, "uploaded": uploaded_count, "errors": errors})
    if uploaded_count:
        flash(f"Uploaded {uploaded_count} JSON file(s) to your dashboard library.", "success")
    for error in errors:
        flash(error, "warning")
    return redirect(url_for("dayz_rotator"))

@app.route("/integrations/dayz/rotator", methods=["GET", "POST"])
def dayz_rotator():
    gid, settings = require_dayz_guild()
    if not gid:
        return redirect(url_for("servers"))

    defaults = {
        "enabled": False,
        "custom_directory": "dayzxb_missions/dayzOffline.enoch/custom",
        "config_file": "dayzxb/config/cfggameplay.json",
        "random_without_repeats": False,
        "backup_enabled": False,
        "restore_on_disable": False,
        "admin_logs_enabled": False,
        "admin_log_channel": "",
        "announcements_enabled": False,
        "announcement_channel": "",
        "groups": [],
    }
    rotator = {**defaults, **(settings.get("json_rotator") or {})}
    selected_map = str(settings.get("map_name", "Chernarus")).strip().casefold()
    mission_folders = {
        "chernarus": "chernarusplus", "chernarus+": "chernarusplus",
        "livonia": "enoch", "enoch": "enoch",
        "sakhal": "sakhal", "nasdara": "nasdara",
        "badlands": "nasdara", "badlands (nasdara)": "nasdara",
    }
    mission_folder = mission_folders.get(selected_map, "enoch")
    # Derive this from the selected profile so it cannot retain another map's path.
    rotator["custom_directory"] = f"dayzxb_missions/dayzOffline.{mission_folder}/custom"
    channels = bot_api_get(f"/api/guild/{gid}/channels") or []
    channels = [channel for channel in channels if channel.get("type") in {"text", "news"}]
    file_result = _bot_api_request("GET", f"/api/dashboard/dayz/{gid}/rotator/files", timeout=35) or {}
    available_files = file_result.get("files", []) if isinstance(file_result, dict) else []
    file_error = file_result.get("error", "") if isinstance(file_result, dict) else ""

    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "upload_json":
            uploads = request.files.getlist("json_files")
            is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
            if not uploads or not any(item and item.filename for item in uploads):
                message = "Choose at least one JSON file to upload."
                if is_ajax:
                    return jsonify({"ok": False, "error": message}), 400
                flash(message, "warning")
                return redirect(url_for("dayz_rotator"))
            import base64
            uploaded_count = 0
            errors = []
            for item in uploads:
                if not item or not item.filename:
                    continue
                filename = os.path.basename(item.filename)
                raw_bytes = item.read(5 * 1024 * 1024 + 1)
                if len(raw_bytes) > 5 * 1024 * 1024:
                    errors.append(f"{filename}: files must be 5 MB or smaller.")
                    continue
                try:
                    encoded = base64.b64encode(raw_bytes).decode("ascii")
                    result = _bot_api_request(
                        "POST", f"/api/dashboard/dayz/{gid}/rotator/files",
                        payload={"filename": filename, "content_base64": encoded},
                        timeout=45,
                    )
                    if not result or not result.get("ok"):
                        errors.append(f"{filename}: {((result or {}).get('error') or 'Upload failed')[:180]}")
                    else:
                        uploaded_count += 1
                except Exception as error:
                    errors.append(f"{filename}: {str(error)[:180]}")
            if is_ajax:
                return jsonify({"ok": uploaded_count > 0 and not errors, "uploaded": uploaded_count, "errors": errors})
            if uploaded_count:
                flash(f"Uploaded {uploaded_count} JSON file(s) to your dashboard library.", "success")
            for error in errors:
                flash(error, "warning")
            return redirect(url_for("dayz_rotator"))
        if action == "save":
            group_name = request.form.get("group_name", "").strip()[:64]
            selected_files = [
                name.strip() for name in request.form.getlist("selected_files")
                if name.strip()
            ]
            if not selected_files:
                selected_files = [
                    line.strip() for line in request.form.get("manual_files", "").splitlines()
                    if line.strip()
                ]
            if group_name and selected_files:
                groups = list(rotator.get("groups", []))
                group_id = request.form.get("group_id", "").strip()
                existing = next((item for item in groups if str(item.get("id")) == group_id), None)
                try:
                    active_count = max(1, min(int(request.form.get("active_count", "2")), 100))
                except ValueError:
                    active_count = 2
                group = {
                    "id": group_id or secrets.token_urlsafe(8),
                    "name": group_name,
                    "enabled": "group_enabled" in request.form,
                    "selected_files": list(dict.fromkeys(selected_files)),
                    "active_count": active_count,
                }
                if existing:
                    groups[groups.index(existing)] = group
                else:
                    groups.append(group)
                rotator["groups"] = groups
            elif group_name or request.form.get("selected_files", "").strip():
                flash("Enter both a group name and at least one JSON filename.", "warning")
                return redirect(url_for("dayz_rotator"))

            rotator.update({
                "enabled": "rotator_enabled" in request.form,
                "custom_directory": rotator["custom_directory"],
                "config_file": request.form.get("config_file", "dayzxb/config/cfggameplay.json").strip(),
                "random_without_repeats": "random_without_repeats" in request.form,
                "backup_enabled": ("backup_enabled" in request.form or "restore_on_disable" in request.form),
                "restore_on_disable": "restore_on_disable" in request.form,
                "admin_logs_enabled": "admin_logs_enabled" in request.form,
                "admin_log_channel": request.form.get("admin_log_channel", "").strip(),
                "announcements_enabled": "announcements_enabled" in request.form,
                "announcement_channel": request.form.get("announcement_channel", "").strip(),
            })
            settings["json_rotator"] = rotator
            save_dayz_settings(settings)
            return redirect(url_for("dayz_rotator"))

        if action == "update_group":
            group_id = request.form.get("group_id", "")
            group = next((item for item in rotator.get("groups", []) if str(item.get("id")) == group_id), None)
            if group:
                group["name"] = request.form.get("group_name", group.get("name", "")).strip()[:64] or group.get("name", "Event group")
                try:
                    group["active_count"] = max(1, min(int(request.form.get("active_count", group.get("active_count", 2))), 100))
                except ValueError:
                    flash("Active file count must be a whole number.", "warning")
                    return redirect(url_for("dayz_rotator"))
                group["enabled"] = "group_enabled" in request.form
                group["selected_files"] = request.form.getlist("selected_files") or group.get("selected_files", [])
                flash(f"Updated event group: {group['name']}.", "success")
            settings["json_rotator"] = rotator
            save_dayz_settings(settings)
            return redirect(url_for("dayz_rotator"))

        if action == "delete_group":
            group_id = request.form.get("group_id", "").strip()
            if not group_id:
                flash("The event group could not be identified.", "warning")
                return redirect(url_for("dayz_rotator"))
            deletion = _bot_api_request(
                "POST", f"/api/dashboard/dayz/{gid}/rotator/delete-group",
                payload={
                    "group_id": group_id,
                    "dayz_server_id": str(settings.get("id") or settings.get("dayz_server_id") or ""),
                },
                timeout=60,
            )
            if not deletion or not deletion.get("ok"):
                flash(
                    "The event was not removed because Nitrado cleanup could not be verified: "
                    + str((deletion or {}).get("error") or "Bot API unavailable"),
                    "warning",
                )
                return redirect(url_for("dayz_rotator"))
            rotator["groups"] = [
                item for item in rotator.get("groups", [])
                if str(item.get("id")) != group_id
            ]
            settings["json_rotator"] = rotator
            save_result = save_dayz_settings(settings)
            if not save_result or not save_result.get("ok"):
                flash(
                    "Nitrado spawn files were removed, but the dashboard settings did not confirm saving. "
                    + str((save_result or {}).get("error") or ""),
                    "warning",
                )
            else:
                flash("Event deleted: its active Nitrado spawn references and rotator JSON files were removed.", "success")
            return redirect(url_for("dayz_rotator"))

    return render_template(
        "dayz/rotator.html",
        dayz=settings,
        rotator=rotator,
        channels=channels,
        available_files=available_files,
        file_error=file_error,
        dayz_tab="rotator",
    )


@app.route("/integrations/dayz/feeds",methods=["GET","POST"])
def dayz_feeds():
    gid,s=require_dayz_guild();channels=bot_api_get(f"/api/guild/{gid}/channels") or []; channels=[c for c in channels if c.get("type") in {"text","news","forum"}]
    if request.method=="POST":
        for k in ("killfeed_channel","deathfeed_channel","hitfeed_channel","player_activity_channel","server_reset_channel","bounty_channel"):s[k]=request.form.get(k,"").strip()
        for k in ("show_weapon","show_distance","show_location"):s[k]=k in request.form
        s["show_hitfeed_location"]="show_hitfeed_location" in request.form
        s["leaderboard_enabled"]="leaderboard_enabled" in request.form
        s["leaderboard_channel"]=request.form.get("leaderboard_channel","").strip()
        s["heatmap_feed_enabled"]="heatmap_feed_enabled" in request.form
        s["heatmap_feed_channel"]=request.form.get("heatmap_feed_channel","").strip()
        s["server_status_feed_enabled"]="server_status_feed_enabled" in request.form
        s["server_status_feed_channel"]=request.form.get("server_status_feed_channel","").strip()
        try:s["server_status_feed_interval"]=max(1,min(60,int(request.form.get("server_status_feed_interval",1) or 1)))
        except ValueError:s["server_status_feed_interval"]=1
        for key in ("leaderboard_interval","heatmap_interval"):
            try:s[key]=max(1,min(1440,int(request.form.get(key,5) or 5)))
            except ValueError:s[key]=5
        s["leaderboard_title"]=request.form.get("leaderboard_title","DayZ Server Leaderboard").strip()[:100]
        s["killfeed_title"]=request.form.get("killfeed_title","☠️ DayZ Killfeed").strip();s["deathfeed_title"]=request.form.get("deathfeed_title","💀 DayZ Deathfeed").strip();s["embed_color"]=request.form.get("embed_color","991111").replace("#","").strip();save_dayz_settings(s);return redirect(url_for("dayz_feeds"))
    return render_template("dayz/feeds.html",dayz=s,channels=channels,dayz_tab="feeds")

@app.route("/integrations/dayz/economy",methods=["GET","POST"])
def dayz_economy():
    gid,s=require_dayz_guild()
    if request.method=="POST":
        s["pay_per_kill_enabled"]="pay_per_kill_enabled" in request.form
        s["auto_bounty_enabled"]="auto_bounty_enabled" in request.form
        for k,d,lo,hi in (
            ("pay_per_kill",25,0,1000000),
            ("minimum_bounty",100,1,100000000),
            ("maximum_bounty",10000,1,100000000),
            ("maximum_active_bounty",30000,1,500000000),
            ("auto_bounty_killstreak",5,2,1000),
            ("auto_bounty_amount",250,1,100000000),
            ("auto_bounty_increment",100,0,100000000),
            ("auto_bounty_max",5000,1,500000000),
        ):
            try:s[k]=max(lo,min(int(request.form.get(k,d) or d),hi))
            except ValueError:s[k]=d
        s["maximum_bounty"]=max(s["minimum_bounty"],s["maximum_bounty"])
        s["maximum_active_bounty"]=max(s["maximum_bounty"],s["maximum_active_bounty"])
        s["auto_bounty_max"]=max(s["auto_bounty_amount"],s["auto_bounty_max"])
        save_dayz_settings(s);return redirect(url_for("dayz_economy"))
    return render_template("dayz/economy.html",dayz=s,dayz_tab="economy")

@app.route("/integrations/dayz/customs", methods=["GET", "POST"])
def dayz_customs_admin():
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))
    profile_id = str(settings.get("active_server_id") or "").strip()
    suffix = ("?dayz_server_id=" + profile_id) if profile_id else ""
    response = bot_api_get(f"/api/dashboard/dayz/{guild_id}/customs{suffix}") or {}
    catalog = response.get("catalog", {}) if isinstance(response, dict) else {}
    if request.method == "POST":
        action = request.form.get("action", "save").strip()
        if action == "delete_custom":
            custom_id = request.form.get("custom_id", "").strip()
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/customs", {
                "action": "delete_custom", "custom_id": custom_id,
                "dayz_server_id": profile_id})
            if result.get("ok"):
                flash("Saved custom deleted from the catalogue.", "success")
            else:
                flash(result.get("error", "Could not delete saved custom."), "warning")
            return redirect(url_for("dayz_customs_admin"))
        if action == "delete_purchase":
            purchase_id = request.form.get("purchase_id", "").strip()
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/customs", {
                "action": "delete_purchase", "purchase_id": purchase_id,
                "dayz_server_id": profile_id})
            if result.get("ok"):
                flash("Order deleted and Nitrado custom spawner refreshed.", "success")
            else:
                flash(result.get("error", "Could not delete order or update Nitrado."), "warning")
            return redirect(url_for("dayz_customs_admin"))
        if action == "save":
            upload = request.files.get("layout_file")
            if not upload or not upload.filename:
                flash("Choose a DayZ Editor JSON layout file.", "warning")
                return redirect(url_for("dayz_customs_admin"))
            try:
                raw = upload.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024:
                    raise ValueError("The layout file must be 5 MB or smaller.")
                layout = json.loads(raw.decode("utf-8-sig"))
                prices = {str(day): int(request.form.get("price_" + str(day), "0") or 0) for day in range(1, 8)}
                new_category = request.form.get("category_new", "").strip()
                image_upload = request.files.get("photo_file")
                photo_data = ""
                if image_upload and image_upload.filename:
                    image_bytes = image_upload.read(2 * 1024 * 1024 + 1)
                    if len(image_bytes) > 2 * 1024 * 1024:
                        raise ValueError("The photo must be 2 MB or smaller.")
                    signatures = {
                        "image/png": bytes.fromhex("89504e470d0a1a0a"),
                        "image/jpeg": bytes.fromhex("ffd8ff"),
                        "image/webp": b"RIFF",
                    }
                    mime = str(image_upload.mimetype or "").lower()
                    if mime not in signatures or not image_bytes.startswith(signatures[mime]):
                        raise ValueError("Upload a valid PNG, JPG or WebP image.")
                    if mime == "image/webp" and image_bytes[8:12] != b"WEBP":
                        raise ValueError("Upload a valid WebP image.")
                    photo_data = "data:" + mime + ";base64," + base64.b64encode(image_bytes).decode("ascii")
                custom = {
                    "id": request.form.get("custom_id", "").strip() or None,
                    "name": request.form.get("name", "").strip(),
                    "category": new_category or request.form.get("category", "").strip(),
                    "layout": layout, "prices": prices,
                    "permanent_price": int(request.form.get("permanent_price", "0") or 0),
                    "mode": request.form.get("mode", "both"),
                    "enabled": request.form.get("enabled") == "on",
                    "photo_data": photo_data,
                }
                saved = bot_api_post(f"/api/dashboard/dayz/{guild_id}/customs", {
                    "dayz_server_id": profile_id, "custom": custom})
                if saved.get("ok"):
                    flash("Custom saved to the catalogue.", "success")
                else:
                    flash(saved.get("error", "Could not save custom."), "warning")
            except (ValueError, UnicodeDecodeError) as error:
                flash("Layout upload failed: " + str(error)[:200], "warning")
        return redirect(url_for("dayz_customs_admin"))
    return render_template("dayz/customs.html", catalog=catalog, dayz=settings, dayz_tab="customs",
        purchases=catalog.get("purchases", []))


@app.route("/member-shop/<guild_id>/firework-locations", methods=["GET"])
@login_required
def member_firework_locations(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    user_id = str(current_user().get("id", ""))
    profile_id = str(request.args.get("dayz_server_id") or "").strip()
    suffix = ("&dayz_server_id=" + profile_id) if profile_id else ""
    response = bot_api_get(f"/api/member/dayz/{guild_id}/customs?user_id={user_id}{suffix}")
    if not isinstance(response, dict) or not response.get("ok"):
        return jsonify({"ok": False, "error": "Firework locations are unavailable."}), 503
    return jsonify({"ok": True, "locations": response.get("locations", [])})


@app.route("/member-shop/<guild_id>/customs", methods=["GET"])
@login_required
def member_customs_page(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    user_id = str(current_user().get("id", ""))
    # Resolve the member's active DayZ server through the same shop endpoint
    # used by the member portal. Customs must read the matching server catalog;
    # otherwise it silently looks in legacy-default and hides valid placements.
    shop = bot_api_get(f"/api/member/dayz/{guild_id}/shop?user_id={user_id}") or {}
    profile_id = str(shop.get("dayz_server_id") or "").strip()
    suffix = ("&dayz_server_id=" + profile_id) if profile_id else ""
    response = bot_api_get(f"/api/member/dayz/{guild_id}/customs?user_id={user_id}{suffix}")
    if not isinstance(response, dict) or not response.get("ok"):
        abort(503, "The Customs portal is unavailable. Please try again shortly.")
    return render_template("member_customs.html", guild_id=guild_id, customs=response,
        dayz_server_id=profile_id, shop_title="Pirate Customs", discord_user=current_user(),
        linked_gamertags=response.get("linked_gamertags", []))


@app.route("/member-shop/<guild_id>/customs/save-location", methods=["POST"])
@login_required
def member_customs_save_location(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    forwarded = dict(payload)
    forwarded["user_id"] = str(current_user().get("id", ""))
    forwarded["dayz_server_id"] = str(forwarded.get("dayz_server_id") or "").strip()
    response = bot_api_post(f"/api/member/dayz/{guild_id}/customs/locations", forwarded)
    return jsonify(response), (200 if response.get("ok") else 400)


@app.route("/member-shop/<guild_id>/customs/checkout", methods=["POST"])
@login_required
def member_customs_checkout(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    forwarded = dict(payload)
    forwarded["user_id"] = str(current_user().get("id", ""))
    forwarded["dayz_server_id"] = str(forwarded.get("dayz_server_id") or "").strip()
    response = bot_api_post(f"/api/member/dayz/{guild_id}/customs/checkout", forwarded)
    return jsonify(response), (200 if response.get("ok") else 400)


@app.route("/integrations/dayz/rentals", methods=["GET", "POST"])
def dayz_rentals():
    """Manage reusable, map-aware DayZ rental product templates."""
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))

    rentals = settings.get("rental_templates", [])
    if not isinstance(rentals, list):
        rentals = []
    categories = settings.get("rental_categories", ["Vehicles", "Base Building", "Gear Kits"])
    if not isinstance(categories, list) or not categories:
        categories = ["Vehicles", "Base Building", "Gear Kits"]

    if request.method == "POST":
        action = request.form.get("action", "save").strip()
        if action == "add_category":
            new_category = request.form.get("new_category", "").strip()[:80]
            if not new_category: flash("Enter a category name.", "warning")
            elif any(str(value).casefold() == new_category.casefold() for value in categories): flash("That rental category already exists.", "warning")
            elif len(categories) >= 30: flash("You can save up to 30 rental categories.", "warning")
            else:
                categories.append(new_category)
                settings["rental_categories"] = categories
                save_dayz_settings(settings)
                flash("Rental category saved.", "success")
            return redirect(url_for("dayz_rentals"))
        if action in {"rename_category", "delete_category"}:
            old_category = request.form.get("category_name", "").strip()
            new_category = request.form.get("renamed_category", "").strip()[:80]
            if old_category not in categories: flash("That category could not be found.", "warning")
            elif action == "rename_category":
                if not new_category: flash("Enter the new category name.", "warning")
                elif any(str(value).casefold() == new_category.casefold() and value != old_category for value in categories): flash("A category with that name already exists.", "warning")
                else:
                    categories = [new_category if value == old_category else value for value in categories]
                    for rental in rentals:
                        if rental.get("category") == old_category: rental["category"] = new_category
                    settings["rental_categories"] = categories
                    settings["rental_templates"] = rentals
                    save_dayz_settings(settings)
                    flash("Rental category renamed.", "success")
            elif any(rental.get("category") == old_category for rental in rentals): flash("Move rentals out of this category before removing it.", "warning")
            else:
                categories = [value for value in categories if value != old_category]
                settings["rental_categories"] = categories
                save_dayz_settings(settings)
                flash("Rental category removed.", "success")
            return redirect(url_for("dayz_rentals"))
        if action == "delete":
            rental_id = request.form.get("rental_id", "").strip()
            rentals = [item for item in rentals if str(item.get("id")) != rental_id]
            settings["rental_templates"] = rentals
            save_dayz_settings(settings)
            flash("Rental template removed from the catalogue. Existing customer rentals are not changed.", "success")
            return redirect(url_for("dayz_rentals"))

        name = request.form.get("name", "").strip()[:100]
        try:
            price = int(request.form.get("price_per_reset", "0"))
            max_quantity = int(request.form.get("max_quantity", "1"))
        except (TypeError, ValueError):
            flash("Price and maximum reset duration must be whole numbers.", "warning")
            return redirect(url_for("dayz_rentals"))

        xml_fields = ("event_name", "nominal", "min", "max", "lifetime", "restock",
                      "saferadius", "distanceradius", "cleanupradius", "position",
                      "limit", "active", "child_lootmax", "child_lootmin",
                      "child_max", "child_min", "child_type")
        xml_values = {key: request.form.get("xml_" + key, "").strip()[:160] for key in xml_fields}
        classname = xml_values["child_type"]
        category = request.form.get("category", "").strip()[:80]
        if not name or not classname or not category or category not in categories or price < 1 or max_quantity < 1 or max_quantity > 30:
            flash("Enter a name, choose a category, enter the child vehicle classname, a positive price and reset limit from 1–30.", "warning")
            return redirect(url_for("dayz_rentals"))
        if not xml_values["event_name"]:
            flash("Enter the event name for the Events Injector template.", "warning")
            return redirect(url_for("dayz_rentals"))

        rental_id = request.form.get("rental_id", "").strip() or secrets.token_urlsafe(9)
        template = {
            "id": rental_id,
            "name": name,
            "classname": classname,
            "category": category,
            "price_per_reset": price,
            "max_quantity": max_quantity,
            "enabled": "enabled" in request.form,
            "description": request.form.get("description", "").strip()[:500],
            "event_xml": xml_values,
            "deletable": "xml_deletable" in request.form,
            "init_random": "xml_init_random" in request.form,
            "remove_damaged": "xml_remove_damaged" in request.form,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        existing = next((item for item in rentals if str(item.get("id")) == rental_id), None)
        if existing:
            rentals[rentals.index(existing)] = template
        else:
            rentals.append(template)
        settings["rental_templates"] = rentals
        save_dayz_settings(settings)
        flash("Rental template saved. Members can now check out this listing using their wallet balance.", "success")
        return redirect(url_for("dayz_rentals"))

    return render_template(
        "dayz/rentals.html",
        dayz=settings,
        rentals=rentals,
        categories=categories,
        dayz_tab="rentals",
    )


@app.route("/integrations/dayz/rental-logs", methods=["GET"])
def dayz_rental_logs():
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))
    profile_id = str(request.args.get("dayz_server_id") or settings.get("dayz_server_id") or "legacy-default")
    result = _bot_api_request(
        "GET",
        f"/api/dashboard/dayz/{guild_id}/rental-logs?dayz_server_id={profile_id}&limit=500",
        timeout=20,
    )
    logs = result.get("logs", []) if isinstance(result, dict) and result.get("ok") else []
    for item in logs:
        try:
            item["timestamp_display"] = datetime.fromtimestamp(
                float(item.get("timestamp", 0) or 0), tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError):
            item["timestamp_display"] = "Unknown"
    rentals = result.get("rentals", []) if isinstance(result, dict) and result.get("ok") else []
    error = "" if isinstance(result, dict) and result.get("ok") else (result or {}).get("error", "Could not load rental logs.")
    return render_template(
        "dayz/rental_logs.html", dayz=settings, logs=logs, rentals=rentals,
        file_error=error, profile_id=profile_id, dayz_tab="rental_logs",
    )


@app.route("/integrations/dayz/adm-archive", methods=["GET"])
def dayz_adm_archive():
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))
    profile_id = str(request.args.get("dayz_server_id") or settings.get("dayz_server_id") or "legacy-default")
    result = _bot_api_request(
        "GET",
        f"/api/dashboard/dayz/{guild_id}/adm-archive?dayz_server_id={profile_id}",
        timeout=35,
    )
    files = result.get("files", []) if isinstance(result, dict) and result.get("ok") else []
    error = "" if isinstance(result, dict) and result.get("ok") else (result or {}).get("error", "Could not load archived ADM files.")
    return render_template(
        "dayz/adm_archive.html",
        dayz=settings,
        files=files,
        file_error=error,
        profile_id=profile_id,
        dayz_tab="adm_archive",
    )


@app.route("/integrations/dayz/adm-archive/<path:filename>", methods=["GET"])
def dayz_adm_archive_download(filename):
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))
    profile_id = str(request.args.get("dayz_server_id") or settings.get("dayz_server_id") or "legacy-default")
    safe_filename = os.path.basename(filename)
    if safe_filename != filename or not safe_filename.casefold().endswith(".adm"):
        abort(404)
    if not DASHBOARD_API_KEY:
        abort(503)
    try:
        response = requests.get(
            f"{BOT_API_URL}/api/dashboard/dayz/{guild_id}/adm-archive/{safe_filename}",
            params={"dayz_server_id": profile_id},
            headers={"X-Dashboard-Key": DASHBOARD_API_KEY},
            timeout=45,
        )
    except requests.RequestException:
        abort(502)
    if response.status_code != 200:
        abort(response.status_code if response.status_code in {401, 404} else 502)
    return send_file(
        io.BytesIO(response.content),
        as_attachment=True,
        download_name=safe_filename,
        mimetype="text/plain",
    )


@app.route("/integrations/dayz/shop", methods=["GET", "POST"])
def dayz_shop():
    guild_id, settings = require_dayz_guild()
    if not guild_id:
        return redirect(url_for("servers"))

    profiles_response = bot_api_get(f"/api/dashboard/dayz/{guild_id}/servers") or {}
    dayz_servers = profiles_response.get("profiles", []) if isinstance(profiles_response, dict) else []
    active_profile_id = str(settings.get("dayz_server_id") or "legacy-default")
    requested_profile_id = str(request.args.get("dayz_server_id") or request.form.get("dayz_server_id") or active_profile_id)
    valid_profile_ids = {str(profile.get("id")) for profile in dayz_servers}
    profile_id = requested_profile_id if requested_profile_id in valid_profile_ids else active_profile_id
    profile_settings_response = bot_api_get(f"/api/dashboard/settings/dayz/{guild_id}?dayz_server_id={profile_id}") or {}
    selected_dayz = profile_settings_response.get("settings", settings) if isinstance(profile_settings_response, dict) else settings

    if request.method == "POST":
        action = request.form.get("action", "").strip()
        current = bot_api_get(f"/api/dashboard/dayz/{guild_id}/shop?dayz_server_id={profile_id}") or {}
        if not current.get("ok"):
            flash(current.get("error", "Could not reach the bot shop API. Nothing was changed."), "warning")
            return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
        current_shop = current.get("shop", {})
        shop_settings = dict(current_shop.get("settings", {}))
        items = list(current_shop.get("items", []))

        if action == "add_category":
            new_category = request.form.get("new_category", "").strip()[:80]
            saved_categories = list(shop_settings.get("categories", []))
            if not new_category:
                flash("Enter a category name first.", "warning")
            elif any(str(value).casefold() == new_category.casefold() for value in saved_categories):
                flash("That category already exists.", "warning")
            elif len(saved_categories) >= 30:
                flash("You can save up to 30 shop categories.", "warning")
            else:
                saved_categories.append(new_category)
                shop_settings["categories"] = saved_categories
                result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
                flash("Category saved." if result.get("ok") else result.get("error", "Could not save category."), "success" if result.get("ok") else "warning")
        elif action in {"rename_category", "delete_category"}:
            old_category = request.form.get("category_name", "").strip()
            new_category = request.form.get("renamed_category", "").strip()[:80]
            saved_categories = list(shop_settings.get("categories", []))
            if old_category not in saved_categories:
                flash("That shop category could not be found.", "warning")
            elif action == "rename_category":
                if not new_category: flash("Enter the new category name.", "warning")
                elif any(str(value).casefold() == new_category.casefold() and value != old_category for value in saved_categories): flash("A category with that name already exists.", "warning")
                else:
                    shop_settings["categories"] = [new_category if value == old_category else value for value in saved_categories]
                    for item in items:
                        if item.get("category") == old_category: item["category"] = new_category
                    result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
                    flash("Shop category renamed." if result.get("ok") else result.get("error", "Could not rename category."), "success" if result.get("ok") else "warning")
            elif any(item.get("category") == old_category for item in items):
                flash("Move listings out of this category before removing it.", "warning")
            else:
                shop_settings["categories"] = [value for value in saved_categories if value != old_category]
                result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
                flash("Shop category removed." if result.get("ok") else result.get("error", "Could not remove category."), "success" if result.get("ok") else "warning")
            return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
        elif action == "save_settings":
            shop_settings["enabled"] = "shop_enabled" in request.form
            shop_settings["title"] = request.form.get("shop_title", "DayZ Online Shop").strip()[:100]
            shop_settings["description"] = request.form.get("shop_description", "").strip()[:500]
            shop_settings["categories"] = list(dict.fromkeys(
                value.strip()[:80] for value in request.form.get("shop_categories", "").split(",")
                if value.strip()
            ))[:30]
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
            flash("Shop settings saved." if result.get("ok") else result.get("error", "Could not save shop settings."), "success" if result.get("ok") else "warning")
        elif action in {"add_item", "update_item"}:
            key = request.form.get("key", "").strip()
            try:
                price = int(request.form.get("price", "0"))
                stock = int(request.form.get("stock", "-1"))
            except ValueError:
                flash("Price and stock must be whole numbers.", "warning")
                return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
            if not key or price < 1 or stock < -1:
                flash("Choose an item and enter a valid price and stock (-1 means unlimited).", "warning")
                return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
            item_type = "pack" if request.form.get("item_type") == "pack" else "single"
            classname = request.form.get("class_name", "").strip()
            display_name = request.form.get("display_name", "").strip()[:100]
            if not key or not display_name:
                flash("Choose a catalogue item or enter a pack name.", "warning")
                return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
            if item_type == "pack":
                try:
                    components = json.loads(request.form.get("components", "[]"))
                except (TypeError, ValueError):
                    components = []
                if not isinstance(components, list) or not components:
                    flash("A pack must contain at least one catalogue item.", "warning")
                    return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
                category = request.form.get("pack_category", "").strip()[:80]
                if not category:
                    flash("Choose a category for this kit pack.", "warning")
                    return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
                classname = "PACK"
            else:
                category = request.form.get("category", "General").strip()[:80]
                components = []
                if not classname or classname == "PACK":
                    flash("Select an item from the DayZ catalogue.", "warning")
                    return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
            role_id = request.form.get("role_id", "").strip()
            image_data = ""
            image_file = request.files.get("pack_image")
            if image_file and image_file.filename:
                import base64
                if not str(image_file.mimetype or "").lower().startswith("image/"):
                    flash("Please choose an image file.", "warning")
                    return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
                image_bytes = image_file.read(1_500_001)
                if len(image_bytes) > 1_500_000:
                    flash("Pack images must be 1.5 MB or smaller.", "warning")
                    return redirect(url_for("dayz_shop", dayz_server_id=profile_id))
                image_data = "data:" + image_file.mimetype + ";base64," + base64.b64encode(image_bytes).decode("ascii")
            item = {
                "key": key, "type": item_type, "classname": classname, "name": display_name,
                "components": components,
                "category": category, "description": request.form.get("description", "").strip()[:500],
                "price": price, "stock": stock, "enabled": "enabled" in request.form,
                "who_can_buy": "everyone" if not role_id else "everyone",
                "role_id": role_id, "image": image_data,
            }
            prior = next((i for i in items if str(i.get("key")) == key), None)
            if prior:
                items[items.index(prior)] = item
            else:
                items.append(item)
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
            flash("Shop item saved." if result.get("ok") else result.get("error", "Could not save item."), "success" if result.get("ok") else "warning")
        elif action == "delete_item":
            key = request.form.get("key", "")
            items = [i for i in items if str(i.get("key")) != key]
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop", {"settings": shop_settings, "items": items, "dayz_server_id": profile_id})
            flash("Shop item deleted." if result.get("ok") else result.get("error", "Could not delete item."), "success" if result.get("ok") else "warning")
        elif action in {"deliver_order", "refund_order", "delete_order"}:
            order_id = request.form.get("order_id", "").strip()
            operation = {"deliver_order": "deliver", "refund_order": "refund", "delete_order": "delete"}[action]
            result = bot_api_post(f"/api/dashboard/dayz/{guild_id}/shop/orders/{order_id}", {"action": operation, "dayz_server_id": profile_id})
            message = {"deliver": "Order marked delivered.", "refund": "Order refunded.", "delete": "Order record permanently deleted."}[operation]
            flash(message if result.get("ok") else result.get("error", "Could not update order."), "success" if result.get("ok") else "warning")
        return redirect(url_for("dayz_shop", dayz_server_id=profile_id))

    response = bot_api_get(f"/api/dashboard/dayz/{guild_id}/shop?dayz_server_id={profile_id}") or {}
    catalogue_response = bot_api_get("/api/dashboard/dayz/shop/catalog") or {}
    if not response.get("ok") or not catalogue_response.get("ok"):
        flash("Could not load the shop from the bot. Check the dashboard-to-bot connection.", "warning")
    shop = response.get("shop", {"settings": {"enabled": False}, "items": []})
    shop["items"] = list(shop.get("items", []))
    shop_settings = shop.get("settings", {})
    shop_settings.setdefault("enabled", False)
    shop_settings.setdefault("title", "DayZ Online Shop")
    shop_settings.setdefault("description", "Buy DayZ items using your shared bot economy.")
    orders = response.get("orders", [])
    catalog = catalogue_response.get("categories", {})
    categories = sorted(category for category in (set(catalog.keys()) | set(shop_settings.get("categories", [])) | {str(i.get("category", "")) for i in shop.get("items", [])}) if str(category).strip() and str(category).casefold() != "rentals")
    roles_response = bot_api_get(f"/api/guild/{guild_id}/roles") or []
    if isinstance(roles_response, dict):
        roles_response = roles_response.get("roles", [])
    roles = sorted(
        [{"id": str(role.get("id", "")), "name": str(role.get("name", "")).strip()} for role in roles_response if isinstance(role, dict) and str(role.get("id", "")).isdigit() and str(role.get("name", "")).strip()],
        key=lambda role: role["name"].casefold(),
    )
    return render_template(
        "dayz/shop.html", dayz=settings, shop=shop,
        shop_settings=shop_settings, categories=categories,
        catalog=catalog, orders=orders, roles=roles, dayz_servers=dayz_servers, selected_dayz=selected_dayz, profile_id=profile_id, communities=manageable_guilds(), dayz_tab="shop"
    )


@app.route("/member-stats", methods=["GET"])
@login_required
def member_stats_page():
    user_id = str((current_user() or {}).get("id", "")).strip()
    if not user_id.isdigit():
        abort(403)
    response = bot_api_get(f"/api/member/stats/{user_id}")
    if not isinstance(response, dict) or not response.get("ok"):
        abort(503, "Your statistics are temporarily unavailable. Please try again shortly.")
    return render_template(
        "member_stats.html",
        stats=response.get("global"),
        servers=response.get("servers", []),
        linked=bool(response.get("linked")),
        discord_user=current_user(),
    )


@app.route("/member-shop", methods=["GET"])
@login_required
def member_shop_directory():
    member_ids = set(session.get("member_guild_ids", []))
    bot_guilds = api_json("/api/guilds", [])
    available = []
    for guild in bot_guilds:
        guild_id = str(guild.get("id"))
        if guild_id not in member_ids:
            continue
        shop = bot_api_get(f"/api/member/dayz/{guild_id}/shop?user_id={current_user().get('id')}")
        if isinstance(shop, dict) and shop.get("ok"):
            available.append(guild)
    return render_template("member_shop_directory.html", guilds=available)


@app.route("/member-shops", methods=["GET"])
@login_required
def member_shops():
    """Keep the legacy URL pointing at the live eligible-server selector."""
    return redirect(url_for("member_shop_directory"))


@app.route("/member-shop/<guild_id>", methods=["GET"])
@login_required
def member_shop(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    response = bot_api_get(f"/api/member/dayz/{guild_id}/shop?user_id={current_user().get('id')}")
    if not isinstance(response, dict) or not response.get("ok"):
        abort(503, "The member shop is unavailable. Please try again shortly.")
    settings = response.get("settings", {})
    profile_id = str(response.get("dayz_server_id") or "").strip()
    suffix = ("&dayz_server_id=" + profile_id) if profile_id else ""
    identity = bot_api_get(f"/api/member/dayz/{guild_id}/customs?user_id={current_user().get('id')}{suffix}") or {}
    linked_gamertags = identity.get("linked_gamertags", [])
    map_name = str(response.get("map_name", "Chernarus")).casefold()
    if "livonia" in map_name or "enoch" in map_name:
        map_image_url = "https://raw.githubusercontent.com/Samg381/DayZ-Map-DL/main/maps/DayZ_1.19.0_livonia_map_32x32_sat.jpg"
    elif "sakhal" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Sakhal/map.png"
    elif "nasdara" in map_name or "badlands" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Nasdara/map.png"
    else:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/ChernarusPlus/map.png"
    return render_template("member_shop.html", guild_id=guild_id, shop=response,
        map_image_url=map_image_url, map_size=int(response.get("map_size", 15360)),
        dayz_server_id=str(settings.get("active_server_id") or response.get("dayz_server_id") or ""),
        shop_title=settings.get("title", "Survivor Supply"), shop_description=settings.get("description", ""),
        discord_user=current_user(), linked_gamertags=linked_gamertags)


@app.route("/member-shop/<guild_id>/rentals", methods=["GET"])
@login_required
def member_rentals_page(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    response = bot_api_get(f"/api/member/dayz/{guild_id}/shop?user_id={current_user().get('id')}")
    if not isinstance(response, dict) or not response.get("ok"):
        abort(503, "The member rentals page is unavailable. Please try again shortly.")
    settings = response.get("settings", {})
    profile_id = str(response.get("dayz_server_id") or "").strip()
    suffix = ("&dayz_server_id=" + profile_id) if profile_id else ""
    identity = bot_api_get(f"/api/member/dayz/{guild_id}/customs?user_id={current_user().get('id')}{suffix}") or {}
    linked_gamertags = identity.get("linked_gamertags", [])
    map_name = str(response.get("map_name", "Chernarus")).casefold()
    if "livonia" in map_name or "enoch" in map_name:
        map_image_url = "https://raw.githubusercontent.com/Samg381/DayZ-Map-DL/main/maps/DayZ_1.19.0_livonia_map_32x32_sat.jpg"
    elif "sakhal" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Sakhal/map.png"
    elif "nasdara" in map_name or "badlands" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Nasdara/map.png"
    else:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/ChernarusPlus/map.png"
    return render_template(
        "member_rentals.html", guild_id=guild_id, rentals=response.get("rentals", []),
        shop_title=settings.get("title", "Survivor Supply"), discord_user=current_user(),
        wallet=response.get("wallet", 0), dayz_server_id=response.get("dayz_server_id", ""),
        map_size=int(response.get("map_size", 15360)), map_image_url=map_image_url,
        linked_gamertags=linked_gamertags,
    )


@app.route("/member-shop/<guild_id>/rentals/checkout", methods=["POST"])
@login_required
def member_rental_checkout(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    forwarded = dict(payload)
    forwarded["user_id"] = str(current_user().get("id", ""))
    response = bot_api_post(f"/api/member/dayz/{guild_id}/rentals/checkout", forwarded)
    return jsonify(response), (200 if response.get("ok") else 400)


@app.route("/member-shop/<guild_id>/location", methods=["GET"])
@login_required
def member_shop_location(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    profile_id = str(request.args.get("dayz_server_id", "")).strip()
    suffix = f"&dayz_server_id={profile_id}" if profile_id else ""
    response = bot_api_get(f"/api/member/dayz/{guild_id}/shop?user_id={current_user().get('id')}{suffix}")
    if not isinstance(response, dict) or not response.get("ok"):
        return jsonify({"ok": False, "error": "Could not refresh your DayZ location."}), 503
    return jsonify({"ok": True, "last_known_position": response.get("last_known_position")})



@app.route("/member-shop/<guild_id>/faction", methods=["GET"])
@login_required
def member_faction_page(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    response = bot_api_get(f"/api/member/dayz/{guild_id}/faction?user_id={current_user().get('id')}")
    if not isinstance(response, dict) or not response.get("ok"):
        abort(403, (response or {}).get("error", "Faction page unavailable."))
    server_members = bot_api_get(f"/api/guild/{guild_id}/members") or []
    faction_members = response.get("members", [])
    faction_member_ids = {str(member.get("id")) for member in faction_members}
    available_members = [member for member in server_members
        if not member.get("bot") and str(member.get("id")) not in faction_member_ids]
    return render_template("member_faction.html", guild_id=guild_id,
        discord_user=current_user(), faction=response.get("faction", {}),
        members=faction_members, available_members=available_members,
        radar_ignored=response.get("radar_ignored", []),
        radar_zones=response.get("radar_zones", []), can_manage=bool(response.get("can_manage", False)))


@app.route("/member-shop/<guild_id>/faction/members", methods=["POST"])
@login_required
def member_faction_members(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    payload["user_id"] = str(current_user().get("id"))
    result = bot_api_post(f"/api/member/dayz/{guild_id}/faction/members", payload)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/member-shop/<guild_id>/faction/settings", methods=["POST"])
@login_required
def member_faction_settings(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    payload["user_id"] = str(current_user().get("id"))
    result = bot_api_post(f"/api/member/dayz/{guild_id}/faction/settings", payload)
    return jsonify(result), (200 if result.get("ok") else 400)

@app.route("/member-shop/<guild_id>/bounties-page", methods=["GET"])
@login_required
def member_bounties_page(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    # The bounty page has its own API endpoint; do not block it on the
    # unrelated DayZ shop being configured or available.
    return render_template("member_bounties.html", guild_id=guild_id, discord_user=current_user())


@app.route("/member-shop/<guild_id>/bounties", methods=["GET", "POST"])
@login_required
def member_shop_bounties(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    user_id = str(current_user().get("id"))
    if request.method == "GET":
        result = bot_api_get(f"/api/member/dayz/{guild_id}/bounties?user_id={user_id}")
        return jsonify(result), (200 if result.get("ok") else 400)
    payload = request.get_json(silent=True) or {}
    payload["user_id"] = user_id
    result = bot_api_post(f"/api/member/dayz/{guild_id}/bounties", payload)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/member-shop/<guild_id>/checkout", methods=["POST"])
@login_required
def member_shop_checkout(guild_id):
    if not str(guild_id).isdigit() or str(guild_id) not in set(session.get("member_guild_ids", [])):
        abort(403)
    payload = request.get_json(silent=True) or {}
    payload["user_id"] = str(current_user().get("id"))
    result = bot_api_post(f"/api/member/dayz/{guild_id}/checkout", payload)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/integrations/dayz/factions")
def dayz_factions():
    gid, settings = require_dayz_guild()
    data = _bot_api_request("GET", f"/api/dashboard/dayz/{gid}/factions", timeout=10) or {}
    factions = data.get("factions", []) if isinstance(data, dict) else []
    error = "" if isinstance(data, dict) and data.get("ok") else (data.get("error", "Faction records are unavailable.") if isinstance(data, dict) else "Faction records are unavailable.")
    return render_template(
        "dayz/factions.html", dayz=settings, factions=factions,
        faction_error=error, faction_total=len(factions), dayz_tab="factions"
    )


@app.route("/integrations/dayz/whitelist", methods=["GET", "POST"])
def dayz_whitelist():
    gid, settings = require_dayz_guild()
    profile_id = str(settings.get("dayz_server_id", "")).strip()
    api_path = f"/api/dashboard/dayz/{gid}/whitelist"
    if profile_id:
        api_path += "?" + urlencode({"dayz_server_id": profile_id})
    if request.method == "POST":
        result = bot_api_post(api_path, {
            "action": request.form.get("action", ""),
            "gamertag": request.form.get("gamertag", ""),
        }) or {}
        if result.get("ok"):
            flash(result.get("message", "Nitrado whitelist updated."), "success")
        else:
            flash(result.get("error", "Nitrado did not confirm the whitelist change."), "warning")
        return redirect(url_for("dayz_whitelist"))
    data = _bot_api_request("GET", api_path, timeout=15) or {}
    whitelist = data.get("whitelist", []) if isinstance(data, dict) else []
    error = "" if isinstance(data, dict) and data.get("ok") else (data.get("error", "Could not load the Nitrado whitelist.") if isinstance(data, dict) else "Could not load the Nitrado whitelist.")
    return render_template(
        "dayz/whitelist.html", dayz=settings, whitelist=whitelist,
        whitelist_error=error, whitelist_total=len(whitelist), dayz_tab="whitelist"
    )

@app.route("/integrations/dayz/map")
def dayz_map():
    gid, settings = require_dayz_guild()
    data = bot_api_get(f"/api/dayz/map/{gid}") or {}
    positions = data.get("positions", []) if isinstance(data, dict) else []
    heatmap = data.get("points", []) if isinstance(data, dict) else []
    active = data.get("bounties", []) if isinstance(data, dict) else []
    map_name = str(settings.get("map_name", "Chernarus")).casefold()
    if "livonia" in map_name or "enoch" in map_name:
        map_image_url = "https://raw.githubusercontent.com/Samg381/DayZ-Map-DL/main/maps/DayZ_1.19.0_livonia_map_32x32_sat.jpg"
    elif "sakhal" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Sakhal/map.png"
    elif "nasdara" in map_name or "badlands" in map_name:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/Nasdara/map.png"
    else:
        map_image_url = "https://raw.githubusercontent.com/BohemiaInteractive/DayZ-Central-Economy/master/CETool/ChernarusPlus/map.png"
    return render_template(
        "dayz/map.html", dayz=settings, positions=positions, heatmap=heatmap,
        bounties=active, map_image_url=map_image_url, map_data_available=bool(data.get("ok")),
        dayz_tab="map"
    )

@app.route("/integrations/dayz/map-data")
def dayz_map_data():
    gid, settings = require_dayz_guild()
    result = bot_api_get(f"/api/dayz/map/{gid}")
    if not isinstance(result, dict) or not result.get("ok"):
        return jsonify({"ok": False, "error": "DayZ map data is unavailable"}), 502
    return jsonify(result)


@app.route("/integrations/dayz/linked-accounts")
@login_required
def dayz_linked_accounts():
    gid, settings = require_dayz_guild()
    if not gid:
        return redirect(url_for("servers"))
    result = bot_api_get(f"/api/dashboard/dayz/{gid}/linked-accounts") or {}
    linked = result.get("linked_accounts", []) if isinstance(result, dict) else []
    guild_members = bot_api_get(f"/api/guild/{gid}/members") or []
    members_by_id = {
        str(member.get("id")): member
        for member in guild_members if isinstance(member, dict)
    }
    rows = []
    for item in linked:
        member = members_by_id.get(str(item.get("discord_id", "")), {})
        rows.append({
            "gamertag": str(item.get("gamertag", "")),
            "discord_id": str(item.get("discord_id", "")),
            "discord_name": str(member.get("name") or member.get("username") or "Unknown Discord member"),
            "member_found": bool(member),
        })
    rows.sort(key=lambda item: item["gamertag"].casefold())
    return render_template(
        "dayz/linked_accounts.html",
        dayz=settings,
        dayz_tab="linked",
        linked_accounts=rows,
        linked_total=len(rows),
        link_error=result.get("error", "") if isinstance(result, dict) else "Could not load linked accounts.",
    )


@app.route("/integrations/dayz/stats")
def dayz_stats_dashboard():
    gid,s=require_dayz_guild();stats=load_or_create_json(os.path.join(BASE_DIR,"dayz_stats.json"),{"servers":{}});players=stats.get("servers",{}).get(str(gid),{}).get("players",{});ranked=sorted(players.items(),key=lambda x:-int(x[1].get("kills",0)));return render_template("dayz/stats.html",dayz=s,players=ranked,dayz_tab="stats")


@app.route("/server-builder")
@login_required
def server_builder():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id: return redirect(url_for("servers"))
    if not can_manage_guild(guild_id): abort(403)
    return render_template("server_builder.html", selected_guild_id=guild_id)

@app.route("/api/server-builder/preview", methods=["POST"])
@login_required
def server_builder_preview():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id or not can_manage_guild(guild_id): abort(403)
    payload = request.get_json(silent=True) or {}
    description = str(payload.get("description", "")).strip()
    if not description or len(description) > 2000:
        return jsonify({"ok": False, "error": "Describe the server in 1–2,000 characters."}), 400
    result = bot_api_post("/api/dashboard/discord-builder/preview", {"guild_id": guild_id, "description": description})
    return jsonify(result), (200 if result.get("ok") else 502)

@app.route("/api/server-builder/apply", methods=["POST"])
@login_required
def server_builder_apply():
    guild_id = str(session.get("selected_guild_id", "")).strip()
    if not guild_id or not can_manage_guild(guild_id): abort(403)
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("plan"), dict):
        return jsonify({"ok": False, "error": "A valid preview plan is required."}), 400
    result = bot_api_post("/api/dashboard/discord-builder/apply", {"guild_id": guild_id, "plan": payload["plan"]})
    return jsonify(result), (200 if result.get("ok") else 502)


@app.route("/logo-maker")
@login_required
def logo_maker():
    return render_template("logo_maker.html")


@app.route("/api/logo-maker/generate", methods=["POST"])
@login_required
def logo_maker_generate():
    payload = request.get_json(silent=True) or {}
    brand = str(payload.get("brand", "")).strip()
    brief = str(payload.get("brief", "")).strip()
    if not brand or not brief:
        return jsonify({"ok": False, "error": "Enter a brand name and describe the logo."}), 400
    result = _bot_api_request("POST", "/api/dashboard/logo-maker/generate", payload={
        "brand": brand[:80], "brief": brief[:1200],
        "style": str(payload.get("style", "modern"))[:40],
        "palette": str(payload.get("palette", "navy, gold and white"))[:120],
        "aspect_ratio": str(payload.get("aspect_ratio", "1:1"))[:8],
    }, timeout=135)
    return jsonify(result), (200 if result.get("ok") else 502)


if __name__ == "__main__":
    print("RUNNING FILE:", os.path.abspath(__file__))

    port = int(os.getenv("PORT", "5050"))

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False
    )