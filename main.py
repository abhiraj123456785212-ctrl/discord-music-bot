import asyncio
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time

import discord
import yt_dlp
from discord import PCMVolumeTransformer, app_commands
from discord.ui import View
from dotenv import load_dotenv


# Windows console / hosting panel me emoji print crash na ho.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# =======================
# Environment / Paths
# =======================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "musicbot.db")

load_dotenv(os.path.join(BASE_DIR, ".env"))

TOKEN = os.getenv("TOKEN") or os.getenv("DISCORD_TOKEN")

try:
    BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "0"))
except (TypeError, ValueError):
    BOT_OWNER_ID = 0

COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
if COOKIES_FILE and not os.path.isabs(COOKIES_FILE):
    COOKIES_FILE = os.path.join(BASE_DIR, COOKIES_FILE)


# =======================
# Premium Colors
# =======================

ACCENT = discord.Color.from_rgb(30, 215, 170)
PAUSED_COLOR = discord.Color.from_rgb(250, 185, 60)

PREMIUM_FOOTER = "PREMIUM MUSIC • /help for all commands"


# =======================
# 👑 BOT OWNER HELPER
# =======================

def is_bot_owner(user) -> bool:
    """BOT_OWNER_ID ko har restriction se bypass milta hai."""
    return (
        BOT_OWNER_ID > 0
        and user is not None
        and getattr(user, "id", None) == BOT_OWNER_ID
    )


# =======================
# Global Runtime State
# =======================

queues: dict[int, list[dict]] = {}
voice_clients: dict[int, discord.VoiceClient] = {}
current_songs: dict[int, dict] = {}
filters_active: dict[int, str] = {}
text_channels: dict[int, int] = {}
volume_transformers: dict[int, PCMVolumeTransformer] = {}
player_messages: dict[int, discord.Message] = {}
progress_tasks: dict[int, asyncio.Task] = {}
last_command_time: dict[int, float] = {}
playback_positions: dict[int, int] = {}
playback_generations: dict[int, int] = {}

skip_flags: set[int] = set()
restart_flags: set[int] = set()
stop_flags: set[int] = set()

volume_cache: dict[int, int] = {}
loop_cache: dict[int, str] = {}
dj_roles: dict[int, int] = {}

bot_instance: discord.Client | None = None


# =======================
# Database
# =======================

def db_connect() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH, timeout=10.0)


def init_db() -> None:
    conn = db_connect()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings
            (
                guild_id INTEGER PRIMARY KEY,
                dj_role INTEGER,
                volume INTEGER DEFAULT 100,
                loop_mode TEXT DEFAULT 'none',
                always_on INTEGER DEFAULT 0
            )
        """)

        # Purane database me naye columns missing ho sakte hain.
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(guild_settings)")
        }
        migrations = {
            "dj_role": "ALTER TABLE guild_settings ADD COLUMN dj_role INTEGER",
            "volume": (
                "ALTER TABLE guild_settings ADD COLUMN volume INTEGER DEFAULT 100"
            ),
            "loop_mode": (
                "ALTER TABLE guild_settings ADD COLUMN loop_mode TEXT DEFAULT 'none'"
            ),
            "always_on": (
                "ALTER TABLE guild_settings ADD COLUMN always_on INTEGER DEFAULT 0"
            ),
        }
        for column, statement in migrations.items():
            if column not in existing:
                conn.execute(statement)

        conn.commit()
    finally:
        conn.close()


def load_settings() -> None:
    """Restart ke baad volume, loop mode aur DJ role wapas load karo."""
    try:
        conn = db_connect()
        try:
            rows = conn.execute(
                "SELECT guild_id, volume, loop_mode, dj_role FROM guild_settings"
            ).fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ Settings load warning: {e}")
        return

    for guild_id, volume, loop_mode, dj_role in rows:
        gid = int(guild_id)
        if volume is not None:
            volume_cache[gid] = max(0, min(150, int(volume)))
        if loop_mode in ("none", "song", "queue"):
            loop_cache[gid] = loop_mode
        if dj_role:
            dj_roles[gid] = int(dj_role)


def get_volume(gid: int) -> int:
    if gid in volume_cache:
        return volume_cache[gid]
    try:
        conn = db_connect()
        try:
            row = conn.execute(
                "SELECT volume FROM guild_settings WHERE guild_id=?",
                (gid,),
            ).fetchone()
        finally:
            conn.close()
        volume = max(0, min(150, int(row[0]))) if row and row[0] is not None else 100
    except Exception:
        volume = 100
    volume_cache[gid] = volume
    return volume


def set_volume(gid: int, volume: int) -> None:
    """UPSERT use karta hai taaki DJ role / loop mode delete na ho."""
    volume = max(0, min(150, int(volume)))
    volume_cache[gid] = volume
    try:
        conn = db_connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings (guild_id, volume)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET volume=excluded.volume
                """,
                (gid, volume),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ Volume save warning: {e}")


def get_loop_mode(gid: int) -> str:
    if gid in loop_cache:
        return loop_cache[gid]
    loop = "none"
    try:
        conn = db_connect()
        try:
            row = conn.execute(
                "SELECT loop_mode FROM guild_settings WHERE guild_id=?",
                (gid,),
            ).fetchone()
        finally:
            conn.close()
        if row and row[0] in ("none", "song", "queue"):
            loop = row[0]
    except Exception:
        pass
    loop_cache[gid] = loop
    return loop


