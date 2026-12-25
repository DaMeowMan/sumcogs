import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import time
from copy import copy
from importlib import metadata
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import discord
import lavalink
import yt_dlp
from yt_dlp.utils import match_filter_func
from redbot.cogs.audio.core import Audio
from redbot.core import Config, commands, app_commands
from redbot.core.bot import Red
from redbot.core.commands import Cog
from redbot.core.data_manager import cog_data_path

log = logging.getLogger("red.ytplay")

# The slash command group: /play youtube ... and /play file ...
# The audioslash cog also has a /play, so unload it first (or change this to "ytplay" to keep both).
COMMAND_NAME = "play"

# Volume (in percent) for songs started with the play commands. 1 to MAX_VOLUME, DEFAULT_VOLUME if left out.
DEFAULT_VOLUME = 10
MAX_VOLUME = 10

# Downloads go to <Audio localtracks folder>/yt-dlp/<uploader>/<title>.<ext>
SUBFOLDER = "yt-dlp"

# QuickJS binary used by yt-dlp to solve YouTube's JavaScript challenges.
# /data is a Docker volume, so it survives container updates.
QUICKJS_PATH = "/data/bin/qjs"

# Optional: ffmpeg and ffprobe. With them, every download gets normal tags (title, artist, ...) plus the
# hidden YouTube id tag. If they're missing, songs still download and are still remembered in the index.
FFMPEG_DIR = "/data/bin"
HIDDEN_TAG = "YOUTUBE_ID"

# SOCKS5 proxy, no login. The bot owner switches it on and off with the ytproxy command.
PROXY_HOST = "192.168.0.213"
PROXY_PORT = 1080
PROXY_URL = f"socks5://{PROXY_HOST}:{PROXY_PORT}"

# Best quality audio-only stream. The fallbacks only match plain audio files (direct links to
# mp3, m4a, ...), so a video can never be downloaded by accident.
AUDIO_FORMAT = (
    "bestaudio/best[ext=mp3]/best[ext=m4a]/best[ext=opus]/best[ext=ogg]/best[ext=flac]/best[ext=wav]/best[ext=aac]"
)

SEARCH_RESULTS = 5  # how many YouTube results a search shows
LOCAL_RESULTS = 5  # how many results from the music folder a search shows
PICK_TIMEOUT = 60  # seconds to choose from the results
SCAN_CACHE_SECONDS = 30  # how long a scan of the music folder is reused
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".webm", ".flac", ".wav", ".aac", ".mka"}

MAX_MINUTES = 60  # refuse anything longer than this (and live streams)
MAX_MB = 200  # refuse files bigger than this
MIN_FREE_MB = 500  # refuse to download when the disk has less free space than this
MAX_PARALLEL = 2  # downloads running at once, the rest wait their turn
UPDATE_EVERY = 2.5  # seconds between edits of the progress message

