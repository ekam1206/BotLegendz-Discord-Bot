import asyncio
import logging
import os
from pathlib import Path
from typing import Optional

import aiosqlite
import discord
from discord.ext import commands

from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import secrets

# -------------------- Logging --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s: %(message)s",
)
log = logging.getLogger("app")

# -------------------- Env --------------------
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not DISCORD_TOKEN:
    log.warning("DISCORD_TOKEN is not set")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "change-me")
TEST_GUILD_ID = os.getenv("TEST_GUILD_ID")  # optional, for fast slash sync

DATA_DIR = Path(os.getenv("BOT_DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_DB = os.getenv("STATE_DB_PATH", str(DATA_DIR / "state.db"))

# -------------------- Feature Flags (SQLite) --------------------
async def _ensure_flags_table():
    async with aiosqlite.connect(STATE_DB) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS flags (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
            """
        )
        await db.commit()

async def set_flag(key: str, value: bool):
    await _ensure_flags_table()
    async with aiosqlite.connect(STATE_DB) as db:
        await db.execute(
            "INSERT INTO flags (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, 1 if value else 0),
        )
        await db.commit()
    logging.getLogger("flags").info("flag[%s] = %s", key, value)

async def get_flag(key: str, default: bool) -> bool:
    await _ensure_flags_table()
    async with aiosqlite.connect(STATE_DB) as db:
        async with db.execute("SELECT value FROM flags WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
    return bool(row[0]) if row else default

# default announcer flag ON
DEFAULT_VC_ANNOUNCER = True

# -------------------- Discord Bot --------------------
intents = discord.Intents.default()
intents.message_content = os.getenv("ENABLE_MESSAGE_CONTENT", "false").lower() == "true"
intents.members = True
intents.guilds = True
intents.voice_states = True

class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.synced = False

    async def setup_hook(self):
        # Load voice cog
        try:
            await self.load_extension("cogs.voice")
            log.info("Loaded cog: cogs.voice")
        except Exception as e:
            log.exception("Failed to load cogs.voice: %r", e)
            raise

        # Log guilds for easy TEST_GUILD_ID copy
        await asyncio.sleep(1)
        if self.guilds:
            log.info("Bot is in %d guild(s): %s",
                     len(self.guilds),
                     ", ".join(f"{g.name}({g.id})" for g in self.guilds))
        else:
            log.warning("Bot is not in any guilds yet.")

        # Slash command sync with safe fallback
        try:
            if TEST_GUILD_ID and TEST_GUILD_ID.isdigit():
                target_id = int(TEST_GUILD_ID)
                if any(g.id == target_id for g in self.guilds):
                    guild_obj = discord.Object(id=target_id)
                    self.tree.copy_global_to(guild=guild_obj)
                    await self.tree.sync(guild=guild_obj)
                    log.info("Slash commands synced to guild %s", TEST_GUILD_ID)
                else:
                    log.warning("TEST_GUILD_ID=%s not among bot guilds; doing global sync", TEST_GUILD_ID)
                    await self.tree.sync()
                    log.info("Global slash commands sync requested")
            else:
                await self.tree.sync()
                log.info("Global slash commands sync requested")
            self.synced = True
        except discord.Forbidden as e:
            log.error("Guild sync forbidden: %r", e)
            try:
                await self.tree.sync()
                log.info("Global slash commands sync requested (fallback)")
            except Exception as e2:
                log.exception("Global sync also failed: %r", e2)
        except Exception as e:
            log.exception("Slash command sync failed: %r", e)

    async def on_ready(self):
        log.info("Logged in as %s (ID: %s)", self.user, getattr(self.user, "id", "?"))
        log.info("Intents: message_content=%s, members=%s, voice_states=%s",
                 intents.message_content, intents.members, intents.voice_states)

bot = MyBot()

# -------------------- FastAPI --------------------
app = FastAPI(title="BotLegendz Admin (BasicAuth)")

basic = HTTPBasic()

def require_admin(credentials: HTTPBasicCredentials = Depends(basic)):
    # Safe compare to avoid timing leaks
    ok_user = secrets.compare_digest(credentials.username, ADMIN_USERNAME)
    ok_pass = secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        # triggers browser login prompt
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True

# -------------------- Pages --------------------
@app.get("/", response_class=HTMLResponse)
async def index(_=Depends(require_admin)):
    vc_announcer_enabled = await get_flag("vc_announcer", DEFAULT_VC_ANNOUNCER)

    return HTMLResponse(
        f"""
<!doctype html>
<html>
<head><title>BotLegendz Admin</title></head>
<body>
  <h1>BotLegendz Admin</h1>

  <h2>Health</h2>
  <div><a href="/health" target="_blank">/health</a></div>

  <h2>Send Message</h2>
  <form method="post" action="/send">
    <label>Channel ID</label><br/>
    <input name="channel_id" /><br/>
    <label>Message</label><br/>
    <textarea name="message" rows="3" cols="60"></textarea><br/>
    <button type="submit">Send</button>
  </form>

  <h2>Voice Controls</h2>
  <form method="post" action="/voice/join" style="margin-bottom:10px">
    <label>Guild ID (optional)</label><br/><input name="guild_id" />
    <label style="margin-left:10px">Voice Channel ID</label><input name="voice_channel_id" />
    <button type="submit" style="margin-left:10px">Join</button>
  </form>

  <form method="post" action="/voice/play" style="margin-bottom:10px">
    <label>Query / URL</label><br/><input name="query" size="60" />
    <button type="submit" style="margin-left:10px">Play</button>
  </form>

  <form method="post" action="/voice/stop" style="display:inline">
    <button>Stop & Clear</button>
  </form>
  <form method="post" action="/voice/leave" style="display:inline; margin-left:8px">
    <button>Leave</button>
  </form>
  <form method="post" action="/voice/volume" style="display:inline; margin-left:8px">
    <label>Volume (0-200)</label>
    <input name="percent" value="100" size="4"/>
    <button>Set</button>
  </form>

  <h2>Voice Join Announcer</h2>
  <form method="post" action="/toggle-announcer">
    <label>Announce member names on join</label><br/>
    <select name="vc_announcer" style="padding:6px">
      <option value="on" {'selected' if vc_announcer_enabled else ''}>On</option>
      <option value="off" {'selected' if not vc_announcer_enabled else ''}>Off</option>
    </select>
    <button type="submit" style="margin-left:8px;">Save</button>
  </form>

  <p style="margin-top:20px;color:#666">Tip: Use slash commands: /join, /play, /skip, /stop, /pause, /resume, /volume, /queue, /now, /vcannounce</p>
</body>
</html>
        """
    )

# -------------------- API --------------------
@app.get("/health", response_class=PlainTextResponse)
async def health():
    return "ok"

@app.post("/toggle-announcer", response_class=PlainTextResponse)
async def toggle_announcer(vc_announcer: str = Form(...), _=Depends(require_admin)):
    enabled = vc_announcer.strip().lower() == "on"
    await set_flag("vc_announcer", enabled)
    logging.getLogger("voice").info("VC announcer set to %s via admin", enabled)
    return f"vc_announcer: {'on' if enabled else 'off'}"

@app.post("/send", response_class=PlainTextResponse)
async def send_message(
    channel_id: str = Form(...),
    message: str = Form(...),
    _=Depends(require_admin),
):
    if not channel_id.isdigit():
        raise HTTPException(status_code=400, detail="channel_id must be numeric")

    channel = bot.get_channel(int(channel_id))
    if channel is None or not isinstance(channel, (discord.TextChannel, discord.Thread, )):
        raise HTTPException(status_code=404, detail="Text channel not found (or bot lacks access)")

    try:
        await channel.send(message)
    except discord.Forbidden:
        raise HTTPException(status_code=403, detail="Bot lacks permission to send here")
    except Exception as e:
        log.exception("Send failed: %r", e)
        raise HTTPException(status_code=500, detail=str(e))

    return "sent"

def _require_connected_guild() -> discord.Guild:
    for g in bot.guilds:
        return g
    raise HTTPException(status_code=400, detail="Bot is not in any guilds yet")

@app.post("/voice/join", response_class=PlainTextResponse)
async def voice_join(
    guild_id: Optional[str] = Form(None),
    voice_channel_id: str = Form(...),
    _=Depends(require_admin),
):
    guild: Optional[discord.Guild]
    if guild_id and guild_id.isdigit():
        guild = bot.get_guild(int(guild_id))
    else:
        guild = _require_connected_guild()

    if guild is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    chan = guild.get_channel(int(voice_channel_id)) if voice_channel_id.isdigit() else None
    if chan is None or not isinstance(chan, discord.VoiceChannel):
        raise HTTPException(status_code=404, detail="Voice channel not found")

    vc = guild.voice_client
    try:
        if vc and vc.channel != chan:
            await vc.move_to(chan)
        elif not vc:
            await chan.connect()
    except Exception as e:
        log.exception("Join failed: %r", e)
        raise HTTPException(status_code=500, detail=str(e))
    return "joined"

@app.post("/voice/play", response_class=PlainTextResponse)
async def voice_play(query: str = Form(...), _=Depends(require_admin)):
    # reuse extraction from the cog
    from cogs.voice import extract_stream  # type: ignore

    vc = None
    guild = None
    for g in bot.guilds:
        if g.voice_client:
            vc = g.voice_client
            guild = g
            break
    if not vc or not guild:
        raise HTTPException(status_code=400, detail="Bot is not connected to a voice channel")

    voice_cog = bot.get_cog("Voice")
    if voice_cog is None:
        raise HTTPException(status_code=500, detail="Voice cog not loaded")
    gp = voice_cog.get_player(guild)  # type: ignore

    try:
        url, title, headers = extract_stream(query)
        track = {"url": url, "title": title, "query": query, "requested_by": "AdminPanel", "headers": headers}
        await gp.queue.put(track)
        gp.ensure_worker(bot)
    except Exception as e:
        log.exception("Admin play failed: %r", e)
        raise HTTPException(status_code=500, detail=str(e))

    return f"queued: {title}"

@app.post("/voice/stop", response_class=PlainTextResponse)
async def voice_stop(_=Depends(require_admin)):
    voice_cog = bot.get_cog("Voice")
    if voice_cog is None:
        return "no voice cog"
    for g in bot.guilds:
        gp = voice_cog.get_player(g)  # type: ignore
        try:
            while True:
                gp.queue.get_nowait(); gp.queue.task_done()
        except asyncio.QueueEmpty:
            pass
        if g.voice_client and g.voice_client.is_playing():
            g.voice_client.stop()
    return "stopped"

@app.post("/voice/leave", response_class=PlainTextResponse)
async def voice_leave(_=Depends(require_admin)):
    for g in bot.guilds:
        if g.voice_client:
            await g.voice_client.disconnect(force=True)
    return "left"

@app.post("/voice/volume", response_class=PlainTextResponse)
async def voice_volume(percent: str = Form(...), _=Depends(require_admin)):
    try:
        p = int(percent)
    except ValueError:
        raise HTTPException(status_code=400, detail="percent must be integer 0-200")
    if p < 0 or p > 200:
        raise HTTPException(status_code=400, detail="percent must be 0-200")

    voice_cog = bot.get_cog("Voice")
    if voice_cog is None:
        return "no voice cog"
    for g in bot.guilds:
        gp = voice_cog.get_player(g)  # type: ignore
        gp.volume = p / 100.0
        vc = g.voice_client
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = gp.volume
    return f"volume: {p}%"

# -------------------- Lifespan --------------------
@app.on_event("startup")
async def on_startup():
    log.info("Starting Discord bot")
    app.state.bot_task = asyncio.create_task(bot.start(DISCORD_TOKEN))

@app.on_event("shutdown")
async def on_shutdown():
    log.info("Shutting down Discord bot")
    try:
        await bot.close()
    except Exception:
        pass
    task = getattr(app.state, "bot_task", None)
    if task:
        task.cancel()

# -------------------- Dev entry --------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
