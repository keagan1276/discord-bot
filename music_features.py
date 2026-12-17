"""Pirates Music: SoundCloud playback through a dedicated Lavalink node."""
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
_node_lock = asyncio.Lock()


def _title(value, limit=100):
    return re.sub(r"[\r\n\t]+", " ", str(value or "Unknown track"))[:limit]


def _state(guild_id):
    return _sessions.setdefault(guild_id, {
        "queue": [], "current": None, "text_channel": None, "volume": 50,
    })


async def _connect_lavalink(bot):
    if getattr(bot, "_pirates_lavalink_connecting", False):
        return
    uri = os.getenv("LAVALINK_URI", "http://lavalink.railway.internal:2333")
    password = os.getenv("LAVALINK_PASSWORD")
    if not password:
        log.error("LAVALINK_PASSWORD is missing; SoundCloud music is unavailable.")
        return
    async with _node_lock:
        if getattr(bot, "_pirates_lavalink_ready", False):
            return
        bot._pirates_lavalink_connecting = True
        try:
            for attempt in range(1, 25):
                try:
                    await wavelink.Pool.connect(
                        nodes=[wavelink.Node(
                            identifier="pirates-lavalink",
                            uri=uri,
                            password=password,
                            client=bot,
                            retries=3,
                        )],
                        client=bot,
                    )
                    bot._pirates_lavalink_ready = True
                    log.info("Connected Pirates music to Lavalink at %s", uri)
                    return
                except Exception:
                    log.exception("Lavalink connection attempt %s/24 failed", attempt)
                    await asyncio.sleep(5)
        finally:
            bot._pirates_lavalink_connecting = False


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
                return
            if player.playing or not state["queue"]:
                if not state["queue"] and not player.playing:
                    state["current"] = None
                return
            track = state["queue"].pop(0)
            state["current"] = track
        try:
            await player.play(track, volume=state["volume"])
            await announce(guild_id, "🎶 Now playing: **" + _title(track.title) + "**")
        except Exception:
            log.exception("Lavalink could not start track in guild %s", guild_id)
            async with _locks[guild_id]:
                state["current"] = None
            await announce(guild_id, "⚠️ Couldn't play **" + _title(track.title) + "**. Skipping to the next song.")
            await start_next(guild_id)

    async def track_ended(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        guild_id = player.guild.id
        state = _state(guild_id)
        async with _locks[guild_id]:
            state["current"] = None
        await start_next(guild_id)

    async def track_exception(payload):
        player = payload.player
        if player is None or player.guild is None:
            return
        guild_id = player.guild.id
        failed = getattr(payload, "track", None)
        exception = getattr(payload, "exception", None)
        log.error(
            "Lavalink track failed in guild %s: title=%s exception=%s",
            guild_id,
            _title(getattr(failed, "title", "Unknown track")),
            exception,
        )
        state = _state(guild_id)
        async with _locks[guild_id]:
            state["current"] = None
        await announce(
            guild_id,
            "⚠️ SoundCloud couldn't provide audio for that track. I'll try the next queued song; choose another search result if the queue is empty.",
        )
        await start_next(guild_id)

    async def connect_lavalink_listener():
        await _connect_lavalink(bot)

    bot.add_listener(connect_lavalink_listener, "on_ready")
    bot.add_listener(track_ended, "on_wavelink_track_end")
    bot.add_listener(track_exception, "on_wavelink_track_exception")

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
        await reply(interaction, f"🏴‍☠️ Joined {player.channel.name}. Use /play to search SoundCloud.")

    @bot.tree.command(name="play", description="Search SoundCloud and choose a song to play")
    @app_commands.describe(song="Song title, artist, or search phrase")
    async def music_play(interaction: discord.Interaction, song: str):
        if not await in_guild(interaction):
            return
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            return await reply(interaction, "Join a voice channel first, then use /play.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            # YouTube is the reliable primary source; SoundCloud is included as an
            # alternative because some SoundCloud uploads no longer expose playable formats.
            results = await asyncio.gather(
                wavelink.Playable.search(song, source=wavelink.TrackSource.YouTube),
                wavelink.Playable.search(song, source=wavelink.TrackSource.SoundCloud),
                return_exceptions=True,
            )
            grouped = []
            for source_name, result in zip(("YouTube", "SoundCloud"), results):
                if isinstance(result, Exception):
                    log.warning("%s search failed for %r: %s", source_name, song, result)
                    continue
                found = list(result.tracks) if isinstance(result, wavelink.Playlist) else list(result or [])
                grouped.append((source_name, found))
            youtube_tracks = next((items for source, items in grouped if source == "YouTube"), [])
            soundcloud_tracks = next((items for source, items in grouped if source == "SoundCloud"), [])
            tracks = youtube_tracks[:3] + soundcloud_tracks[:2]
            if len(tracks) < 5:
                used = {getattr(track, "identifier", None) for track in tracks}
                for _source, items in grouped:
                    for track in items:
                        if getattr(track, "identifier", None) not in used:
                            tracks.append(track)
                            used.add(getattr(track, "identifier", None))
                        if len(tracks) >= 5:
                            break
                    if len(tracks) >= 5:
                        break
            if not tracks:
                return await interaction.followup.send(
                    "I couldn't find playable tracks on YouTube or SoundCloud. Please try another search.",
                    ephemeral=True,
                )
            await interaction.followup.send(
                f"Music results for **{_title(song, 150)}** — choose a YouTube or SoundCloud result:",
                view=SearchResultsView(tracks, interaction.user.id),
                ephemeral=True,
            )
        except Exception:
            log.exception("Lavalink SoundCloud search failed")
            await interaction.followup.send("SoundCloud search is temporarily unavailable. Please try again shortly.", ephemeral=True)

    @bot.tree.command(name="testaudio", description="Play a short SoundCloud test tone to check voice audio")
    async def music_testaudio(interaction: discord.Interaction):
        player = await connect_member(interaction)
        if player is None:
            return
        if player.playing:
            await reply(interaction, "Stop the current track with /stop before running the audio test.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            results = await wavelink.Playable.search("440 Hz test tone", source=wavelink.TrackSource.YouTube)
            if not results:
                results = await wavelink.Playable.search("440 Hz test tone", source=wavelink.TrackSource.YouTubeMusic)
            if not results:
                return await interaction.followup.send("I couldn't find an audio test tone.", ephemeral=True)
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            async with _locks[interaction.guild_id]:
                state["queue"].append(results[0])
            await interaction.followup.send("🔊 Queued a SoundCloud test tone.", ephemeral=True)
            await start_next(interaction.guild_id)
        except Exception:
            log.exception("SoundCloud test tone failed")
            await interaction.followup.send("The SoundCloud audio test could not start.", ephemeral=True)

    @bot.tree.command(name="pause", description="Pause the current song")
    async def music_pause(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.playing:
            await player.pause(True)
            await reply(interaction, "⏸️ Music paused.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="resume", description="Resume paused music")
    async def music_resume(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.paused:
            await player.pause(False)
            await reply(interaction, "▶️ Music resumed.")
        else:
            await reply(interaction, "The music isn't paused.")

    @bot.tree.command(name="skip", description="Skip the current song")
    async def music_skip(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player) and player.playing:
            await player.skip()
            await reply(interaction, "⏭️ Skipped the current song.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="queue", description="Show the current song and upcoming queue")
    async def music_queue(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        lines = []
        if state["current"]:
            lines.append("🎶 Now playing: **" + _title(state["current"].title) + "**")
        lines.extend(f"{index}. {_title(track.title)}" for index, track in enumerate(state["queue"], 1))
        await reply(interaction, "\n".join(lines) if lines else "The music queue is empty.")

    @bot.tree.command(name="nowplaying", description="Show the song currently playing")
    async def music_nowplaying(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        current = _state(interaction.guild_id)["current"]
        await reply(interaction, "🎶 **" + _title(current.title) + "**" if current else "Nothing is currently playing.")

    @bot.tree.command(name="volume", description="Set music volume from 0 to 200 percent")
    @app_commands.describe(level="0 mutes, 50 is half volume, 100 is normal, 200 is maximum")
    async def music_volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        state["volume"] = level
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player):
            await player.set_volume(level)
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
        if isinstance(player, wavelink.Player) and player.connected:
            await player.disconnect(force=True)
            await reply(interaction, "🏴‍☠️ Stopped the music, cleared the queue, and left voice chat.")
        else:
            await reply(interaction, "Queue cleared. I'm not in a voice channel.")

    log.info("Registered Pirates Music commands using Lavalink: join, play, testaudio, pause, resume, skip, queue, nowplaying, volume, stop")