URL_RE = re.compile(r"^https?://", re.IGNORECASE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


# ------------------------------------------------------------------- helpers


def fmt_bytes(count: Optional[float]) -> str:
    if not count:
        return "?"
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "?"


def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def progress_bar(percent: Optional[float], width: int = 14) -> str:
    filled = 0 if percent is None else max(0, min(width, round(width * percent / 100)))
    return "▰" * filled + "▱" * (width - filled)


def clean_error(error: BaseException) -> str:
    """A short, readable version of a yt-dlp error (no colours, no tracebacks, one line)."""
    text = ANSI_RE.sub("", str(error)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    first = text.splitlines()[0] if text else "Unknown error"
    return first[:300]


def parse_input(text: str) -> Optional[Tuple[str, str]]:
    """("url", link) for web links, ("search", words) for anything else, None if it isn't allowed."""
    text = text.strip()
    if not text:
        return None
    if URL_RE.match(text):
        return "url", text
    if "://" in text:
        return None  # file://, ftp:// and friends are not allowed
    return "search", text


def youtube_id(url: str) -> Optional[str]:
    """The 11 character video id from any YouTube link (watch, youtu.be, shorts, embed, music.), no network needed."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    candidate = ""
    if host == "youtu.be":
        candidate = parsed.path.lstrip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com") or host.endswith((".youtube.com", ".youtube-nocookie.com")):
        query = parse_qs(parsed.query)
        if query.get("v"):
            candidate = query["v"][0]
        else:
            match = re.match(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", parsed.path)
            candidate = match.group(1) if match else ""
    return candidate if YT_ID_RE.match(candidate) else None


def pick_results(info: Optional[dict], limit: int) -> List[dict]:
    """Turn a flat yt-dlp search into a short list, dropping live streams and anything too long."""
    results = []
    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue
        duration = entry.get("duration")
        if entry.get("live_status") in ("is_live", "is_upcoming") or entry.get("is_live"):
            continue
        if duration and duration > MAX_MINUTES * 60:
            continue
        url = entry.get("url") or (f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None)
        if not url or not URL_RE.match(url):
            continue
        results.append(
            {
                "kind": "youtube",
                "id": entry.get("id") if YT_ID_RE.match(entry.get("id") or "") else youtube_id(url),
                "title": entry.get("title") or "Untitled",
                "channel": entry.get("channel") or entry.get("uploader") or "Unknown",
                "duration": duration,
                "url": url,
            }
        )
        if len(results) >= limit:
            break
    return results


def host_is_public(host: str) -> bool:
    """Don't let people point the bot at addresses inside the home network."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


# ---------------------------------------------------------------- the library


class Library:
    """Remembers which YouTube video is which file in the music folder.

    The id is also embedded in the files themselves (the hidden YOUTUBE_ID tag), so this index can always be
    rebuilt from the files with the ytreindex command.
    """

    def __init__(self, path: Path):
        self.path = path
        self.items: Dict[str, dict] = {}
        self._loaded = False
        self._load()

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            self.items = json.loads(self.path.read_text(encoding="utf-8")).get("items", {})
        except FileNotFoundError:
            self.items = {}
        except (OSError, ValueError):
            log.warning("Could not read the library index %s, starting empty", self.path, exc_info=True)
            self.items = {}

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps({"version": 1, "items": self.items}, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, self.path)
        except OSError:
            log.warning("Could not save the library index", exc_info=True)

    def get(self, video_id: Optional[str], root: Path) -> Optional[dict]:
        """The entry for this video if its file is still there (and forget it if the file is gone)."""
        if not video_id:
            return None
        self._load()
        entry = self.items.get(video_id)
        if entry is None:
            return None
        if not (root / entry["path"]).is_file():
            del self.items[video_id]
            self._save()
            return None
        return entry

    def add(self, video_id: str, entry: dict):
        self._load()
        self.items[video_id] = entry
        self._save()

    def merge(self, found: Dict[str, dict], root: Path) -> int:
        """Add entries found by scanning the files, and keep the existing ones whose file still exists."""
        self._load()
        kept = {vid: entry for vid, entry in self.items.items() if (root / entry["path"]).is_file()}
        kept.update(found)
        self.items = kept
        self._save()
        return len(kept)

    def by_path(self) -> Dict[str, Tuple[str, dict]]:
        self._load()
        return {entry["path"]: (vid, entry) for vid, entry in self.items.items()}


def scan_library(root: Path) -> List[dict]:
    """List every audio file under the music folder (runs in a worker thread)."""
    files = []
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if os.path.splitext(name)[1].lower() not in AUDIO_EXTS:
                continue
            full = Path(folder) / name
            try:
                mtime = full.stat().st_mtime
            except OSError:
                continue
            relative = full.relative_to(root).as_posix()
            files.append(
                {"path": relative, "title": full.stem, "channel": Path(relative).parent.name or "Local", "mtime": mtime}
            )
    return files


def local_item(file: dict, by_path: Dict[str, Tuple[str, dict]]) -> dict:
    """A file from the music folder as a result, using the remembered title and channel when there are some."""
    known = by_path.get(file["path"])
    entry = known[1] if known else {}
    return {
        "kind": "local",
        "id": known[0] if known else None,
        "title": entry.get("title") or file["title"],
        "channel": entry.get("channel") or file["channel"],
        "duration": entry.get("duration"),
        "path": file["path"],
        "mtime": file["mtime"],
    }


def search_local(files: List[dict], words: str, by_path: Dict[str, Tuple[str, dict]], limit: int) -> List[dict]:
    """Files whose folder, name or remembered title/channel contain every search word, newest first."""
    wanted = words.lower().split()
    if not wanted:
        return []
    matches = []
    for file in files:
        item = local_item(file, by_path)
        if all(word in f"{file['path']} {item['title']} {item['channel']}".lower() for word in wanted):
            matches.append(item)
    matches.sort(key=lambda item: item["mtime"], reverse=True)
    return matches[:limit]


def file_key(path: str) -> str:
    """A short stable id for a file path. Discord limits a choice's value to 100 characters, paths can be longer."""
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:20]


def find_file(files: List[dict], query: str, by_path: Dict[str, Tuple[str, dict]]) -> Optional[dict]:
    """The file picked from the dropdown (by its key), or the best match if the person typed words instead."""
    for file in files:
        if file_key(file["path"]) == query:
            return local_item(file, by_path)
    found = search_local(files, query, by_path, 1)
    return found[0] if found else None


def merge_results(local: List[dict], youtube: List[dict], lookup) -> List[dict]:
    """Local songs first. A YouTube result that is already in the library becomes a local result."""
    merged = list(local)
    seen = {item["path"] for item in local}
    remaining = []
    for result in youtube:
        entry = lookup(result.get("id"))
        if entry is None:
            remaining.append(result)
        elif entry["path"] not in seen:
            seen.add(entry["path"])
            merged.append(
                {
                    "kind": "local",
                    "id": result.get("id"),
                    "title": entry.get("title") or result["title"],
                    "channel": entry.get("channel") or result["channel"],
                    "duration": entry.get("duration") or result.get("duration"),
                    "path": entry["path"],
                }
            )
    return merged + remaining


# ---------------------------------------------------------------- the tags


def find_tool(name: str) -> Optional[str]:
    """ffmpeg / ffprobe from FFMPEG_DIR, or from the PATH."""
    candidate = Path(FFMPEG_DIR) / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which(name)


async def _run(args: List[str], timeout: float) -> Tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        raise
    return process.returncode or 0, out


async def embed_tags(path: Path, tags: Dict[str, str]) -> Path:
    """Write normal tags plus the hidden id tag without re-encoding. Returns the final path.

    Whether WebM keeps custom tags depends on the ffmpeg version, so a .webm (Opus) download is remuxed to an
    .opus file (Ogg), which stores them as plain Vorbis comments everywhere. If anything goes wrong the untagged
    file is kept, so a download never fails because of tagging.
    """
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return path
    suffix = path.suffix.lower()
    if suffix == ".webm":
        candidates = [".opus", ".ogg"]
    elif suffix in (".m4a", ".mp3", ".opus", ".ogg", ".flac"):
        candidates = [suffix]
    else:
        return path
    for ext in candidates:
        temp = path.with_name(f"{path.stem}.tagging{ext}")
        final = path.with_suffix(ext)
        command = [ffmpeg, "-y", "-v", "error", "-i", str(path), "-vn", "-map", "0:a:0", "-map_metadata", "-1", "-c", "copy"]
        if ext == ".m4a":
            command += ["-movflags", "use_metadata_tags"]
        if ext == ".mp3":
            command += ["-id3v2_version", "3"]
        for key, value in tags.items():
            if value:
                command += ["-metadata", f"{key}={value}"]
        command.append(str(temp))
        try:
            code, _ = await _run(command, 120)
            if code == 0 and temp.is_file() and temp.stat().st_size > 0:
                os.replace(temp, final)
                if final != path:
                    path.unlink(missing_ok=True)
                return final
        except (OSError, asyncio.TimeoutError):
            log.warning("Tagging %s failed", path.name, exc_info=True)
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    log.warning("Could not tag %s, keeping it as it is", path.name)
    return path


async def read_tags(ffprobe: str, path: Path) -> Dict[str, str]:
    """All tags of a file with upper-case keys, plus _DURATION (seconds) if known."""
    code, out = await _run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_entries", "format=duration:format_tags:stream_tags", str(path)],
        20,
    )
    if code != 0:
        return {}
    try:
        data = json.loads(out or b"{}")
    except ValueError:
        return {}
    tags: Dict[str, str] = {}
    sources = [(data.get("format") or {}).get("tags") or {}] + [(s.get("tags") or {}) for s in data.get("streams") or []]
    for source in sources:
        for key, value in source.items():
            tags.setdefault(str(key).upper(), str(value))
    duration = (data.get("format") or {}).get("duration")
    if duration:
        tags["_DURATION"] = str(duration)
    return tags


