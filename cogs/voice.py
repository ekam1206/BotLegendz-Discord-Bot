# cogs/voice.py
# BotLegendz voice cog — stable YouTube playback (m4a preferred, avoids HLS), queue, and controls.
# Requires: PyNaCl, ffmpeg, libopus (Dockerfile installs ffmpeg+libopus0), yt-dlp

import asyncio
import logging
import os
import time
import typing as t

import discord
from discord import app_commands
from discord.ext import commands

import yt_dlp
from yt_dlp.utils import DownloadError

log = logging.getLogger("voice")

# ---- FFmpeg configuration ----
# Use system 'ffmpeg' (PATH) so it works on Windows and in Docker
FFMPEG_EXE = "ffmpeg"

# Robust reconnects; larger rw_timeout (in µs) helps on slow networks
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


# ---- yt-dlp helpers ----
def _base_ydl_opts() -> dict:
    """
    Baseline yt-dlp options:
      - Prefer m4a (AAC) direct over webm and exclude HLS (m3u8) when possible
      - Avoid playlists; allow search terms
      - Gentle chunking
      - Optional cookiefile (Netscape txt) via YTDLP_COOKIES
    """
    opts: dict = {
        # Prefer m4a; otherwise avoid HLS (m3u8) if possible
        "format": "bestaudio[ext=m4a]/bestaudio[protocol!=m3u8]/bestaudio",
        "quiet": True,
        "noplaylist": True,
        "default_search": "auto",
        "source_address": "0.0.0.0",
        "http_chunk_size": 10 * 1024 * 1024,  # 10 MiB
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
    """
    Extract a direct audio stream URL, title, and http headers using yt-dlp.
    Tries YouTube clients that DON'T require Android PO-token:
      ios -> web_safari -> web -> default
    Returns: (stream_url, title, http_headers)
    Raises DownloadError if all attempts fail.
    """
    base = _base_ydl_opts()
    clients = ["ios", "web_safari", "web"]  # No 'android' (requires PO token)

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

    # Final fallback: default client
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


# ---- Utility / checks ----
def in_voice_channel():
    async def predicate(interaction: discord.Interaction) -> bool:
        return isinstance(interaction.user, discord.Member) and interaction.user.voice is not None
    return app_commands.check(predicate)


# ---- Types & player ----
class Track(t.TypedDict, total=False):
    url: str
    title: str
    query: str
    requested_by: str
    headers: dict  # HTTP headers for ffmpeg (-headers "..."), if provided


class GuildPlayer:
    """Per-guild player with an asyncio queue and a background worker."""
    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.current: t.Optional[Track] = None
        self.volume: float = 0.8  # 80%
        self.worker_task: t.Optional[asyncio.Task] = None

    def ensure_worker(self, bot: commands.Bot):
        if self.worker_task and not self.worker_task.done():
            return
        self.worker_task = bot.loop.create_task(self.player_worker())

    async def _play_once(self, vc: discord.VoiceClient, track: Track) -> None:
        """Start ffmpeg playback once, forwarding headers if present."""
        # Build per-call before_options with headers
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
        """Continuously consume the queue and play."""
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

            # Play; if it ends almost instantly, refresh URL/headers once and retry
            started = time.monotonic()
            try:
                await self._play_once(vc, track)
            except Exception as e:
                log.error("voice: ffmpeg/stream error: %r", e)

            elapsed = time.monotonic() - started
            if elapsed < 3.0:
                # One-shot refresh: signed URL might have expired or headers changed
                try:
                    log.info("voice: very short playback (%.2fs), refreshing stream once", elapsed)
                    new_url, _, new_headers = extract_stream(track.get("query", track.get("title", "")))
                    track["url"] = new_url
                    track["headers"] = new_headers
                    await self._play_once(vc, track)
                except Exception as e:
                    log.warning("voice: refresh retry failed: %r", e)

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

    # ----- Commands -----

    @app_commands.command(name="join", description="Join your current voice channel.")
    @in_voice_channel()
    async def join(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_connected(interaction)
        await interaction.followup.send("Joined voice channel.", ephemeral=True)

    @app_commands.command(name="leave", description="Leave the voice channel and clear queue.")
    async def leave(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        gp = self.get_player(interaction.guild)
        # Clear queue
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
    @in_voice_channel()
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(ephemeral=True)
        assert interaction.guild is not None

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
    @app_commands.describe(percent="0–200 (default 80)")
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
        items = list(gp.queue._queue)  # type: ignore (inspection only)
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
            description=f"**{t['title']}**\nRequested by: {t['requested_by']}",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Voice(bot))  # type: ignore
