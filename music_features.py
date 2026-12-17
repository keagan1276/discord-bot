"""Pirates Music voice commands using SoundCloud search."""
import asyncio
import re
import discord
from discord import app_commands
import yt_dlp

YDL = {"format":"bestaudio/best","noplaylist":True,"quiet":True,"no_warnings":True}
FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
sessions = {}

def extract(query):
    with yt_dlp.YoutubeDL(YDL) as ydl:
        return ydl.extract_info(query, download=False)

def register_music_commands(bot):
    def state(gid):
        return sessions.setdefault(gid, {"queue": [], "current": None, "channel": None, "volume": 0.5, "source": None})

    async def next_track(gid):
        s = state(gid)
        guild = bot.get_guild(gid)
        voice = guild.voice_client if guild else None
        if not voice or not voice.is_connected() or not s["queue"]:
            s["current"] = None
            return
        track = s["queue"].pop(0)
        s["current"] = track
        try:
            info = await asyncio.to_thread(extract, track["url"])
            if info.get("entries"):
                info = next((x for x in info["entries"] if x), {})
            if not info.get("url"):
                raise RuntimeError("No playable audio stream.")
            audio = discord.FFmpegPCMAudio(info["url"], before_options=FFMPEG_BEFORE, options="-vn")\n            source = discord.PCMVolumeTransformer(audio, volume=s["volume"])\n            s["source"] = source
            def after(error):
                if error:
                    print(f"[music] {error}")
                bot.loop.call_soon_threadsafe(lambda: asyncio.create_task(next_track(gid)))
            voice.play(source, after=after)
            if s["channel"]:
                await s["channel"].send(f"🎶 Now playing: **{info.get('title', track['title'])}**")
        except Exception as exc:
            s["current"] = None
            if s["channel"]:
                await s["channel"].send(f"⚠️ Couldn't play **{track['title']}**: {str(exc)[:200]}")
            await next_track(gid)

    async def connect(interaction):
        if not interaction.guild:
            await interaction.response.send_message("Use music commands in a server.", ephemeral=True)
            return None
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
            return None
        voice = interaction.guild.voice_client
        if voice and voice.is_connected():
            if voice.channel != member_voice.channel:
                await voice.move_to(member_voice.channel)
        else:
            voice = await member_voice.channel.connect()
        return voice

    class SongSelect(discord.ui.Select):
        def __init__(self, tracks, requester):
            self.tracks, self.requester = tracks, requester
            options = []
            for i, track in enumerate(tracks[:5]):
                title = re.sub(r"[^\w \-.,'!()]", "", str(track.get("title") or "Unknown"))[:100] or "Unknown"
                artist = str(track.get("uploader") or "SoundCloud")[:45]
                options.append(discord.SelectOption(label=title, description=artist, value=str(i)))
            super().__init__(placeholder="Choose a song…", options=options)
        async def callback(self, interaction):
            if interaction.user.id != self.requester:
                return await interaction.response.send_message("Only the person who searched can choose.", ephemeral=True)
            voice = await connect(interaction)
            if not voice:
                return
            track = self.tracks[int(self.values[0])]
            s = state(interaction.guild_id)
            s["channel"] = interaction.channel
            s["queue"].append({"title":str(track.get("title") or "Unknown"),"url":str(track.get("webpage_url") or track.get("url"))})
            position = len(s["queue"]) + (1 if s["current"] else 0)
            await interaction.response.edit_message(content=f"🏴‍☠️ Added **{track.get('title','Unknown')}** to the queue (position {position}).", view=None)
            if s["current"] is None and not voice.is_playing() and not voice.is_paused():
                await next_track(interaction.guild_id)

    class ResultsView(discord.ui.View):
        def __init__(self, tracks, requester):
            super().__init__(timeout=60)
            self.add_item(SongSelect(tracks, requester))

    @bot.tree.command(name="join", description="Join your current voice channel")
    async def music_join(interaction: discord.Interaction):
        voice = await connect(interaction)
        if voice:
            state(interaction.guild_id)["channel"] = interaction.channel
            await interaction.response.send_message(f"🏴‍☠️ Joined **{voice.channel.name}**. Use /play to find music.")

    @bot.tree.command(name="play", description="Search SoundCloud for a song and choose a result")
    @app_commands.describe(song="Song name or artist")
    async def music_play(interaction: discord.Interaction, song: str):
        if not interaction.guild:
            return await interaction.response.send_message("Use this in a server.", ephemeral=True)
        member_voice = getattr(interaction.user, "voice", None)
        if not member_voice or not member_voice.channel:
            return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await asyncio.to_thread(extract, "scsearch5:" + song)
            tracks = [x for x in (result.get("entries") or []) if x and (x.get("webpage_url") or x.get("url"))][:5]
            if not tracks:
                return await interaction.followup.send("No SoundCloud results found. Try another search.")
            await interaction.followup.send(f"Search results for **{song[:100]}**:", view=ResultsView(tracks, interaction.user.id))
        except Exception as exc:
            await interaction.followup.send(f"Search failed: {str(exc)[:200]}")

    @bot.tree.command(name="volume", description="Set music volume from 0 to 200 percent")
    @app_commands.describe(level="Volume percentage (0 = mute, 100 = normal, 200 = maximum)")
    async def music_volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
        if not interaction.guild:
            return await interaction.response.send_message("Use this in a server.", ephemeral=True)
        s = state(interaction.guild_id)
        s["volume"] = level / 100
        source = s.get("source")
        if source and isinstance(source, discord.PCMVolumeTransformer):
            source.volume = s["volume"]
        await interaction.response.send_message(f"🔊 Music volume set to **{level}%**.")

    @bot.tree.command(name="pause", description="Pause music")
    async def music_pause(interaction: discord.Interaction):
        v = interaction.guild.voice_client if interaction.guild else None
        if v and v.is_playing():
            v.pause()
            await interaction.response.send_message("⏸️ Paused.")
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @bot.tree.command(name="resume", description="Resume music")
    async def music_resume(interaction: discord.Interaction):
        v = interaction.guild.voice_client if interaction.guild else None
        if v and v.is_paused():
            v.resume()
            await interaction.response.send_message("▶️ Resumed.")
        else:
            await interaction.response.send_message("Music isn't paused.", ephemeral=True)

    @bot.tree.command(name="skip", description="Skip the current song")
    async def music_skip(interaction: discord.Interaction):
        v = interaction.guild.voice_client if interaction.guild else None
        if v and (v.is_playing() or v.is_paused()):
            v.stop()
            await interaction.response.send_message("⏭️ Skipped.")
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @bot.tree.command(name="queue", description="Show the music queue")
    async def music_queue(interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("Use this in a server.", ephemeral=True)
        s = state(interaction.guild_id)
        lines = ([f"**Now playing:** {s['current']['title']}"] if s["current"] else [])
        lines += [f"**{i}.** {t['title']}" for i,t in enumerate(s["queue"],1)]
        await interaction.response.send_message("\n".join(lines) if lines else "The queue is empty.", ephemeral=True)

    @bot.tree.command(name="nowplaying", description="Show the current song")
    async def music_nowplaying(interaction: discord.Interaction):
        s = state(interaction.guild_id) if interaction.guild else None
        cur = s["current"] if s else None
        await interaction.response.send_message(f"🎶 **{cur['title']}**" if cur else "Nothing is playing.", ephemeral=True)

    @bot.tree.command(name="stop", description="Stop music, clear the queue, and leave voice chat")
    async def music_stop(interaction: discord.Interaction):
        v = interaction.guild.voice_client if interaction.guild else None
        if not v:
            return await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        s = state(interaction.guild_id)
        s["queue"].clear()
        s["current"] = None
        await v.disconnect()
        await interaction.response.send_message("🏴‍☠️ Stopped and left voice chat.")
