import os
import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from fastapi import FastAPI, Depends, HTTPException, status, Form
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from dotenv import load_dotenv
import aiosqlite
import uvicorn

# ---------- env & logging ----------
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
ADMIN_USER = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "change-me")
DEFAULT_CHANNEL_ID = int(os.getenv("DEFAULT_CHANNEL_ID", "0") or 0)
TEST_GUILD_ID = int(os.getenv("TEST_GUILD_ID", "0") or 0)
ENABLE_MESSAGE_CONTENT = os.getenv("ENABLE_MESSAGE_CONTENT", "false").lower() == "true"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s: %(message)s")
log = logging.getLogger("cloud-bot")
# Append a rotating file handler without removing console logs
from logging.handlers import RotatingFileHandler
import os

os.makedirs("logs", exist_ok=True)
file_handler = RotatingFileHandler("logs/botlegendz.log", maxBytes=2_000_000, backupCount=5)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s: %(message)s"))
logging.getLogger().addHandler(file_handler)

DB_PATH = "state.db"

# ---------- feature flags (SQLite) ----------
INIT_SQL = """
CREATE TABLE IF NOT EXISTS flags (
  key TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);
"""
GET_FLAG_SQL = "SELECT value FROM flags WHERE key = ?"
SET_FLAG_SQL = "INSERT INTO flags(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"

async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(INIT_SQL)
        await db.commit()

async def set_flag(key: str, value: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(SET_FLAG_SQL, (key, 1 if value else 0))
        await db.commit()

async def get_flag(key: str, default: bool = False) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(GET_FLAG_SQL, (key,)) as cur:
            row = await cur.fetchone()
            return bool(row[0]) if row else default

# ---------- Discord bot ----------
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = ENABLE_MESSAGE_CONTENT

class MyBot(commands.Bot):
    def __init__(self):
        # command_prefix is required but we’re using slash commands; keep a dummy
        super().__init__(command_prefix="!", intents=intents)
    async def setup_hook(self):
        await self.load_extension("cogs.basic")
        await self.load_extension("cogs.moderation")
        await self.load_extension("cogs.voice")
        if TEST_GUILD_ID:
            await self.tree.sync(guild=discord.Object(id=TEST_GUILD_ID))
            log.info(f"Slash commands synced to TEST guild {TEST_GUILD_ID}")
        else:
            await self.tree.sync()
            log.info("Slash commands synced globally.")

bot = MyBot()

@bot.event
async def on_ready():
    log.info(f"Logged in as {bot.user} (ID: {bot.user.id})")
    try:
        await bot.change_presence(activity=discord.Game(name="/ping"))
    except:
        pass

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if ENABLE_MESSAGE_CONTENT:
        if await get_flag("greetings", True) and message.content.lower().strip() == "hello bot":
            await message.channel.send(f"Hi {message.author.mention}! Try `/ping` ✨")
# This does nothing unless you add legacy prefix commands, but it's safe:
    await bot.process_commands(message)

# ---------- FastAPI admin ----------
app = FastAPI(title="Discord Bot Admin")
security = HTTPBasic()

def require_admin(creds: HTTPBasicCredentials = Depends(security)):
    correct = (creds.username == ADMIN_USER and creds.password == ADMIN_PASS)
    if not correct:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized",
                            headers={"WWW-Authenticate": "Basic"})
    return True

