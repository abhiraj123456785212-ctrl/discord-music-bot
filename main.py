import discord
from discord import app_commands, PCMVolumeTransformer
from discord.ui import View
import asyncio
import yt_dlp
import urllib.parse
import urllib.request
import re
from dotenv import load_dotenv
import os
import random
import sqlite3
import time
import subprocess
import threading


# =======================
# Environment
# =======================

load_dotenv()

TOKEN = os.getenv("TOKEN")

try:
    BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "0"))
except (TypeError, ValueError):
    BOT_OWNER_ID = 0


# =======================
# 👑 BOT OWNER HELPER
# =======================

def is_bot_owner(user) -> bool:
    """
    .env me diye BOT_OWNER_ID ko check karta hai.
    Owner ko bot ke internal DJ/Admin restrictions
    se bypass diya jayega.
    """

    return (
        BOT_OWNER_ID > 0
        and user is not None
        and getattr(user, "id", None) == BOT_OWNER_ID
    )


# =======================
# Database Setup
# =======================

def init_db():
    conn = sqlite3.connect(
        "musicbot.db",
        check_same_thread=False
    )

    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings
        (
            guild_id INTEGER PRIMARY KEY,
            dj_role INTEGER,
            volume INTEGER DEFAULT 100,
            loop_mode TEXT DEFAULT 'none',
            always_on INTEGER DEFAULT 0
        )
    """)

    conn.commit()
    conn.close()


# =======================
# VPS FFmpeg Auto-Detect
# =======================

def find_ffmpeg() -> str:

    paths = [
        "ffmpeg",
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "./ffmpeg",
    ]

    for path in paths:

        try:

            subprocess.run(
                [path, "-version"],
                capture_output=True,
                check=True,
                timeout=5
            )

            print(
                f"✅ FFmpeg found: {path}"
            )

            return path

        except Exception:
            continue

    raise FileNotFoundError(
        "❌ FFmpeg not found! Ubuntu: sudo apt install ffmpeg"
    )


FFMPEG_PATH = find_ffmpeg()


# =======================
# Global Variables
# =======================

queues: dict[int, list[dict]] = {}

voice_clients: dict[
    int,
    discord.VoiceClient
] = {}

current_songs: dict[int, dict] = {}

filters_active: dict[
    int,
    str
] = {}

dj_roles: dict[
    int,
    int
] = {}

text_channels: dict[
    int,
    int
] = {}

volume_transformers: dict[
    int,
    PCMVolumeTransformer
] = {}

bot_instance: discord.Client | None = None

last_command_time: dict[
    int,
    float
] = {}


# =======================
# yt-dlp Options
# =======================

# IMPORTANT:
# Download nahi karna hai.
# Sirf direct audio stream URL lena hai.

ytdl_opts = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "skip_download": True,
    "source_address": "0.0.0.0",
}

sc_opts = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "skip_download": True,
    "source_address": "0.0.0.0",
}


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

    "options": (
        "-vn "
        "-loglevel warning"
    ),

    "executable": FFMPEG_PATH,
}


# =======================
# Audio Filters
# =======================

FILTERS = {
    "bassboost": "bass=g=15,dynaudnorm=f=110",
    "nightcore": "atempo=1.2,asetrate=44100*1.2",
    "vaporwave": "atempo=0.85,asetrate=44100*0.85",
    "8d": "stereotools=phase=45:stereowideness=500",
    "karaoke": "stereotools=mlev=0.03:mlevtype=1:mono=1",
    "clear": "",
}


# =======================
# Helpers
# =======================

def is_youtube_url(url: str) -> bool:

    url_lower = url.lower()

    return any(
        x in url_lower
        for x in [
            "youtube.com",
            "youtu.be",
            "youtube-nocookie.com",
        ]
    )


def touch_command(gid: int):

    last_command_time[gid] = time.time()


def get_volume(gid: int) -> int:

    try:

        conn = sqlite3.connect(
            "musicbot.db",
            timeout=5.0
        )

        c = conn.cursor()

        c.execute(
            "SELECT volume FROM guild_settings WHERE guild_id=?",
            (gid,)
        )

        result = c.fetchone()

        conn.close()

        return result[0] if result else 100

    except Exception:

        return 100


def set_volume(
    gid: int,
    vol: int
) -> None:

    try:

        conn = sqlite3.connect(
            "musicbot.db",
            timeout=5.0
        )

        c = conn.cursor()

        c.execute(
            """
            INSERT OR REPLACE INTO guild_settings
            (guild_id, volume)
            VALUES (?, ?)
            """,
            (
                gid,
                vol
            )
        )

        conn.commit()
        conn.close()

    except Exception:

        pass


def cleanup_guild(gid: int) -> None:

    try:

        volume_transformers.pop(
            gid,
            None
        )

        voice_clients.pop(
            gid,
            None
        )

        queues.pop(
            gid,
            None
        )

        current_songs.pop(
            gid,
            None
        )

        filters_active.pop(
            gid,
            None
        )

        text_channels.pop(
            gid,
            None
        )

        last_command_time.pop(
            gid,
            None
        )

        dj_roles.pop(
            gid,
            None
        )

    except Exception:

        pass


# =======================
# YouTube Search Helper
# =======================

async def yt_search(
    query: str
) -> str | None:

    try:

        q = urllib.parse.urlencode({
            "search_query": query
        })

        url = (
            f"https://www.youtube.com/results?"
            f"{q}"
        )

        html = await asyncio.to_thread(
            lambda: urllib.request.urlopen(
                url,
                timeout=10
            ).read().decode(
                "utf-8",
                errors="ignore"
            )
        )

        vid = re.search(
            r"/watch\?v=([A-Za-z0-9_-]{11})",
            html
        )

        if vid:

            return (
                "https://www.youtube.com/watch?v="
                f"{vid.group(1)}"
            )

        return None

    except Exception:

        return None


# =======================
# yt-dlp Extraction
# =======================

async def extract_song_info(
    query: str,
    is_playlist: bool = False
) -> list[dict] | dict:

    def sync_extract(
        url_or_search
    ):

        try:

            if is_youtube_url(
                url_or_search
            ):

                opts = ytdl_opts.copy()

            else:

                opts = sc_opts.copy()

            if is_playlist:

                opts["noplaylist"] = False
                opts["playlistend"] = 50

            else:

                opts["noplaylist"] = True

            with yt_dlp.YoutubeDL(
                opts
            ) as ydl:

                info = ydl.extract_info(
                    url_or_search,
                    download=False
                )

                return info

        except Exception as e:

            print(
                "❌ yt-dlp extraction error: "
                f"{type(e).__name__}: {e}"
            )

            return None

    try:

        # =======================
        # Playlist
        # =======================

        if (
            "playlist" in query.lower()
            or "list=" in query.lower()
            or is_playlist
        ):

            raw_info = await asyncio.to_thread(
                sync_extract,
                query
            )

            if (
                isinstance(raw_info, dict)
                and raw_info.get("_type") == "playlist"
            ):

                entries = raw_info.get(
                    "entries",
                    []
                )

                songs = []

                for entry in entries[:50]:

                    if not entry:
                        continue

                    webpage_url = (
                        entry.get("webpage_url")
                        or entry.get("original_url")
                        or entry.get("url")
                    )

                    if not webpage_url:
                        continue

                    songs.append({
                        "stream_url": entry.get(
                            "url"
                        ),

                        "webpage_url": webpage_url,

                        "title": entry.get(
                            "title",
                            "Unknown"
                        )[:100],

                        "duration": int(
                            entry.get(
                                "duration"
                            ) or 0
                        ),

                        "thumbnail": entry.get(
                            "thumbnail",
                            ""
                        ),

                        "is_live": (
                            entry.get(
                                "duration"
                            ) is None
                        ),
                    })

                return (
                    songs
                    if songs
                    else {}
                )

        # =======================
        # SoundCloud First
        # =======================

        if not is_youtube_url(query):

            try:

                sc_info = await asyncio.to_thread(
                    sync_extract,
                    f"scsearch1:{query}"
                )

                if (
                    isinstance(sc_info, dict)
                    and sc_info.get("entries")
                ):

                    entry = sc_info["entries"][0]

                    webpage_url = (
                        entry.get(
                            "webpage_url"
                        )
                        or entry.get(
                            "original_url"
                        )
                    )

                    return {
                        "stream_url": entry.get(
                            "url"
                        ),

                        "webpage_url": webpage_url,

                        "title": entry.get(
                            "title",
                            "SoundCloud Track"
                        )[:100],

                        "duration": int(
                            entry.get(
                                "duration"
                            ) or 0
                        ),

                        "thumbnail": entry.get(
                            "thumbnail",
                            ""
                        ),

                        "is_live": (
                            entry.get(
                                "duration"
                            ) is None
                        ),
                    }

            except Exception as e:

                print(
                    f"⚠️ SoundCloud search failed: {e}"
                )

        # =======================
        # YouTube Search / URL
        # =======================

        search_query = (
            query
            if is_youtube_url(query)
            else f"ytsearch1:{query}"
        )

        raw_info = await asyncio.to_thread(
            sync_extract,
            search_query
        )

        if isinstance(raw_info, dict):

            if (
                raw_info.get("entries")
                and isinstance(
                    raw_info.get("entries"),
                    list
                )
            ):

                raw_info = raw_info[
                    "entries"
                ][0]

            if (
                raw_info
                and raw_info.get("url")
            ):

                webpage_url = (
                    raw_info.get(
                        "webpage_url"
                    )
                    or raw_info.get(
                        "original_url"
                    )
                    or query
                )

                return {
                    "stream_url": raw_info.get(
                        "url"
                    ),

                    "webpage_url": webpage_url,

                    "title": raw_info.get(
                        "title",
                        "Unknown"
                    )[:100],

                    "duration": int(
                        raw_info.get(
                            "duration"
                        ) or 0
                    ),

                    "thumbnail": raw_info.get(
                        "thumbnail",
                        ""
                    ),

                    "is_live": (
                        raw_info.get(
                            "duration"
                        ) is None
                    ),
                }

        return {}

    except Exception as e:

        print(
            "❌ Full extraction failed: "
            f"{type(e).__name__}: {e}"
        )

        return {}


# =======================
# 🔄 Refresh Stream URL
# =======================

async def refresh_stream_url(
    song: dict
) -> str | None:

    webpage_url = song.get(
        "webpage_url"
    )

    if not webpage_url:

        return song.get(
            "stream_url"
        )

    def refresh_sync():

        try:

            opts = ytdl_opts.copy()

            opts["noplaylist"] = True

            with yt_dlp.YoutubeDL(
                opts
            ) as ydl:

                info = ydl.extract_info(
                    webpage_url,
                    download=False
                )

                if not info:
                    return None

                if (
                    info.get("entries")
                    and isinstance(
                        info.get("entries"),
                        list
                    )
                ):

                    info = info["entries"][0]

                return info.get(
                    "url"
                )

        except Exception as e:

            print(
                "❌ Stream refresh error: "
                f"{type(e).__name__}: {e}"
            )

            return None

    fresh_url = await asyncio.to_thread(
        refresh_sync
    )

    if fresh_url:

        song["stream_url"] = fresh_url

        return fresh_url

    return song.get(
        "stream_url"
    )


# =======================
# Production Buttons
# =======================

class ProMusicButtons(View):

    def __init__(
        self,
        guild_id: int
    ):

        super().__init__(
            timeout=7200
        )

        self.guild_id = guild_id

    # =======================
    # 👑 DJ Permission
    # =======================

    def has_dj_permission(
        self,
        interaction: discord.Interaction
    ) -> bool:

        # 👑 BOT OWNER BYPASS
        if is_bot_owner(
            interaction.user
        ):
            return True

        guild = interaction.guild

        if not guild:
            return False

        dj_role_id = dj_roles.get(
            guild.id
        )

        member = interaction.user

        if not isinstance(
            member,
            discord.Member
        ):
            return False

        return (
            member.guild_permissions.administrator
            or (
                dj_role_id
                and any(
                    r.id == dj_role_id
                    for r in member.roles
                )
            )
        )

    # =======================
    # Previous
    # =======================

    @discord.ui.button(
        emoji="⏮️",
        style=discord.ButtonStyle.secondary,
        row=0
    )
    async def previous(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.send_message(
            "⏮️ Previous feature coming soon!",
            ephemeral=True
        )

    # =======================
    # Pause / Resume
    # =======================

    @discord.ui.button(
        emoji="⏯️",
        style=discord.ButtonStyle.primary,
        row=0
    )
    async def pause_resume(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        vc = voice_clients.get(
            self.guild_id
        )

        if not vc:

            return await interaction.response.send_message(
                "❌ Bot is not playing!",
                ephemeral=True
            )

        if vc.is_paused():

            vc.resume()

            await interaction.response.send_message(
                "▶️ Resumed!",
                ephemeral=True
            )

        else:

            vc.pause()

            await interaction.response.send_message(
                "⏸️ Paused!",
                ephemeral=True
            )

    # =======================
    # Skip
    # =======================

    @discord.ui.button(
        emoji="⏭️",
        style=discord.ButtonStyle.secondary,
        row=0
    )
    async def skip(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        vc = voice_clients.get(
            self.guild_id
        )

        if vc:

            vc.stop()

        touch_command(
            self.guild_id
        )

        await interaction.response.send_message(
            "⏭️ Skipped!",
            ephemeral=True
        )

    # =======================
    # Volume Down
    # =======================

    @discord.ui.button(
        emoji="🔉",
        style=discord.ButtonStyle.secondary,
        row=1
    )
    async def volume_down(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        current_vol = get_volume(
            self.guild_id
        )

        new_vol = max(
            0,
            current_vol - 10
        )

        set_volume(
            self.guild_id,
            new_vol
        )

        transformer = volume_transformers.get(
            self.guild_id
        )

        if transformer:

            transformer.volume = (
                new_vol / 100.0
            )

        touch_command(
            self.guild_id
        )

        await interaction.response.send_message(
            f"🔊 **{new_vol}%**",
            ephemeral=True,
            delete_after=2.0
        )

    # =======================
    # Volume Up
    # =======================

    @discord.ui.button(
        emoji="🔊",
        style=discord.ButtonStyle.secondary,
        row=1
    )
    async def volume_up(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        current_vol = get_volume(
            self.guild_id
        )

        new_vol = min(
            150,
            current_vol + 10
        )

        set_volume(
            self.guild_id,
            new_vol
        )

        transformer = volume_transformers.get(
            self.guild_id
        )

        if transformer:

            transformer.volume = (
                new_vol / 100.0
            )

        touch_command(
            self.guild_id
        )

        await interaction.response.send_message(
            f"🔊 **{new_vol}%**",
            ephemeral=True,
            delete_after=2.0
        )

    # =======================
    # Stop
    # =======================

    @discord.ui.button(
        emoji="⏹️",
        style=discord.ButtonStyle.danger,
        row=1
    )
    async def stop(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        vc = voice_clients.get(
            self.guild_id
        )

        if vc:

            vc.stop()

            await asyncio.sleep(
                1
            )

            await vc.disconnect()

        cleanup_guild(
            self.guild_id
        )

        await interaction.response.send_message(
            "⏹️ Stopped & disconnected!",
            ephemeral=True
        )

    # =======================
    # Shuffle
    # =======================

    @discord.ui.button(
        emoji="🔀",
        style=discord.ButtonStyle.secondary,
        row=2
    )
    async def shuffle(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not self.has_dj_permission(
            interaction
        ):

            return await interaction.response.send_message(
                "❌ DJ/Admin only!",
                ephemeral=True
            )

        if queues.get(
            self.guild_id
        ):

            random.shuffle(
                queues[self.guild_id]
            )

        touch_command(
            self.guild_id
        )

        await interaction.response.send_message(
            "🔀 Queue shuffled!",
            ephemeral=True
        )


# =======================
# Filter Select
# =======================

class FilterSelect(View):

    def __init__(
        self,
        guild_id: int
    ):

        super().__init__(
            timeout=300
        )

        self.guild_id = guild_id

    @discord.ui.select(
        placeholder="🎛️ Choose Filter",
        options=[
            discord.SelectOption(
                label=k.title(),
                value=k
            )
            for k in FILTERS.keys()
        ],
    )
    async def select_filter(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select
    ):

        filters_active[
            self.guild_id
        ] = FILTERS[
            select.values[0]
        ]

        touch_command(
            self.guild_id
        )

        await interaction.response.send_message(
            f"✅ **{select.values[0].title()}** filter applied!",
            ephemeral=True
        )


# =======================
# Play Next
# =======================

async def play_next_safe(
    gid: int
):

    try:

        current_songs.pop(
            gid,
            None
        )

        conn = sqlite3.connect(
            "musicbot.db",
            timeout=5.0
        )

        c = conn.cursor()

        c.execute(
            "SELECT loop_mode FROM guild_settings WHERE guild_id=?",
            (gid,)
        )

        result = c.fetchone()

        loop_mode = (
            result[0]
            if result
            else "none"
        )

        conn.close()

        vc = voice_clients.get(
            gid
        )

        if (
            not vc
            or not vc.is_connected()
        ):
            return

        if (
            loop_mode == "song"
            and queues.get(gid)
            and queues[gid]
        ):

            song = queues[gid][0].copy()

        elif (
            queues.get(gid)
            and queues[gid]
        ):

            song = queues[gid].pop(
                0
            )

        else:

            await asyncio.sleep(
                2
            )

            if (
                vc.channel
                and not [
                    m
                    for m in vc.channel.members
                    if not m.bot
                ]
            ):

                await vc.disconnect()

                cleanup_guild(
                    gid
                )

            return

        current_songs[
            gid
        ] = song

        channel_id = text_channels.get(
            gid
        )

        if channel_id and bot_instance:

            channel = bot_instance.get_channel(
                channel_id
            )

            if channel:

                embed = discord.Embed(
                    title="⏭️ Up Next",
                    color=0x00ff9f
                )

                d = song.get(
                    "duration",
                    0
                )

                duration_str = (
                    f"{d//60:02d}:{d%60:02d}"
                    if d > 0
                    else "🔴 LIVE"
                )

                embed.description = (
                    f"**{song['title'][:100]}**\n"
                    f"`{duration_str}`"
                )

                thumb = song.get(
                    "thumbnail"
                )

                if thumb:

                    embed.set_thumbnail(
                        url=thumb
                    )

                await channel.send(
                    embed=embed
                )

        await play_ready_song_from_guild(
            gid,
            song
        )

    except Exception as e:

        print(
            "❌ play_next_safe error: "
            f"{type(e).__name__}: {e}"
        )


# =======================
# Main Play Command
# =======================

async def play_command(
    interaction: discord.Interaction,
    song: str
):

    if (
        not interaction.user
        or not isinstance(
            interaction.user,
            discord.Member
        )
    ):

        return await interaction.response.send_message(
            "❌ User error!",
            ephemeral=True
        )

    if (
        not interaction.user.voice
        or not interaction.user.voice.channel
    ):

        return await interaction.response.send_message(
            "❌ पहले voice channel join करो!",
            ephemeral=True
        )

    gid = interaction.guild.id

    touch_command(
        gid
    )

    text_channels[
        gid
    ] = interaction.channel.id

    await interaction.response.defer(
        thinking=True
    )

    # =======================
    # Extract Song
    # =======================

    song_obj = await extract_song_info(
        song
    )

    # =======================
    # Playlist
    # =======================

    if (
        isinstance(song_obj, list)
        and song_obj
    ):

        vc = voice_clients.get(
            gid
        )

        if (
            not vc
            or not vc.is_connected()
        ):

            vc = await interaction.user.voice.channel.connect()

            voice_clients[
                gid
            ] = vc

            set_volume(
                gid,
                100
            )

        added_count = 0

        for s in song_obj:

            queues.setdefault(
                gid,
                []
            ).append(
                s
            )

            added_count += 1

        await interaction.followup.send(
            f"📝 **Playlist** ({len(song_obj)}) "
            f"- **{added_count}** songs queue में!\n"
            f"🎵 **{song_obj[0]['title'][:50]}**..."
        )

        if not vc.is_playing():

            await play_next_safe(
                gid
            )

        return

    # =======================
    # No Song
    # =======================

    if (
        not song_obj
        or not song_obj.get(
            "stream_url"
        )
    ):

        return await interaction.followup.send(
            "❌ Song/Playlist नहीं मिला!\n"
            "🔄 Different name या URL try करो!"
        )

    # =======================
    # Single Song
    # =======================

    vc = voice_clients.get(
        gid
    )

    if (
        not vc
        or not vc.is_connected()
    ):

        vc = await interaction.user.voice.channel.connect()

        voice_clients[
            gid
        ] = vc

        set_volume(
            gid,
            100
        )

    if (
        vc.is_playing()
        or vc.is_paused()
    ):

        queues.setdefault(
            gid,
            []
        ).append(
            song_obj
        )

        await interaction.followup.send(
            f"📝 **{song_obj['title']}** queue में डाला गया!\n"
            f"`Queue: {len(queues[gid])} songs`"
        )

    else:

        await play_ready_song_from_guild(
            gid,
            song_obj,
            first_interaction=interaction
        )


# =======================
# 🔥 FIXED AUDIO PLAYBACK
# =======================

async def play_ready_song_from_guild(
    gid: int,
    song: dict,
    first_interaction: discord.Interaction | None = None
):

    vc = voice_clients.get(
        gid
    )

    if (
        not vc
        or not vc.is_connected()
    ):
        return

    # =======================
    # Refresh Direct Stream URL
    # =======================

    print(
        "🔄 Getting fresh audio stream: "
        f"{song.get('title', 'Unknown')}"
    )

    stream_url = await refresh_stream_url(
        song
    )

    if not stream_url:

        print(
            "❌ Could not get fresh audio stream URL"
        )

        if first_interaction:

            await first_interaction.followup.send(
                "❌ Audio stream नहीं मिला. "
                "yt-dlp से fresh stream URL नहीं मिला."
            )

        return

    title = song.get(
        "title",
        "Unknown"
    )[:100]

    metadata_duration = int(
        song.get(
            "duration",
            0
        )
    )

    thumbnail = song.get(
        "thumbnail",
        ""
    )

    is_live = song.get(
        "is_live",
        False
    )

    print(
        f"🎵 Playing: {title}"
    )

    print(
        "🔗 Stream URL received: "
        f"{stream_url[:120]}..."
    )

    # =======================
    # FFmpeg
    # =======================

    filter_str = filters_active.get(
        gid,
        ""
    )

    ffmpeg_opts = ffmpeg_opts_base.copy()

    if filter_str:

        ffmpeg_opts["options"] = (
            '-vn -loglevel warning '
            f'-af "{filter_str}"'
        )

    try:

        ffmpeg_source = discord.FFmpegPCMAudio(
            stream_url,
            **ffmpeg_opts
        )

    except Exception as e:

        print(
            "❌ FFmpeg creation error: "
            f"{type(e).__name__}: {e}"
        )

        if first_interaction:

            await first_interaction.followup.send(
                "❌ FFmpeg audio decode error!"
            )

        return

    # =======================
    # Volume
    # =======================

    vol = get_volume(
        gid
    ) / 100.0

    volume_transformer = PCMVolumeTransformer(
        ffmpeg_source,
        volume=vol
    )

    volume_transformers[
        gid
    ] = volume_transformer

    # =======================
    # Embed
    # =======================

    duration_str = (
        f"{metadata_duration//60:02d}:"
        f"{metadata_duration%60:02d}"
        if metadata_duration > 0
        and not is_live
        else "🔴 LIVE"
    )

    embed = discord.Embed(
        title="🎧 NOW PLAYING",
        color=0x00ff9f
    )

    embed.description = (
        f"🎧 **{title}**\n"
        f"{'━' * 28}\n"
        f"`00:00 / {duration_str}`"
    )

    vol_percent = get_volume(
        gid
    )

    filter_name = (
        [
            k
            for k, v in FILTERS.items()
            if v == filter_str
        ]
        or ["clear"]
    )[0].title()

    embed.add_field(
        name="⏱️ Duration",
        value=f"`{duration_str}`",
        inline=True
    )

    embed.add_field(
        name="🔊 Volume",
        value=f"`{vol_percent}%`",
        inline=True
    )

    embed.add_field(
        name="🎛️ Filter",
        value=f"`{filter_name}`",
        inline=True
    )

    if thumbnail:

        embed.set_thumbnail(
            url=thumbnail
        )

    channel_id = text_channels.get(
        gid
    )

    if (
        channel_id is None
        or bot_instance is None
    ):
        return

    channel = bot_instance.get_channel(
        channel_id
    )

    if channel is None:
        return

    view = ProMusicButtons(
        gid
    )

    try:

        if first_interaction:

            msg = await first_interaction.followup.send(
                embed=embed,
                view=view
            )

        else:

            msg = await channel.send(
                embed=embed,
                view=view
            )

    except Exception as e:

        print(
            f"❌ Embed send error: {e}"
        )

        return

    current_songs[
        gid
    ] = song

    # =======================
    # Playback Callback
    # =======================

    def after_callback(
        error
    ):

        if error:

            print(
                "❌ Discord playback error: "
                f"{type(error).__name__}: {error}"
            )

        else:

            print(
                f"✅ Audio stream finished: {title}"
            )

        try:

            if (
                bot_instance
                and bot_instance.loop
            ):

                asyncio.run_coroutine_threadsafe(
                    play_next_safe(gid),
                    bot_instance.loop
                )

        except Exception as e:

            print(
                f"❌ Next-song callback error: {e}"
            )

    # =======================
    # START AUDIO
    # =======================

    try:

        vc.play(
            volume_transformer,
            after=after_callback
        )

        print(
            f"▶️ FFmpeg playback started: {title}"
        )

    except Exception as e:

        print(
            "❌ vc.play() error: "
            f"{type(e).__name__}: {e}"
        )

        try:

            ffmpeg_source.cleanup()

        except Exception:

            pass

        return

    # =======================
    # Progress
    # =======================

    asyncio.create_task(
        progress_bar(
            msg,
            embed,
            title,
            metadata_duration,
            vc,
            duration_str,
            gid,
            is_live
        )
    )


# =======================
# Progress Bar
# =======================

async def progress_bar(
    msg,
    embed,
    title,
    metadata_duration,
    vc,
    duration_str,
    gid,
    is_live
):

    bar_length = 28

    start_time = time.time()

    last_edit = 0

    EDIT_INTERVAL = 2.0

    while vc.is_connected():

        await asyncio.sleep(
            0.5
        )

        if not (
            vc.is_playing()
            or vc.is_paused()
        ):

            break

        now = time.time()

        if vc.is_paused():

            start_time += 0.5

            continue

        elapsed = (
            now - start_time
        )

        if is_live:

            ratio = 0.4

            cur_str = (
                f"{int(elapsed)//60:02d}:"
                f"{int(elapsed)%60:02d}"
            )

        else:

            if metadata_duration <= 0:

                ratio = 0

                cur_str = "00:00"

            else:

                ratio = min(
                    elapsed / metadata_duration,
                    1.0
                )

                shown_secs = min(
                    int(elapsed),
                    metadata_duration
                )

                cur_str = (
                    f"{shown_secs//60:02d}:"
                    f"{shown_secs%60:02d}"
                )

        if (
            now - last_edit
            < EDIT_INTERVAL
        ):

            continue

        filled = int(
            ratio * (
                bar_length - 1
            )
        )

        bar = (
            "━" * filled
            + "▸"
            + "━" * (
                bar_length
                - 1
                - filled
            )
        )

        embed.description = (
            f"🎧 **{title}**\n"
            f"{bar}\n"
            f"`{cur_str} / {duration_str}`"
        )

        vol_percent = get_volume(
            gid
        )

        filter_str = filters_active.get(
            gid,
            ""
        )

        filter_name = (
            [
                k
                for k, v in FILTERS.items()
                if v == filter_str
            ]
            or ["clear"]
        )[0].title()

        embed.clear_fields()

        embed.add_field(
            name="⏱️ Duration",
            value=f"`{duration_str}`",
            inline=True
        )

        embed.add_field(
            name="🔊 Volume",
            value=f"`{vol_percent}%`",
            inline=True
        )

        embed.add_field(
            name="🎛️ Filter",
            value=f"`{filter_name}`",
            inline=True
        )

        try:

            await msg.edit(
                embed=embed
            )

            last_edit = now

        except discord.HTTPException:

            break

        if (
            not is_live
            and ratio >= 1.0
        ):

            break


# =======================
# Bot Class
# =======================

class ProMaxBot(
    discord.Client
):

    def __init__(self):

        intents = discord.Intents.default()

        intents.message_content = True

        intents.voice_states = True

        super().__init__(
            intents=intents
        )

        self.tree = app_commands.CommandTree(
            self
        )

    async def setup_hook(
        self
    ):

        init_db()

        self.loop.create_task(
            self.auto_leave_task()
        )

        self.loop.create_task(
            self.memory_cleanup_task()
        )

        await self.tree.sync()

        print(
            "✅ Slash commands synced!"
        )

    async def auto_leave_task(
        self
    ):

        await self.wait_until_ready()

        while not self.is_closed():

            try:

                now = time.time()

                for vc in list(
                    self.voice_clients
                ):

                    gid = vc.guild.id

                    last = last_command_time.get(
                        gid,
                        now
                    )

                    if (
                        vc.channel
                        and not [
                            m
                            for m in vc.channel.members
                            if not m.bot
                        ]
                        and (
                            now - last
                        ) > 180
                    ):

                        await vc.disconnect()

                        cleanup_guild(
                            gid
                        )

                await asyncio.sleep(
                    30
                )

            except Exception:

                await asyncio.sleep(
                    30
                )

    async def memory_cleanup_task(
        self
    ):

        await self.wait_until_ready()

        while not self.is_closed():

            try:

                await asyncio.sleep(
                    300
                )

                for gid in list(
                    queues.keys()
                ):

                    if (
                        gid not in voice_clients
                        or not voice_clients[
                            gid
                        ].is_connected()
                    ):

                        cleanup_guild(
                            gid
                        )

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

    print(
        f"🚀 PRO MAX MUSIC BOT v2.0 | "
        f"{bot.user} | Ready!"
    )

    print(
        f"📱 Guilds: {len(bot.guilds)} | "
        f"FFmpeg: {FFMPEG_PATH}"
    )

    if BOT_OWNER_ID:

        print(
            f"👑 Bot Owner ID loaded: "
            f"{BOT_OWNER_ID}"
        )

    else:

        print(
            "⚠️ BOT_OWNER_ID not configured!"
        )


# =======================
# /play
# =======================

@bot.tree.command(
    name="play",
    description="🎵 Song या playlist play करो"
)
@app_commands.describe(
    song="Song name, YouTube URL या Playlist link"
)
async def slash_play(
    interaction: discord.Interaction,
    song: str
):

    await play_command(
        interaction,
        song
    )


# =======================
# /volume
# =======================

@bot.tree.command(
    name="volume",
    description="🔊 Volume set या check करो"
)
@app_commands.describe(
    level="0-150% (optional)"
)
async def slash_volume(
    interaction: discord.Interaction,
    level: int | None = None
):

    gid = interaction.guild.id

    touch_command(
        gid
    )

    if level is None:

        return await interaction.response.send_message(
            f"🔊 Current Volume: "
            f"**{get_volume(gid)}%**",
            ephemeral=True
        )

    level = max(
        0,
        min(
            150,
            level
        )
    )

    set_volume(
        gid,
        level
    )

    transformer = volume_transformers.get(
        gid
    )

    if transformer:

        transformer.volume = (
            level / 100.0
        )

    await interaction.response.send_message(
        f"🔊 Volume set to **{level}%**",
        ephemeral=True
    )


# =======================
# /queue
# =======================

@bot.tree.command(
    name="queue",
    description="📝 Current queue देखो"
)
async def slash_queue(
    interaction: discord.Interaction
):

    gid = interaction.guild.id

    touch_command(
        gid
    )

    q = queues.get(
        gid,
        []
    )

    if not q:

        return await interaction.response.send_message(
            "📝 Queue खाली है!",
            ephemeral=True
        )

    embed = discord.Embed(
        title=f"📝 Queue ({len(q)} songs)",
        color=discord.Color.blurple()
    )

    for i, song in enumerate(
        q[:10]
    ):

        d = song.get(
            "duration",
            0
        )

        duration = (
            f"{d//60:02d}:{d%60:02d}"
            if d > 0
            else "LIVE"
        )

        embed.add_field(
            name=f"#{i+1}",
            value=(
                f"**{song.get('title', 'Unknown')[:50]}** "
                f"`[{duration}]`"
            ),
            inline=False
        )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# =======================
# /clear
# =======================

@bot.tree.command(
    name="clear",
    description="🗑️ Queue clear करो"
)
async def slash_clear(
    interaction: discord.Interaction
):

    gid = interaction.guild.id

    touch_command(
        gid
    )

    queues[gid] = []

    await interaction.response.send_message(
        "🗑️ Queue cleared!",
        ephemeral=True
    )


# =======================
# /filters
# =======================

@bot.tree.command(
    name="filters",
    description="🎛️ Audio filters choose करो"
)
async def slash_filters(
    interaction: discord.Interaction
):

    gid = interaction.guild.id

    touch_command(
        gid
    )

    active = filters_active.get(
        gid,
        "clear"
    )

    embed = discord.Embed(
        title="🎛️ Audio Filters",
        color=discord.Color.purple()
    )

    for name, effect in FILTERS.items():

        status = (
            "✅ Active"
            if effect == active
            else "➖"
        )

        embed.add_field(
            name=name.title(),
            value=status,
            inline=True
        )

    view = FilterSelect(
        gid
    )

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True
    )


# =======================
# /djset
# =======================

@bot.tree.command(
    name="djset",
    description="👑 DJ role set करो"
)
@app_commands.describe(
    role="DJ Role mention करो"
)
async def slash_djset(
    interaction: discord.Interaction,
    role: discord.Role
):

    guild = interaction.guild

    if not guild:

        return await interaction.response.send_message(
            "❌ Guild error!",
            ephemeral=True
        )

    # =======================
    # 👑 OWNER / ADMIN CHECK
    # =======================

    if (
        not is_bot_owner(
            interaction.user
        )
        and not interaction.user.guild_permissions.administrator
    ):

        return await interaction.response.send_message(
            "❌ Admin/Owner only!",
            ephemeral=True
        )

    dj_roles[
        guild.id
    ] = role.id

    try:

        conn = sqlite3.connect(
            "musicbot.db",
            timeout=5.0
        )

        c = conn.cursor()

        c.execute(
            """
            INSERT OR REPLACE INTO guild_settings
            (guild_id, dj_role)
            VALUES (?, ?)
            """,
            (
                guild.id,
                role.id
            )
        )

        conn.commit()

        conn.close()

    except Exception:

        pass

    await interaction.response.send_message(
        f"✅ DJ role set: {role.mention}",
        ephemeral=True
    )


# =======================
# Run Bot
# =======================

if __name__ == "__main__":

    load_dotenv()

    TOKEN = os.getenv(
        "TOKEN"
    )

    try:

        BOT_OWNER_ID = int(
            os.getenv(
                "BOT_OWNER_ID",
                "0"
            )
        )

    except (
        TypeError,
        ValueError
    ):

        BOT_OWNER_ID = 0

    if not TOKEN:

        print(
            "❌ .env file में TOKEN add करो!"
        )

        raise SystemExit(1)

    if not BOT_OWNER_ID:

        print(
            "⚠️ .env file में BOT_OWNER_ID add करो!"
        )

    print(
        "🚀 Starting Pro Max Music Bot v2.0..."
    )

    print(
        "💡 VPS Deploy: "
        "sudo apt install ffmpeg python3-pip"
    )

    print(
        "💡 pip install -U "
        "discord.py[voice] yt-dlp python-dotenv davey"
    )

    if BOT_OWNER_ID:

        print(
            f"👑 Owner bypass enabled for ID: "
            f"{BOT_OWNER_ID}"
        )

    try:

        bot.run(
            TOKEN
        )

    except Exception as e:

        print(
            f"❌ Bot error: "
            f"{type(e).__name__}: {e}"
        )
