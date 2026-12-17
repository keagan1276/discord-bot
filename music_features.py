"""Pirates Music: searchable SoundCloud playback and per-server voice controls."""
import asyncio
import ctypes.util
import logging
import re
from collections import defaultdict

import discord
from discord import app_commands
import yt_dlp
import imageio_ffmpeg

log = logging.getLogger("pirates.music")

# discord.py needs libopus to encode audio for voice transmission.
if not discord.opus.is_loaded():
    # Nixpacks may provide the shared library without an ldconfig cache, so
    # find_library() can return None even when the standard soname is loadable.
    _opus_library = ctypes.util.find_library("opus") or "libopus.so.0"
    try:
        discord.opus.load_opus(_opus_library)
        log.info("Loaded Discord Opus encoder from %s", _opus_library)
    except OSError:
        log.exception("Could not load the Opus library (%s); voice playback is unavailable.", _opus_library)
SEARCH_OPTIONS = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist", "noplaylist": True}
STREAM_OPTIONS = {"format": "bestaudio/best", "quiet": True, "no_warnings": True, "noplaylist": True}
FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
_sessions = {}
_locks = defaultdict(asyncio.Lock)


def _extract(query, options):
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(query, download=False)


def _title(value, limit=100):
    return re.sub(r"[\r\n\t]+", " ", str(value or "Unknown track"))[:limit]