@app.get("/", response_class=HTMLResponse)
async def index(_=Depends(require_admin)):
    greetings_enabled = await get_flag("greetings", True)
    body = f"""
    <html>
      <head><title>Discord Bot Admin</title></head>
      <body style="font-family:system-ui;padding:24px;max-width:720px;margin:auto;">
        <h1>Discord Bot Admin</h1>
        <p>Status: {"online ✅" if bot.is_ready() else "starting… ⏳"}</p>

        <h2>Send Message</h2>
        <form method="post" action="/send">
          <label>Channel ID</label><br/>
          <input name="channel_id" value="{DEFAULT_CHANNEL_ID or ''}" style="width:100%;padding:8px" /><br/><br/>
          <label>Message</label><br/>
          <textarea name="text" rows="4" style="width:100%;padding:8px"></textarea><br/><br/>
          <button type="submit">Send</button>
        </form>

        <h2>Feature Flags</h2>
        <form method="post" action="/toggle">
          <label>Greetings (hello bot reply)</label><br/>
          <select name="greetings" style="padding:6px">
            <option value="on" {"selected" if greetings_enabled else ""}>On</option>
            <option value="off" {"selected" if not greetings_enabled else ""}>Off</option>
          </select>
          <button type="submit" style="margin-left:8px;">Save</button>
        </form>
        <h2>Voice Controls</h2>
        <p style="margin-top:-6px;color:#555">Use your <b>Guild ID</b> and a <b>Voice Channel ID</b> you want the bot to join.</p>
        <form method="post" action="/voice/join" style="margin-bottom:8px">
          <input name="guild_id" placeholder="Guild ID" style="width:49%;padding:8px" />
          <input name="voice_channel_id" placeholder="Voice Channel ID" style="width:49%;padding:8px" />
          <button type="submit">Join Voice</button>
        </form>
        <form method="post" action="/voice/play" style="margin-bottom:8px">
          <input name="guild_id" placeholder="Guild ID" style="width:49%;padding:8px" />
          <input name="query" placeholder="YouTube URL or search" style="width:49%;padding:8px" />
          <button type="submit">Play</button>
        </form>
        <form method="post" action="/voice/stop" style="display:inline-block;margin-right:8px">
          <input name="guild_id" placeholder="Guild ID" style="width:260px;padding:8px" />
          <button type="submit">Stop & Clear</button>
        </form>
        <form method="post" action="/voice/leave" style="display:inline-block">
          <input name="guild_id" placeholder="Guild ID" style="width:260px;padding:8px" />
          <button type="submit">Leave</button>
        </form>
        <form method="post" action="/voice/volume" style="margin-top:8px">
          <input name="guild_id" placeholder="Guild ID" style="width:49%;padding:8px" />
          <input name="percent" placeholder="Volume 0-200" style="width:49%;padding:8px" />
          <button type="submit">Set Volume</button>
        </form>

        <h2>Health</h2>
        <pre>/health</pre>
      </body>
    </html>
    """
    return HTMLResponse(content=body)

@app.post("/send", response_class=PlainTextResponse)
async def send_message(channel_id: str = Form(...), text: str = Form(...), _=Depends(require_admin)):
    if not bot.is_ready():
        raise HTTPException(503, "Bot not ready")
    try:
        cid = int(channel_id)
    except:
        raise HTTPException(400, "Invalid channel id")
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except Exception as e:
            raise HTTPException(404, f"Channel not found: {e}")
    try:
        await channel.send(text)
        return "OK"
    except Exception as e:
        raise HTTPException(500, f"Send failed: {e}")

@app.post("/toggle", response_class=PlainTextResponse)
async def toggle(greetings: str = Form("on"), _=Depends(require_admin)):
    await set_flag("greetings", greetings == "on")
    return "Saved"
# -------- Voice admin endpoints --------
@app.post("/voice/join", response_class=PlainTextResponse)
async def voice_join(guild_id: str = Form(...), voice_channel_id: str = Form(...), _=Depends(require_admin)):
    if not bot.is_ready():
        raise HTTPException(503, "Bot not ready")
    try:
        gid = int(guild_id); cid = int(voice_channel_id)
    except:
        raise HTTPException(400, "IDs must be integers")
    guild = bot.get_guild(gid)
    if not guild:
        raise HTTPException(404, "Guild not found (bot must share it)")
    channel = guild.get_channel(cid)
    if not isinstance(channel, discord.VoiceChannel):
        raise HTTPException(404, "Voice channel not found")
    try:
        vc = guild.voice_client
        if vc and vc.channel != channel:
            await vc.move_to(channel)
        elif not vc:
            await channel.connect()
        return "Joined"
    except Exception as e:
        raise HTTPException(500, f"Join failed: {e}")

