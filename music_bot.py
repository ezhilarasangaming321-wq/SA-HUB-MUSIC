import asyncio
import io
import json
import os
import random
import re
from typing import Any, Dict, List, Optional

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

# ================= CONFIG =================
TOKEN = os.getenv("MUSIC_DISCORD_TOKEN") or os.getenv("DISCORD")
MUSIC_LOGS_CHANNEL_NAME = "│⬣・music"
SAAVN_API_BASE = os.getenv("SAAVN_API_URL", "https://musicapi-le65.onrender.com")
FFMPEG_BEFORE_OPTIONS = (
    "-nostdin "
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
    '-user_agent "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36" '
    '-headers "Referer: https://www.jiosaavn.com/\\r\\nOrigin: https://www.jiosaavn.com"'
)
FFMPEG_OPTIONS = "-vn -af volume=1.0"
# ==========================================

intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", name.strip().lower())
    return cleaned.strip("_") or "user"


def pick_best_stream_url(track_data: Dict[str, Any]) -> Optional[str]:
    urls = track_data.get("downloadUrl") or track_data.get("download_url") or []
    if isinstance(urls, list) and urls:
        for preferred in ("320kbps", "160kbps", "96kbps", "48kbps"):
            for item in urls:
                if isinstance(item, dict) and item.get("quality") == preferred:
                    u = item.get("url") or item.get("link")
                    if u:
                        return u
        for item in reversed(urls):
            if isinstance(item, dict):
                u = item.get("url") or item.get("link")
                if u:
                    return u
            elif isinstance(item, str) and item.startswith("http"):
                return item
    return track_data.get("url") or track_data.get("stream_url")


def pick_cover_image(track_data: Dict[str, Any]) -> Optional[str]:
    imgs = track_data.get("image") or []
    if isinstance(imgs, list) and imgs:
        for item in reversed(imgs):
            if isinstance(item, dict):
                u = item.get("url") or item.get("link")
                if u:
                    return u
            elif isinstance(item, str) and item.startswith("http"):
                return item
    return None


def pick_artists(track_data: Dict[str, Any]) -> str:
    artists = track_data.get("artists")
    if isinstance(artists, dict):
        primary = artists.get("primary") or []
        names = [a.get("name") for a in primary if isinstance(a, dict) and a.get("name")]
        if names:
            return ", ".join(names)
    if isinstance(track_data.get("primaryArtists"), str) and track_data["primaryArtists"]:
        return track_data["primaryArtists"]
    if isinstance(track_data.get("primary_artists"), str) and track_data["primary_artists"]:
        return track_data["primary_artists"]
    if isinstance(track_data.get("subtitle"), str) and track_data["subtitle"]:
        return track_data["subtitle"]
    return "Unknown Artist"


def normalize_song(raw: Dict[str, Any], default_language: str = "General") -> Optional[Dict[str, Any]]:
    stream_url = pick_best_stream_url(raw)
    if not stream_url:
        return None
    title = raw.get("name") or raw.get("title") or "Unknown Track"
    song_id = str(raw.get("id") or title)
    raw_lang = (raw.get("language") or "").strip()
    lang_display = raw_lang.title() if raw_lang else (default_language.title() if default_language else "General")
    return {
        "id": song_id,
        "title": title,
        "artist": pick_artists(raw),
        "language": lang_display,
        "url": stream_url,
        "cover": pick_cover_image(raw),
    }


