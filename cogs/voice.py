# cogs/voice.py
# BotLegendz voice cog — queue + stable YouTube playback + VC join announcer (Indian English TTS)
# Requires: PyNaCl, ffmpeg, libopus, yt-dlp, gTTS

import asyncio
import logging
import os
import time
import typing as t
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import yt_dlp
from yt_dlp.utils import DownloadError
from gtts import gTTS

log = logging.getLogger("voice")

DATA_DIR = Path(os.getenv("BOT_DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
TTS_DIR = DATA_DIR / "tts_cache"
TTS_DIR.mkdir(parents=True, exist_ok=True)

# ---- FFmpeg configuration ----
FFMPEG_EXE = "ffmpeg"
FFMPEG_OPTS = {
    "before_options": (
        "-nostdin "
        "-reconnect 1 "
        "-reconnect_streamed 1 "
        "-reconnect_on_network_error 1 "
        "-reconnect_on_http_error 4xx,5xx "
        "-reconnect_delay_max 10 "
        "-rw_timeout 15000000"
    ),
    "options": "-vn",
}

# ---- Feature flag storage (uses the same SQLite DB schema your app uses) ----
# If your app already exposes helpers, you could import them; to avoid circular imports,
# we implement lightweight versions here targeting the same 'state.db' file.
import aiosqlite

STATE_DB = os.getenv("STATE_DB_PATH", str(DATA_DIR / "state.db"))

async def _ensure_flags_table():
    async with aiosqlite.connect(STATE_DB) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS flags (
              key TEXT PRIMARY KEY,
              value INTEGER NOT NULL
            )
        """)
        await db.commit()

async def set_flag_local(key: str, value: bool):
    await _ensure_flags_table()
    async with aiosqlite.connect(STATE_DB) as db:
        await db.execute(
            "INSERT INTO flags (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, 1 if value else 0),
        )
        await db.commit()

async def get_flag_local(key: str, default: bool) -> bool:
    await _ensure_flags_table()
    async with aiosqlite.connect(STATE_DB) as db:
        async with db.execute("SELECT value FROM flags WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
    return bool(row[0]) if row else default

# Default: announcer ON
VC_ANNOUNCER_FLAG = "vc_announcer"

# ---- yt-dlp helpers (stable extraction; avoid HLS) ----
def _base_ydl_opts() -> dict:
    opts: dict = {
        "format": "bestaudio[ext=m4a]/bestaudio[protocol!=m3u8]/bestaudio",
        "quiet": True,
        "noplaylist": True,
        "default_search": "auto",
        "source_address": "0.0.0.0",
        "http_chunk_size": 10 * 1024 * 1024,
        "concurrent_fragment_downloads": 1,
        "noprogress": True,
    }
    cookie_path = os.getenv("YTDLP_COOKIES")
    if cookie_path and os.path.exists(cookie_path):
        opts["cookiefile"] = cookie_path
        log.info("yt-dlp: cookiefile detected and will be used")
    elif cookie_path:
        log.warning("yt-dlp: YTDLP_COOKIES set, but file not found: %s", cookie_path)
    return opts

def extract_stream(query: str) -> tuple[str, str, dict]:
    base = _base_ydl_opts()
    clients = ["ios", "web_safari", "web"]
    last_err: t.Optional[Exception] = None

    for client in clients:
        opts = dict(base)
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(query, download=False)
                if "entries" in info:
                    info = info["entries"][0]
                url = info.get("url")
                title = info.get("title", "Unknown Title")
                headers = info.get("http_headers") or {}
                if not url:
                    raise DownloadError("No stream URL in info")
                log.info("yt-dlp: client=%s, title=%s, url_len=%s", client, title, len(url))
                return url, title, headers
        except DownloadError as e:
            log.warning("yt-dlp: extract failed (client=%s): %s", client, e)
            last_err = e
            continue
        except Exception as e:
            log.warning("yt-dlp: unexpected error (client=%s): %r", client, e)
            last_err = e
            continue

    with yt_dlp.YoutubeDL(base) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info:
            info = info["entries"][0]
        url = info.get("url")
        title = info.get("title", "Unknown Title")
        headers = info.get("http_headers") or {}
        if not url:
            raise last_err or DownloadError("No stream URL in fallback")
        log.info("yt-dlp: client=default, title=%s, url_len=%s", title, len(url))
        return url, title, headers

# ---- Types & player ----
class Track(t.TypedDict, total=False):
    url: str
    title: str
    query: str
    requested_by: str
    headers: dict      # for network streams
    cleanup_path: str  # local file to delete after play (for TTS wav/mp3)

class GuildPlayer:
    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.current: t.Optional[Track] = None
        self.volume: float = 0.9
        self.worker_task: t.Optional[asyncio.Task] = None

    def ensure_worker(self, bot: commands.Bot):
        if self.worker_task and not self.worker_task.done():
            return
        self.worker_task = bot.loop.create_task(self.player_worker())

    async def _play_once(self, vc: discord.VoiceClient, track: Track) -> None:
        hdrs: dict = track.get("headers") or {}
        if hdrs:
            header_blob = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
            before_opts = FFMPEG_OPTS["before_options"] + f' -headers "{header_blob}"'
        else:
            before_opts = FFMPEG_OPTS["before_options"]
        ff_opts = {**FFMPEG_OPTS, "before_options": before_opts}

        source = discord.FFmpegPCMAudio(track["url"], executable=FFMPEG_EXE, **ff_opts)
        pcm = discord.PCMVolumeTransformer(source, volume=self.volume)
        done = asyncio.Event()

        def after(err: t.Optional[BaseException]):
            if err:
                log.error("voice: playback error: %r", err)
            done.set()

        vc.play(pcm, after=after)
        await done.wait()

    async def player_worker(self):
        while True:
            track = await self.queue.get()
            self.current = track
            vc: discord.VoiceClient | None = self.guild.voice_client  # type: ignore

            if vc is None:
                log.warning("voice: no VoiceClient for guild %s; dropping track", self.guild.id)
                self.current = None
                self.queue.task_done()
                continue

            log.info("voice: starting playback — %s", track.get("title", "<unknown>"))
            started = time.monotonic()
            try:
                await self._play_once(vc, track)
            except Exception as e:
                log.error("voice: ffmpeg/stream error: %r", e)

            elapsed = time.monotonic() - started
            if elapsed < 2.5 and "query" in track and track.get("headers") is not None:
                # One-shot refresh for streams that died immediately (signed URL expired)
                try:
                    log.info("voice: short playback (%.2fs), refreshing stream once", elapsed)
                    new_url, _, new_headers = extract_stream(track["query"])
                    track["url"] = new_url
                    track["headers"] = new_headers
                    await self._play_once(vc, track)
                except Exception as e:
                    log.warning("voice: refresh retry failed: %r", e)

            # Cleanup temporary TTS file if present
            cleanup = track.get("cleanup_path")
            if cleanup:
                try:
                    Path(cleanup).unlink(missing_ok=True)
                except Exception as e:
                    log.warning("voice: could not delete tts temp file %s: %r", cleanup, e)

            log.info("voice: finished — %s", track.get("title", "<unknown>"))
            self.current = None
            self.queue.task_done()

# ---- The Cog ----
class Voice(commands.Cog):
    def __init__(self, bot: commands.Bot | discord.Client):
        self.bot = t.cast(commands.Bot, bot)
        self.players: dict[int, GuildPlayer] = {}

    def get_player(self, guild: discord.Guild) -> GuildPlayer:
        gp = self.players.get(guild.id)
        if gp is None:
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

    # --------- VC Join Announcer ----------
    async def _speak_name(self, guild: discord.Guild, display_name: str):
        """Synthesize 'display_name joined' with Indian English accent and enqueue."""
        # Only announce in the channel where the bot is currently connected
        vc = guild.voice_client  # type: ignore
        if not vc or not vc.channel:
            return

        text = f"{display_name} joined."
        # gTTS: Indian English accent via tld='co.in'
        fname = TTS_DIR / f"join_{int(time.time()*1000)}.mp3"
        try:
            tts = gTTS(text=text, lang="en", tld="co.in", slow=False)
            tts.save(str(fname))
        except Exception as e:
            log.warning("tts: gTTS failed: %r", e)
            return

        gp = self.get_player(guild)
        track: Track = {
            "url": str(fname),
            "title": f"TTS: {text}",
            "requested_by": "Announcer",
            "cleanup_path": str(fname),
        }
        await gp.queue.put(track)
        gp.ensure_worker(self.bot)
        log.info("tts: enqueued announcer clip for %s", display_name)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        # Ignore the bot itself
        if member.bot:
            return
        # Only act on real joins (channel changed to non-None)
        if before.channel == after.channel or after.channel is None:
            return

        # Only announce if feature enabled AND the bot is in that channel
        enabled = await get_flag_local(VC_ANNOUNCER_FLAG, True)
        if not enabled:
            return

        guild = member.guild
        vc = guild.voice_client  # type: ignore
        if vc and vc.channel and vc.channel.id == after.channel.id:
            # Announce this member
            await self._speak_name(guild, member.display_name)

    # ---------- Slash Commands ----------
    @app_commands.command(name="vcannounce", description="Turn the voice join announcer on/off or check status.")
    @app_commands.describe(mode="on, off, or status")
    async def vcannounce(self, interaction: discord.Interaction, mode: str):
        mode = mode.strip().lower()
        if mode not in {"on", "off", "status"}:
            await interaction.response.send_message("Use: `/vcannounce on`, `/vcannounce off`, or `/vcannounce status`.", ephemeral=True)
            return

        if mode == "status":
            enabled = await get_flag_local(VC_ANNOUNCER_FLAG, True)
            await interaction.response.send_message(f"Voice join announcer is **{'ON' if enabled else 'OFF'}**.", ephemeral=True)
            return

        enabled = (mode == "on")
        await set_flag_local(VC_ANNOUNCER_FLAG, enabled)
        await interaction.response.send_message(f"Voice join announcer set to **{'ON' if enabled else 'OFF'}**.", ephemeral=True)
        log.info("VC announcer toggled via slash to %s", enabled)

    # ----- Normal music controls (unchanged) -----
    @app_commands.command(name="join", description="Join your current voice channel.")
    async def join(self, interaction: discord.Interaction):
        # Wrapped by vcannounce command above; leaving simple here to avoid double decorators
        await interaction.response.defer(ephemeral=True)
        await self._ensure_connected(interaction)
        await interaction.followup.send("Joined voice channel.", ephemeral=True)

    @app_commands.command(name="leave", description="Leave the voice channel and clear queue.")
    async def leave(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        try:
            while True:
                gp.queue.get_nowait()
                gp.queue.task_done()
        except asyncio.QueueEmpty:
            pass
        vc = interaction.guild.voice_client  # type: ignore
        if vc:
            await vc.disconnect(force=True)
            await interaction.response.send_message("Left voice and cleared queue.", ephemeral=True)
        else:
            await interaction.response.send_message("Not connected.", ephemeral=True)

    @app_commands.command(name="play", description="Queue and play audio from a URL or search.")
    @app_commands.describe(query="YouTube link or search phrase")
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(ephemeral=True)
        assert interaction.guild is not None
        # Ensure connected to the caller's channel
        await self._ensure_connected(interaction)
        try:
            stream_url, title, headers = extract_stream(query)
        except Exception as e:
            await interaction.followup.send(f"Could not extract audio: `{e}`", ephemeral=True)
            return
        gp = self.get_player(interaction.guild)
        track: Track = {
            "url": stream_url,
            "title": title,
            "query": query,
            "requested_by": interaction.user.display_name,  # type: ignore
            "headers": headers,
        }
        await gp.queue.put(track)
        gp.ensure_worker(self.bot)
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
        try:
            while True:
                gp.queue.get_nowait()
                gp.queue.task_done()
        except asyncio.QueueEmpty:
            pass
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
    @app_commands.describe(percent="0–200 (default 90)")
    async def volume(self, interaction: discord.Interaction, percent: int):
        assert interaction.guild is not None
        if percent < 0 or percent > 200:
            await interaction.response.send_message("Volume must be 0–200.", ephemeral=True)
            return
        gp = self.get_player(interaction.guild)
        gp.volume = percent / 100.0
        vc = interaction.guild.voice_client  # type: ignore
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = gp.volume
        await interaction.response.send_message(f"Volume set to {percent}%.", ephemeral=True)

    @app_commands.command(name="queue", description="Show the current queue.")
    async def queue(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        items = list(gp.queue._queue)  # type: ignore
        now = gp.current["title"] if gp.current else "Nothing"
        desc = f"**Now:** {now}\n"
        if items:
            desc += "\n".join([f"{i+1}. {t['title']}" for i, t in enumerate(items)])
        else:
            desc += "_Queue is empty._"
        embed = discord.Embed(title="Queue", description=desc)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="now", description="Show the currently playing track.")
    async def now(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        if not gp.current:
            await interaction.response.send_message("Nothing playing.", ephemeral=True)
            return
        t = gp.current
        embed = discord.Embed(
            title="Now Playing",
            description=f"**{t['title']}**\nRequested by: {t.get('requested_by','')}",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Voice(bot))  # type: ignore