def file_tags(info: dict) -> Dict[str, str]:
    """Normal tags for a download, plus the hidden id tag for YouTube."""
    date = str(info.get("upload_date") or "")
    tags = {
        "title": info.get("title") or "",
        "artist": info.get("uploader") or info.get("channel") or "",
        "date": f"{date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 else "",
        "comment": info.get("webpage_url") or "",
    }
    if info.get("extractor_key") == "Youtube" and info.get("id"):
        tags[HIDDEN_TAG] = info["id"]
    return tags


# ---------------------------------------------------------------- the messages


class Progress:
    """Written to by yt-dlp's download thread, read by the message updater."""

    def __init__(self, position: Tuple[int, int] = (1, 1), proxy: bool = False):
        self.stage = "waiting"
        self.title: Optional[str] = None
        self.downloaded = 0
        self.total: Optional[float] = None
        self.speed: Optional[float] = None
        self.eta: Optional[float] = None
        self.position = position
        self.proxy = proxy

    def hook(self, d: dict):
        info = d.get("info_dict") or {}
        if info.get("title"):
            self.title = info["title"]
        status = d.get("status")
        if status == "downloading":
            self.stage = "downloading"
            self.downloaded = d.get("downloaded_bytes") or 0
            self.total = d.get("total_bytes") or d.get("total_bytes_estimate")
            self.speed = d.get("speed")
            self.eta = d.get("eta")
        elif status == "finished":
            self.stage = "finishing"
            self.total = d.get("total_bytes") or d.get("downloaded_bytes") or self.total
            self.downloaded = self.total or self.downloaded

    def percent(self) -> Optional[float]:
        if self.total:
            return min(100.0, self.downloaded * 100 / self.total)
        return None

    def embed(self) -> discord.Embed:
        number, total = self.position
        suffix = f" ({number}/{total})" if total > 1 else ""
        title = f"**{self.title}**" if self.title else "your song"
        if self.stage == "waiting":
            embed = discord.Embed(title="⏳ Waiting for a free download slot" + suffix, description=title, color=0x95A5A6)
        elif self.stage == "looking":
            embed = discord.Embed(title="🔎 Looking it up…" + suffix, description=title, color=0x3498DB)
        elif self.stage == "finishing":
            embed = discord.Embed(title="⚙️ Finishing up…" + suffix, description=title, color=0xF1C40F)
        elif self.stage == "tagging":
            embed = discord.Embed(title="🏷️ Adding tags…" + suffix, description=title, color=0xF1C40F)
        else:
            percent = self.percent()
            shown = f"{percent:.1f}%" if percent is not None else "…"
            lines = [title, f"{progress_bar(percent)}  {shown}"]
            lines.append(
                f"{fmt_bytes(self.downloaded)} / {fmt_bytes(self.total)}  •  {fmt_bytes(self.speed)}/s  •  ETA {fmt_time(self.eta)}"
            )
            embed = discord.Embed(title="⬇️ Downloading" + suffix, description="\n".join(lines), color=0x2ECC71)
        if self.proxy:
            embed.set_footer(text="via proxy")
        return embed