def _state(guild_id):
    return _sessions.setdefault(guild_id, {
        "queue": [], "current": None, "source": None,
        "text_channel": None, "volume": 0.5, "generation": 0,
    })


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
            if voice and voice.is_connected():
                if voice.channel != channel:
                    if voice.is_playing() or voice.is_paused():
                        await reply(interaction, "I'm already playing in another voice channel. Use /stop there first.")
                        return None
                    await voice.move_to(channel)
                return voice

            # A stale VoiceClient can remain attached to the guild after a
            # failed/disconnected session. Calling channel.connect() then
            # raises "Already connected to a voice channel".
            if voice is not None:
                try:
                    await voice.disconnect(force=True)
                except (discord.ClientException, asyncio.TimeoutError, OSError):
                    log.warning("Could not clear stale voice connection; retrying fresh connection.", exc_info=True)

            voice = await channel.connect(timeout=30, reconnect=True)
            return voice
        except discord.Forbidden as exc:
            log.warning("Discord denied voice connection (check Connect/Speak permissions): %s", exc)
            await reply(interaction, "Discord denied my voice connection. Please check my Connect and Speak permissions for that channel.")
            return None
        except (discord.ClientException, asyncio.TimeoutError, OSError) as exc:
            log.exception("Voice connection failed in guild %s, channel %s", interaction.guild_id, channel.id)
            await reply(interaction, "I couldn't establish the voice connection. Try /stop, then /join again. If it continues, I'll check the connection logs.")
            return None

    async def announce(guild_id, message):
        channel = _state(guild_id)["text_channel"]
        if channel:
            try:
                await channel.send(message)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not send music announcement in guild %s", guild_id)

    async def track_finished(guild_id, generation):
        state = _state(guild_id)
        async with _locks[guild_id]:
            if generation != state["generation"]:
                return
            state["current"] = None
            state["source"] = None
        await start_next(guild_id)

    async def start_next(guild_id):
        state = _state(guild_id)
        async with _locks[guild_id]:
            guild = bot.get_guild(guild_id)
            voice = guild.voice_client if guild else None
            if not voice or not voice.is_connected():
                state["current"] = None
                state["source"] = None
                return
            if voice.is_playing() or voice.is_paused():
                return
            if not state["queue"]:
                state["current"] = None
                state["source"] = None
                return
            track = state["queue"].pop(0)
            state["current"] = track
            generation = state["generation"]

        try:
            try:
                info = await asyncio.to_thread(_extract, track["url"], STREAM_OPTIONS)
                if info and info.get("entries"):
                    info = next((entry for entry in info["entries"] if entry), None)
                if not info or not info.get("url"):
                    raise RuntimeError("No playable audio stream was returned.")
            except Exception as source_error:
                # SoundCloud results can be DRM-protected. Automatically try
                # the same title on YouTube instead of silently skipping it.
                log.warning(
                    "Primary music source failed for %r; trying YouTube fallback: %s",
                    track["title"], source_error,
                )
                fallback = await asyncio.to_thread(
                    _extract, "ytsearch1:" + track["title"], STREAM_OPTIONS
                )
                candidates = (fallback or {}).get("entries") or []
                info = next((entry for entry in candidates if entry and entry.get("url")), None)
                if not info:
                    raise RuntimeError(
                        "The selected source was unavailable and no playable YouTube result was found."
                    ) from source_error
            audio = discord.FFmpegPCMAudio(
                info["url"], before_options=FFMPEG_BEFORE_OPTIONS, options="-vn",
                executable=imageio_ffmpeg.get_ffmpeg_exe()
            )
            source = discord.PCMVolumeTransformer(audio, volume=state["volume"])
            async with _locks[guild_id]:
                guild = bot.get_guild(guild_id)
                voice = guild.voice_client if guild else None
                if (generation != state["generation"] or not voice
                        or not voice.is_connected() or voice.is_playing() or voice.is_paused()):
                    source.cleanup()
                    if generation == state["generation"]:
                        state["current"] = None
                    return
                state["source"] = source

                def after(error):
                    if error:
                        log.warning("Audio playback error in guild %s: %s", guild_id, error)
                    bot.loop.call_soon_threadsafe(
                        lambda: asyncio.create_task(track_finished(guild_id, generation))
                    )

                try:
                    voice.play(source, after=after)
                except Exception:
                    state["source"] = None
                    state["current"] = None
                    source.cleanup()
                    raise
            await announce(guild_id, "🎶 Now playing: **" + _title(info.get("title") or track["title"]) + "**")
        except Exception:
            log.exception("Could not play track in guild %s", guild_id)
            async with _locks[guild_id]:
                if generation == state["generation"]:
                    state["current"] = None
                    state["source"] = None
            await announce(guild_id, "⚠️ Couldn't play **" + _title(track["title"]) + "**. Skipping to the next song.")
            await start_next(guild_id)

    class SongSelect(discord.ui.Select):
        def __init__(self, tracks, requester_id):
            self.tracks = tracks
            self.requester_id = requester_id
            options = []
            for index, track in enumerate(tracks[:5]):
                options.append(discord.SelectOption(
                    label=_title(track.get("title"), 95),
                    description=_title(track.get("uploader") or track.get("artist") or "SoundCloud", 90),
                    value=str(index),
                ))
            super().__init__(placeholder="Choose a song to add to the queue…", options=options)

        async def callback(self, interaction):
            if interaction.user.id != self.requester_id:
                return await reply(interaction, "Only the person who searched can choose these results.")
            voice = await connect_member(interaction)
            if voice is None:
                return
            chosen = self.tracks[int(self.values[0])]
            url = chosen.get("webpage_url") or chosen.get("original_url") or chosen.get("url")
            if not url:
                return await reply(interaction, "That result has no playable link. Search for another song.")
            state = _state(interaction.guild_id)
            state["text_channel"] = interaction.channel
            item = {"title": _title(chosen.get("title")), "url": str(url)}
            async with _locks[interaction.guild_id]:
                state["queue"].append(item)
                position = len(state["queue"]) + (1 if state["current"] else 0)
            await interaction.response.edit_message(
                content=f"🏴‍☠️ Added **{item['title']}** to the queue (position **{position}**).",
                view=None,
            )
            await start_next(interaction.guild_id)

    class SearchResultsView(discord.ui.View):
        def __init__(self, tracks, requester_id):
            super().__init__(timeout=90)
            self.add_item(SongSelect(tracks, requester_id))

    @bot.tree.command(name="join", description="Join the voice channel you're currently in")
    async def music_join(interaction: discord.Interaction):
        voice = await connect_member(interaction)
        if voice is None:
            return
        _state(interaction.guild_id)["text_channel"] = interaction.channel
        await reply(interaction, f"🏴‍☠️ Joined {voice.channel.name}. Use /play to search for music.")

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
            result = await asyncio.to_thread(_extract, "scsearch5:" + song, SEARCH_OPTIONS)
            tracks = [
                item for item in (result or {}).get("entries", [])
                if item and (item.get("webpage_url") or item.get("original_url") or item.get("url"))
            ][:5]
            if not tracks:
                return await interaction.followup.send("I couldn't find matching songs. Try another search.", ephemeral=True)
            await interaction.followup.send(
                f"Search results for **{_title(song, 150)}** — choose one:",
                view=SearchResultsView(tracks, interaction.user.id),
                ephemeral=True,
            )
        except Exception:
            log.exception("SoundCloud search failed")
            await interaction.followup.send("Song search failed. Please try again in a moment.", ephemeral=True)

    @bot.tree.command(name="testaudio", description="Play a short test tone to check voice audio")
    async def music_testaudio(interaction: discord.Interaction):
        voice = await connect_member(interaction)
        if voice is None:
            return
        if voice.is_playing() or voice.is_paused():
            await reply(interaction, "Stop the current track with /stop before running the audio test.")
            return
        try:
            tone = discord.FFmpegPCMAudio(
                "sine=frequency=440:duration=5:sample_rate=48000",
                before_options="-f lavfi",
                options="-af volume=6",
                executable=imageio_ffmpeg.get_ffmpeg_exe(),
            )
            # discord.py catches OSError inside send_audio_packet, so count at
            # the lower UDP send_packet layer to distinguish real sends from drops.
            connection = voice._connection
            original_send_packet = connection.send_packet
            sent_packets = [0]
            send_errors = [0]

            def tracked_send_packet(packet):
                try:
                    result = original_send_packet(packet)
                    sent_packets[0] += 1
                    return result
                except OSError:
                    send_errors[0] += 1
                    log.exception(
                        "Discord voice UDP send failed guild=%s endpoint=%s:%s",
                        interaction.guild_id,
                        getattr(voice, "endpoint_ip", None),
                        getattr(voice, "voice_port", None),
                    )
                    raise

            connection.send_packet = tracked_send_packet

            def test_finished(error):
                connection.send_packet = original_send_packet
                log.info(
                    "Voice test finished guild=%s udp_packets_sent=%s udp_send_errors=%s "
                    "error=%s udp_endpoint=%s:%s encryption_mode=%s",
                    interaction.guild_id, sent_packets[0], send_errors[0], error,
                    getattr(voice, "endpoint_ip", None),
                    getattr(voice, "voice_port", None),
                    getattr(voice, "mode", None),
                )

            voice.play(tone, after=test_finished)
            await reply(interaction, "🔊 Playing a 5-second test tone. Can everyone hear it?")
        except Exception as exc:
            log.exception("Voice test tone failed in guild %s", interaction.guild_id)
            await reply(interaction, "⚠️ The voice audio test failed to start: " + _title(exc, 180))

    @bot.tree.command(name="pause", description="Pause the current song")
    async def music_pause(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        voice = interaction.guild.voice_client
        if voice and voice.is_playing():
            voice.pause()
            await reply(interaction, "⏸️ Music paused.")
        else:
            await reply(interaction, "Nothing is currently playing.")

    @bot.tree.command(name="resume", description="Resume paused music")
    async def music_resume(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        voice = interaction.guild.voice_client
        if voice and voice.is_paused():
            voice.resume()
            await reply(interaction, "▶️ Music resumed.")
        else:
            await reply(interaction, "The music isn't paused.")

    @bot.tree.command(name="skip", description="Skip the current song")
    async def music_skip(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        voice = interaction.guild.voice_client
        if voice and (voice.is_playing() or voice.is_paused()):
            voice.stop()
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
            lines.append("🎶 Now playing: **" + state["current"]["title"] + "**")
        lines.extend(f"{index}. {item['title']}" for index, item in enumerate(state["queue"], 1))
        await reply(interaction, "\n".join(lines) if lines else "The music queue is empty.")

    @bot.tree.command(name="nowplaying", description="Show the song currently playing")
    async def music_nowplaying(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        current = _state(interaction.guild_id)["current"]
        await reply(interaction, "🎶 **" + current["title"] + "**" if current else "Nothing is currently playing.")

    @bot.tree.command(name="volume", description="Set music volume from 0 to 200 percent")
    @app_commands.describe(level="0 mutes, 50 is half volume, 100 is normal, 200 is maximum")
    async def music_volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        state["volume"] = level / 100
        if state["source"] is not None:
            state["source"].volume = state["volume"]
        await reply(interaction, f"🔊 Music volume set to {level}%.")

    @bot.tree.command(name="stop", description="Stop playback, clear the queue, and leave voice chat")
    async def music_stop(interaction: discord.Interaction):
        if not await in_guild(interaction):
            return
        state = _state(interaction.guild_id)
        voice = interaction.guild.voice_client
        async with _locks[interaction.guild_id]:
            state["generation"] += 1
            state["queue"].clear()
            state["current"] = None
            state["source"] = None
        if voice and voice.is_connected():
            if voice.is_playing() or voice.is_paused():
                voice.stop()
            await voice.disconnect(force=True)
            await reply(interaction, "🏴‍☠️ Stopped the music, cleared the queue, and left voice chat.")
        else:
            await reply(interaction, "Queue cleared. I'm not in a voice channel.")

    log.info("Registered Pirates Music commands: join, play, testaudio, pause, resume, skip, queue, nowplaying, volume, stop")
