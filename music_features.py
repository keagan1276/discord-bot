"""Pirates Music: multi-source playback through a dedicated Lavalink node."""
import asyncio
import logging
import os
import re
from collections import defaultdict

import discord
from discord import app_commands
import wavelink

log = logging.getLogger("pirates.music")
_sessions = {}
_locks = defaultdict(asyncio.Lock)


def _title(value, limit=100):
    return re.sub(r"[\r\n\t]+", " ", str(value or "Unknown track"))[:limit]


def _state(guild_id):
    return _sessions.setdefault(guild_id, {
        "queue": [], "current": None, "starting": False,
        "text_channel": None, "volume": 50,
    })


async def _connect_lavalink(bot):
    """Retry initial node setup indefinitely; Wavelink handles later reconnects."""
    task = getattr(bot, "_pirates_lavalink_task", None)
    if task is not None and not task.done():
        return

    async def connect_forever():
        uri = os.getenv("LAVALINK_URI", "http://lavalink.railway.internal:2333").strip()
        delay = 5
        while not getattr(bot, "_pirates_lavalink_ready", False):
            password = os.getenv("LAVALINK_PASSWORD")
            if not password:
                log.error("LAVALINK_PASSWORD is missing; music cannot connect to Lavalink.")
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
            except Exception:
                log.exception("Lavalink connection failed; retrying in %s seconds.", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            else:
                bot._pirates_lavalink_ready = True
                log.info("Connected Pirates music to Lavalink at %s", uri)
                return

    bot._pirates_lavalink_task = asyncio.create_task(connect_forever(), name="pirates-lavalink-connect")


def register_music_commands(bot):
    async def reply(interaction, message, ephemeral=True):
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(message, ephemeral=ephemeral)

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
        permissions = channel.permissions_for(interaction.guild.me)
        if not permissions.connect or not permissions.speak:
            await reply(interaction, "I need Connect and Speak permissions in that voice channel.")
            return None
        if not getattr(bot, "_pirates_lavalink_ready", False):
            await reply(interaction, "The music service is connecting to Lavalink. Please try again in a moment.")
            return None
        voice = interaction.guild.voice_client
        try:
            if isinstance(voice, wavelink.Player) and voice.connected:
                if voice.channel != channel:
                    if voice.playing:
                        await reply(interaction, "I'm already playing in another voice channel. Use /stop there first.")
                        return None
                    await voice.move_to(channel)
                return voice
            if voice is not None:
                try:
                    await voice.disconnect(force=True)
                except Exception:
                    log.warning("Could not clear the previous voice session.", exc_info=True)
            return await channel.connect(cls=wavelink.Player, timeout=30, reconnect=True)
        except discord.Forbidden:
            await reply(interaction, "Discord denied my voice connection. Please check Connect and Speak permissions.")
            return None
        except Exception:
            log.exception("Lavalink voice connection failed in guild %s", interaction.guild_id)
            await reply(interaction, "I couldn't connect to the voice channel. Please try /join again in a moment.")
            return None

    async def announce(guild_id, message):
        channel = _state(guild_id)["text_channel"]
        if channel:
            try:
                await channel.send(message)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not send music announcement in guild %s", guild_id)

    async def start_next(guild_id):
        state = _state(guild_id)
        async with _locks[guild_id]:
            guild = bot.get_guild(guild_id)
            player = guild.voice_client if guild else None
            if not isinstance(player, wavelink.Player) or not player.connected:
                state["current"] = None
                state["starting"] = False
                return
            if player.playing or state["starting"]:
                return
            state["starting"] = True
            try:
                while state["queue"] and not player.playing:
                    track = state["queue"].pop(0)
                    state["current"] = track
                    try:
                        await player.play(track, volume=state["volume"])
                        return
                    except Exception:
                        log.exception("Lavalink could not start track %r in guild %s", _title(getattr(track, "title", "Unknown track")), guild_id)
                        state["current"] = None
                        await announce(guild_id, "⚠️ Couldn't start **" + _title(getattr(track, "title", "Unknown track")) + "**. Trying the next queued track.")
                if not state["queue"] and not player.playing:
                    state["current"] = None
            finally:
                state["starting"] = False

    async def track_started(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        track = payload.original or payload.track
        _state(player.guild.id)["current"] = track
        await announce(player.guild.id, "🎶 Now playing: **" + _title(track.title) + "**")

    async def track_ended(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        reason = str(getattr(payload, "reason", "")).casefold()
        if reason not in {"finished", "stopped", "loadfailed", "load_failed"}:
            return
        guild_id = player.guild.id
        state = _state(guild_id)
        ended = payload.original or payload.track
        async with _locks[guild_id]:
            current = state["current"]
            if current is None:
                return
            current_id = getattr(current, "identifier", None)
            ended_id = getattr(ended, "identifier", None)
            if current_id and ended_id and current_id != ended_id:
                return
            state["current"] = None
        await start_next(guild_id)

    async def track_exception(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        guild_id = player.guild.id
        failed = getattr(payload, "original", None) or payload.track
        exception = getattr(payload, "exception", None)
        log.error("Lavalink track failed in guild %s: title=%s exception=%s", guild_id, _title(getattr(failed, "title", "Unknown track")), exception)
        state = _state(guild_id)
        async with _locks[guild_id]:
            current = state["current"]
            current_id = getattr(current, "identifier", None)
            failed_id = getattr(failed, "identifier", None)
            if current is None or (current_id and failed_id and current_id != failed_id):
                return
            state["current"] = None
        await announce(guild_id, "⚠️ That track failed to play. I'll try the next queued song.")
        await start_next(guild_id)

    async def track_stuck(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        guild_id = player.guild.id
        log.warning("Lavalink track became stuck in guild %s; skipping it.", guild_id)
        state = _state(guild_id)
        async with _locks[guild_id]:
            state["current"] = None
        await announce(guild_id, "⚠️ Audio stalled on that track. Skipping to the next song.")
        try:
            await player.skip()
        except Exception:
            log.exception("Could not skip stuck track in guild %s", guild_id)
        finally:
            await start_next(guild_id)

    async def node_disconnected(payload):
        bot._pirates_lavalink_ready = False
        log.warning("Lavalink node %s disconnected; waiting for Wavelink to reconnect.", payload.node.identifier)

    async def connect_lavalink_listener():
        await _connect_lavalink(bot)

    async def node_ready(payload):
        bot._pirates_lavalink_ready = True
        log.info("Lavalink node %s is ready (resumed=%s).", payload.node.identifier, payload.resumed)

    bot.add_listener(connect_lavalink_listener, "on_ready")
    bot.add_listener(node_ready, "on_wavelink_node_ready")
    bot.add_listener(node_disconnected, "on_wavelink_node_disconnected")
    bot.add_listener(track_started, "on_wavelink_track_start")
    bot.add_listener(track_ended, "on_wavelink_track_end")
    bot.add_listener(track_exception, "on_wavelink_track_exception")
    bot.add_listener(track_stuck, "on_wavelink_track_stuck")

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
                for index, track in enumerate(tracks[:5])
            ]
            super().__init__(placeholder="Choose a song to add to the queue…", options=options)

        async def callback(self, interaction):
            if interaction.user.id != self.requester_id:
                return await reply(interaction, "Only the person who searched can choose these results.")
            player = await connect_member(interaction)
            if player is None:
                return
            chosen = self.tracks[int(self.values[0])]
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            async with _locks[interaction.guild_id]:
                state["queue"].append(chosen)
                position = len(state["queue"]) + (1 if state["current"] else 0)
            await interaction.response.edit_message(
                content=f"🏴‍☠️ Added **{_title(chosen.title)}** to the queue (position **{position}**).",
                view=None,
            )
            await start_next(interaction.guild_id)

    class SearchResultsView(discord.ui.View):
        def __init__(self, tracks, requester_id):
            super().__init__(timeout=90)
            self.add_item(SongSelect(tracks, requester_id))

    @bot.tree.command(name="join", description="Join the voice channel you're currently in")
    async def music_join(interaction: discord.Interaction):
        player = await connect_member(interaction)
        if player is None:
            return
        _state(interaction.guild_id)["text_channel"] = interaction.channel
        await reply(interaction, f"🏴‍☠️ Joined {player.channel.name}. Use /play to search for music.")

    @bot.tree.command(name="play", description="Search YouTube, YouTube Music, and SoundCloud for a song")
    @app_commands.describe(song="Song title, artist, or search phrase")
    async def music_play(interaction: discord.Interaction, song: str):
        if not await in_guild(interaction):
            return
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            return await reply(interaction, "Join a voice channel first, then use /play.")
        if not getattr(bot, "_pirates_lavalink_ready", False):
            return await reply(interaction, "The music service is reconnecting. Please try /play again in a moment.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            # Try standard YouTube first: some YouTube Music searches return no
            # playable tracks even while the plugin is connected. Keep YTM and
            # SoundCloud as independent fallbacks.
            sources = (
                ("YouTube", wavelink.TrackSource.YouTube),
                ("YouTube Music", wavelink.TrackSource.YouTubeMusic),
                ("SoundCloud", wavelink.TrackSource.SoundCloud),
            )
            results = await asyncio.gather(
                *(asyncio.wait_for(wavelink.Playable.search(song, source=source), timeout=20) for _, source in sources),
                return_exceptions=True,
            )
            grouped = []
            for (source_name, _source), result in zip(sources, results):
                if isinstance(result, Exception):
                    log.warning("%s search failed for %r: %s", source_name, song, result)
                    continue
                found = list(result.tracks) if isinstance(result, wavelink.Playlist) else list(result or [])
                grouped.append((source_name, found))
            tracks, seen = [], set()
            for source_name, items in grouped:
                limit, added = (3 if source_name == "YouTube" else 2), 0
                for track in items:
                    identifier = getattr(track, "identifier", None) or getattr(track, "encoded", None)
                    if identifier and identifier in seen:
                        continue
                    if identifier:
                        seen.add(identifier)
                    tracks.append(track)
                    added += 1
                    if added >= limit or len(tracks) >= 5:
                        break
            if len(tracks) < 5:
                for _source_name, items in grouped:
                    for track in items:
                        identifier = getattr(track, "identifier", None) or getattr(track, "encoded", None)
                        if identifier and identifier in seen:
                            continue
                        if identifier:
                            seen.add(identifier)
                        tracks.append(track)
                        if len(tracks) >= 5:
                            break
                    if len(tracks) >= 5:
                        break
            if not tracks:
                return await interaction.followup.send(
                    "I couldn't find any tracks on YouTube Music or SoundCloud. Please try another search.",
                    ephemeral=True,
                )
            await interaction.followup.send(
                f"Music results for **{_title(song, 150)}** — choose a YouTube, YouTube Music, or SoundCloud result:",
                view=SearchResultsView(tracks, interaction.user.id),
                ephemeral=True,
            )
        except Exception:
            log.exception("Music search failed")
            await interaction.followup.send("Music search is temporarily unavailable. Please try again shortly.", ephemeral=True)

    @bot.tree.command(name="testaudio", description="Play a short test tone to check voice audio")
    async def music_testaudio(interaction: discord.Interaction):
        player = await connect_member(interaction)
        if player is None:
            return
        if player.playing:
            await reply(interaction, "Stop the current track with /stop before running the audio test.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            test_track = None
            for source_name, source in (
                ("YouTube", wavelink.TrackSource.YouTube),
                ("YouTube Music", wavelink.TrackSource.YouTubeMusic),
                ("SoundCloud", wavelink.TrackSource.SoundCloud),
            ):
                try:
                    results = await asyncio.wait_for(
                        wavelink.Playable.search("440 Hz test tone", source=source),
                        timeout=20,
                    )
                    if isinstance(results, wavelink.Playlist):
                        test_track = results.tracks[0] if results.tracks else None
                    else:
                        test_track = results[0] if results else None
                    if test_track is not None:
                        log.info("Audio test track found using %s.", source_name)
                        break
                except Exception:
                    log.exception("Audio test search failed using %s.", source_name)
            if test_track is None:
                return await interaction.followup.send("I couldn't find an audio test tone on either source.", ephemeral=True)
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            async with _locks[interaction.guild_id]:
                state["queue"].append(test_track)
            await interaction.followup.send("🔊 Queued an audio test tone.", ephemeral=True)
            await start_next(interaction.guild_id)
        except Exception:
            log.exception("Audio test tone failed")
            await interaction.followup.send("The audio test could not start. Check the Lavalink connection and try again.", ephemeral=True)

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
                log.exception("Could not pause music in guild %s", interaction.guild_id)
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
                log.exception("Could not resume music in guild %s", interaction.guild_id)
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
                await player.skip()
                await reply(interaction, "⏭️ Skipped the current song.")
            except Exception:
                log.exception("Could not skip music in guild %s", interaction.guild_id)
                await reply(interaction, "I couldn't skip the current song. Please try again.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="queue", description="Show the current song and upcoming queue")
    async def music_queue(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        lines = []
        player = interaction.guild.voice_client
        current = state["current"] or (player.current if isinstance(player, wavelink.Player) else None)
        if current:
            lines.append("🎶 Now playing: **" + _title(current.title) + "**")
        lines.extend(f"{index}. {_title(track.title)}" for index, track in enumerate(state["queue"], 1))
        await reply(interaction, "\n".join(lines) if lines else "The music queue is empty.")

    @bot.tree.command(name="nowplaying", description="Show the song currently playing")
    async def music_nowplaying(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        player = interaction.guild.voice_client
        current = state["current"] or (player.current if isinstance(player, wavelink.Player) else None)
        await reply(interaction, "🎶 **" + _title(current.title) + "**" if current else "Nothing is currently playing.")

    @bot.tree.command(name="volume", description="Set music volume from 0 to 200 percent")
    @app_commands.describe(level="0 mutes, 50 is half volume, 100 is normal, 200 is maximum")
    async def music_volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.connected:
            try:
                await player.set_volume(level)
            except Exception:
                log.exception("Could not change music volume in guild %s", interaction.guild_id)
                return await reply(interaction, "I couldn't change the volume. Please try again.")
        state["volume"] = level
        await reply(interaction, f"🔊 Music volume set to {level}%.")

    @bot.tree.command(name="stop", description="Stop playback, clear the queue, and leave voice chat")
    async def music_stop(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        player = interaction.guild.voice_client
        async with _locks[interaction.guild_id]:
            state["queue"].clear()
            state["current"] = None
            state["starting"] = False
        if isinstance(player, wavelink.Player) and player.connected:
            await player.disconnect(force=True)
            await reply(interaction, "🏴‍☠️ Stopped the music, cleared the queue, and left voice chat.")
        else:
            await reply(interaction, "Queue cleared. I'm not in a voice channel.")

    log.info("Registered Pirates Music commands using Lavalink: join, play, testaudio, pause, resume, skip, queue, nowplaying, volume, stop")