def set_loop_mode(gid: int, mode: str) -> None:
    if mode not in ("none", "song", "queue"):
        mode = "none"
    loop_cache[gid] = mode
    try:
        conn = db_connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings (guild_id, loop_mode)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET loop_mode=excluded.loop_mode
                """,
                (gid, mode),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ Loop save warning: {e}")


def set_dj_role(gid: int, role_id: int) -> None:
    dj_roles[gid] = role_id
    try:
        conn = db_connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings (guild_id, dj_role)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET dj_role=excluded.dj_role
                """,
                (gid, role_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ DJ role save warning: {e}")


def clear_dj_role(gid: int) -> None:
    dj_roles.pop(gid, None)
    try:
        conn = db_connect()
        try:
            conn.execute(
                """
                INSERT INTO guild_settings (guild_id, dj_role)
                VALUES (?, NULL)
                ON CONFLICT(guild_id) DO UPDATE SET dj_role=NULL
                """,
                (gid,),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ DJ role clear warning: {e}")


# =======================
# VPS FFmpeg Auto-Detect
# =======================

def find_ffmpeg() -> str:
    paths = [
        "ffmpeg",
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "./ffmpeg",
        "ffmpeg.exe",
    ]

    # Windows par PATH se direct executable mil jaye to pehle wahi try karo.
    discovered = shutil.which("ffmpeg")
    if discovered:
        paths.insert(0, discovered)

    for path in paths:
        try:
            subprocess.run(
                [path, "-version"],
                capture_output=True,
                check=True,
                timeout=20,
            )
        except Exception as e:
            print(f"⚠️ FFmpeg check failed ({path!r}): {type(e).__name__}: {e}")
            continue

        print(f"✅ FFmpeg found: {path}")
        return path

    raise FileNotFoundError(
        "❌ FFmpeg not found! Ubuntu: sudo apt install ffmpeg | Windows: winget install ffmpeg"
    )


FFMPEG_PATH = find_ffmpeg()


# =======================
# yt-dlp Options
# =======================

ytdl_opts = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": False,
    "noplaylist": True,
    "skip_download": True,
    "extractor_retries": 3,
    "retries": 3,
    "fragment_retries": 3,
    "js_runtimes": {"deno": {"path": shutil.which("deno") or "deno"}},
}

sc_opts = ytdl_opts.copy()

if COOKIES_FILE and os.path.exists(COOKIES_FILE):
    ytdl_opts["cookiefile"] = COOKIES_FILE
    print(f"🍪 Cookies loaded: {os.path.basename(COOKIES_FILE)}")


# =======================
# FFmpeg Options
# =======================

ffmpeg_opts_base = {
    "before_options": (
        "-reconnect 1 "
        "-reconnect_streamed 1 "
        "-reconnect_delay_max 5 "
        "-nostdin"
    ),
    "options": "-vn",
    "executable": FFMPEG_PATH,
}


# =======================
# Audio Filters (validated)
# =======================

FILTERS = {
    "clear": "",
    "bassboost": "bass=g=15,dynaudnorm=f=110",
    "nightcore": "asetrate=44100*1.2,aresample=44100",
    "vaporwave": "asetrate=44100*0.85,aresample=44100",
    "8d": "apulsator=hz=0.08:amount=0.8",
    "karaoke": "pan=stereo|c0=0.5*c0-0.5*c1|c1=0.5*c1-0.5*c0",
}

FILTER_META = {
    "clear": ("Clear", "✨"),
    "bassboost": ("Bass Boost", "🔊"),
    "nightcore": ("Nightcore", "⚡"),
    "vaporwave": ("Vaporwave", "🌙"),
    "8d": ("8D Audio", "🎧"),
    "karaoke": ("Karaoke", "🎤"),
}

LOOP_NAMES = {
    "none": "Off",
    "song": "Track",
    "queue": "Queue",
}


# =======================
# General Helpers
# =======================

def is_youtube_url(url: str) -> bool:
    url_lower = (url or "").lower()
    return any(
        x in url_lower
        for x in ["youtube.com", "youtu.be", "youtube-nocookie.com"]
    )


def format_time(seconds) -> str:
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def parse_time(value: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    parts = value.split(":")
    if 1 < len(parts) <= 3 and all(part.isdigit() for part in parts):
        total = 0
        for part in parts:
            total = total * 60 + int(part)
        return total
    return None


def make_progress_bar(ratio: float, length: int = 18) -> str:
    ratio = max(0.0, min(1.0, ratio))
    filled = int(ratio * length)
    return "▰" * filled + "▱" * (length - filled)


def safe_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def get_thumbnail(info: dict) -> str:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb:
        return thumb
    thumbs = info.get("thumbnails") or []
    if thumbs and isinstance(thumbs, list) and isinstance(thumbs[-1], dict):
        return thumbs[-1].get("url") or ""
    return ""


def touch_command(gid: int) -> None:
    last_command_time[gid] = time.time()


def can_control(interaction: discord.Interaction) -> bool:
    """
    Owner/Admin hamesha allowed.
    Agar DJ role set nahi hai to server ke sab members allowed.
    Agar DJ role set hai to sirf DJ role wale allowed.
    """
    if is_bot_owner(interaction.user):
        return True

    guild = interaction.guild
    member = interaction.user
    if not guild or not isinstance(member, discord.Member):
        return False

    if (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_guild
    ):
        return True

    dj_role_id = dj_roles.get(guild.id)
    if not dj_role_id:
        return True

    return any(role.id == dj_role_id for role in member.roles)


def get_active_filter_key(gid: int) -> str:
    effect = filters_active.get(gid, "")
    for key, value in FILTERS.items():
        if value == effect:
            return key
    return "clear"


# =======================
# Cleanup / Delete Helpers
# =======================

async def delete_message_later(message: discord.Message, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
        await message.delete()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass
    except asyncio.CancelledError:
        pass


async def _delete_original_later(
    interaction: discord.Interaction,
    delay: float,
) -> None:
    try:
        await asyncio.sleep(delay)
        await interaction.delete_original_response()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass
    except asyncio.CancelledError:
        pass


def schedule_interaction_delete(
    interaction: discord.Interaction,
    delay: float,
) -> None:
    asyncio.create_task(_delete_original_later(interaction, delay))


async def _clear_flag_later(flags: set[int], gid: int, delay: float) -> None:
    await asyncio.sleep(delay)
    flags.discard(gid)


async def send_temp(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: View | None = None,
    delay: float = 6.0,
    ephemeral: bool = True,
):
    """
    Sab ephemeral replies ke liye ek hi safe helper.

    discord.py me interaction.followup.send() DELETE_AFTER support
    nahi karta. Isliye message bhejkar khud background me delete
    karte hain. Isse 'delete_after' wala crash dobara nahi aayega.
    """
    message = None

    try:
        if interaction.response.is_done():
            message = await interaction.followup.send(
                content=content,
                **({"embed": embed} if embed is not None else {}),
                **({'view': view} if view is not None else {}),
                ephemeral=ephemeral,
                wait=True,
            )
        else:
            response = await interaction.response.send_message(
                content=content,
                **({"embed": embed} if embed is not None else {}),
                **({'view': view} if view is not None else {}),
                ephemeral=ephemeral,
            )
            message = getattr(response, "resource", None)
            if message is None:
                try:
                    message = await interaction.original_response()
                except (discord.NotFound, discord.HTTPException):
                    message = None
    except (discord.NotFound, discord.HTTPException):
        # Component interaction ke kuch rare cases me followup safe hota hai.
        try:
            message = await interaction.followup.send(
                content=content,
                **({"embed": embed} if embed is not None else {}),
                **({'view': view} if view is not None else {}),
                ephemeral=ephemeral,
                wait=True,
            )
        except Exception:
            return None
    except Exception as e:
        print(f"⚠️ send_temp error: {type(e).__name__}: {e}")
        return None

    if message is not None and delay and delay > 0:
        asyncio.create_task(delete_message_later(message, delay))

    return message


async def clear_thinking(interaction: discord.Interaction) -> None:
    """Defer ke baad 'Bot is thinking...' wali ephemeral line hatao."""
    try:
        await interaction.delete_original_response()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


def cleanup_guild(gid: int) -> None:
    task = progress_tasks.pop(gid, None)
    if task and not task.done():
        task.cancel()

    volume_transformers.pop(gid, None)
    voice_clients.pop(gid, None)
    queues.pop(gid, None)
    current_songs.pop(gid, None)
    filters_active.pop(gid, None)
    text_channels.pop(gid, None)
    last_command_time.pop(gid, None)
    playback_positions.pop(gid, None)
    playback_generations.pop(gid, None)
    skip_flags.discard(gid)
    restart_flags.discard(gid)

    # Settings (volume / loop / DJ role) ko mat delete karo.
    # Woh database-backed hain aur restart ke baad load hoti hain.


async def delete_player_message(gid: int) -> None:
    message = player_messages.pop(gid, None)
    if message:
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass


# =======================
# Voice Helpers
# =======================

def get_voice_client(gid: int) -> discord.VoiceClient | None:
    vc = voice_clients.get(gid)
    if vc and vc.is_connected():
        return vc

    guild = bot_instance.get_guild(gid) if bot_instance else None
    real_vc = guild.voice_client if guild else None
    if real_vc and real_vc.is_connected():
        voice_clients[gid] = real_vc
        return real_vc

    voice_clients.pop(gid, None)
    return None


async def get_or_connect_voice(
    interaction: discord.Interaction,
    gid: int,
) -> discord.VoiceClient:
    target = interaction.user.voice.channel
    guild = interaction.guild
    vc = get_voice_client(gid)

    if vc is None and guild and guild.voice_client and guild.voice_client.is_connected():
        vc = guild.voice_client
        voice_clients[gid] = vc

    if vc:
        if vc.channel and vc.channel.id != target.id:
            if vc.is_playing() or vc.is_paused():
                raise RuntimeError(
                    "Bot already dusre voice channel me music play kar raha hai. "
                    "Pehle wahi channel join karo ya `/leave` karo."
                )
            try:
                await vc.move_to(target)
            except Exception as e:
                raise RuntimeError(
                    f"Bot ko dusre voice channel me move nahi kar paya: {e}"
                )
        touch_command(gid)
        return vc

    try:
        vc = await target.connect(self_deaf=True)
    except discord.ClientException:
        existing = guild.voice_client if guild else None
        if existing and existing.is_connected():
            vc = existing
        else:
            raise

    voice_clients[gid] = vc
    touch_command(gid)
    return vc


# =======================
# yt-dlp Extraction
# =======================

def looks_like_playlist(query: str) -> bool:
    lower = (query or "").lower()
    return (
        "list=" in lower
        or "/sets/" in lower
        or "/playlist" in lower
    )


async def extract_song_info(query: str) -> list[dict] | dict:
    def sync_extract(url_or_search):
        try:
            opts = ytdl_opts.copy() if is_youtube_url(url_or_search) or url_or_search.startswith("ytsearch") else sc_opts.copy()
            opts["noplaylist"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url_or_search, download=False)
        except Exception as e:
            print(f"❌ yt-dlp extraction error: {type(e).__name__}: {e}")
            return None

    try:
        # ---------- Playlist / Mix ----------
        if looks_like_playlist(query):
            def sync_playlist_extract():
                opts = ytdl_opts.copy() if is_youtube_url(query) else sc_opts.copy()
                opts.update({
                    "noplaylist": False,
                    "playlistend": 50,
                    "extract_flat": "in_playlist",
                    "ignoreerrors": True,
                    "skip_download": True,
                })
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(query, download=False)

            raw_info = await asyncio.to_thread(sync_playlist_extract)

            if isinstance(raw_info, dict):
                entries = raw_info.get("entries") or []
                playlist_title = (
                    raw_info.get("title")
                    or raw_info.get("playlist_title")
                    or "Playlist"
                )
                extractor = str(raw_info.get("extractor_key") or "").lower()
                songs: list[dict] = []

                for entry in entries[:50]:
                    if not isinstance(entry, dict):
                        continue

                    entry_id = entry.get("id")
                    webpage_url = (
                        entry.get("webpage_url")
                        or entry.get("original_url")
                    )

                    # Flat YouTube entries me sirf video ID hoti hai.
                    if not webpage_url and entry_id and (
                        "youtube" in extractor or is_youtube_url(query)
                    ):
                        webpage_url = (
                            f"https://www.youtube.com/watch?v={entry_id}"
                        )

                    if not webpage_url:
                        candidate = entry.get("url")
                        if (
                            isinstance(candidate, str)
                            and candidate.startswith(("http://", "https://"))
                        ):
                            webpage_url = candidate

                    if not webpage_url:
                        continue

                    songs.append({
                        "stream_url": None,
                        "stream_fetched_at": 0,
                        "webpage_url": webpage_url,
                        "title": (
                            entry.get("title") or f"Track {len(songs) + 1}"
                        )[:100],
                        "duration": safe_int(entry.get("duration")),
                        "thumbnail": get_thumbnail(entry),
                        "is_live": bool(entry.get("is_live")),
                        "playlist_title": str(playlist_title)[:100],
                    })

                if songs:
                    print(
                        f"📚 Playlist loaded: {playlist_title} "
                        f"({len(songs)} tracks)"
                    )
                    return songs

                print("⚠️ Playlist extractor returned no playable entries.")

        # ---------- SoundCloud fallback ----------
        if not is_youtube_url(query):
            try:
                sc_info = await asyncio.to_thread(
                    sync_extract,
                    f"scsearch1:{query}",
                )
                if isinstance(sc_info, dict) and sc_info.get("entries"):
                    entry = sc_info["entries"][0]
                    webpage_url = (
                        entry.get("webpage_url")
                        or entry.get("original_url")
                        or query
                    )
                    return {
                        "stream_url": entry.get("url"),
                        "stream_fetched_at": time.time() if entry.get("url") else 0,
                        "webpage_url": webpage_url,
                        "title": entry.get("title", "SoundCloud Track")[:100],
                        "duration": safe_int(entry.get("duration")),
                        "thumbnail": get_thumbnail(entry),
                        "is_live": entry.get("duration") is None,
                    }
            except Exception as e:
                print(f"⚠️ SoundCloud search failed: {e}")

        # ---------- YouTube search / URL ----------
        search_query = query if is_youtube_url(query) else f"ytsearch1:{query}"
        raw_info = await asyncio.to_thread(sync_extract, search_query)

        if isinstance(raw_info, dict):
            if raw_info.get("entries") and isinstance(raw_info.get("entries"), list):
                raw_info = raw_info["entries"][0]

            if raw_info and (raw_info.get("url") or raw_info.get("webpage_url")):
                stream_url = raw_info.get("url")
                if not stream_url:
                    formats = [
                        fmt for fmt in (raw_info.get("formats") or [])
                        if fmt.get("url") and fmt.get("acodec") != "none"
                    ]
                    if formats:
                        stream_url = formats[-1].get("url")

                webpage_url = (
                    raw_info.get("webpage_url")
                    or raw_info.get("original_url")
                    or query
                )
                return {
                    "stream_url": stream_url,
                    "stream_fetched_at": time.time() if stream_url else 0,
                    "webpage_url": webpage_url,
                    "title": raw_info.get("title", "Unknown")[:100],
                    "duration": safe_int(raw_info.get("duration")),
                    "thumbnail": get_thumbnail(raw_info),
                    "is_live": (
                        raw_info.get("duration") is None
                        or bool(raw_info.get("is_live"))
                    ),
                }

        return {}

    except Exception as e:
        print(f"❌ Full extraction failed: {type(e).__name__}: {e}")
        return {}


async def refresh_stream_url(song: dict, force: bool = False) -> str | None:
    webpage_url = song.get("webpage_url")

    if not webpage_url:
        return song.get("stream_url")

    # Fresh URL reuse karo, taaki same song ke liye double extraction na ho.
    if not force:
        cached_url = song.get("stream_url")
        fetched_at = float(song.get("stream_fetched_at") or 0)
        if cached_url and (time.time() - fetched_at) < 900:
            return cached_url

    def refresh_sync():
        try:
            opts = ytdl_opts.copy() if is_youtube_url(webpage_url) else sc_opts.copy()
            opts["noplaylist"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(webpage_url, download=False)
                if not info:
                    return None
                if info.get("entries") and isinstance(info.get("entries"), list):
                    info = info["entries"][0]
                if not info:
                    return None

                url = info.get("url")
                if not url:
                    formats = [
                        fmt for fmt in (info.get("formats") or [])
                        if fmt.get("url") and fmt.get("acodec") != "none"
                    ]
                    if formats:
                        url = formats[-1].get("url")

                if not song.get("thumbnail"):
                    song["thumbnail"] = get_thumbnail(info)
                if not song.get("duration"):
                    song["duration"] = safe_int(info.get("duration"))

                return url
        except Exception as e:
            print(f"❌ Stream refresh error: {type(e).__name__}: {e}")
            return None

    fresh_url = await asyncio.to_thread(refresh_sync)

    if fresh_url:
        song["stream_url"] = fresh_url
        song["stream_fetched_at"] = time.time()
        return fresh_url

    return song.get("stream_url")


async def resolve_stream_url(song: dict) -> str | None:
    url = song.get("stream_url")
    fetched_at = float(song.get("stream_fetched_at") or 0)
    if url and (time.time() - fetched_at) < 900:
        return url
    return await refresh_stream_url(song, force=True)


# =======================
# Premium Embeds
# =======================

def build_player_embed(
    gid: int,
    song: dict,
    elapsed: int = 0,
) -> discord.Embed:
    title = (song.get("title") or "Unknown")[:100]
    duration = safe_int(song.get("duration"))
    is_live = bool(song.get("is_live"))
    webpage_url = song.get("webpage_url") or ""
    vc = get_voice_client(gid)
    paused = bool(vc and vc.is_paused())
    loop_mode = get_loop_mode(gid)
    filter_key = get_active_filter_key(gid)
    filter_name = FILTER_META.get(filter_key, ("Clear", "✨"))[0]
    queue = queues.get(gid, [])
    requester = song.get("requester") or "Unknown"

    if is_live:
        current = max(0, int(elapsed))
        duration_text = "🔴 LIVE"
        bar = "▰▰▰▰▰▰▰▰▰▰"
    else:
        current = max(0, int(elapsed))
        if duration > 0:
            current = min(current, duration)
            bar = make_progress_bar(current / duration)
        else:
            bar = make_progress_bar(0)
        duration_text = format_time(duration)

    title_md = discord.utils.escape_markdown(title)
    title_line = (
        f"**[{title_md}]({webpage_url})**"
        if webpage_url
        else f"**{title_md}**"
    )
    description = (
        f"**{'⏸️ PAUSED' if paused else '▶️ NOW PLAYING'}**\n"
        f"{title_line}\n\n"
        f"`{format_time(current)}`  {bar}  `{duration_text}`"
    )

    embed = discord.Embed(
        description=description,
        color=PAUSED_COLOR if paused else ACCENT,
        url=webpage_url or None,
    )

    if bot_instance and bot_instance.user:
        embed.set_author(
            name="🎧 PREMIUM MUSIC",
            icon_url=bot_instance.user.display_avatar.url,
        )

    embed.add_field(
        name="🔊 Volume",
        value=f"`{get_volume(gid)}%`",
        inline=True,
    )
    embed.add_field(
        name="🎛️ Effect",
        value=f"`{filter_name}`",
        inline=True,
    )
    embed.add_field(
        name="🔁 Loop",
        value=f"`{LOOP_NAMES.get(loop_mode, 'Off')}`",
        inline=True,
    )
    embed.add_field(
        name="📥 Requested by",
        value=requester[:50],
        inline=True,
    )
    embed.add_field(
        name="📜 Queue",
        value=f"`{len(queue)} tracks`",
        inline=True,
    )
    embed.add_field(
        name="⏱️ Time",
        value=f"`{format_time(current)} / {duration_text}`",
        inline=True,
    )

    if song.get("playlist_title"):
        embed.add_field(
            name="📚 Playlist",
            value=f"`{str(song['playlist_title'])[:90]}`",
            inline=False,
        )

    if queue:
        next_song = queue[0]
        next_duration = (
            "LIVE"
            if next_song.get("is_live")
            else format_time(next_song.get("duration"))
        )
        embed.add_field(
            name=f"⏭️ Next Up  •  {len(queue)} in queue",
            value=(
                f"**{discord.utils.escape_markdown((next_song.get('title') or 'Unknown')[:85])}**\n"
                f"`{next_duration}`"
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="⏭️ Next Up",
            value="`Queue is empty`",
            inline=False,
        )

    thumbnail = song.get("thumbnail")
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)

    state = "Paused" if paused else "Playing"
    embed.set_footer(
        text=f"{PREMIUM_FOOTER} • {state}"
    )
    return embed


def build_queue_embed(gid: int) -> discord.Embed:
    queue = queues.get(gid, [])
    now = current_songs.get(gid)

    embed = discord.Embed(
        title=f"📜 Queue  •  {len(queue)} track{'s' if len(queue) != 1 else ''}",
        color=ACCENT,
    )

    lines: list[str] = []
    if now:
        lines.append(
            f"**▶️ Now:** {discord.utils.escape_markdown((now.get('title') or 'Unknown')[:70])}"
        )

    if queue:
        if lines:
            lines.append("")
        for index, item in enumerate(queue[:15], start=1):
            duration = (
                "LIVE"
                if item.get("is_live")
                else format_time(item.get("duration"))
            )
            lines.append(
                f"`{index:02d}.` **{discord.utils.escape_markdown((item.get('title') or 'Unknown')[:70])}**  `{duration}`"
            )
        if len(queue) > 15:
            lines.append(f"\n… +{len(queue) - 15} more tracks")
        total = sum(safe_int(item.get("duration")) for item in queue)
        embed.set_footer(
            text=f"Total queue time: {format_time(total)} • {PREMIUM_FOOTER}"
        )
    else:
        lines.append("\nQueue is empty. Use `/play <song>` to add tracks.")
        embed.set_footer(text=PREMIUM_FOOTER)

    embed.description = "\n".join(lines)[:4000]
    return embed


def build_filters_embed(gid: int) -> discord.Embed:
    active_key = get_active_filter_key(gid)
    embed = discord.Embed(
        title="🎛️ Audio Effects",
        description=(
            "Neeche se effect choose karo.\n"
            "Effect **current song par turant** apply hoga."
        ),
        color=ACCENT,
    )

    for key, (label, emoji) in FILTER_META.items():
        is_active = key == active_key
        embed.add_field(
            name=f"{emoji} {label}",
            value="✅ **Active**" if is_active else "▫️ Available",
            inline=True,
        )

    embed.set_footer(text="Panel 45 seconds me auto-close ho jayega.")
    return embed


def build_help_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎧 Premium Music  •  Help",
        description=(
            "**Buttons wale player se sab kuch instantly control karo.**\n"
            "Neeche saare commands diye hain."
        ),
        color=ACCENT,
    )
    embed.add_field(
        name="▶️ Playback",
        value=(
            "`/play <song/url>`  — song ya playlist play karo\n"
            "`/pause`  — pause karo\n"
            "`/resume`  — resume karo\n"
            "`/skip [count]`  — track skip karo\n"
            "`/stop`  — playback band karo\n"
            "`/seek <1:30>`  — current song me jump karo\n"
            "`/nowplaying`  — current song dekho"
        ),
        inline=False,
    )
    embed.add_field(
        name="📜 Queue",
        value=(
            "`/queue`  — queue dekho\n"
            "`/shuffle`  — queue shuffle karo\n"
            "`/clear`  — queue clear karo\n"
            "`/remove <position>`  — queue se track hatao\n"
            "`/loop <Off/Track/Queue>`  — loop mode"
        ),
        inline=False,
    )
    embed.add_field(
        name="⚙️ Settings",
        value=(
            "`/volume [0-150]`  — volume set / check\n"
            "`/filters`  — audio effects panel\n"
            "`/join`  — voice channel join karo\n"
            "`/leave`  — voice channel leave karo\n"
            "`/djset [role]`  — DJ role set / off karo"
        ),
        inline=False,
    )
    embed.set_footer(text=PREMIUM_FOOTER)
    return embed


# =======================
# Premium Player View
# =======================

class PlayerView(View):
    def __init__(
        self,
        gid: int,
        song_url: str | None = None,
        paused: bool = False,
        loop_mode: str = "none",
        active_filter: str = "clear",
    ):
        # timeout=None => progress edits ke baad bhi buttons zinda rehte hain.
        super().__init__(timeout=None)
        self.gid = gid

        for child in self.children:
            if isinstance(child, discord.ui.Button):
                if child.custom_id == "pm_pause":
                    child.label = "Resume" if paused else "Pause"
                    child.emoji = "▶️" if paused else "⏸️"
                    child.style = (
                        discord.ButtonStyle.success
                        if paused
                        else discord.ButtonStyle.primary
                    )
                elif child.custom_id == "pm_loop":
                    child.label = f"Loop: {LOOP_NAMES.get(loop_mode, 'Off')}"
                    child.style = (
                        discord.ButtonStyle.success
                        if loop_mode != "none"
                        else discord.ButtonStyle.secondary
                    )
            elif (
                isinstance(child, discord.ui.Select)
                and child.custom_id == "pm_filter"
            ):
                for option in child.options:
                    option.default = option.value == active_filter

        if (
            song_url
            and song_url.startswith(("http://", "https://"))
            and len(song_url) <= 512
        ):
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="Source",
                    emoji="🔗",
                    url=song_url,
                    row=1,
                )
            )

    def _gid(self, interaction: discord.Interaction) -> int:
        # Persistent fallback view ke liye guild interaction se lo.
        return interaction.guild_id or self.gid

    async def _deny(self, interaction: discord.Interaction):
        return await send_temp(
            interaction,
            "❌ Sirf DJ/Admin player control kar sakte hain.",
            delay=3,
        )

    @discord.ui.button(
        label="Pause",
        emoji="⏸️",
        style=discord.ButtonStyle.primary,
        custom_id="pm_pause",
        row=0,
    )
    async def pause_resume(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        vc = get_voice_client(gid)
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return await send_temp(
                interaction,
                "❌ Abhi kuch play nahi ho raha.",
                delay=3,
            )

        try:
            await interaction.response.defer()
        except discord.HTTPException:
            return

        if vc.is_paused():
            vc.resume()
            paused = False
        else:
            vc.pause()
            paused = True

        touch_command(gid)
        await update_player_ui(gid, paused=paused)

    @discord.ui.button(
        label="Skip",
        emoji="⏭️",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_skip",
        row=0,
    )
    async def skip(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        vc = get_voice_client(gid)
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return await send_temp(
                interaction,
                "❌ Abhi kuch play nahi ho raha.",
                delay=3,
            )

        try:
            await interaction.response.defer()
        except discord.HTTPException:
            return

        await skip_current(gid)

    @discord.ui.button(
        label="Stop",
        emoji="⏹️",
        style=discord.ButtonStyle.danger,
        custom_id="pm_stop",
        row=0,
    )
    async def stop(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)

        try:
            await interaction.response.defer()
        except discord.HTTPException:
            return

        await stop_playback(gid)

        # Restart ke baad bacha hua purana player message bhi hatao.
        if interaction.message:
            try:
                await interaction.message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        await send_temp(
            interaction,
            "⏹️ Playback stopped aur bot disconnect ho gaya.",
            delay=4,
        )

    @discord.ui.button(
        label="Shuffle",
        emoji="🔀",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_shuffle",
        row=0,
    )
    async def shuffle(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        queue = queues.get(gid, [])
        if len(queue) < 2:
            return await send_temp(
                interaction,
                "🔀 Shuffle ke liye queue me 2+ tracks chahiye.",
                delay=3,
            )

        random.shuffle(queue)
        touch_command(gid)
        await send_temp(
            interaction,
            f"🔀 Queue shuffled  •  **{len(queue)} tracks**",
            delay=3,
        )
        await update_player_ui(gid)

    @discord.ui.button(
        label="Loop: Off",
        emoji="🔁",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_loop",
        row=0,
    )
    async def loop(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        order = ["none", "song", "queue"]
        current = get_loop_mode(gid)
        new_mode = order[(order.index(current) + 1) % len(order)]
        set_loop_mode(gid, new_mode)
        touch_command(gid)

        await send_temp(
            interaction,
            f"🔁 Loop mode: **{LOOP_NAMES[new_mode]}**",
            delay=3,
        )
        await update_player_ui(gid)

    @discord.ui.button(
        label="Vol -",
        emoji="🔉",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_voldown",
        row=1,
    )
    async def volume_down(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        current = get_volume(gid)
        new_volume = max(0, current - 10)
        if new_volume == current:
            return await send_temp(
                interaction,
                "🔇 Volume already minimum par hai.",
                delay=2,
            )

        set_volume(gid, new_volume)
        transformer = volume_transformers.get(gid)
        if transformer:
            transformer.volume = new_volume / 100.0
        touch_command(gid)
        await update_player_ui(gid)

    @discord.ui.button(
        label="Vol +",
        emoji="🔊",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_volup",
        row=1,
    )
    async def volume_up(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        current = get_volume(gid)
        new_volume = min(150, current + 10)
        if new_volume == current:
            return await send_temp(
                interaction,
                "🔊 Volume already maximum par hai.",
                delay=2,
            )

        set_volume(gid, new_volume)
        transformer = volume_transformers.get(gid)
        if transformer:
            transformer.volume = new_volume / 100.0
        touch_command(gid)
        await update_player_ui(gid)

    @discord.ui.button(
        label="Queue",
        emoji="📜",
        style=discord.ButtonStyle.secondary,
        custom_id="pm_queue",
        row=1,
    )
    async def show_queue(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        gid = self._gid(interaction)
        await send_temp(
            interaction,
            embed=build_queue_embed(gid),
            delay=20,
        )

    @discord.ui.select(
        custom_id="pm_filter",
        placeholder="🎛️ Choose an audio effect",
        min_values=1,
        max_values=1,
        row=2,
        options=[
            discord.SelectOption(
                label=label,
                value=key,
                emoji=emoji,
            )
            for key, (label, emoji) in FILTER_META.items()
        ],
    )
    async def choose_filter(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ):
        if not can_control(interaction):
            return await self._deny(interaction)

        gid = self._gid(interaction)
        key = select.values[0]
        filters_active[gid] = FILTERS.get(key, "")
        touch_command(gid)

        try:
            await interaction.response.defer()
        except discord.HTTPException:
            return

        vc = get_voice_client(gid)
        song = current_songs.get(gid)
        applied = True

        if song and vc and (vc.is_playing() or vc.is_paused()):
            applied = await restart_current_playback(gid)

        await update_player_ui(gid)

        if not applied:
            await send_temp(
                interaction,
                "❌ Effect apply nahi hua. Song dobara `/play` karo.",
                delay=4,
            )


# =======================
# Filter Panel (for /filters)
# =======================

class FilterPanel(View):
    def __init__(self, gid: int, active_key: str = "clear"):
        super().__init__(timeout=90)
        self.gid = gid

        for child in self.children:
            if isinstance(child, discord.ui.Select):
                for option in child.options:
                    option.default = option.value == active_key

    @discord.ui.select(
        custom_id="pm_filter_panel",
        placeholder="🎛️ Choose an audio effect",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(
                label=label,
                value=key,
                emoji=emoji,
            )
            for key, (label, emoji) in FILTER_META.items()
        ],
    )
    async def pick_filter(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ):
        if not can_control(interaction):
            return await send_temp(
                interaction,
                "❌ Sirf DJ/Admin effect change kar sakte hain.",
                delay=3,
            )

        key = select.values[0]
        filters_active[self.gid] = FILTERS.get(key, "")
        touch_command(self.gid)

        try:
            await interaction.response.edit_message(
                embed=build_filters_embed(self.gid),
                view=FilterPanel(self.gid, key),
            )
        except (discord.NotFound, discord.HTTPException):
            pass

        vc = get_voice_client(self.gid)
        song = current_songs.get(self.gid)
        if song and vc and (vc.is_playing() or vc.is_paused()):
            applied = await restart_current_playback(self.gid)
            if not applied:
                await send_temp(
                    interaction,
                    "❌ Effect apply nahi hua. Song dobara `/play` karo.",
                    delay=4,
                )

        await update_player_ui(self.gid)


# =======================
# Playback Controls
# =======================

async def update_player_ui(
    gid: int,
    elapsed: int | None = None,
    paused: bool | None = None,
    refresh_view: bool = True,
) -> bool:
    song = current_songs.get(gid)
    message = player_messages.get(gid)
    if not song or not message:
        return False

    if elapsed is None:
        elapsed = playback_positions.get(gid, 0)

    vc = get_voice_client(gid)
    if paused is None:
        paused = bool(vc and vc.is_paused())

    edit_kwargs = {
        "embed": build_player_embed(gid, song, elapsed),
    }
    if refresh_view:
        edit_kwargs["view"] = PlayerView(
            gid,
            song_url=song.get("webpage_url"),
            paused=bool(paused),
            loop_mode=get_loop_mode(gid),
            active_filter=get_active_filter_key(gid),
        )

    try:
        await message.edit(**edit_kwargs)
        return True
    except discord.NotFound:
        player_messages.pop(gid, None)
        return False
    except discord.Forbidden:
        player_messages.pop(gid, None)
        return False
    except discord.HTTPException as e:
        print(f"⚠️ Player UI update failed: {e}")
        return False


async def send_player_message(gid: int, song: dict) -> bool:
    channel_id = text_channels.get(gid)
    channel = bot_instance.get_channel(channel_id) if bot_instance and channel_id else None
    if channel is None:
        print(f"❌ Player UI channel not found for guild {gid}")
        return False

    try:
        message = await channel.send(
            embed=build_player_embed(gid, song, 0),
            view=PlayerView(
                gid,
                song_url=song.get("webpage_url"),
                paused=False,
                loop_mode=get_loop_mode(gid),
                active_filter=get_active_filter_key(gid),
            ),
        )
        player_messages[gid] = message
        return True
    except Exception as e:
        print(f"❌ Player UI send error: {type(e).__name__}: {e}")
        return False


class PipeAudioSource(discord.AudioSource):
    """Stream media through yt-dlp stdout and FFmpeg PCM; no saved audio file."""
    def __init__(self, page_url, start_at=0, audio_filter=""):
        self.first_frame = b""
        self.closed = False
        self.downloader = None
        self.decoder = None
        cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config",
               "--no-playlist", "--no-progress", "--quiet", "--no-cache-dir",
               "--socket-timeout", "20", "--retries", "2",
               "-f", "bestaudio/best", "-o", "-"]
        if is_youtube_url(page_url):
            if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
                cmd += ["--cookies", COOKIES_FILE]
            cmd += ["--js-runtimes", "deno:" + (shutil.which("deno") or "deno")]
        cmd += ["--", page_url]
        try:
            self.downloader = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            ff = [FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-nostdin",
                  "-i", "pipe:0"]
            if start_at > 0:
                ff += ["-ss", str(int(start_at))]
            ff += ["-vn", "-sn", "-dn"]
            if audio_filter:
                ff += ["-af", audio_filter]
            ff += ["-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"]
            self.decoder = subprocess.Popen(ff, stdin=self.downloader.stdout,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.downloader.stdout.close()
        except BaseException:
            self.cleanup()
            raise

    def _read_frame(self):
        data = self.decoder.stdout.read(3840)
        if len(data) == 3840:
            return data
        if self.closed:
            return b""
        # A non-zero exit must not be mistaken for a finished track.
        try:
            rc = self.decoder.wait(timeout=2)
            dc = self.downloader.poll()
            if dc is None:
                dc = self.downloader.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise RuntimeError("Audio pipeline ended unexpectedly")
        if rc or dc:
            raise RuntimeError(f"Audio pipeline failed (yt-dlp={dc}, FFmpeg={rc})")
        return data.ljust(3840, b"\0") if data else b""

    def prime(self):
        self.first_frame = self._read_frame()
        return bool(self.first_frame)

    def read(self):
        if self.first_frame:
            frame, self.first_frame = self.first_frame, b""
            return frame
        return self._read_frame()

    def is_opus(self):
        return False

    def cleanup(self):
        if self.closed:
            return
        self.closed = True
        for proc in (self.decoder, self.downloader):
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                if proc.stdout is not None:
                    proc.stdout.close()


async def play_ready_song_from_guild(
    gid: int,
    song: dict,
    start_at: int = 0,
) -> bool:
    vc = get_voice_client(gid)
    if not vc or not vc.is_connected():
        return False

    old_task = progress_tasks.pop(gid, None)
    if old_task and not old_task.done():
        old_task.cancel()

    print(f"🔄 Preparing audio: {song.get('title', 'Unknown')}")
    page_url = song.get("webpage_url")
    if not page_url or not page_url.startswith(("https://", "http://")):
        print("❌ Original media page unavailable")
        return False

    title = song.get("title", "Unknown")[:100]
    filter_str = FILTERS.get(get_active_filter_key(gid), "")
    ffmpeg_source = None
    try:
        ffmpeg_source = PipeAudioSource(page_url, start_at, filter_str)
        # Do not show Now Playing until actual decoded PCM is available.
        ready = await asyncio.wait_for(asyncio.to_thread(ffmpeg_source.prime), timeout=90)
        if not ready:
            raise RuntimeError("No audio frames received")
        if not vc.is_connected() or gid in stop_flags:
            raise RuntimeError("Voice connection closed during preparation")
    except asyncio.CancelledError:
        if ffmpeg_source:
            await asyncio.to_thread(ffmpeg_source.cleanup)
        raise
    except Exception as e:
        if ffmpeg_source:
            await asyncio.to_thread(ffmpeg_source.cleanup)
        print(f"❌ Audio preparation failed: {type(e).__name__}: {e}")
        return False

    volume_transformer = PCMVolumeTransformer(
        ffmpeg_source,
        volume=get_volume(gid) / 100.0,
    )
    volume_transformers[gid] = volume_transformer
    current_songs[gid] = song
    playback_positions[gid] = max(0, int(start_at))

    # Har naye player ka apna generation number. Purane player ka
    # late after-callback is generation ko match nahi karega, isliye
    # wo naye song ko accidentally skip nahi kar sakta.
    generation = playback_generations.get(gid, 0) + 1
    playback_generations[gid] = generation

    def after_callback(error):
        if playback_generations.get(gid) != generation:
            return

        if error:
            print(f"❌ Playback error: {type(error).__name__}: {error}")
        else:
            print(f"✅ Finished: {title}")

        try:
            if gid in stop_flags:
                stop_flags.discard(gid)
                return
            if gid in restart_flags:
                restart_flags.discard(gid)
                return

            skipped = gid in skip_flags
            skip_flags.discard(gid)

            if bot_instance and bot_instance.loop and not bot_instance.is_closed():
                asyncio.run_coroutine_threadsafe(
                    play_next_safe(gid, skipped=skipped or bool(error)),
                    bot_instance.loop,
                )
        except Exception as e:
            print(f"❌ Next-song callback error: {e}")

    # vc.play() ko chhote retry ke saath call karo.
    played = False
    last_error = None
    for attempt in range(3):
        try:
            vc.play(volume_transformer, after=after_callback)
            played = True
            break
        except discord.ClientException as e:
            last_error = e
            if attempt < 2:
                await asyncio.sleep(0.4)
                continue
            break
        except Exception as e:
            last_error = e
            break

    if not played:
        print(f"❌ vc.play() error: {type(last_error).__name__}: {last_error}")
        try:
            ffmpeg_source.cleanup()
        except Exception:
            pass
        if current_songs.get(gid) is song:
            current_songs.pop(gid, None)
            playback_positions.pop(gid, None)
        volume_transformers.pop(gid, None)
        await delete_player_message(gid)
        return False

    # Player UI ensure karo.
    message = player_messages.get(gid)
    ui_ok = False
    if message is not None:
        ui_ok = await update_player_ui(gid, elapsed=start_at, paused=False)
    if not ui_ok:
        ui_ok = await send_player_message(gid, song)

    if not ui_ok:
        # UI fail hone par bhi music chalta rahe. Buttons na hon to
        # user slash commands se control kar sakta hai.
        print("⚠️ Player UI unavailable; continuing audio without buttons.")

    print(f"▶️ Playing: {title}")
    progress_tasks[gid] = asyncio.create_task(
        progress_bar(gid, vc, song, start_at)
    )
    return True


async def progress_bar(
    gid: int,
    vc: discord.VoiceClient,
    song: dict,
    start_at: int = 0,
):
    start_time = time.time() - max(0, int(start_at))
    paused_total = 0.0
    pause_started = None
    last_edit = 0.0

    try:
        while vc.is_connected() and current_songs.get(gid) is song:
            await asyncio.sleep(0.5)

            if not (vc.is_playing() or vc.is_paused()):
                break

            now = time.time()

            if vc.is_paused():
                if pause_started is None:
                    pause_started = now
                continue

            if pause_started is not None:
                paused_total += now - pause_started
                pause_started = None

            elapsed = max(0, int(now - start_time - paused_total))
            playback_positions[gid] = elapsed

            if now - last_edit < 2.5:
                continue

            # Sirf embed update karo; view ko touch mat karo taaki
            # select menu / buttons baar-baar reset na hon.
            await update_player_ui(
                gid,
                elapsed=elapsed,
                paused=False,
                refresh_view=False,
            )
            last_edit = now

    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"⚠️ Progress task error: {type(e).__name__}: {e}")
    finally:
        if progress_tasks.get(gid) is asyncio.current_task():
            progress_tasks.pop(gid, None)


async def skip_current(gid: int) -> bool:
    vc = get_voice_client(gid)
    if not vc or not (vc.is_playing() or vc.is_paused()):
        return False

    skip_flags.add(gid)
    restart_flags.discard(gid)
    touch_command(gid)

    try:
        vc.stop()
        return True
    except Exception as e:
        print(f"⚠️ Skip error: {e}")
        skip_flags.discard(gid)
        return False


async def stop_playback(gid: int) -> None:
    stop_flags.add(gid)
    skip_flags.discard(gid)
    restart_flags.discard(gid)

    task = progress_tasks.pop(gid, None)
    if task and not task.done():
        task.cancel()

    vc = get_voice_client(gid)
    if vc:
        try:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
        except Exception:
            pass
        try:
            if vc.is_connected():
                await vc.disconnect()
        except Exception as e:
            print(f"⚠️ Voice disconnect warning: {e}")

    await delete_player_message(gid)
    cleanup_guild(gid)

    # Agar after-callback na aaye to flag stale na rahe.
    asyncio.create_task(_clear_flag_later(stop_flags, gid, 5.0))


async def restart_current_playback(
    gid: int,
    position: int | None = None,
) -> bool:
    song = current_songs.get(gid)
    vc = get_voice_client(gid)

    if not song or not vc or not (vc.is_playing() or vc.is_paused()):
        return False

    if position is None:
        position = playback_positions.get(gid, 0)
    position = max(0, int(position))
    if song.get("is_live"):
        # Live stream me -ss ka koi matlab nahi; live edge se restart karo.
        position = 0
    was_paused = vc.is_paused()

    restart_flags.add(gid)
    skip_flags.discard(gid)

    try:
        vc.stop()
    except Exception as e:
        print(f"⚠️ Restart stop error: {e}")
        restart_flags.discard(gid)
        return False

    # Old player thread ke after-callback ko finish hone do.
    await asyncio.sleep(0.35)

    started = await play_ready_song_from_guild(gid, song, start_at=position)

    # Agar seek position par stream fail hui to start se retry karo.
    if not started and position > 0:
        started = await play_ready_song_from_guild(gid, song, start_at=0)

    restart_flags.discard(gid)

    if not started:
        await play_next_safe(gid, skipped=True)
        return False

    # Agar song paused tha to effect/seek ke baad bhi paused hi rahe.
    if was_paused:
        new_vc = get_voice_client(gid)
        if new_vc and new_vc.is_playing():
            new_vc.pause()
            await update_player_ui(gid, paused=True)

    return True


async def play_next_safe(gid: int, skipped: bool = False) -> bool:
    try:
        previous_song = current_songs.get(gid)
        current_songs.pop(gid, None)
        playback_positions.pop(gid, None)

        loop_mode = get_loop_mode(gid)
        vc = get_voice_client(gid)
        if not vc or not vc.is_connected():
            return False

        # Loop current track.
        if previous_song and loop_mode == "song" and not skipped:
            if await play_ready_song_from_guild(gid, previous_song.copy()):
                return True

        # Loop queue: current track ko end me wapas lagao.
        if previous_song and loop_mode == "queue" and not skipped:
            queues.setdefault(gid, []).append(previous_song)

        attempts = 0
        while queues.get(gid) and attempts < 50:
            song = queues[gid].pop(0)
            attempts += 1
            if await play_ready_song_from_guild(gid, song):
                return True
            print(f"⚠️ Skipping unavailable track: {song.get('title', 'Unknown')}")

        # Queue finished.
        await asyncio.sleep(0.8)
        current_songs.pop(gid, None)
        playback_positions.pop(gid, None)
        volume_transformers.pop(gid, None)
        await delete_player_message(gid)

        if previous_song is not None and not skipped and gid not in stop_flags:
            channel_id = text_channels.get(gid)
            channel = (
                bot_instance.get_channel(channel_id)
                if bot_instance and channel_id
                else None
            )
            if channel:
                try:
                    ended = discord.Embed(
                        title="⏹️ Queue Finished",
                        description=(
                            "Saare tracks play ho gaye.\n"
                            "Naya song add karne ke liye `/play` use karo."
                        ),
                        color=ACCENT,
                    )
                    ended.set_footer(text=PREMIUM_FOOTER)
                    ended_message = await channel.send(embed=ended)
                    asyncio.create_task(
                        delete_message_later(ended_message, 6)
                    )
                except Exception:
                    pass

        # Agar channel empty hai to disconnect, warna next /play ke liye ready.
        vc = get_voice_client(gid)
        if (
            vc
            and vc.channel
            and not any(not member.bot for member in vc.channel.members)
        ):
            try:
                await vc.disconnect()
            except Exception:
                pass
            cleanup_guild(gid)

        return False

    except Exception as e:
        print(f"❌ play_next_safe error: {type(e).__name__}: {e}")
        return False


# =======================
# Main /play Flow
# =======================

async def play_command(interaction: discord.Interaction, query: str):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await send_temp(
            interaction,
            "❌ Ye command sirf server me chalegi.",
            delay=5,
        )

    if not interaction.user.voice or not interaction.user.voice.channel:
        return await send_temp(
            interaction,
            "❌ Pehle voice channel join karo, phir `/play` karo.",
            delay=5,
        )

    gid = interaction.guild.id
    touch_command(gid)

    if gid not in player_messages:
        text_channels[gid] = interaction.channel_id

    try:
        await interaction.response.defer(ephemeral=True)
    except discord.HTTPException:
        return

    try:
        result = await extract_song_info(query)

        # ---------- Playlist ----------
        if isinstance(result, list) and result:
            vc = await get_or_connect_voice(interaction, gid)
            was_active = vc.is_playing() or vc.is_paused()
            playlist_title = result[0].get("playlist_title", "Playlist")
            incoming = len(result)

            for item in result:
                item["requester"] = interaction.user.display_name
                item["requester_id"] = interaction.user.id

            queues.setdefault(gid, []).extend(result)

            started = await play_next_safe(gid) if not was_active else False
            if was_active:
                await update_player_ui(gid)

            queued_count = incoming if was_active else max(0, incoming - 1)
            status = (
                f"📚 **{playlist_title}**\n"
                f"🎵 Tracks found: **{incoming}**\n"
            )
            if was_active:
                status += f"⏭️ Queue me add: **{queued_count}**"
            elif started:
                status += (
                    "▶️ Playback start ho gaya\n"
                    f"⏭️ Queue me add: **{queued_count}**"
                )
            else:
                status += (
                    "⚠️ Tracks queue me hain, lekin pehla track start nahi hua.\n"
                    "🔄 Dobara `/play` try karo."
                )

            await send_temp(interaction, status, delay=8)
            await clear_thinking(interaction)
            return

        # ---------- Single song ----------
        if not result or (
            not result.get("webpage_url")
            and not result.get("stream_url")
        ):
            await send_temp(
                interaction,
                "❌ Song/Playlist nahi mila!\n"
                "🔄 Dusra naam ya direct URL try karo.",
                delay=5,
            )
            await clear_thinking(interaction)
            return

        song = result
        song["requester"] = interaction.user.display_name
        song["requester_id"] = interaction.user.id

        vc = await get_or_connect_voice(interaction, gid)

        if vc.is_playing() or vc.is_paused():
            queues.setdefault(gid, []).append(song)
            await update_player_ui(gid)
            await send_temp(
                interaction,
                f"⏭️ **Queue me add hua**\n{song.get('title', 'Unknown')[:90]}",
                delay=5,
            )
            await clear_thinking(interaction)
            return

        started = await play_ready_song_from_guild(gid, song)
        if started:
            await send_temp(
                interaction,
                f"▶️ **Now Playing**\n{song.get('title', 'Unknown')[:90]}",
                delay=4,
            )
        else:
            await send_temp(
                interaction,
                "❌ Audio stream nahi mila. Dobara try karo.",
                delay=5,
            )
        await clear_thinking(interaction)

    except RuntimeError as e:
        await send_temp(interaction, f"❌ {e}", delay=5)
        await clear_thinking(interaction)
    except Exception as e:
        print(f"❌ /play error: {type(e).__name__}: {e}")
        await send_temp(
            interaction,
            "❌ Play command me error aaya. Console log check karo.",
            delay=5,
        )
        await clear_thinking(interaction)


# =======================
# Bot Class
# =======================

class ProMaxBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        init_db()
        load_settings()

        # Persistent fallback: bot restart ke baad bhi purane player
        # messages ke buttons kaam karte rahen.
        self.add_view(PlayerView(0))

        self.loop.create_task(self.auto_leave_task())
        self.loop.create_task(self.memory_cleanup_task())

        try:
            await self.tree.sync()
            print("✅ Slash commands synced!")
        except Exception as e:
            # Sync fail hone par bot band na ho; purane commands chalte rahenge.
            print(f"⚠️ Slash command sync failed: {type(e).__name__}: {e}")

    async def auto_leave_task(self):
        await self.wait_until_ready()

        while not self.is_closed():
            try:
                now = time.time()

                for vc in list(self.voice_clients):
                    gid = vc.guild.id
                    last = last_command_time.get(gid, now)

                    if (
                        vc.channel
                        and not any(not member.bot for member in vc.channel.members)
                        and (now - last) > 180
                    ):
                        try:
                            await vc.disconnect()
                        except Exception:
                            pass
                        await delete_player_message(gid)
                        cleanup_guild(gid)

                await asyncio.sleep(30)

            except Exception:
                await asyncio.sleep(30)

    async def memory_cleanup_task(self):
        await self.wait_until_ready()

        while not self.is_closed():
            try:
                await asyncio.sleep(300)

                guild_ids = set(queues.keys())
                guild_ids.update(player_messages.keys())
                guild_ids.update(voice_clients.keys())

                for gid in list(guild_ids):
                    if not get_voice_client(gid):
                        await delete_player_message(gid)
                        cleanup_guild(gid)

            except Exception:
                pass


# =======================
# Bot Instance
# =======================

bot = ProMaxBot()
bot_instance = bot


# =======================
# Ready
# =======================

@bot.event
async def on_ready():
    print(f"🚀 PREMIUM MUSIC BOT v3.2 | {bot.user} | Ready!")
    print(f"📱 Guilds: {len(bot.guilds)} | FFmpeg: {FFMPEG_PATH}")
    print(f"🗄️ Database: {DB_PATH}")

    if BOT_OWNER_ID:
        print(f"👑 Bot Owner bypass: {BOT_OWNER_ID}")
    else:
        print("⚠️ BOT_OWNER_ID not configured!")

    try:
        await bot.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name="/play • Premium Music",
            )
        )
    except Exception:
        pass


# =======================
# Voice State Cleanup
# =======================

@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    if not bot.user or member.id != bot.user.id:
        return

    # Bot ko voice channel se bahar nikala gaya / disconnect kiya gaya.
    if after.channel is None and before.channel is not None:
        gid = member.guild.id
        await delete_player_message(gid)
        cleanup_guild(gid)


# =======================
# Global Slash Command Error Handler
# =======================

@bot.tree.error
async def on_tree_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    print(f"❌ Command error: {type(error).__name__}: {error}")

    if isinstance(error, app_commands.CommandInvokeError):
        error = error.original

    if isinstance(error, app_commands.MissingPermissions):
        message = "❌ Tumhare paas is command ki permission nahi hai."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = "❌ Bot ke paas required permissions nahi hain."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"⏳ Thoda wait karo: **{error.retry_after:.1f}s**"
    else:
        message = "❌ Kuch galat ho gaya. Console log check karo."

    try:
        await send_temp(interaction, message, delay=5)
    except Exception:
        pass


# =======================
# Slash Commands
# =======================

@bot.tree.command(name="play", description="🎵 Song ya playlist play karo")
@app_commands.describe(song="Song name, YouTube URL ya playlist link")
async def slash_play(interaction: discord.Interaction, song: str):
    await play_command(interaction, song)


@bot.tree.command(name="pause", description="⏸️ Current song pause karo")
async def slash_pause(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    vc = get_voice_client(gid)

    if not vc or not (vc.is_playing() or vc.is_paused()):
        return await send_temp(interaction, "❌ Abhi kuch play nahi ho raha.", delay=4)
    if vc.is_paused():
        return await send_temp(interaction, "⏸️ Song already paused hai. `/resume` use karo.", delay=3)

    vc.pause()
    touch_command(gid)
    await send_temp(interaction, "⏸️ Paused.", delay=3)
    await update_player_ui(gid, paused=True)


@bot.tree.command(name="resume", description="▶️ Paused song resume karo")
async def slash_resume(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    vc = get_voice_client(gid)

    if not vc or not vc.is_paused():
        return await send_temp(interaction, "❌ Koi paused song nahi hai.", delay=4)

    vc.resume()
    touch_command(gid)
    await send_temp(interaction, "▶️ Resumed.", delay=3)
    await update_player_ui(gid, paused=False)


@bot.tree.command(name="skip", description="⏭️ Current song skip karo")
@app_commands.describe(count="Kitne tracks skip karne hain (1-20)")
async def slash_skip(interaction: discord.Interaction, count: int = 1):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    vc = get_voice_client(gid)

    if not vc or not (vc.is_playing() or vc.is_paused()):
        return await send_temp(interaction, "❌ Abhi kuch play nahi ho raha.", delay=4)

    count = max(1, min(20, count))
    removed = 0
    queue = queues.get(gid, [])

    while removed < count - 1 and queue:
        queue.pop(0)
        removed += 1

    await skip_current(gid)
    await send_temp(interaction, f"⏭️ Skipped **{count}** track(s).", delay=3)


@bot.tree.command(name="stop", description="⏹️ Playback band karo aur disconnect karo")
async def slash_stop(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    await send_temp(interaction, "⏹️ Stopping playback...", delay=4)
    await stop_playback(gid)


@bot.tree.command(name="nowplaying", description="🎵 Current song ka detail dekho")
async def slash_nowplaying(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)

    gid = interaction.guild.id
    song = current_songs.get(gid)

    if not song:
        return await send_temp(interaction, "❌ Abhi kuch play nahi ho raha.", delay=4)

    embed = build_player_embed(
        gid,
        song,
        playback_positions.get(gid, 0),
    )
    await send_temp(interaction, embed=embed, delay=20)


@bot.tree.command(name="queue", description="📜 Current queue dekho")
async def slash_queue(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)

    gid = interaction.guild.id
    await send_temp(
        interaction,
        embed=build_queue_embed(gid),
        delay=20,
    )


@bot.tree.command(name="clear", description="🗑️ Queue clear karo")
async def slash_clear(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    count = len(queues.get(gid, []))
    queues[gid] = []
    touch_command(gid)
    await send_temp(interaction, f"🗑️ Queue cleared  •  **{count} tracks**", delay=4)
    await update_player_ui(gid)


@bot.tree.command(name="shuffle", description="🔀 Queue shuffle karo")
async def slash_shuffle(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    queue = queues.get(gid, [])

    if len(queue) < 2:
        return await send_temp(
            interaction,
            "🔀 Shuffle ke liye queue me 2+ tracks chahiye.",
            delay=4,
        )

    random.shuffle(queue)
    touch_command(gid)
    await send_temp(interaction, f"🔀 Shuffled **{len(queue)}** tracks.", delay=3)
    await update_player_ui(gid)


@bot.tree.command(name="loop", description="🔁 Loop mode set karo")
@app_commands.choices(mode=[
    app_commands.Choice(name="Off", value="none"),
    app_commands.Choice(name="Track", value="song"),
    app_commands.Choice(name="Queue", value="queue"),
])
@app_commands.describe(mode="Loop mode choose karo")
async def slash_loop(
    interaction: discord.Interaction,
    mode: app_commands.Choice[str],
):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    set_loop_mode(gid, mode.value)
    touch_command(gid)
    await send_temp(
        interaction,
        f"🔁 Loop mode: **{LOOP_NAMES[mode.value]}**",
        delay=4,
    )
    await update_player_ui(gid)


@bot.tree.command(name="volume", description="🔊 Volume set ya check karo")
@app_commands.describe(level="0-150% (khali chhodo to current volume dekho)")
async def slash_volume(
    interaction: discord.Interaction,
    level: int | None = None,
):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)

    gid = interaction.guild.id

    if level is None:
        return await send_temp(
            interaction,
            f"🔊 Current volume: **{get_volume(gid)}%**",
            delay=4,
        )

    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    level = max(0, min(150, level))
    set_volume(gid, level)
    transformer = volume_transformers.get(gid)
    if transformer:
        transformer.volume = level / 100.0
    touch_command(gid)

    await send_temp(interaction, f"🔊 Volume set: **{level}%**", delay=4)
    await update_player_ui(gid)


@bot.tree.command(name="filters", description="🎛️ Audio effects panel kholo")
async def slash_filters(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)

    gid = interaction.guild.id

    try:
        await interaction.response.send_message(
            embed=build_filters_embed(gid),
            view=FilterPanel(gid, get_active_filter_key(gid)),
            ephemeral=True,
        )
        schedule_interaction_delete(interaction, 45)
    except (discord.NotFound, discord.HTTPException):
        pass


@bot.tree.command(name="seek", description="⏩ Current song me aage-peeche jao")
@app_commands.describe(position="Time like 1:30 ya 90 seconds")
async def slash_seek(interaction: discord.Interaction, position: str):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    vc = get_voice_client(gid)
    song = current_songs.get(gid)

    if not vc or not (vc.is_playing() or vc.is_paused()) or not song:
        return await send_temp(interaction, "❌ Abhi kuch play nahi ho raha.", delay=4)
    if song.get("is_live"):
        return await send_temp(interaction, "❌ Live stream me seek nahi hota.", delay=4)

    seconds = parse_time(position)
    if seconds is None:
        return await send_temp(
            interaction,
            "❌ Invalid time. Example: `1:30` ya `90`.",
            delay=4,
        )

    duration = safe_int(song.get("duration"))
    if duration > 0 and seconds >= duration:
        return await send_temp(
            interaction,
            f"❌ Song sirf **{format_time(duration)}** lamba hai.",
            delay=4,
        )

    try:
        await interaction.response.defer(ephemeral=True)
    except discord.HTTPException:
        return

    started = await restart_current_playback(gid, seconds)
    if started:
        await send_temp(
            interaction,
            f"⏩ Seeked to **{format_time(seconds)}**",
            delay=4,
        )
    else:
        await send_temp(interaction, "❌ Seek fail hua.", delay=4)

    await clear_thinking(interaction)


@bot.tree.command(name="remove", description="🗑️ Queue se ek track hatao")
@app_commands.describe(position="Queue position (1 = next track)")
async def slash_remove(interaction: discord.Interaction, position: int):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    queue = queues.get(gid, [])

    if not queue:
        return await send_temp(interaction, "❌ Queue khali hai.", delay=4)
    if position < 1 or position > len(queue):
        return await send_temp(
            interaction,
            f"❌ Position **1 se {len(queue)}** ke beech honi chahiye.",
            delay=4,
        )

    removed = queue.pop(position - 1)
    touch_command(gid)
    await send_temp(
        interaction,
        f"🗑️ Removed: **{removed.get('title', 'Unknown')[:80]}**",
        delay=4,
    )
    await update_player_ui(gid)


@bot.tree.command(name="join", description="🔊 Bot ko apne voice channel me bulao")
async def slash_join(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await send_temp(interaction, "❌ Pehle voice channel join karo.", delay=4)

    gid = interaction.guild.id

    try:
        vc = await get_or_connect_voice(interaction, gid)
    except Exception as e:
        return await send_temp(interaction, f"❌ {e}", delay=5)

    text_channels[gid] = interaction.channel_id
    touch_command(gid)
    await send_temp(
        interaction,
        f"✅ Joined **{vc.channel.mention}**",
        delay=4,
    )


@bot.tree.command(name="leave", description="👋 Bot ko voice channel se bhejo")
async def slash_leave(interaction: discord.Interaction):
    if not interaction.guild:
        return await send_temp(interaction, "❌ Server only command.", delay=4)
    if not can_control(interaction):
        return await send_temp(interaction, "❌ DJ/Admin only!", delay=3)

    gid = interaction.guild.id
    vc = get_voice_client(gid)

    if not vc:
        await delete_player_message(gid)
        cleanup_guild(gid)
        return await send_temp(interaction, "ℹ️ Bot voice channel me nahi hai.", delay=4)

    await send_temp(interaction, "👋 Left voice channel.", delay=4)
    await stop_playback(gid)


@bot.tree.command(name="djset", description="👑 DJ role set ya off karo")
@app_commands.describe(role="DJ role (khali chhodo to DJ mode off)")
async def slash_djset(
    interaction: discord.Interaction,
    role: discord.Role | None = None,
):
    guild = interaction.guild
    member = interaction.user

    if not guild or not isinstance(member, discord.Member):
        return await send_temp(interaction, "❌ Server only command.", delay=4)

    if not is_bot_owner(member) and not (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_guild
    ):
        return await send_temp(interaction, "❌ Admin/Owner only!", delay=4)

    if role is None:
        clear_dj_role(guild.id)
        await send_temp(
            interaction,
            "✅ DJ mode off. Ab sab members player control kar sakte hain.",
            delay=5,
        )
        return

    set_dj_role(guild.id, role.id)
    await send_temp(
        interaction,
        f"✅ DJ role set: {role.mention}",
        delay=5,
    )


@bot.tree.command(name="help", description="📖 Saare commands dekho")
async def slash_help(interaction: discord.Interaction):
    await send_temp(
        interaction,
        embed=build_help_embed(),
        delay=30,
    )


# =======================
# Run Bot
# =======================

if __name__ == "__main__":
    if not TOKEN:
        print("❌ .env file me TOKEN add karo!")
        raise SystemExit(1)

    print("=" * 56)
    print("🎧  PREMIUM MUSIC BOT  v3.2 | PIPE STREAMING")
    print("=" * 56)
    print("💡 VPS: sudo apt install ffmpeg python3-pip")
    print("💡 pip install -U -r requirements.txt")
    print("💡 Windows: winget install ffmpeg")

    if BOT_OWNER_ID:
        print(f"👑 Owner bypass enabled for ID: {BOT_OWNER_ID}")
    else:
        print("⚠️ .env me BOT_OWNER_ID add karo!")

    try:
        bot.run(TOKEN)
    except KeyboardInterrupt:
        print("👋 Bot stopped.")
    except Exception as e:
        print(f"❌ Bot error: {type(e).__name__}: {e}")
