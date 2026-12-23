"""Pirates Music: per-guild Lavalink playback using Wavelink's native queue."""
import asyncio
import logging
import os
import re
from collections import defaultdict
from urllib.parse import urlparse

import discord
from discord import app_commands
import wavelink

log = logging.getLogger("pirates.music")


class ReliablePlayer(wavelink.Player):
    """Handle Discord's voice events arriving in either order.

    Wavelink dispatches the Lavalink voice update from on_voice_server_update.
    If Discord delivers that event before the session_id in
    on_voice_state_update, the first dispatch has incomplete data. Retry once
    the session_id arrives so the connection event can complete.
    """

    async def on_voice_state_update(self, data, /):
        await super().on_voice_state_update(data)
        voice = self._voice_state.get("voice", {})
        if (
            data.get("channel_id")
            and voice.get("session_id")
            and voice.get("token")
            and voice.get("endpoint")
            and not self._connection_event.is_set()
        ):
            log.info(
                "Completing delayed voice handshake for guild %s after session update",
                self.guild.id if self.guild else "unknown",
            )
            await self._dispatch_voice_update()
_sessions = {}
_locks = defaultdict(asyncio.Lock)
_voice_locks = defaultdict(asyncio.Lock)
MAX_QUEUE = 100
SEARCH_TIMEOUT = 20


def _title(value, limit=100):
    return re.sub(r"[\r\n\t]+", " ", str(value or "Unknown track"))[:limit]


def _state(guild_id):
    return _sessions.setdefault(guild_id, {"text_channel": None, "volume": 50})


def _is_url(value):
    try:
        return urlparse(value).scheme in {"http", "https"} and bool(urlparse(value).netloc)
    except Exception:
        return False


