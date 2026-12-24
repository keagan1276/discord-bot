"""Central, persistent statistics store shared by every Pirate's Bot DayZ server."""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

DATA_DIR = os.environ.get("DAYZ_DATA_DIR") or os.path.join(os.path.dirname(__file__), "dayz_data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "global_stats.sqlite3")
_LOCK = threading.RLock()


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _db():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    with _LOCK, _db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS identities (
            platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            discord_user_id TEXT NOT NULL UNIQUE,
            linked_at REAL NOT NULL,
            PRIMARY KEY(platform, platform_id)
        );
        CREATE TABLE IF NOT EXISTS servers (
            server_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            server_name TEXT NOT NULL,
            game TEXT NOT NULL DEFAULT 'DayZ',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS player_stats (
            server_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            gamertag TEXT NOT NULL DEFAULT '',
            kills INTEGER NOT NULL DEFAULT 0,
            pvp_deaths INTEGER NOT NULL DEFAULT 0,
            pve_deaths INTEGER NOT NULL DEFAULT 0,
            current_streak INTEGER NOT NULL DEFAULT 0,
            best_streak INTEGER NOT NULL DEFAULT 0,
            headshots INTEGER NOT NULL DEFAULT 0,
            longest_kill REAL NOT NULL DEFAULT 0,
            weapons_json TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL,
            PRIMARY KEY(server_id, platform, platform_id),
            FOREIGN KEY(server_id) REFERENCES servers(server_id)
        );
        CREATE TABLE IF NOT EXISTS processed_events (
            server_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            processed_at REAL NOT NULL,
            PRIMARY KEY(server_id, event_id)
        );
        CREATE TABLE IF NOT EXISTS legacy_migrations (
            server_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            migrated_at REAL NOT NULL,
            PRIMARY KEY(server_id, platform, platform_id)
        );
        """)
        # Additive migrations for databases created by an earlier iteration.
        columns = {r["name"] for r in db.execute("PRAGMA table_info(player_stats)")}
        if "headshots" not in columns:
            db.execute("ALTER TABLE player_stats ADD COLUMN headshots INTEGER NOT NULL DEFAULT 0")


def link_player(discord_user_id, platform_id, platform="xbox"):
    platform = str(platform or "xbox").strip().lower()
    platform_id = str(platform_id or "").strip().casefold()
    discord_user_id = str(discord_user_id or "").strip()
    if platform not in {"xbox"}:
        raise ValueError("Only Xbox platform IDs are supported for this DayZ link.")
    if not discord_user_id.isdigit() or not platform_id or len(platform_id) > 128:
        raise ValueError("A valid Discord account and Xbox/game platform ID are required.")
    now = time.time()
    with _LOCK, _connect() as db:
        existing = db.execute(
            "SELECT discord_user_id FROM identities WHERE platform=? AND lower(platform_id)=lower(?)",
            (platform, platform_id),
        ).fetchone()
        owner = db.execute(
            "SELECT platform_id FROM identities WHERE discord_user_id=? AND platform=?",
            (discord_user_id, platform),
        ).fetchone()
        if existing and existing["discord_user_id"] != discord_user_id:
            raise ValueError("That Xbox/game ID is already linked to another Discord account.")
        if owner and owner["platform_id"].casefold() != platform_id.casefold():
            raise ValueError("Your Discord account already has a different Xbox/game ID linked. Contact support to change it.")
        db.execute(
            """INSERT INTO identities(platform,platform_id,discord_user_id,linked_at)
               VALUES(?,?,?,?) ON CONFLICT(platform,platform_id) DO UPDATE SET
               discord_user_id=excluded.discord_user_id, linked_at=excluded.linked_at""",
            (platform, platform_id, discord_user_id, now),
        )
    return {"platform": platform, "platform_id": platform_id, "discord_user_id": discord_user_id}


def identity_for_discord(discord_user_id, platform="xbox"):
    with _db() as db:
        row = db.execute(
            "SELECT platform_id FROM identities WHERE discord_user_id=? AND platform=?",
            (str(discord_user_id), str(platform)),
        ).fetchone()
    return row["platform_id"] if row else None


def _upsert_server(db, server_id, guild_id, server_name, game="DayZ"):
    db.execute(
        """INSERT INTO servers(server_id,guild_id,server_name,game,updated_at)
           VALUES(?,?,?,?,?) ON CONFLICT(server_id) DO UPDATE SET
           guild_id=excluded.guild_id, server_name=excluded.server_name,
           game=excluded.game, updated_at=excluded.updated_at""",
        (str(server_id), str(guild_id), str(server_name or "DayZ Server"), str(game), time.time()),
    )


def record_event(server_id, guild_id, server_name, event):
    event_id = str(event.get("id") or "").strip()
    if not event_id:
        raise ValueError("Statistics events require a stable event ID.")
    event_type = str(event.get("type") or "").lower()
    if event_type not in {"kill", "pve_death"}:
        return False
    now = time.time()
    with _LOCK, _connect() as db:
        _upsert_server(db, server_id, guild_id, server_name)
        inserted = db.execute(
            "INSERT OR IGNORE INTO processed_events(server_id,event_id,processed_at) VALUES(?,?,?)",
            (str(server_id), event_id, now),
        ).rowcount
        if not inserted:
            return False

        def ensure_player(platform_id, name):
            platform_id = str(platform_id or "").strip().casefold()
            if not platform_id or platform_id.casefold() in {"unknown", "none", "null"}:
                return None
            db.execute(
                """INSERT OR IGNORE INTO player_stats
                   (server_id,platform,platform_id,gamertag,updated_at)
                   VALUES(?,?,?,?,?)""",
                (str(server_id), "xbox", platform_id, str(name or "")[:96], now),
            )
            if name:
                db.execute(
                    "UPDATE player_stats SET gamertag=?,updated_at=? WHERE server_id=? AND platform='xbox' AND platform_id=?",
                    (str(name)[:96], now, str(server_id), platform_id),
                )
            return platform_id

        def get_player(platform_id):
            return db.execute(
                "SELECT * FROM player_stats WHERE server_id=? AND platform='xbox' AND platform_id=?",
                (str(server_id), platform_id),
            ).fetchone()

        if event_type == "kill":
            killer_id = ensure_player(event.get("killer_guid"), event.get("killer"))
            victim_id = ensure_player(event.get("victim_guid"), event.get("victim"))
            weapon = str(event.get("weapon") or "Unknown").strip()[:160] or "Unknown"
            headshot = bool(event.get("headshot")) or "head" in str(event.get("hitzone") or "").casefold()
            try:
                distance = max(0.0, float(event.get("distance") or 0))
            except (TypeError, ValueError):
                distance = 0.0
            if killer_id:
                row = get_player(killer_id)
                weapons = json.loads(row["weapons_json"] or "{}")
                weapons[weapon] = int(weapons.get(weapon, 0)) + 1
                db.execute(
                    """UPDATE player_stats SET kills=kills+1,current_streak=current_streak+1,
                       best_streak=MAX(best_streak,current_streak+1),headshots=headshots+?,
                       longest_kill=MAX(longest_kill,?),weapons_json=?,updated_at=?
                       WHERE server_id=? AND platform='xbox' AND platform_id=?""",
                    (1 if headshot else 0, distance, json.dumps(weapons), now, str(server_id), killer_id),
                )
            if victim_id:
                db.execute(
                    """UPDATE player_stats SET pvp_deaths=pvp_deaths+1,current_streak=0,updated_at=?
                       WHERE server_id=? AND platform='xbox' AND platform_id=?""",
                    (now, str(server_id), victim_id),
                )
        else:
            victim_id = ensure_player(event.get("victim_guid"), event.get("victim"))
            if victim_id:
                db.execute(
                    """UPDATE player_stats SET pve_deaths=pve_deaths+1,current_streak=0,updated_at=?
                       WHERE server_id=? AND platform='xbox' AND platform_id=?""",
                    (now, str(server_id), victim_id),
                )
    return True


def seed_legacy_snapshot(server_id, guild_id, server_name, platform_id, gamertag, record):
    """Import a player's already-tracked per-server totals once, without replaying old events."""
    platform_id = str(platform_id or "").strip().casefold()
    if not platform_id:
        return False
    now = time.time()
    weapons = record.get("weapons", {}) if isinstance(record.get("weapons"), dict) else {}
    with _LOCK, _connect() as db:
        _upsert_server(db, server_id, guild_id, server_name)
        migrated = db.execute(
            "INSERT OR IGNORE INTO legacy_migrations(server_id,platform,platform_id,migrated_at) VALUES(?,?,?,?)",
            (str(server_id), "xbox", platform_id, now),
        ).rowcount
        if not migrated:
            return False
        db.execute(
            """INSERT OR IGNORE INTO player_stats
               (server_id,platform,platform_id,gamertag,updated_at)
               VALUES(?,?,?,?,?)""",
            (str(server_id), "xbox", platform_id, str(gamertag or "")[:96], now),
        )
        db.execute(
            """UPDATE player_stats SET kills=?,pvp_deaths=?,pve_deaths=?,current_streak=?,
               best_streak=?,headshots=?,longest_kill=?,weapons_json=?,gamertag=?,updated_at=?
               WHERE server_id=? AND platform='xbox' AND platform_id=?""",
            (int(record.get("kills", 0) or 0), int(record.get("deaths", 0) or 0),
             int(record.get("pve_deaths", 0) or 0), int(record.get("streak", 0) or 0),
             int(record.get("best_streak", 0) or 0), int(record.get("headshots", 0) or 0),
             float(record.get("longest_kill", 0) or 0), json.dumps(weapons),
             str(gamertag or "")[:96], now, str(server_id), platform_id),
        )
    return True


def _format(rows):
    result = {"kills": 0, "pvp_deaths": 0, "pve_deaths": 0, "best_streak": 0,
              "headshots": 0, "longest_kill": 0.0, "weapons": {}, "servers": []}
    for row in rows:
        result["kills"] += int(row["kills"] or 0)
        result["pvp_deaths"] += int(row["pvp_deaths"] or 0)
        result["pve_deaths"] += int(row["pve_deaths"] or 0)
        result["best_streak"] = max(result["best_streak"], int(row["best_streak"] or 0))
        result["headshots"] += int(row["headshots"] or 0)
        result["longest_kill"] = max(result["longest_kill"], float(row["longest_kill"] or 0))
        for weapon, count in json.loads(row["weapons_json"] or "{}").items():
            result["weapons"][weapon] = result["weapons"].get(weapon, 0) + int(count or 0)
        server_weapons = json.loads(row["weapons_json"] or "{}")
        most = min(server_weapons, key=lambda k: (-server_weapons[k], k.casefold())) if server_weapons else "No data"
        least = min(server_weapons, key=lambda k: (server_weapons[k], k.casefold())) if server_weapons else "No data"
        result["servers"].append({"server_id": row["server_id"], "guild_id": row["guild_id"],
                                  "server_name": row["server_name"], "game": row["game"],
                                  "kills": int(row["kills"] or 0), "pvp_deaths": int(row["pvp_deaths"] or 0),
                                  "pve_deaths": int(row["pve_deaths"] or 0),
                                  "best_streak": int(row["best_streak"] or 0),
                                  "headshots": int(row["headshots"] or 0),
                                  "longest_kill": float(row["longest_kill"] or 0),
                                  "most_used_gun": most, "least_used_gun": least})
    counts = result["weapons"]
    result["most_used_gun"] = min(counts, key=lambda k: (-counts[k], k.casefold())) if counts else "No data"
    result["least_used_gun"] = min(counts, key=lambda k: (counts[k], k.casefold())) if counts else "No data"
    return result


def get_server_stats(discord_user_id, server_id):
    platform_id = identity_for_discord(discord_user_id)
    if not platform_id:
        return None
    with _connect() as db:
        rows = db.execute(
            """SELECT p.*,s.guild_id,s.server_name,s.game FROM player_stats p
               JOIN servers s ON s.server_id=p.server_id
               WHERE p.server_id=? AND p.platform='xbox' AND p.platform_id=?""",
            (str(server_id), platform_id),
        ).fetchall()
    return _format(rows) if rows else None


def get_global_stats(discord_user_id):
    platform_id = identity_for_discord(discord_user_id)
    if not platform_id:
        return None
    with _connect() as db:
        rows = db.execute(
            """SELECT p.*,s.guild_id,s.server_name,s.game FROM player_stats p
               JOIN servers s ON s.server_id=p.server_id
               WHERE p.platform='xbox' AND p.platform_id=?""",
            (platform_id,),
        ).fetchall()
    return _format(rows) if rows else None


def list_player_servers(discord_user_id):
    platform_id = identity_for_discord(discord_user_id)
    if not platform_id:
        return []
    with _connect() as db:
        rows = db.execute(
            """SELECT p.*,s.guild_id,s.server_name,s.game FROM player_stats p
               JOIN servers s ON s.server_id=p.server_id
               WHERE p.platform='xbox' AND p.platform_id=? ORDER BY s.server_name COLLATE NOCASE""",
            (platform_id,),
        ).fetchall()
    return _format(rows)["servers"] if rows else []


def list_tracked_servers():
    with _connect() as db:
        rows = db.execute("SELECT server_id,guild_id,server_name,game FROM servers ORDER BY server_name COLLATE NOCASE").fetchall()
    return [dict(row) for row in rows]
