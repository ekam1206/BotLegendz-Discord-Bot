import asyncio
import typing as t
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp

FFMPEG_OPTS = {
    "before_options": "-nostdin",
    "options": "-vn"
}

def in_voice_channel():
    async def predicate(interaction: discord.Interaction) -> bool:
        return isinstance(interaction.user, discord.Member) and interaction.user.voice is not None
    return app_commands.check(predicate)

class Track(t.TypedDict):
    url: str
    title: str

class GuildPlayer:
    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.play_next = asyncio.Event()
        self.current: t.Optional[Track] = None
        self.volume: float = 0.6  # 60%
        self.worker_task: t.Optional[asyncio.Task] = None
        self.lock = asyncio.Lock()

    def ensure_worker(self, bot: commands.Bot):
        if self.worker_task and not self.worker_task.done():
            return
        self.worker_task = bot.loop.create_task(self.player_worker())

    async def player_worker(self):
        """Continuously consumes the queue and plays tracks."""
        while True:
            self.current = await self.queue.get()
            vc = self.guild.voice_client
            if vc is None:
                # No VC connected → drop current & wait for next
                self.current = None
                continue

            # Prepare source
            source = discord.FFmpegPCMAudio(self.current["url"], **FFMPEG_OPTS)
            # Wrap with volume control
            src = discord.PCMVolumeTransformer(source, volume=self.volume)
            done = asyncio.Event()

            def after_play(_):
                done.set()

            vc.play(src, after=after_play)
            await done.wait()
            self.current = None

    def clear(self):
        # Drain queue quickly
        try:
            while True:
                self.queue.get_nowait()
                self.queue.task_done()
        except asyncio.QueueEmpty:
            pass

class Voice(commands.Cog):
    def __init__(self, bot: commands.Bot | discord.Client):
        self.bot = t.cast(commands.Bot, bot)
        self.players: dict[int, GuildPlayer] = {}

    def get_player(self, guild: discord.Guild) -> GuildPlayer:
        gp = self.players.get(guild.id)
        if not gp:
            gp = GuildPlayer(guild)
            self.players[guild.id] = gp
        return gp

    async def _ensure_connected(self, interaction: discord.Interaction) -> discord.VoiceClient:
        assert interaction.guild is not None
        assert isinstance(interaction.user, discord.Member)
        channel = interaction.user.voice.channel  # type: ignore
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.channel != channel:
            await vc.move_to(channel)
        elif not vc:
            vc = await channel.connect()
        return vc

    # ---------- Commands ----------

    @app_commands.command(name="join", description="Join your current voice channel.")
    @in_voice_channel()
    async def join(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_connected(interaction)
        await interaction.followup.send("Joined voice channel.", ephemeral=True)

    @app_commands.command(name="leave", description="Leave the current voice channel and clear queue.")
    async def leave(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        gp.clear()
        vc = interaction.guild.voice_client  # type: ignore
        if vc:
            await vc.disconnect(force=True)
            await interaction.response.send_message("Left voice and cleared queue.", ephemeral=True)
        else:
            await interaction.response.send_message("Not connected.", ephemeral=True)

    @app_commands.command(name="play", description="Queue and play audio from a URL or search.")
    @app_commands.describe(query="YouTube link or search phrase")
    @in_voice_channel()
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(ephemeral=True)
        assert interaction.guild is not None

        # Ensure VC
        await self._ensure_connected(interaction)

        # Extract best audio
        ydl_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "noplaylist": True,
            "default_search": "auto",
            "source_address": "0.0.0.0",
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(query, download=False)
            if "entries" in info:
                info = info["entries"][0]
            stream_url = info["url"]
            title = info.get("title", "Unknown Title")

        track: Track = {"url": stream_url, "title": title}

        gp = self.get_player(interaction.guild)
        await gp.queue.put(track)
        gp.ensure_worker(self.bot)

        # Autostart if nothing is playing and VC is idle (worker handles playback order)
        await interaction.followup.send(f"Queued: **{title}**", ephemeral=True)

    @app_commands.command(name="skip", description="Skip the current track.")
    async def skip(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.is_playing():
            vc.stop()
            await interaction.response.send_message("Skipped.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing playing.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback and clear the queue.")
    async def stop(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        gp.clear()
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.is_playing():
            vc.stop()
        await interaction.response.send_message("Stopped and cleared queue.", ephemeral=True)

    @app_commands.command(name="pause", description="Pause playback.")
    async def pause(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.is_playing():
            vc.pause()
            await interaction.response.send_message("Paused.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing playing.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume playback.")
    async def resume(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.is_paused():
            vc.resume()
            await interaction.response.send_message("Resumed.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing paused.", ephemeral=True)

    @app_commands.command(name="volume", description="Set volume (0–200%).")
    @app_commands.describe(percent="0–200 (default 60)")
    async def volume(self, interaction: discord.Interaction, percent: int):
        assert interaction.guild is not None
        if percent < 0 or percent > 200:
            await interaction.response.send_message("Volume must be 0–200.", ephemeral=True)
            return
        gp = self.get_player(interaction.guild)
        gp.volume = percent / 100.0
        # Only applies to the next track; to apply immediately, restart current
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = gp.volume
        await interaction.response.send_message(f"Volume set to {percent}%.", ephemeral=True)

    @app_commands.command(name="queue", description="Show the current queue.")
    async def queue(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        items = list(gp.queue._queue)  # type: ignore (just to show)
        now = gp.current["title"] if gp.current else "Nothing"
        desc = f"**Now:** {now}\n"
        if items:
            desc += "\n".join([f"{i+1}. {t['title']}" for i, t in enumerate(items)])
        else:
            desc += "_Queue is empty._"
        embed = discord.Embed(title="Queue", description=desc)
        await interaction.response.send_message(embed=embed, ephemeral=True)

async def setup(bot):
    await bot.add_cog(Voice(bot))  # type: ignore