async def _connect_lavalink(bot):
    """Connect once; Wavelink owns automatic reconnection after the first connection."""
    if getattr(bot, "_pirates_lavalink_configured", False):
        return
    task = getattr(bot, "_pirates_lavalink_task", None)
    if task is not None and not task.done():
        return

    ready_event = getattr(bot, "_pirates_lavalink_ready_event", None)
    if ready_event is None:
        ready_event = asyncio.Event()
        bot._pirates_lavalink_ready_event = ready_event

    async def connect_forever():
        uri = os.getenv("LAVALINK_URI", "http://lavalink.railway.internal:2333").strip()
        delay = 5
        while not getattr(bot, "_pirates_lavalink_configured", False):
            password = os.getenv("LAVALINK_PASSWORD")
            if not password:
                log.error("LAVALINK_PASSWORD is missing; music cannot connect.")
                await asyncio.sleep(30)
                continue
            try:
                await wavelink.Pool.connect(
                    nodes=[wavelink.Node(
                        identifier="pirates-lavalink",
                        uri=uri,
                        password=password,
                        retries=3,
                    )],
                    client=bot,
                )
                bot._pirates_lavalink_configured = True
                await asyncio.wait_for(ready_event.wait(), timeout=30)
                log.info("Pirates music connected to Lavalink at %s", uri)
                return
            except Exception:
                bot._pirates_lavalink_configured = False
                log.exception("Initial Lavalink connection failed; retrying in %s seconds.", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    bot._pirates_lavalink_task = asyncio.create_task(
        connect_forever(), name="pirates-lavalink-connect"
    )


def register_music_commands(bot):
    async def reply(interaction, message, ephemeral=True, **kwargs):
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=ephemeral, **kwargs)
        else:
            await interaction.response.send_message(message, ephemeral=ephemeral, **kwargs)

    async def in_guild(interaction):
        if interaction.guild is None:
            await reply(interaction, "Music commands only work inside a Discord server.")
            return False
        return True

    async def connect_member(interaction):
        if not await in_guild(interaction):
            return None
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            await reply(interaction, "Join a voice channel first, then use /join or /play.")
            return None
        channel = member_voice.channel
        me = interaction.guild.me
        permissions = channel.permissions_for(me) if me else None
        if permissions is None or not permissions.connect or not permissions.speak:
            await reply(interaction, "I need Connect and Speak permissions in that voice channel.")
            return None
        if not getattr(bot, "_pirates_lavalink_ready", False):
            await reply(interaction, "The music server is reconnecting. Please try again in a moment.")
            return None

        # Serialize all /join, /play and search-menu connection attempts per guild.
        # Concurrent channel.connect() calls race Discord's two-part voice handshake
        # (VOICE_STATE_UPDATE and VOICE_SERVER_UPDATE) and can time out each other.
        async with _voice_locks[interaction.guild_id]:
            voice = interaction.guild.voice_client
            try:
                if isinstance(voice, wavelink.Player) and voice.connected:
                    if voice.channel != channel:
                        if voice.current is not None:
                            await reply(interaction, "I'm already playing in another voice channel. Use /stop there first.")
                            return None
                        await voice.move_to(channel)
                    return voice
                if voice is not None:
                    try:
                        await voice.disconnect(force=True)
                    except Exception:
                        log.warning("Could not clear stale voice session.", exc_info=True)
                log.info(
                    "Starting voice handshake for guild %s in channel %s",
                    interaction.guild_id, channel.id,
                )
                player = await channel.connect(
                    cls=ReliablePlayer, timeout=45, reconnect=True, self_deaf=True
                )
                player.inactive_timeout = 180
                log.info(
                    "Voice handshake completed for guild %s in channel %s",
                    interaction.guild_id, channel.id,
                )
                return player
            except discord.Forbidden:
                await reply(interaction, "Discord denied my voice connection. Check my Connect and Speak permissions.")
                return None
            except Exception:
                log.exception("Voice connection failed in guild %s", interaction.guild_id)
                await reply(interaction, "I couldn't connect to voice chat. Please try /join again.")
                return None

    async def announce(guild_id, message):
        channel = _state(guild_id)["text_channel"]
        if channel:
            try:
                await channel.send(message)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not send music announcement in guild %s", guild_id)

    async def start_next(guild_id, after_end=False):
        """Drain the Wavelink queue until one track starts or the queue is empty."""
        state = _state(guild_id)
        async with _locks[guild_id]:
            guild = bot.get_guild(guild_id)
            player = guild.voice_client if guild else None
            if not isinstance(player, wavelink.Player) or not player.connected:
                return
            if player.current is not None and not after_end:
                return
            while player.queue:
                track = player.queue.get()
                try:
                    await player.play(track, replace=after_end, volume=state["volume"])
                    log.info(
                        "Started track in guild %s: %s",
                        guild_id,
                        _title(getattr(track, "title", "Unknown track")),
                    )
                    return
                except Exception:
                    log.exception(
                        "Could not start track in guild %s: %s",
                        guild_id,
                        _title(getattr(track, "title", "Unknown track")),
                    )
                    await announce(
                        guild_id,
                        "⚠️ I couldn't play that track, so I'm moving on to the next one.",
                    )
            log.info("Music queue is empty in guild %s.", guild_id)

    async def track_started(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        track = getattr(payload, "original", None) or payload.track
        await announce(
            player.guild.id,
            "🎶 Now playing: **" + _title(getattr(track, "title", "Unknown track")) + "**",
        )

    async def track_ended(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        reason = getattr(payload, "reason", "")
        reason = str(getattr(reason, "value", reason)).casefold().replace("_", "")
        if reason not in {"finished", "stopped"}:
            return
        ended = getattr(payload, "original", None) or payload.track
        current = player.current
        ended_id = getattr(ended, "identifier", None)
        current_id = getattr(current, "identifier", None)
        # Ignore delayed end events from a replaced track.
        if current is not None and ended_id and current_id and ended_id != current_id:
            return
        await start_next(player.guild.id, after_end=True)

    async def track_exception(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        failed = getattr(payload, "track", None)
        log.error(
            "Lavalink track exception in guild %s for %s: %s",
            player.guild.id,
            _title(getattr(failed, "title", "Unknown track")),
            getattr(payload, "exception", "Unknown error"),
        )
        # YouTube often returns searchable results that later fail playback when
        # its anonymous clients are challenged. Retry the same song via JioSaavn
        # before giving up and advancing the queue.
        fallback_query = " ".join(
            part for part in (
                getattr(failed, "title", ""),
                getattr(failed, "author", ""),
            ) if part
        ).strip()
        try:
            source_value = getattr(failed, "source", None)
            source_name = str(getattr(source_value, "name", source_value) or "").casefold()
            log.info(
                "Failed track source in guild %s: %r (normalized=%s)",
                player.guild.id, source_value, source_name,
            )
            # Try independent direct-streaming sources in order. SoundCloud is
            # available on this Lavalink node without account cookies; JioSaavn
            # remains a secondary option. YouTube is deliberately not retried here.
            if fallback_query:
                requested_title = str(getattr(failed, "title", "") or "").casefold()
                unwanted_version = re.compile(
                    r"\b(instrumental|karaoke|backing\s+track|minus\s+one|"
                    r"karaoke\s+version|cover\s+version|tribute\s+version)\b",
                    re.IGNORECASE,
                )
                for source in ("scsearch", "jssearch"):
                    try:
                        alternatives = await asyncio.wait_for(
                            wavelink.Playable.search(fallback_query, source=source),
                            timeout=SEARCH_TIMEOUT,
                        )
                        alternatives = list(alternatives or [])
                        safe_alternatives = [
                            item for item in alternatives
                            if not unwanted_version.search(str(getattr(item, "title", "") or ""))
                        ]
                        if requested_title:
                            exact = [
                                item for item in safe_alternatives
                                if requested_title in str(getattr(item, "title", "") or "").casefold()
                                or str(getattr(item, "title", "") or "").casefold() in requested_title
                            ]
                            if exact:
                                safe_alternatives = exact
                        if safe_alternatives:
                            fallback = safe_alternatives[0]
                            log.info("Retrying failed track via %s: %s", source, _title(fallback.title))
                            await announce(
                                player.guild.id,
                                "🔄 The first source couldn't stream that result; trying another music source.",
                            )
                            await player.play(fallback, replace=True, volume=_state(player.guild.id)["volume"])
                            return
                        log.warning("No suitable result via %s for %s", source, _title(requested_title))
                    except Exception:
                        log.exception("Fallback search via %s failed in guild %s", source, player.guild.id)
        except Exception:
            log.exception("Alternate-source retry failed in guild %s", player.guild.id)
        await announce(player.guild.id, "⚠️ That track failed on all available sources. I'll skip it and continue the queue.")
        try:
            if player.current is not None:
                await player.skip(force=True)
        except Exception:
            log.exception("Could not skip failed track in guild %s", player.guild.id)

    async def track_stuck(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        log.warning("Track became stuck in guild %s; skipping.", player.guild.id)
        await announce(player.guild.id, "⚠️ Audio stalled on that track. Skipping it.")
        try:
            if player.current is not None:
                await player.skip(force=True)
        except Exception:
            log.exception("Could not skip stuck track in guild %s", player.guild.id)

    async def node_disconnected(payload):
        bot._pirates_lavalink_ready = False
        event = getattr(bot, "_pirates_lavalink_ready_event", None)
        if event:
            event.clear()
        log.warning("Lavalink node %s disconnected; Wavelink will reconnect automatically.", payload.node.identifier)

    async def node_ready(payload):
        bot._pirates_lavalink_ready = True
        bot._pirates_lavalink_configured = True
        event = getattr(bot, "_pirates_lavalink_ready_event", None)
        if event:
            event.set()
        log.info("Lavalink node %s is ready (resumed=%s).", payload.node.identifier, payload.resumed)

    async def inactive_player(player):
        if player.guild is None or player.current is not None or player.queue:
            return
        try:
            await announce(player.guild.id, "👋 The music queue has been empty for a while, so I'm leaving voice chat.")
            await player.disconnect(force=True)
        except Exception:
            log.exception("Inactive music disconnect failed in guild %s", player.guild.id)

    async def connect_lavalink_listener():
        await _connect_lavalink(bot)

    bot.add_listener(connect_lavalink_listener, "on_ready")
    bot.add_listener(node_ready, "on_wavelink_node_ready")
    bot.add_listener(node_disconnected, "on_wavelink_node_disconnected")
    bot.add_listener(track_started, "on_wavelink_track_start")
    bot.add_listener(track_ended, "on_wavelink_track_end")
    bot.add_listener(track_exception, "on_wavelink_track_exception")
    bot.add_listener(track_stuck, "on_wavelink_track_stuck")
    bot.add_listener(inactive_player, "on_wavelink_inactive_player")

    class SongSelect(discord.ui.Select):
        def __init__(self, tracks, requester_id):
            self.tracks = tracks
            self.requester_id = requester_id
            options = [
                discord.SelectOption(
                    label=_title(track.title, 95),
                    description=_title(
                        f"{getattr(track, 'author', None) or 'Unknown artist'} • "
                        f"{getattr(getattr(track, 'source', None), 'name', getattr(track, 'source', 'Audio'))}",
                        90,
                    ),
                    value=str(index),
                )
                for index, track in enumerate(tracks[:25])
            ]
            super().__init__(placeholder="Choose a song to add to the queue…", options=options)

        async def callback(self, interaction):
            if interaction.user.id != self.requester_id:
                return await reply(interaction, "Only the person who searched can choose these results.")
            player = await connect_member(interaction)
            if player is None:
                return
            track = self.tracks[int(self.values[0])]
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            if len(player.queue) >= MAX_QUEUE:
                return await reply(interaction, f"The queue is full (maximum {MAX_QUEUE} upcoming tracks).")
            player.queue.put(track)
            position = len(player.queue) + (1 if player.current is not None else 0)
            await interaction.response.edit_message(
                content=f"🏴‍☠️ Added **{_title(track.title)}** to the queue (position **{position}**).",
                view=None,
            )
            await start_next(interaction.guild_id)

    class SearchResultsView(discord.ui.View):
        def __init__(self, tracks, requester_id):
            super().__init__(timeout=90)
            self.add_item(SongSelect(tracks, requester_id))

    async def search_tracks(query):
        """Resolve JioSaavn/SoundCloud links; prefer SoundCloud for searches."""
        if _is_url(query):
            host = (urlparse(query).hostname or "").lower()
            is_jiosaavn = host == "jiosaavn.com" or host.endswith(".jiosaavn.com")
            is_soundcloud = host == "soundcloud.com" or host.endswith(".soundcloud.com")
            if not (is_jiosaavn or is_soundcloud):
                raise ValueError("Please use a JioSaavn or SoundCloud link. YouTube links are not supported.")
            result = await asyncio.wait_for(
                wavelink.Playable.search(query), timeout=SEARCH_TIMEOUT
            )
            if isinstance(result, wavelink.Playlist):
                return "playlist", list(result.tracks)
            tracks = list(result or [])
            return "direct", tracks[:1]

        # Combine results from every configured source. Returning as soon as the
        # first source responds hides songs that are only indexed elsewhere.
        combined = []
        seen = set()
        for source in ("scsearch", "jssearch", "ytsearch"):
            try:
                result = await asyncio.wait_for(
                    wavelink.Playable.search(query, source=source),
                    timeout=SEARCH_TIMEOUT,
                )
                items = list(result.tracks) if isinstance(result, wavelink.Playlist) else list(result or [])
                for track in items:
                    identifier = getattr(track, "identifier", None)
                    key = (str(identifier).casefold() if identifier else
                           (_title(getattr(track, "title", "")).casefold(),
                            _title(getattr(track, "author", "")).casefold()))
                    if key in seen:
                        continue
                    seen.add(key)
                    combined.append(track)
                    if len(combined) >= 25:
                        break
                log.info("Music search found %s results using %s (combined total %s)",
                         len(items), source, len(combined))
                if len(combined) >= 25:
                    break
            except asyncio.TimeoutError:
                log.warning("Music search timed out using %s", source)
            except Exception:
                log.exception("Music search failed using %s", source)
        return "search", combined

    @bot.tree.command(name="join", description="Join the voice channel you're currently in")
    async def music_join(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        player = await connect_member(interaction)
        if player is None:
            return
        _state(interaction.guild_id)["text_channel"] = interaction.channel
        await reply(interaction, f"🏴‍☠️ Joined {player.channel.name}. Use /play to search for music.")

    @bot.tree.command(name="play", description="Play a song or playlist, or search for music")
    @app_commands.describe(song="Song title, artist, or a music link")
    async def music_play(interaction: discord.Interaction, song: str):
        if not await in_guild(interaction):
            return
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            return await reply(interaction, "Join a voice channel first, then use /play.")
        if not getattr(bot, "_pirates_lavalink_ready", False):
            return await reply(interaction, "The music server is reconnecting. Please try /play again shortly.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            kind, tracks = await search_tracks(song.strip())
            if not tracks:
                return await interaction.followup.send(
                    "I couldn't find a playable track. Try another title or a SoundCloud/JioSaavn link.",
                    ephemeral=True,
                )
            player = await connect_member(interaction)
            if player is None:
                return
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            if kind in {"direct", "playlist"}:
                remaining = max(0, MAX_QUEUE - len(player.queue))
                if kind == "playlist":
                    tracks = tracks[:remaining]
                    if not tracks:
                        return await interaction.followup.send("The queue is full.", ephemeral=True)
                    player.queue.put(tracks)
                    await interaction.followup.send(
                        f"📃 Added **{len(tracks)}** playlist tracks to the queue.",
                        ephemeral=True,
                    )
                else:
                    if remaining <= 0:
                        return await interaction.followup.send("The queue is full.", ephemeral=True)
                    player.queue.put(tracks[0])
                    await interaction.followup.send(
                        f"🎶 Added **{_title(tracks[0].title)}** to the queue.",
                        ephemeral=True,
                    )
                await start_next(interaction.guild_id)
                return
            await interaction.followup.send(
                f"Search results for **{_title(song, 150)}** — choose a track:",
                view=SearchResultsView(tracks, interaction.user.id),
                ephemeral=True,
            )
        except asyncio.TimeoutError:
            await interaction.followup.send("The music search timed out. Please try again.", ephemeral=True)
        except Exception:
            log.exception("Music search/play failed for %r", song)
            await interaction.followup.send("Music search is temporarily unavailable. Please try again shortly.", ephemeral=True)

    @bot.tree.command(name="testaudio", description="Play a short test tone to check voice audio")
    async def music_testaudio(interaction: discord.Interaction):
        player = await connect_member(interaction)
        if player is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            kind, tracks = await search_tracks("440 Hz test tone")
            if not tracks:
                return await interaction.followup.send(
                    "I couldn't find a playable test tone. The configured music sources may be unavailable.",
                    ephemeral=True,
                )
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            player.queue.put(tracks[0])
            await interaction.followup.send("🔊 Queued an audio test. You should hear it in voice chat.", ephemeral=True)
            await start_next(interaction.guild_id)
        except Exception:
            log.exception("Audio test failed in guild %s", interaction.guild_id)
            await interaction.followup.send("The audio test could not start. Please try again.", ephemeral=True)

    @bot.tree.command(name="pause", description="Pause the current song")
    async def music_pause(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.current is not None and not player.paused:
            try:
                await player.pause(True)
                await reply(interaction, "⏸️ Music paused.")
            except Exception:
                log.exception("Pause failed in guild %s", interaction.guild_id)
                await reply(interaction, "I couldn't pause the music. Please try again.")
        elif isinstance(player, wavelink.Player) and player.paused:
            await reply(interaction, "The music is already paused.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="resume", description="Resume paused music")
    async def music_resume(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.paused:
            try:
                await player.pause(False)
                await reply(interaction, "▶️ Music resumed.")
            except Exception:
                log.exception("Resume failed in guild %s", interaction.guild_id)
                await reply(interaction, "I couldn't resume the music. Please try again.")
        else:
            await reply(interaction, "The music isn't paused.")

    @bot.tree.command(name="skip", description="Skip the current song")
    async def music_skip(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.current is not None:
            try:
                await player.skip(force=True)
                await reply(interaction, "⏭️ Skipped the current song.")
            except Exception:
                log.exception("Skip failed in guild %s", interaction.guild_id)
                await reply(interaction, "I couldn't skip the current song. Please try again.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="queue", description="Show the current song and upcoming queue")
    async def music_queue(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if not isinstance(player, wavelink.Player):
            return await reply(interaction, "The music queue is empty.")
        lines = []
        if player.current:
            lines.append("🎶 Now playing: **" + _title(player.current.title) + "**")
        upcoming = list(player.queue)
        lines.extend(
            f"{index}. {_title(track.title)}"
            for index, track in enumerate(upcoming[:15], 1)
        )
        if len(upcoming) > 15:
            lines.append(f"…and {len(upcoming) - 15} more.")
        await reply(interaction, "\n".join(lines) if lines else "The music queue is empty.")

    @bot.tree.command(name="nowplaying", description="Show the song currently playing")
    async def music_nowplaying(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        current = player.current if isinstance(player, wavelink.Player) else None
        await reply(
            interaction,
            "🎶 **" + _title(current.title) + "**" if current else "Nothing is currently playing.",
        )

    @bot.tree.command(name="volume", description="Set music volume from 0 to 200 percent")
    @app_commands.describe(level="0 mutes, 50 is half volume, 100 is normal, 200 is maximum")
    async def music_volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if not isinstance(player, wavelink.Player) or not player.connected:
            return await reply(interaction, "Join a voice channel and start music first.")
        try:
            await player.set_volume(level)
            _state(interaction.guild_id)["volume"] = level
            await reply(interaction, f"🔊 Music volume set to {level}%.")
        except Exception:
            log.exception("Volume change failed in guild %s", interaction.guild_id)
            await reply(interaction, "I couldn't change the volume. Please try again.")

    @bot.tree.command(name="stop", description="Stop playback, clear the queue, and leave voice chat")
    async def music_stop(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player):
            player.queue.clear()
            try:
                await player.disconnect(force=True)
            except Exception:
                log.exception("Music disconnect failed in guild %s", interaction.guild_id)
                return await reply(interaction, "I couldn't disconnect cleanly. Please try /stop again.")
        await reply(interaction, "🏴‍☠️ Stopped the music, cleared the queue, and left voice chat.")

    log.info(
        "Registered Wavelink music commands: join, play, testaudio, pause, resume, "
        "skip, queue, nowplaying, volume, stop"
    )