def _safe(text: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))


def _item_line(index: int, item: dict) -> str:
    length = fmt_time(item["duration"]) if item.get("duration") else "?"
    return f"**{index}.** {_safe(item['title'])}\n　{_safe(item['channel'])} • {length}"


def results_embed(items: List[dict], youtube_failed: bool = False) -> discord.Embed:
    sections = []
    for kind, header in (("local", "📁 **On the server** (no download needed)"), ("youtube", "▶️ **YouTube**")):
        # The numbers are the item's place in the list, so they match the labels in the menu
        lines = [_item_line(index, item) for index, item in enumerate(items, 1) if item["kind"] == kind]
        if lines:
            sections.append(header + "\n" + "\n".join(lines))
    embed = discord.Embed(title="🔎 Pick what to play", description="\n\n".join(sections), color=0x3498DB)
    footer = f"Choose one or more below. This menu closes in {PICK_TIMEOUT} seconds."
    if youtube_failed:
        footer = "YouTube search didn't work, so these are only from the server. " + footer
    embed.set_footer(text=footer)
    return embed


class ResultPicker(discord.ui.View):
    """A menu under the search results. Only the person who searched can use it."""

    def __init__(self, user_id: int, items: List[dict]):
        super().__init__(timeout=PICK_TIMEOUT)
        self.user_id = user_id
        self.chosen: Optional[List[int]] = None
        options = []
        for index, item in enumerate(items):
            length = fmt_time(item["duration"]) if item.get("duration") else "?"
            icon = "📁" if item["kind"] == "local" else "▶️"
            options.append(
                discord.SelectOption(
                    label=f"{index + 1}. {item['title']}"[:100],
                    description=f"{item['channel']} • {length}"[:100],
                    value=str(index),
                    emoji=icon,
                )
            )
        select = discord.ui.Select(placeholder="Pick one or more songs…", min_values=1, max_values=len(options), options=options)
        select.callback = self._picked
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return False
        return True

    async def _picked(self, interaction: discord.Interaction):
        self.chosen = sorted(int(value) for value in interaction.data["values"])  # noqa
        await interaction.response.defer()  # the original message keeps being edited from the command
        self.stop()


def order_for_display(items: List[dict]) -> List[dict]:
    """Local songs first, then YouTube, so the numbers in the embed match the menu."""
    return [i for i in items if i["kind"] == "local"] + [i for i in items if i["kind"] != "local"]


# ------------------------------------------------------------------------ cog