class JioSaavnClient:
    def __init__(self, base_url: str = SAAVN_API_BASE):
        self.base_url = base_url.rstrip("/")

    def _extract_raw_items(self, payload: Any) -> List[Dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("results", "songs"):
                val = data.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
                if isinstance(val, dict) and isinstance(val.get("results"), list):
                    return [x for x in val["results"] if isinstance(x, dict)]
        elif isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]

        for key in ("results", "songs"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        return []

    async def _request_songs(self, query: str, limit: int = 15) -> List[Dict[str, Any]]:
        timeout = aiohttp.ClientTimeout(total=25)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/plain, */*",
        }
        url = f"{self.base_url}/api/search/songs"
        params = {"query": query, "limit": limit}

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            for attempt in range(2):
                try:
                    async with session.get(url, params=params) as resp:
                        if resp.status != 200:
                            print(f"[SAAVN] HTTP {resp.status} for query={query!r} (attempt {attempt + 1})")
                            await asyncio.sleep(1.5)
                            continue
                        data = await resp.json(content_type=None)
                        items = self._extract_raw_items(data)
                        print(f"[SAAVN] query={query!r} -> {len(items)} items")
                        return items
                except Exception as exc:
                    print(f"[SAAVN] error for query={query!r} (attempt {attempt + 1}): {exc}")
                    await asyncio.sleep(1.5)
        return []

    async def search_by_name(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Searches purely by entered song name without strict language filtering."""
        clean_query = query.strip()
        if not clean_query:
            return []

        raw_list = await self._request_songs(clean_query, limit=max(limit * 2, 15))
        results: List[Dict[str, Any]] = []
        seen_urls = set()

        for item in raw_list:
            song = normalize_song(item, default_language="General")
            if not song or song["url"] in seen_urls:
                continue
            seen_urls.add(song["url"])
            results.append(song)
            if len(results) >= limit:
                break
        return results

    async def get_related_songs_by_language(
        self, song: Dict[str, Any], language: str = "Tamil", limit: int = 8
    ) -> List[Dict[str, Any]]:
        """Finds related next tracks matching the selected language."""
        target_lang = (language or song.get("language") or "Tamil").strip()
        song_id = song.get("id")
        candidates: List[Dict[str, Any]] = []

        lang_queries = [
            f"{target_lang} hits",
            f"{target_lang} melody",
            f"{song.get('artist', '')} {target_lang}".strip(),
            target_lang,
        ]
        for q in lang_queries:
            if not q.strip():
                continue
            raw_list = await self._request_songs(q.strip(), limit=limit * 2)
            for item in raw_list:
                s = normalize_song(item, default_language=target_lang)
                if not s or s["id"] == song_id:
                    continue
                item_lang = (item.get("language") or "").lower()
                if not item_lang or target_lang.lower() in item_lang:
                    candidates.append(s)
            if len(candidates) >= limit:
                break

        unique: List[Dict[str, Any]] = []
        seen_ids = set()
        for c in candidates:
            cid = c.get("id")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                unique.append(c)
        return unique[:limit]


saavn = JioSaavnClient()


class UserPlaylistStorage:
    """Stores per-user liked songs in `│⬣・music` as `<username>-<count>.json`."""

    @staticmethod
    def get_music_channel(guild: Optional[discord.Guild]) -> Optional[discord.TextChannel]:
        if not guild:
            return None
        ch = discord.utils.get(guild.text_channels, name=MUSIC_LOGS_CHANNEL_NAME)
        if ch:
            return ch
        for c in guild.text_channels:
            if "music" in c.name.lower() and c.category and "log" in c.category.name.lower():
                return c
        return None

    @staticmethod
    def _parse_user_index(filename: str, prefix: str) -> Optional[int]:
        match = re.match(rf"^{re.escape(prefix)}-(\d+)\.json$", filename.lower())
        if not match:
            return None
        return int(match.group(1))

    async def load_latest_user_playlist(
        self, guild: Optional[discord.Guild], user: discord.abc.User
    ) -> tuple[int, List[Dict[str, Any]]]:
        channel = self.get_music_channel(guild)
        if not channel:
            return 0, []

        prefix = sanitize_filename(user.name)
        best_num = 0
        best_attachment: Optional[discord.Attachment] = None

        async for msg in channel.history(limit=100):
            for att in msg.attachments:
                num = self._parse_user_index(att.filename, prefix)
                if num is not None and num > best_num:
                    best_num = num
                    best_attachment = att

        if not best_attachment:
            return 0, []

        try:
            raw_bytes = await best_attachment.read()
            payload = json.loads(raw_bytes.decode("utf-8"))
            songs = payload.get("songs") if isinstance(payload, dict) else payload
            if isinstance(songs, list):
                valid_songs = [s for s in songs if isinstance(s, dict) and s.get("url") and s.get("title")]
                return best_num, valid_songs
        except Exception:
            pass
        return best_num, []

    async def save_liked_song(
        self,
        guild: Optional[discord.Guild],
        user: discord.abc.User,
        song: Dict[str, Any],
    ) -> tuple[bool, int, str]:
        channel = self.get_music_channel(guild)
        if not channel:
            return False, 0, f"`{MUSIC_LOGS_CHANNEL_NAME}` சேனல் கிடைக்கவில்லை."

        prefix = sanitize_filename(user.name)
        last_num, existing_songs = await self.load_latest_user_playlist(guild, user)

        filtered = [s for s in existing_songs if s.get("id") != song.get("id")]
        filtered.append(song)

        next_num = last_num + 1
        new_filename = f"{prefix}-{next_num}.json"

        data_obj = {
            "user_id": user.id,
            "username": user.name,
            "playlist": "liked",
            "version": next_num,
            "total_songs": len(filtered),
            "songs": filtered,
        }
        encoded = json.dumps(data_obj, indent=2, ensure_ascii=False).encode("utf-8")
        file_obj = discord.File(io.BytesIO(encoded), filename=new_filename)

        await channel.send(
            content=f"💾 **{user.mention}** (`{prefix}`) Liked Playlist — `{new_filename}` ({len(filtered)} songs)",
            file=file_obj,
        )
        return True, next_num, new_filename


storage = UserPlaylistStorage()


class GuildPlayer:
    def __init__(self, guild: discord.Guild, text_channel: discord.abc.Messageable):
        self.guild = guild
        self.text_channel = text_channel
        self.language: str = "Tamil"
        self.queue: List[Dict[str, Any]] = []
        self.history: List[Dict[str, Any]] = []
        self.current: Optional[Dict[str, Any]] = None
        self.shuffle: bool = False
        self.repeat: bool = False
        self.panel_message: Optional[discord.Message] = None
        self._skip_flag: bool = False
        self._stopped_manually: bool = False
        self._consecutive_failures: int = 0
        self._last_error_msg: str = ""

    def build_embed(self) -> discord.Embed:
        if not self.current:
            if self._stopped_manually:
                desc = "⏹️ Player நிறுத்தப்பட்டு Voice Channel-லிருந்து Disconnect ஆகிவிட்டது."
                color = 0xEF4444
            elif self._last_error_msg:
                desc = f"⚠️ {self._last_error_msg}"
                color = 0xF59E0B
            else:
                desc = (
                    f"Auto-play Language: **{self.language}**\n"
                    "கீழே உள்ள **🔍 Search** பட்டன் மூலம் எந்தப் பாட்டுப் பேரையும் தேடி பிளே செய்யுங்கள்!"
                )
                color = 0x3B82F6
            return discord.Embed(title="🎵 SA Music Player", description=desc, color=color)

        embed = discord.Embed(
            title="🎶 Now Playing",
            description=(
                f"**[{self.current['title']}]({self.current['url']})**\n"
                f"👤 **Artist:** {self.current['artist']}\n"
                f"🌐 **Track Lang:** {self.current.get('language', 'General')} • **Auto-Next Lang:** {self.language}"
            ),
            color=0x10B981,
        )
        modes = []
        if self.shuffle:
            modes.append("🔀 Shuffle: ON")
        if self.repeat:
            modes.append("🔁 Repeat: ON")
        modes.append(f"📜 Queue: {len(self.queue)} tracks")
        embed.set_footer(text=" • ".join(modes))
        if self.current.get("cover"):
            embed.set_thumbnail(url=self.current["cover"])
        return embed

    async def send_or_update_panel(self, channel: Optional[discord.abc.Messageable] = None) -> None:
        target = channel or self.text_channel
        view = PlayerControlView(self)
        embed = self.build_embed()
        if self.panel_message and self.panel_message.channel == target:
            try:
                await self.panel_message.edit(embed=embed, view=view)
                return
            except Exception:
                pass
        self.panel_message = await target.send(embed=embed, view=view)

    async def play_song(
        self,
        song: Dict[str, Any],
        add_current_to_history: bool = True,
        allow_auto_skip_on_fail: bool = True,
    ) -> None:
        vc = self.guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            print("[AUDIO] Voice client not connected.")
            return

        self._stopped_manually = False
        self._last_error_msg = ""

        if add_current_to_history and self.current:
            if not self.history or self.history[-1].get("id") != self.current.get("id"):
                self.history.append(self.current)

        self.current = song
        self._skip_flag = True

        if vc.is_playing() or vc.is_paused():
            vc.stop()

        print(f"[AUDIO] Starting '{song['title']}' | URL: {song['url']}")

        try:
            source = discord.FFmpegPCMAudio(
                song["url"],
                before_options=FFMPEG_BEFORE_OPTIONS,
                options=FFMPEG_OPTIONS,
                stderr=asyncio.subprocess.PIPE if False else None,
            )
        except Exception as exc:
            print(f"[AUDIO] FFmpegPCMAudio creation error: {exc}")
            self._skip_flag = False
            self._consecutive_failures += 1
            self._last_error_msg = f"FFmpeg error: {exc}"
            await self.send_or_update_panel()
            return

        started_at = bot.loop.time()

        def after_playback(error: Optional[Exception]) -> None:
            elapsed = bot.loop.time() - started_at
            if error:
                print(f"[AUDIO] Playback error after {elapsed:.2f}s: {error}")
            else:
                print(f"[AUDIO] Playback ended after {elapsed:.2f}s.")
            bot.loop.create_task(
                self._on_track_end(
                    elapsed=elapsed,
                    had_error=bool(error),
                    allow_auto_skip=allow_auto_skip_on_fail,
                )
            )

        self._skip_flag = False
        try:
            vc.play(source, after=after_playback)
            await self.send_or_update_panel()
        except Exception as exc:
            print(f"[AUDIO] vc.play failed: {exc}")
            self._consecutive_failures += 1
            self._last_error_msg = f"Voice play failed: {exc}"
            await self.send_or_update_panel()

    async def _on_track_end(
        self,
        elapsed: float = 0.0,
        had_error: bool = False,
        allow_auto_skip: bool = True,
    ) -> None:
        if self._skip_flag or self._stopped_manually:
            return

        if had_error or elapsed < 3.0:
            self._consecutive_failures += 1
            print(f"[AUDIO] Stream ended early ({elapsed:.2f}s), error={had_error}, fails={self._consecutive_failures}")
            if not allow_auto_skip or self._consecutive_failures >= 2:
                self._last_error_msg = (
                    f"`{self.current['title'] if self.current else 'Track'}` ஸ்ட்ரீமை பிளே செய்ய முடியவில்லை "
                    f"({elapsed:.1f}s). GitHub Actions log-ல் `[AUDIO]` வரியைப் பார்க்கவும்."
                )
                self.current = None
                await self.send_or_update_panel()
                return
        else:
            self._consecutive_failures = 0

        if self.repeat and self.current:
            await self.play_song(self.current, add_current_to_history=False, allow_auto_skip_on_fail=False)
            return

        await self.play_next()

    async def play_next(self) -> None:
        if self._stopped_manually:
            return

        if self._consecutive_failures >= 2:
            print("[AUDIO] Skipping blocked because consecutive stream failures >= 2.")
            return

        if self.queue:
            if self.shuffle:
                idx = random.randrange(len(self.queue))
                next_song = self.queue.pop(idx)
            else:
                next_song = self.queue.pop(0)
            await self.play_song(next_song, add_current_to_history=True)
            return

        base_song = self.current or (self.history[-1] if self.history else None)
        if base_song:
            related = await saavn.get_related_songs_by_language(
                song=base_song,
                language=self.language,
                limit=8,
            )
            seen_ids = {base_song.get("id")} | {h.get("id") for h in self.history[-6:]}
            fresh = [r for r in related if r.get("id") not in seen_ids]
            pool = fresh or related
            if pool:
                chosen = random.choice(pool) if self.shuffle else pool[0]
                await self.play_song(chosen, add_current_to_history=True)
                return

        self.current = None
        await self.send_or_update_panel()

    async def play_previous(self) -> None:
        if not self.history:
            return
        self._consecutive_failures = 0
        prev_song = self.history.pop()
        if self.current:
            self.queue.insert(0, self.current)
        await self.play_song(prev_song, add_current_to_history=False)

    async def stop_and_disconnect(self) -> None:
        self._stopped_manually = True
        self._skip_flag = True
        self._consecutive_failures = 0
        self._last_error_msg = ""
        self.queue.clear()
        self.history.clear()
        self.current = None

        vc = self.guild.voice_client
        if isinstance(vc, discord.VoiceClient):
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            if vc.is_connected():
                await vc.disconnect(force=True)

        await self.send_or_update_panel()


players: Dict[int, GuildPlayer] = {}


def get_player(guild: discord.Guild, channel: discord.abc.Messageable) -> GuildPlayer:
    player = players.get(guild.id)
    if not player:
        player = GuildPlayer(guild, channel)
        players[guild.id] = player
    else:
        player.text_channel = channel
    return player


class SearchSongModal(ui.Modal, title="🔍 Search Song"):
    query_input = ui.TextInput(
        label="Song Name",
        placeholder="பாட்டுப் பேரை டைப் பண்ணி Submit பண்ணுங்க...",
        required=True,
        max_length=120,
    )

    def __init__(self, player: GuildPlayer):
        super().__init__()
        self.player = player

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        query = self.query_input.value.strip()
        results = await saavn.search_by_name(query=query, limit=10)
        if not results:
            await interaction.followup.send(
                f"❌ `{query}` என்ற பெயரில் பாடல்கள் எதுவும் கிடைக்கவில்லை.",
                ephemeral=True,
            )
            return

        select_view = SearchResultsView(self.player, results)
        await interaction.followup.send(
            f"🎧 Search Results for **{query}** — கீழே உள்ள மெனுவுல பாட்டைத் தேர்ந்தெடுங்க:",
            view=select_view,
            ephemeral=True,
        )


class SearchResultsSelect(ui.Select):
    def __init__(self, player: GuildPlayer, songs: List[Dict[str, Any]]):
        self.player = player
        self.songs_map = {s["id"]: s for s in songs}
        options = [
            discord.SelectOption(
                label=s["title"][:100],
                description=f"{s['artist']} • {s['language']}"[:100],
                value=s["id"][:100],
            )
            for s in songs[:25]
        ]
        super().__init__(placeholder="பிளே பண்ண வேண்டிய பாட்டைக் கிளிக் பண்ணுங்க...", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen_id = self.values[0]
        song = self.songs_map.get(chosen_id)
        if not song:
            await interaction.response.send_message("⚠️ பாட்டை எடுக்க முடியவில்லை.", ephemeral=True)
            return

        vc = interaction.guild.voice_client if interaction.guild else None
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
                await interaction.user.voice.channel.connect()
            else:
                await interaction.response.send_message("⚠️ முதல்ல ஒரு Voice Channel-ல ஜாயின் பண்ணுங்க!", ephemeral=True)
                return

        self.player._consecutive_failures = 0
        await interaction.response.send_message(f"▶️ Playing **{song['title']}**...", ephemeral=True)
        await self.player.play_song(song, add_current_to_history=True)


class SearchResultsView(ui.View):
    def __init__(self, player: GuildPlayer, songs: List[Dict[str, Any]]):
        super().__init__(timeout=180)
        self.add_item(SearchResultsSelect(player, songs))


class PlayerControlView(ui.View):
    def __init__(self, player: GuildPlayer):
        super().__init__(timeout=None)
        self.player = player

    @ui.button(label="🔍 Search", style=discord.ButtonStyle.primary, row=0)
    async def search_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_modal(SearchSongModal(self.player))

    @ui.button(label="⏮️ Prev", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        await self.player.play_previous()

    @ui.button(label="⏯️ Pause/Resume", style=discord.ButtonStyle.secondary, row=0)
    async def pause_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, discord.VoiceClient):
            if vc.is_playing():
                vc.pause()
                await interaction.response.send_message("⏸️ Paused.", ephemeral=True)
            elif vc.is_paused():
                vc.resume()
                await interaction.response.send_message("▶️ Resumed.", ephemeral=True)
            else:
                await interaction.response.send_message("ℹ️ இப்போ எதுவும் பிளே ஆகவில்லை.", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ Voice Channel-ல் பாட் இல்லை.", ephemeral=True)

    @ui.button(label="⏭️ Next", style=discord.ButtonStyle.secondary, row=0)
    async def next_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.player._consecutive_failures = 0
        await interaction.response.defer()
        await self.player.play_next()

    @ui.button(label="⏹️ Stop", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.player.stop_and_disconnect()
        await interaction.followup.send("⏹️ Stopped playback and disconnected from voice channel.", ephemeral=True)

    @ui.button(label="🔀 Shuffle", style=discord.ButtonStyle.secondary, row=1)
    async def shuffle_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.player.shuffle = not self.player.shuffle
        await self.player.send_or_update_panel()
        await interaction.response.send_message(
            f"🔀 Shuffle **{'ON' if self.player.shuffle else 'OFF'}**", ephemeral=True
        )

    @ui.button(label="🔁 Repeat", style=discord.ButtonStyle.secondary, row=1)
    async def repeat_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.player.repeat = not self.player.repeat
        await self.player.send_or_update_panel()
        await interaction.response.send_message(
            f"🔁 Repeat **{'ON' if self.player.repeat else 'OFF'}**", ephemeral=True
        )

    @ui.button(label="❤️ Like", style=discord.ButtonStyle.danger, row=1)
    async def like_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.player.current:
            await interaction.response.send_message("⚠️ இப்போ எந்தப் பாட்டும் பிளே ஆகவில்லை.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, version_num, filename = await storage.save_liked_song(
            guild=interaction.guild,
            user=interaction.user,
            song=self.player.current,
        )
        if ok:
            await interaction.followup.send(
                f"❤️ **{self.player.current['title']}** சேமிக்கப்பட்டது! (`{filename}` — #{version_num})",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(f"⚠️ {filename}", ephemeral=True)


@bot.event
async def on_ready() -> None:
    try:
        synced = await bot.tree.sync()
        print(f"✅ Synced {len(synced)} slash commands as {bot.user}")
    except Exception as exc:
        print(f"⚠️ Slash sync warning: {exc}")


@bot.tree.command(name="play", description="Set auto-next language, join your voice channel, and open search")
@app_commands.describe(language="Language for auto-played related next songs (e.g., Tamil, Hindi, English)")
async def play_cmd(interaction: discord.Interaction, language: str = "Tamil") -> None:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("⚠️ இந்தக் கமெண்ட் சர்வரில் மட்டுமே வேலை செய்யும்.", ephemeral=True)
        return

    voice_state = interaction.user.voice
    if not voice_state or not voice_state.channel:
        await interaction.response.send_message(
            "⚠️ முதல்ல ஒரு Voice Channel-ல ஜாயின் பண்ணிட்டு `/play` கொடுங்க!",
            ephemeral=True,
        )
        return

    await interaction.response.defer()
    target_vc = voice_state.channel
    vc = interaction.guild.voice_client

    if isinstance(vc, discord.VoiceClient):
        if vc.channel != target_vc:
            await vc.move_to(target_vc)
    else:
        await target_vc.connect()

    player = get_player(interaction.guild, interaction.channel)
    player.language = language.strip().title() or "Tamil"
    player._stopped_manually = False
    player._consecutive_failures = 0
    player._last_error_msg = ""

    search_embed = discord.Embed(
        title=f"🎧 Search & Control Panel (Auto-Next: {player.language})",
        description=(
            f"🔊 Joined **{target_vc.mention}**!\n"
            f"**🔍 Search** அழுத்தி எந்தப் பாட்டுப் பேரையும் தேடுங்க; அடுத்த பாட்டு தானாக வரும்போது **{player.language}** மொழியில் வரும்."
        ),
        color=0xDC2626,
    )
    view = PlayerControlView(player)
    msg = await interaction.followup.send(embed=search_embed, view=view, wait=True)
    player.panel_message = msg


@bot.tree.command(name="playlist", description="Play a saved playlist")
@app_commands.describe(playlist="Choose playlist type")
@app_commands.choices(
    playlist=[
        app_commands.Choice(name="liked", value="liked"),
    ]
)
async def playlist_cmd(interaction: discord.Interaction, playlist: app_commands.Choice[str]) -> None:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("⚠️ இந்தக் கமெண்ட் சர்வரில் மட்டுமே வேலை செய்யும்.", ephemeral=True)
        return

    voice_state = interaction.user.voice
    if not voice_state or not voice_state.channel:
        await interaction.response.send_message(
            "⚠️ முதல்ல ஒரு Voice Channel-ல ஜாயின் பண்ணிட்டு `/playlist` கொடுங்க!",
            ephemeral=True,
        )
        return

    await interaction.response.defer()

    if playlist.value == "liked":
        version_num, songs = await storage.load_latest_user_playlist(interaction.guild, interaction.user)
        if not songs:
            await interaction.followup.send(
                f"📭 **{interaction.user.display_name}** பெயரில் `{MUSIC_LOGS_CHANNEL_NAME}` சேனலில் Liked playlist எதுவும் இல்லை.",
                ephemeral=True,
            )
            return

        target_vc = voice_state.channel
        vc = interaction.guild.voice_client
        if isinstance(vc, discord.VoiceClient):
            if vc.channel != target_vc:
                await vc.move_to(target_vc)
        else:
            await target_vc.connect()

        player = get_player(interaction.guild, interaction.channel)
        player._stopped_manually = False
        player._consecutive_failures = 0
        player._last_error_msg = ""
        first_song = songs[0]
        player.queue = songs[1:].copy()
        await interaction.followup.send(
            f"❤️ Loaded **{len(songs)}** liked songs (`{sanitize_filename(interaction.user.name)}-{version_num}.json`)!"
        )
        await player.play_song(first_song, add_current_to_history=True)


if TOKEN:
    bot.run(TOKEN)
else:
    print("❌ Bot token missing. Set MUSIC_DISCORD_TOKEN or DISCORD environment variable.")