@app.post("/voice/play", response_class=PlainTextResponse)
async def voice_play(guild_id: str = Form(...), query: str = Form(...), _=Depends(require_admin)):
    if not bot.is_ready():
        raise HTTPException(503, "Bot not ready")
    try:
        gid = int(guild_id)
    except:
        raise HTTPException(400, "IDs must be integers")
    guild = bot.get_guild(gid)
    if not guild:
        raise HTTPException(404, "Guild not found (bot must share it)")

    # Load the Voice cog and enqueue via its API
    cog = bot.get_cog("Voice")
    if not cog:
        raise HTTPException(500, "Voice cog not loaded")
    # We fake an Interaction-less queue by doing minimal duplication:
    # Use yt_dlp directly and push into GuildPlayer queue
    import yt_dlp
    ydl_opts = {"format": "bestaudio/best", "quiet": True, "noplaylist": True, "default_search": "auto", "source_address": "0.0.0.0"}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info: info = info["entries"][0]
        stream_url = info["url"]; title = info.get("title", "Unknown Title")
    gp = cog.get_player(guild)  # type: ignore
    await gp.queue.put({"url": stream_url, "title": title})
    gp.ensure_worker(bot)
    return f"Queued: {title}"

@app.post("/voice/stop", response_class=PlainTextResponse)
async def voice_stop(guild_id: str = Form(...), _=Depends(require_admin)):
    try:
        gid = int(guild_id)
    except:
        raise HTTPException(400, "IDs must be integers")
    guild = bot.get_guild(gid)
    if not guild:
        raise HTTPException(404, "Guild not found")
    cog = bot.get_cog("Voice")
    if not cog:
        raise HTTPException(500, "Voice cog not loaded")
    gp = cog.get_player(guild)  # type: ignore
    gp.clear()
    vc = guild.voice_client  # type: ignore
    if vc and vc.is_playing():
        vc.stop()
    return "Stopped & cleared"

@app.post("/voice/leave", response_class=PlainTextResponse)
async def voice_leave(guild_id: str = Form(...), _=Depends(require_admin)):
    try:
        gid = int(guild_id)
    except:
        raise HTTPException(400, "IDs must be integers")
    guild = bot.get_guild(gid)
    if not guild:
        raise HTTPException(404, "Guild not found")
    vc = guild.voice_client  # type: ignore
    if vc:
        await vc.disconnect(force=True)
        return "Left voice"
    return "Not connected"

@app.post("/voice/volume", response_class=PlainTextResponse)
async def voice_volume(guild_id: str = Form(...), percent: str = Form(...), _=Depends(require_admin)):
    try:
        gid = int(guild_id); p = int(percent)
    except:
        raise HTTPException(400, "IDs/percent must be integers")
    if p < 0 or p > 200:
        raise HTTPException(400, "Volume must be 0–200")
    guild = bot.get_guild(gid)
    if not guild:
        raise HTTPException(404, "Guild not found")
    cog = bot.get_cog("Voice")
    if not cog:
        raise HTTPException(500, "Voice cog not loaded")
    gp = cog.get_player(guild)  # type: ignore
    gp.volume = p / 100.0
    vc = guild.voice_client  # type: ignore
    if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = gp.volume
    return f"Volume set to {p}%"

@app.get("/health", response_class=PlainTextResponse)
async def health():
    return "ok"

# ---------- lifecycle ----------
@app.on_event("startup")
async def startup():
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN missing")
    await db_init()
    loop = asyncio.get_event_loop()
    loop.create_task(bot.start(TOKEN))

@app.on_event("shutdown")
async def shutdown():
    try:
        await bot.close()
    except Exception:
        pass

if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