class YtPlay(Cog):
    """Downloads audio with yt-dlp, saves it in Audio's local tracks and plays it."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=458120793, force_registration=True)
        self.config.register_global(use_proxy=False)
        self.data_path = cog_data_path(cog_instance=self)
        self.library = Library(self.data_path.joinpath("index.json"))
        self._slots = asyncio.Semaphore(MAX_PARALLEL)
        self._busy_users: set = set()
        self._scan_cache: Optional[Tuple[float, List[dict]]] = None

    async def red_delete_data_for_user(self, *args, **kwargs):
        """Nothing to delete"""
        pass

    # ------------------------------------------------------------ audio plumbing

    async def _get_context(self, inter: discord.Interaction, audio: Audio) -> commands.Context:
        ctx: commands.Context = await self.bot.get_context(inter)  # noqa
        if ctx.command is not None:
            command = copy(ctx.command)  # a copy, so our own command isn't re-parented to the Audio cog
            command.cog = audio
            ctx.command = command
        return ctx

    async def _can_run(self, ctx: commands.Context, command_name: str) -> bool:
        """Respect the Audio cog's own rules (DJ role, channel restrictions, ...) for its play command."""
        prefix = await self.bot.get_prefix(ctx.message)
        prefix = prefix[0] if isinstance(prefix, list) else prefix
        fake_message = copy(ctx.message)
        fake_message.content = prefix + command_name
        command = self.bot.get_command(command_name)
        fake_context: commands.Context = await self.bot.get_context(fake_message)  # noqa
        try:
            allowed = await command.can_run(fake_context, check_all_parents=True, change_permission_state=False)
        except commands.CommandError:
            allowed = False
        if not allowed:
            await ctx.send("You do not have permission to do this.", ephemeral=True)
        return allowed

    # ------------------------------------------------------------------ yt-dlp

    def _base_options(self, use_proxy: bool) -> dict:
        options = {
            # Only the live stats are shown, never yt-dlp's own output
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": 20,
            "retries": 3,
            "cachedir": str(self.data_path.joinpath("cache")),
            # QuickJS solves YouTube's JavaScript challenges (the solver scripts come with yt-dlp-ejs)
            "js_runtimes": {"quickjs": {"path": QUICKJS_PATH}},
        }
        if use_proxy:
            options["proxy"] = PROXY_URL
        return options

    def _search(self, words: str, use_proxy: bool) -> List[dict]:
        """Runs in a worker thread: a quick YouTube search that doesn't download anything."""
        options = self._base_options(use_proxy)
        options.update({"extract_flat": True, "skip_download": True})
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"ytsearch{SEARCH_RESULTS * 2}:{words}", download=False)
        return pick_results(info, SEARCH_RESULTS)

    def _download(self, query: str, base: Path, progress: Progress, use_proxy: bool) -> dict:
        """Runs in a worker thread. Returns what was downloaded, or raises."""
        progress.stage = "looking"
        options = self._base_options(use_proxy)
        options.update(
            {
                "format": AUDIO_FORMAT,
                "paths": {"home": str(base)},
                "outtmpl": "%(uploader,channel|Unknown).50B/%(title).150B.%(ext)s",
                "windowsfilenames": True,
                "noplaylist": True,
                "playlist_items": "1",
                "match_filter": match_filter_func(f"!is_live & duration <=? {MAX_MINUTES * 60}"),
                "max_filesize": MAX_MB * 1024 * 1024,
                "progress_hooks": [progress.hook],
                "fragment_retries": 3,
            }
        )
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(query, download=True)
            if info and info.get("entries"):
                entries = [entry for entry in info["entries"] if entry]
                info = entries[0] if entries else None
            if not info:
                raise ValueError(f"That was skipped: live streams and anything over {MAX_MINUTES} minutes aren't allowed.")
            downloads = info.get("requested_downloads") or []
            path = (downloads[0].get("filepath") if downloads else None) or ydl.prepare_filename(info)
        return {
            "path": Path(path),
            "title": info.get("title") or Path(path).stem,
            "duration": info.get("duration"),
            "id": info.get("id"),
            "extractor_key": info.get("extractor_key"),
            "uploader": info.get("uploader") or info.get("channel"),
            "upload_date": info.get("upload_date"),
            "webpage_url": info.get("webpage_url"),
        }

    async def _run_download(self, query: str, base: Path, progress: Progress, use_proxy: bool) -> dict:
        async with self._slots:
            return await asyncio.to_thread(self._download, query, base, progress, use_proxy)

    async def _edit(self, inter: discord.Interaction, embed: discord.Embed, view: Optional[discord.ui.View] = None):
        try:
            await inter.edit_original_response(embed=embed, view=view)
        except discord.HTTPException:
            pass  # e.g. the interaction expired, the song still plays

    # ------------------------------------------------------------- searching

    async def _scan(self, root: Path) -> List[dict]:
        if self._scan_cache and time.monotonic() - self._scan_cache[0] < SCAN_CACHE_SECONDS:
            return self._scan_cache[1]
        files = await asyncio.to_thread(scan_library, root)
        self._scan_cache = (time.monotonic(), files)
        return files

    async def _choose(
        self, inter: discord.Interaction, words: str, localtracks: Path, use_proxy: bool
    ) -> Optional[List[dict]]:
        """Search the music folder and YouTube together and let the person pick. None if nothing was picked."""
        files_task = asyncio.create_task(self._scan(localtracks))
        youtube_task = asyncio.create_task(asyncio.to_thread(self._search, words, use_proxy))
        files = await files_task
        local = search_local(files, words, self.library.by_path(), LOCAL_RESULTS)
        youtube_failed = False
        try:
            youtube = await youtube_task
        except Exception as error:
            log.warning("YouTube search failed for %r: %s", words, clean_error(error))
            youtube, youtube_failed = [], True
            youtube_error = clean_error(error)

        items = order_for_display(merge_results(local, youtube, lambda vid: self.library.get(vid, localtracks)))
        if not items:
            if youtube_failed:
                await self._edit(inter, discord.Embed(title="❌ The search failed", description=youtube_error, color=0xE74C3C))
            else:
                await self._edit(inter, discord.Embed(title="😿 No results", description="Try different words.", color=0xE74C3C))
            return None

        picker = ResultPicker(inter.user.id, items)
        await self._edit(inter, results_embed(items, youtube_failed), picker)
        await picker.wait()
        if picker.chosen is None:
            await self._edit(
                inter, discord.Embed(title="⌛ Search timed out", description="Run the command again to pick something.", color=0x95A5A6)
            )
            return None
        return [items[index] for index in picker.chosen]

    # ----------------------------------------------------------------- one song

    async def _apply_volume(self, guild: discord.Guild, volume: int):
        """Set the player volume (percent). Quietly does nothing if the bot isn't connected yet."""
        try:
            await lavalink.get_player(guild.id).set_volume(volume)
        except Exception:
            log.debug("Could not set the volume to %s yet", volume, exc_info=True)

    async def _queue_path(
        self, ctx: commands.Context, audio: Audio, relative: str, title: str, volume: int
    ) -> Tuple[bool, str]:
        # Audio's own play command handles joining, the queue, DJ rules and its messages
        await self._apply_volume(ctx.guild, volume)  # already connected: start quiet
        try:
            await audio.command_play(ctx, query=relative)
        except Exception:
            log.warning("Audio's play command failed for %s", relative, exc_info=True)
            await ctx.send(f"I couldn't queue that. Try `play {relative}`.", ephemeral=True)
            return False, f"{title}: couldn't be queued"
        await self._apply_volume(ctx.guild, volume)  # just connected: Audio loaded its own saved volume
        return True, title

    async def _queue_local(
        self,
        inter: discord.Interaction,
        ctx: commands.Context,
        audio: Audio,
        relative: str,
        title: str,
        localtracks: Path,
        volume: int,
    ) -> Tuple[bool, str]:
        if not (localtracks / relative).is_file():
            await self._edit(inter, discord.Embed(title="❌ That file is gone", description=_safe(title), color=0xE74C3C))
            return False, f"{title}: the file is gone"
        await self._edit(
            inter,
            discord.Embed(
                title="📁 Already on the server",
                description=f"**{_safe(title)}**\nPlaying it from the library, no download needed.",
                color=0x2ECC71,
            ),
        )
        return await self._queue_path(ctx, audio, relative, title, volume)

    async def _handle(
        self,
        inter: discord.Interaction,
        ctx: commands.Context,
        audio: Audio,
        target: dict,
        base: Path,
        localtracks: Path,
        use_proxy: bool,
        position: Tuple[int, int],
        volume: int,
    ) -> Tuple[bool, str]:
        """Play one chosen song: from the library if it's there, otherwise download it first."""
        if target["kind"] == "local":
            return await self._queue_local(inter, ctx, audio, target["path"], target["title"], localtracks, volume)
        entry = self.library.get(target.get("id"), localtracks)
        if entry:
            title = entry.get("title") or target.get("title") or "your song"
            return await self._queue_local(inter, ctx, audio, entry["path"], title, localtracks, volume)
        return await self._fetch_and_queue(inter, ctx, audio, target["url"], base, localtracks, use_proxy, position, volume)

    async def _fetch_and_queue(
        self,
        inter: discord.Interaction,
        ctx: commands.Context,
        audio: Audio,
        query: str,
        base: Path,
        localtracks: Path,
        use_proxy: bool,
        position: Tuple[int, int],
        volume: int,
    ) -> Tuple[bool, str]:
        """Download one song with live stats, tag it, remember it, then queue it."""
        progress = Progress(position, use_proxy)
        await self._edit(inter, progress.embed())
        started = time.monotonic()
        task = asyncio.create_task(self._run_download(query, base, progress, use_proxy))
        last = None
        while not task.done():
            await asyncio.sleep(UPDATE_EVERY)
            embed = progress.embed()
            if embed.to_dict() != last:
                last = embed.to_dict()
                await self._edit(inter, embed)
        try:
            result = task.result()
        except Exception as error:
            reason = clean_error(error)
            log.warning("Download failed for %r: %s", query, reason)
            await self._edit(inter, discord.Embed(title="❌ Couldn't download that", description=reason, color=0xE74C3C))
            return False, f"{progress.title or query}: {reason}"

        path: Path = result["path"]
        if find_tool("ffmpeg"):
            progress.stage = "tagging"
            await self._edit(inter, progress.embed())
            path = await embed_tags(path, file_tags(result))
        try:
            size = path.stat().st_size
            relative = path.relative_to(localtracks).as_posix()
        except (OSError, ValueError):
            log.warning("Downloaded file is missing or outside the music folder: %s", path)
            await self._edit(inter, discord.Embed(title="❌ The file went missing after downloading", color=0xE74C3C))
            return False, f"{result['title']}: the file went missing"

        if result.get("extractor_key") == "Youtube" and result.get("id"):
            self.library.add(
                result["id"],
                {
                    "path": relative,
                    "title": result["title"],
                    "channel": result.get("uploader") or "Unknown",
                    "duration": result.get("duration"),
                    "added": int(time.time()),
                },
            )
        self._scan_cache = None  # the folder changed

        await self._edit(
            inter,
            discord.Embed(
                title="✅ Downloaded",
                description=f"**{_safe(result['title'])}**\n{fmt_bytes(size)} in {fmt_time(time.monotonic() - started)}",
                color=0x2ECC71,
            ),
        )
        return await self._queue_path(ctx, audio, relative, result["title"], volume)

    # ------------------------------------------------------------------ commands

    play = app_commands.Group(
        name=COMMAND_NAME, description="Play a song from the server's music folder or from YouTube", guild_only=True
    )

    async def _begin(self, inter: discord.Interaction, need_download: bool):
        """The checks every play command shares. Returns (audio, ctx, music folder), or None after replying."""
        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        if audio is None:
            await inter.response.send_message("The Audio cog isn't loaded.", ephemeral=True)
            return None
        ctx = await self._get_context(inter, audio)
        if not await self._can_run(ctx, "play"):
            return None
        voice = getattr(inter.user, "voice", None)
        if not (voice and voice.channel):
            await inter.response.send_message("Join a voice channel first.", ephemeral=True)
            return None
        localtracks = audio.local_folder_current_path
        if not localtracks:
            await inter.response.send_message("The Audio cog isn't ready yet, try again in a moment.", ephemeral=True)
            return None
        if need_download and not Path(QUICKJS_PATH).exists():
            await inter.response.send_message(
                f"QuickJS isn't installed at `{QUICKJS_PATH}`. The bot owner can run `ytcheck` for details.", ephemeral=True
            )
            return None
        if inter.user.id in self._busy_users:
            await inter.response.send_message("Wait for your current request to finish first.", ephemeral=True)
            return None
        return audio, ctx, Path(localtracks)

    @play.command(name="youtube", description="Play from YouTube: type words to search, or paste a link")
    @app_commands.describe(
        search="Search words or a link (it picks the right one itself)",
        volume=f"Volume from 1 to {MAX_VOLUME} percent (default {DEFAULT_VOLUME})",
    )
    async def play_youtube(
        self,
        inter: discord.Interaction,
        search: app_commands.Range[str, 1, 300],
        volume: Optional[app_commands.Range[int, 1, MAX_VOLUME]] = None,
    ):
        begun = await self._begin(inter, need_download=True)
        if begun is None:
            return
        audio, ctx, localtracks = begun
        volume = volume or DEFAULT_VOLUME

        parsed = parse_input(search)
        if parsed is None:
            return await inter.response.send_message("Only web links (http or https) or search words, please.", ephemeral=True)
        kind, value = parsed
        if kind == "url":
            host = urlparse(value).hostname or ""
            if not await asyncio.to_thread(host_is_public, host):
                return await inter.response.send_message("I can't reach that address.", ephemeral=True)

        base = localtracks / SUBFOLDER
        try:
            base.mkdir(parents=True, exist_ok=True)
            free_mb = shutil.disk_usage(base).free / 1024 / 1024
        except OSError:
            log.warning("Could not prepare %s", base, exc_info=True)
            return await inter.response.send_message("I can't write to the music folder.", ephemeral=True)

        use_proxy = await self.config.use_proxy()
        self._busy_users.add(inter.user.id)
        try:
            if kind == "url":
                video_id = youtube_id(value)
                already = self.library.get(video_id, localtracks)
                if already is None and free_mb < MIN_FREE_MB:
                    return await inter.response.send_message(
                        f"The disk is almost full ({free_mb:.0f} MB free), so I won't download.", ephemeral=True
                    )
                targets = [{"kind": "youtube", "id": video_id, "url": value, "title": None}]
                await inter.response.send_message(embed=Progress(proxy=use_proxy).embed())
            else:
                await inter.response.send_message(
                    embed=discord.Embed(title="🔎 Searching…", description=_safe(value), color=0x3498DB)
                )
                targets = await self._choose(inter, value, localtracks, use_proxy)
                if targets is None:
                    return

            outcomes = []
            for number, target in enumerate(targets, 1):
                if target["kind"] != "local" and free_mb < MIN_FREE_MB and not self.library.get(target.get("id"), localtracks):
                    outcomes.append((False, f"{target.get('title') or 'a song'}: the disk is almost full"))
                    continue
                outcomes.append(
                    await self._handle(inter, ctx, audio, target, base, localtracks, use_proxy, (number, len(targets)), volume)
                )
            if len(targets) > 1:
                good = sum(1 for ok, _ in outcomes if ok)
                lines = [("✅ " if ok else "❌ ") + _safe(text) for ok, text in outcomes]
                await self._edit(
                    inter,
                    discord.Embed(
                        title=f"Queued {good} of {len(targets)} songs",
                        description="\n".join(lines)[:4000],
                        color=0x2ECC71 if good else 0xE74C3C,
                    ),
                )
        finally:
            self._busy_users.discard(inter.user.id)

    @play.command(name="file", description="Play a song that's already in the server's music folder")
    @app_commands.describe(
        track="Start typing to search the music folder, then pick one",
        volume=f"Volume from 1 to {MAX_VOLUME} percent (default {DEFAULT_VOLUME})",
    )
    async def play_file(
        self,
        inter: discord.Interaction,
        track: app_commands.Range[str, 1, 200],
        volume: Optional[app_commands.Range[int, 1, MAX_VOLUME]] = None,
    ):
        begun = await self._begin(inter, need_download=False)
        if begun is None:
            return
        audio, ctx, localtracks = begun
        files = await self._scan(localtracks)
        item = find_file(files, track.strip(), self.library.by_path())
        if item is None:
            return await inter.response.send_message(
                "I couldn't find that file. Pick one from the list that appears while you type.", ephemeral=True
            )
        await inter.response.send_message(
            embed=discord.Embed(title="📁 Found it", description=f"**{_safe(item['title'])}**", color=0x3498DB)
        )
        self._busy_users.add(inter.user.id)
        try:
            await self._queue_local(inter, ctx, audio, item["path"], item["title"], localtracks, volume or DEFAULT_VOLUME)
        finally:
            self._busy_users.discard(inter.user.id)

    @play_file.autocomplete("track")
    async def track_autocomplete(self, inter: discord.Interaction, current: str):
        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        root = getattr(audio, "local_folder_current_path", None) if audio else None
        if not root:
            return []
        files = await self._scan(Path(root))
        by_path = self.library.by_path()
        words = current.lower().split()
        items = []
        for file in files:
            item = local_item(file, by_path)
            if all(word in f"{file['path']} {item['title']} {item['channel']}".lower() for word in words):
                items.append(item)
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return [
            app_commands.Choice(name=f"{item['channel']} • {item['title']}"[:100], value=file_key(item["path"]))
            for item in items[:25]
        ]

    # -------------------------------------------------------------- owner tools

    @commands.command()
    @commands.is_owner()
    async def ytproxy(self, ctx: commands.Context, mode: Optional[Literal["on", "off", "status"]] = None):
        """Owner only: switch yt-dlp between a direct connection and the SOCKS5 proxy.

        With no argument it swaps to the other one. `ytproxy status` shows which is in use.
        """
        current = await self.config.use_proxy()
        if mode == "status":
            return await ctx.send(f"yt-dlp is using the **{'proxy' if current else 'direct connection'}**. Proxy: `{PROXY_URL}`")
        new = (not current) if mode is None else mode == "on"
        await self.config.use_proxy.set(new)
        if not new:
            return await ctx.send("yt-dlp now uses a **direct connection**.")
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(PROXY_HOST, PROXY_PORT), 4)
            writer.close()
            note = "The proxy answered."
        except (OSError, asyncio.TimeoutError):
            note = f"⚠️ I couldn't reach `{PROXY_HOST}:{PROXY_PORT}` from the bot, so downloads will fail until it's up."
        await ctx.send(f"yt-dlp now uses the **proxy** (`{PROXY_URL}`). {note}")

    @commands.command()
    @commands.is_owner()
    async def ytreindex(self, ctx: commands.Context):
        """Owner only: rebuild the library index by reading the hidden YouTube id tag from every file."""
        ffprobe = find_tool("ffprobe")
        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        if not ffprobe:
            return await ctx.send("I need `ffprobe` for this. Run `ytcheck` for how to add it.")
        if audio is None or not audio.local_folder_current_path:
            return await ctx.send("The Audio cog isn't ready.")
        root = Path(audio.local_folder_current_path)
        async with ctx.typing():
            files = await asyncio.to_thread(scan_library, root)
            semaphore = asyncio.Semaphore(4)
            found: Dict[str, dict] = {}
            untagged = 0

            async def check(file: dict):
                nonlocal untagged
                async with semaphore:
                    try:
                        tags = await read_tags(ffprobe, root / file["path"])
                    except (OSError, asyncio.TimeoutError):
                        tags = {}
                video_id = tags.get(HIDDEN_TAG)
                if video_id and YT_ID_RE.match(video_id):
                    duration = tags.get("_DURATION")
                    found[video_id] = {
                        "path": file["path"],
                        "title": tags.get("TITLE") or file["title"],
                        "channel": tags.get("ARTIST") or file["channel"],
                        "duration": float(duration) if duration else None,
                        "added": int(file["mtime"]),
                    }
                else:
                    untagged += 1

            await asyncio.gather(*(check(file) for file in files))
            total = self.library.merge(found, root)
        self._scan_cache = None
        await ctx.send(
            f"Scanned **{len(files)}** files. Found the YouTube id tag in **{len(found)}** of them "
            f"({untagged} without one). The library now knows **{total}** songs."
        )

    @commands.command()
    @commands.is_owner()
    async def ytcheck(self, ctx: commands.Context):
        """Owner only: check that yt-dlp, its tools and the music folder are ready."""

        def version(pkg: str) -> str:
            try:
                return metadata.version(pkg)
            except metadata.PackageNotFoundError:
                return "NOT INSTALLED (run: pip install -U \"yt-dlp[default]\")"

        lines = [f"yt-dlp: {version('yt-dlp')}", f"yt-dlp-ejs (YouTube challenge solver): {version('yt-dlp-ejs')}"]

        qjs = Path(QUICKJS_PATH)
        if not qjs.exists():
            lines.append(f"QuickJS: NOT FOUND at {QUICKJS_PATH}")
        else:
            try:
                process = await asyncio.create_subprocess_exec(
                    str(qjs), "--help", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
                )
                out, _ = await asyncio.wait_for(process.communicate(), 10)
                first = out.decode(errors="replace").splitlines()[0] if out else "no output"
                lines.append(f"QuickJS: {first} ({QUICKJS_PATH})")
            except Exception as error:
                lines.append(f"QuickJS: found but it won't run ({error!r})")

        ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
        if ffmpeg and ffprobe:
            lines.append(f"ffmpeg/ffprobe: found ({ffmpeg}), tags will be embedded")
        else:
            lines.append("ffmpeg/ffprobe: NOT FOUND, songs still work but tags are NOT embedded")

        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        if audio is None:
            lines.append("Audio cog: NOT LOADED")
        elif not audio.local_folder_current_path:
            lines.append("Audio local folder: not ready yet")
        else:
            base = Path(audio.local_folder_current_path) / SUBFOLDER
            try:
                base.mkdir(parents=True, exist_ok=True)
                free = shutil.disk_usage(base).free / 1024 / 1024 / 1024
                files = sum(1 for p in base.rglob("*") if p.is_file())
                lines.append(f"Music folder: {base} ({files} files, {free:.1f} GiB free)")
            except OSError as error:
                lines.append(f"Music folder: {base} is NOT writable ({error})")
        self.library._load()
        lines.append(f"Library index: {len(self.library.items)} YouTube songs remembered")
        lines.append(f"Connection: {'proxy ' + PROXY_URL if await self.config.use_proxy() else 'direct'}")
        lines.append(f"Format: {AUDIO_FORMAT.split('/')[0]} (audio only)")
        lines.append(f"Slash commands: /{COMMAND_NAME} youtube, /{COMMAND_NAME} file (volume {DEFAULT_VOLUME}%, max {MAX_VOLUME}%)")
        await ctx.send("```\n" + "\n".join(lines) + "\n```")
