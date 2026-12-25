import asyncio
import hashlib
import io
import logging
import logging.handlers
import os
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import discord
import edge_tts
import lavalink
from discord.ext import tasks
from redbot.cogs.audio.core import Audio
from redbot.core import Config, commands, app_commands
from redbot.core.bot import Red
from redbot.core.commands import Cog
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import box, pagify

log = logging.getLogger("red.edgespeech")

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

# Loggers that get turned up to DEBUG while verbose logging is on (or while running [p]ttsdebug)
DEBUG_LOGGERS = [
    "red.edgespeech",
    "red.Audio",
    "red.Lavalink",
    "lavalink",
    "discord.voice_state",
    "discord.voice_client",
]

# Voice used when the person doesn't pick one. Any name from `edge-tts --list-voices` works.
DEFAULT_VOICE = "en-US-AriaNeural"

# Where generated speech is cached. Lavalink has to be able to read this path, so inside the
# container it must exist and be writable. If it isn't, the cog falls back to its own data folder.
CACHE_DIR = Path("/tmp/edgespeech_cache")
CACHE_TTL = 15 * 60  # seconds a cached file is kept after it was last used
CACHE_MAX_FILES = 300  # the oldest files are removed beyond this many

MAX_PENDING = 5  # speech requests allowed to wait per server before new ones are refused
SYNTH_ATTEMPTS = 3  # tries per request (the last one uses the default voice if the chosen one keeps failing)
SYNTH_TIMEOUT = 30  # seconds before one attempt is given up on
VERBOSE_MINUTES = 15  # how long [p]ttslog on stays on by default


def player_state(player) -> str:
    """One-line snapshot of a Lavalink player for the logs."""
    out = {}
    for name in ("channel", "is_playing", "paused", "position", "volume", "current"):
        try:
            out[name] = str(getattr(player, name, "?"))[:120]
        except Exception as error:  # noqa
            out[name] = f"<error {error}>"
    try:
        out["queue_len"] = len(player.queue)
    except Exception:  # noqa
        pass
    return str(out)


class EdgeSpeech(Cog):
    """Plays text to speech in voice chat using Edge voices. Briefly interrupts music."""

    def __init__(self, bot: Red, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bot = bot
        self.config = Config.get_conf(self, identifier=519283746, force_registration=True)
        # "all" = every Edge voice, "english" = only en-US voices. Applies to everyone.
        self.config.register_global(voice_mode="all")
        # Volume used only while speech plays. None = same as the normal bot volume.
        self.config.register_guild(tts_volume=None)
        self.data_path = cog_data_path(cog_instance=self)
        self.cache_dir: Path = self.data_path.joinpath("tts")
        self._voices: List[dict] = []
        self._file_handler: Optional[logging.Handler] = None
        self._preload_task: Optional[asyncio.Task] = None
        self._locks: Dict[int, asyncio.Lock] = {}
        self._pending: Dict[int, int] = {}
        self._inflight: Dict[str, asyncio.Task] = {}
        self._synth_sem = asyncio.Semaphore(2)
        self._verbose = False
        self._saved_levels: Dict[str, int] = {}
        self._verbose_task: Optional[asyncio.Task] = None

    async def cog_load(self):
        # Quiet by default: only fatal errors are logged until [p]ttslog on (or [p]ttsdebug) is used
        log.setLevel(logging.CRITICAL)
        self.data_path.mkdir(parents=True, exist_ok=True)
        self._file_handler = logging.handlers.RotatingFileHandler(
            self.data_path.joinpath("edgespeech.log"), maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        self._file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
        log.addHandler(self._file_handler)

        await asyncio.to_thread(self._setup_cache)
        self.clear_old_tts.start()
        # Load the voice list in the background so loading the cog never waits on the network
        self._preload_task = asyncio.create_task(self._load_voices())

    async def cog_unload(self):
        self.clear_old_tts.stop()
        if self._preload_task:
            self._preload_task.cancel()
        if self._verbose_task:
            self._verbose_task.cancel()
        for task in list(self._inflight.values()):
            task.cancel()
        self._set_verbose(False)
        if self._file_handler:
            log.removeHandler(self._file_handler)
            self._file_handler.close()
            self._file_handler = None

    async def red_delete_data_for_user(self, *args, **kwargs):
        """Nothing to delete"""
        pass

    # ------------------------------------------------------------------ logging

    def _set_verbose(self, on: bool):
        """Verbose mode logs everything about TTS, Audio and voice connections to edgespeech.log."""
        if on == self._verbose:
            return
        if on:
            for name in DEBUG_LOGGERS:
                target = logging.getLogger(name)
                self._saved_levels[name] = target.level
                target.setLevel(logging.DEBUG)
                if target is not log and self._file_handler:
                    target.addHandler(self._file_handler)
        else:
            for name, level in self._saved_levels.items():
                target = logging.getLogger(name)
                target.setLevel(level)
                if target is not log and self._file_handler:
                    target.removeHandler(self._file_handler)
            self._saved_levels.clear()
        self._verbose = on

    async def _verbose_timer(self, minutes: int):
        try:
            await asyncio.sleep(minutes * 60)
            log.info("Verbose logging timed out")
            self._set_verbose(False)
        except asyncio.CancelledError:
            pass

    # -------------------------------------------------------------------- cache

    def _setup_cache(self):
        """Pick the first cache folder that can actually be written to."""
        for candidate in (CACHE_DIR, self.data_path.joinpath("tts")):
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate.joinpath(".write_test")
                probe.write_bytes(b"ok")
                probe.unlink()
            except OSError:
                log.warning("Cache folder %s is not usable", candidate, exc_info=True)
                continue
            if candidate != CACHE_DIR:
                log.warning("Using the fallback cache folder %s", candidate)
            self.cache_dir = candidate
            return

    def _prune_cache(self, everything: bool = False) -> int:
        """Delete expired cache files, and the oldest ones beyond the size cap."""
        removed = 0
        now = time.time()
        for folder in {self.cache_dir, self.data_path.joinpath("tts")}:
            if not folder.exists():
                continue
            files = []
            for file in folder.glob("*.mp3"):
                try:
                    files.append((file.stat().st_mtime, file))
                except OSError:
                    pass
            files.sort(key=lambda item: item[0])
            keep = []
            for mtime, file in files:
                if everything or now - mtime > CACHE_TTL:
                    try:
                        file.unlink()
                        removed += 1
                    except OSError:
                        pass
                else:
                    keep.append(file)
            for file in keep[: max(0, len(keep) - CACHE_MAX_FILES)]:
                try:
                    file.unlink()
                    removed += 1
                except OSError:
                    pass
            for part in folder.glob("*.part"):  # leftovers from interrupted downloads
                try:
                    if now - part.stat().st_mtime > 300:
                        part.unlink()
                except OSError:
                    pass
        return removed

    @tasks.loop(minutes=5)
    async def clear_old_tts(self):
        try:
            removed = await asyncio.to_thread(self._prune_cache)
            if removed:
                log.info("Removed %d expired cache files", removed)
        except Exception:
            log.warning("Trying to clear old TTS audio files", exc_info=True)

    def _cache_path(self, voice: str, text: str) -> Path:
        key = hashlib.sha256(f"{voice}\n{text}".encode("utf-8")).hexdigest()[:40]
        return self.cache_dir.joinpath(f"{key}.mp3")

    async def _synthesize(self, text: str, voice: str) -> Tuple[Path, str]:
        """Generate the audio, retrying when Edge drops the connection. Returns (file, voice used)."""
        attempts = [voice] * (SYNTH_ATTEMPTS - 1) + [DEFAULT_VOICE]
        last_error: Optional[BaseException] = None
        async with self._synth_sem:
            for number, used in enumerate(attempts, 1):
                path = self._cache_path(used, text)
                part = path.with_suffix(".part")
                try:
                    started = time.monotonic()
                    await asyncio.wait_for(edge_tts.Communicate(text, used).save(str(part)), SYNTH_TIMEOUT)
                    if not part.exists() or part.stat().st_size == 0:
                        raise RuntimeError("Edge returned no audio")
                    os.replace(part, path)
                    try:
                        os.chmod(path, 0o644)
                    except OSError:
                        pass
                    log.info(
                        "Generated %s (%d bytes) with %s in %.1fs (attempt %d)",
                        path,
                        path.stat().st_size,
                        used,
                        time.monotonic() - started,
                        number,
                    )
                    return path, used
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    last_error = error
                    log.warning("Synthesis attempt %d/%d with %s failed: %r", number, len(attempts), used, error)
                    try:
                        part.unlink()
                    except OSError:
                        pass
                    if number < len(attempts):
                        await asyncio.sleep(1.5 * number)
        raise last_error  # type: ignore

    async def _get_audio(self, text: str, voice: str) -> Tuple[Path, str]:
        """Cached audio if we have it, otherwise generate it (one generation is shared by identical requests)."""
        path = self._cache_path(voice, text)
        try:
            if path.stat().st_size > 0:
                os.utime(path, None)  # reading it again keeps it in the cache a bit longer
                log.info("Cache hit: %s", path.name)
                return path, voice
        except OSError:
            pass
        task = self._inflight.get(path.name)
        if task is None:
            task = asyncio.create_task(self._synthesize(text, voice))
            self._inflight[path.name] = task
            task.add_done_callback(lambda _t, key=path.name: self._inflight.pop(key, None))
        return await asyncio.shield(task)

    # ------------------------------------------------------------------- voices

    async def _load_voices(self) -> List[dict]:
        if not self._voices:
            try:
                self._voices = await edge_tts.list_voices()
                log.info("Loaded %d Edge voices", len(self._voices))
            except Exception:
                log.warning("Could not fetch the Edge TTS voice list", exc_info=True)
        return self._voices

    async def _available_voices(self) -> List[dict]:
        """Voices allowed right now, depending on the mode the owner picked."""
        voices = await self._load_voices()
        if await self.config.voice_mode() == "english":
            voices = [v for v in voices if v["Locale"].lower() == "en-us"]
        return voices

    @staticmethod
    def _haystack(voice: dict) -> str:
        return f"{voice['ShortName']} {voice.get('FriendlyName', '')} {voice['Locale']} {voice['Gender']}".lower()

    @staticmethod
    def _sort_key(voice: dict):
        return (0 if voice["Locale"].startswith("en-US") else 1, voice["Locale"], voice["ShortName"])

    async def _split_voice(self, text: str):
        """If the first word is a known voice name, return (voice, rest of the text)."""
        first, _, rest = text.strip().partition(" ")
        names = {v["ShortName"].lower(): v["ShortName"] for v in await self._available_voices()}
        if rest.strip() and first.lower() in names:
            return names[first.lower()], rest.strip()
        return None, text

    # ------------------------------------------------------------ the commands

    @app_commands.command(name="tts")
    @app_commands.guild_only
    @app_commands.describe(text="What to say", voice="Voice to use (leave empty for the default).")
    async def speak_slash(self, inter: discord.Interaction, text: str, voice: Optional[str] = None):
        """Speak in voice chat. Overrides music."""
        ctx: commands.Context = await self.bot.get_context(inter)  # noqa
        await ctx.defer()
        await self._speak(ctx, text, voice)

    @speak_slash.autocomplete("voice")
    async def voice_autocomplete(self, interaction: discord.Interaction, current: str):
        # Discord only ever shows 25 choices, so this works as a search: type words like
        # "japanese", "female", "en-GB" or part of a name to narrow the list down.
        words = current.lower().split()
        matches = [v for v in await self._available_voices() if all(w in self._haystack(v) for w in words)]
        matches.sort(key=self._sort_key)
        return [
            app_commands.Choice(name=f"{v['ShortName']} ({v['Gender']}, {v['Locale']})"[:100], value=v["ShortName"])
            for v in matches[:25]
        ]

    @commands.command(name="tts")
    @commands.guild_only()
    async def tts_prefix(self, ctx: commands.Context, *, text: str):
        """Speak in voice chat. Overrides music.

        To pick a voice, put its name first: `[p]tts en-GB-RyanNeural hello there`
        Find voice names with `[p]ttsvoices`.
        """
        voice, text = await self._split_voice(text)
        await self._speak(ctx, text, voice)

    @commands.command()
    @commands.is_owner()
    async def ttsmode(self, ctx: commands.Context, mode: Optional[Literal["all", "english"]] = None):
        """Switch which voices everyone can use: `all` or `english` (US English voices only).

        With no argument it swaps to the other mode.
        """
        if mode is None:
            mode = "english" if await self.config.voice_mode() == "all" else "all"
        await self.config.voice_mode.set(mode)
        count = len(await self._available_voices())
        await ctx.send(f"Voice mode is now **{mode}** ({count} voices) for everyone.")

    async def _can_set_volume(self, user: discord.abc.User) -> bool:
        if await self.bot.is_owner(user):
            return True
        return bool(getattr(user, "guild_permissions", None) and user.guild_permissions.manage_guild)

    async def _volume_reply(self, guild: discord.Guild, level: Optional[int]) -> str:
        """Show or change the speech volume. Level 0 means 'same as the normal bot volume'."""
        if level is None:
            current = await self.config.guild(guild).tts_volume()
            if current:
                return f"🔊 Speech plays at **{current}%**. The music volume isn't affected."
            return "🔊 Speech uses the **normal bot volume**. Set a separate one with `ttsvolume 1-150`."
        await self.config.guild(guild).tts_volume.set(level or None)
        if not level:
            return "🔊 Speech now uses the **normal bot volume** again."
        return f"🔊 Speech now plays at **{level}%**. The music volume stays exactly as it was."

    @app_commands.command(name="ttsvolume")
    @app_commands.guild_only
    @app_commands.describe(level="Speech volume 1-150. 0 = same as the normal bot volume. Leave empty to see it.")
    async def ttsvolume_slash(self, inter: discord.Interaction, level: Optional[app_commands.Range[int, 0, 150]] = None):
        """Set the volume used for text to speech only. The music volume isn't changed."""
        assert inter.guild
        if level is not None and not await self._can_set_volume(inter.user):
            return await inter.response.send_message("You need the Manage Server permission to change this.", ephemeral=True)
        await inter.response.send_message(await self._volume_reply(inter.guild, level), ephemeral=level is None)

    @commands.command(name="ttsvolume")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ttsvolume_prefix(self, ctx: commands.Context, level: Optional[int] = None):
        """Set the volume used for text to speech only (1-150, 0 = same as the normal bot volume).

        The music volume (`volume`) is never changed by this.
        """
        if level is not None and not 0 <= level <= 150:
            return await ctx.send("Pick a number from 0 to 150.")
        await ctx.send(await self._volume_reply(ctx.guild, level))

    @commands.command()
    @commands.guild_only()
    async def ttsvoices(self, ctx: commands.Context, *, search: Optional[str] = None):
        """List the available voices.

        Use `[p]ttsvoices` to see the language codes, or search, for example:
        `[p]ttsvoices en-GB` or `[p]ttsvoices female french`
        """
        voices = await self._available_voices()
        if not voices:
            return await ctx.send("I couldn't load the voice list. Turn on `[p]ttslog on` and try again.")

        mode = await self.config.voice_mode()
        if not search:
            locales = sorted({v["Locale"] for v in voices})
            await ctx.send(f"Voice mode: **{mode}** ({len(voices)} voices). Language codes:")
            for page in pagify(", ".join(locales), delims=[", "], page_length=1800):
                await ctx.send(box(page))
            return await ctx.send("Search with a code, e.g. `ttsvoices en-GB`, then use a name like `tts en-GB-RyanNeural hello`.")

        words = search.lower().split()
        matches = sorted((v for v in voices if all(w in self._haystack(v) for w in words)), key=self._sort_key)
        if not matches:
            return await ctx.send("No voices matched that search.")

        lines = [f"{v['ShortName']} ({v['Gender']}, {v['Locale']})" for v in matches]
        if len(lines) <= 40:
            for page in pagify("\n".join(lines), page_length=1800):
                await ctx.send(box(page))
        else:
            data = io.BytesIO("\n".join(lines).encode("utf-8"))
            await ctx.send(f"{len(lines)} voices matched, here is the full list:", file=discord.File(data, filename="edge-voices.txt"))

    @commands.command()
    @commands.guild_only()
    @commands.is_owner()
    async def ttslog(self, ctx: commands.Context, mode: Optional[Literal["on", "off", "file"]] = None, minutes: int = VERBOSE_MINUTES):
        """Verbose logging for the TTS cog. While it's off, only fatal errors are logged.

        `[p]ttslog on [minutes]` turns it on (it switches itself off after 15 minutes by default)
        `[p]ttslog off` turns it off
        `[p]ttslog file` sends the current log file
        `[p]ttslog` shows whether it's on
        """
        if mode == "on":
            minutes = max(1, min(minutes, 240))
            self._set_verbose(True)
            if self._verbose_task:
                self._verbose_task.cancel()
            self._verbose_task = asyncio.create_task(self._verbose_timer(minutes))
            log.info("===== verbose logging on for %d minutes =====", minutes)
            await self._dump_env(ctx)
            return await ctx.send(f"Verbose logging is **on** for {minutes} minutes. Use `[p]ttslog file` to get the log.")
        if mode == "off":
            log.info("===== verbose logging off =====")
            if self._verbose_task:
                self._verbose_task.cancel()
                self._verbose_task = None
            self._set_verbose(False)
            return await ctx.send("Verbose logging is **off**. Only fatal errors are logged now.")
        if mode == "file":
            path = self.data_path.joinpath("edgespeech.log")
            if not path.exists() or path.stat().st_size == 0:
                return await ctx.send("The log is empty (only fatal errors are logged unless verbose logging is on).")
            try:
                return await ctx.send(file=discord.File(str(path), filename="edgespeech.log"))
            except discord.HTTPException:
                return await ctx.send(f"Couldn't attach it. It's at `{path}` inside the container.")
        state = "**on**" if self._verbose else "**off** (only fatal errors are logged)"
        await ctx.send(f"Verbose logging is {state}.")

    @commands.command()
    @commands.is_owner()
    async def ttscache(self, ctx: commands.Context, action: Optional[Literal["check", "clear"]] = None):
        """Show the speech cache. `check` re-tests the cache folder, `clear` deletes the cached files."""
        if action == "check":
            await asyncio.to_thread(self._setup_cache)
        elif action == "clear":
            removed = await asyncio.to_thread(self._prune_cache, True)
            await ctx.send(f"Deleted {removed} cached files.")

        files = list(self.cache_dir.glob("*.mp3"))
        size = 0
        for file in files:
            try:
                size += file.stat().st_size
            except OSError:
                pass
        note = ""
        if self.cache_dir != CACHE_DIR:
            note = f"\n⚠️ `{CACHE_DIR}` isn't usable from inside the container, so this is the fallback folder."
        await ctx.send(
            f"Cache folder: `{self.cache_dir}`\n"
            f"{len(files)} files, {size / 1_000_000:.1f} MB. Files are kept {CACHE_TTL // 60} minutes after last use "
            f"(at most {CACHE_MAX_FILES}).{note}"
        )

    @commands.command()
    @commands.guild_only()
    @commands.is_owner()
    async def ttsdebug(self, ctx: commands.Context, *, text: str = "This is a test of the Edge text to speech cog."):
        """Owner only: run a full TTS attempt and write a detailed log to a file."""
        path = self.data_path.joinpath("debug.log")
        handler = logging.FileHandler(path, mode="w", encoding="utf-8")
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        handler.setLevel(logging.DEBUG)

        saved_levels = {}
        for name in DEBUG_LOGGERS:
            target = logging.getLogger(name)
            saved_levels[name] = target.level
            target.setLevel(logging.DEBUG)
            target.addHandler(handler)

        async def on_lavalink_event(player, event_type, extra):
            try:
                if player.guild.id == ctx.guild.id:
                    log.info("LAVALINK EVENT %s extra=%s", event_type, extra)
            except Exception:  # noqa
                log.warning("Logging a Lavalink event", exc_info=True)

        try:
            lavalink.register_event_listener(on_lavalink_event)
        except Exception:
            log.warning("Could not register a Lavalink event listener", exc_info=True)

        try:
            log.info("===== ttsdebug start =====")
            await self._dump_env(ctx)
            await self._speak(ctx, text, None, monitor=True)
            log.info("===== ttsdebug end =====")
        except Exception:
            log.critical("ttsdebug crashed", exc_info=True)
        finally:
            try:
                lavalink.unregister_event_listener(on_lavalink_event)
            except Exception:  # noqa
                pass
            for name, level in saved_levels.items():
                target = logging.getLogger(name)
                target.removeHandler(handler)
                target.setLevel(level)
            handler.close()

        try:
            await ctx.send(
                f"Debug log written to `{path}` inside the container. Here is a copy:",
                file=discord.File(str(path), filename="edgespeech-debug.log"),
            )
        except discord.HTTPException:
            await ctx.send(f"Debug log written to `{path}` inside the container (couldn't attach it).")

    # ------------------------------------------------------------- diagnostics

    async def _dump_env(self, ctx: commands.Context):
        def version(pkg: str) -> str:
            try:
                return metadata.version(pkg)
            except metadata.PackageNotFoundError:
                return "NOT INSTALLED"

        log.info("python=%s", sys.version.split()[0])
        for pkg in ("Red-DiscordBot", "discord.py", "Red-Lavalink", "edge-tts", "PyNaCl", "davey", "aiohttp"):
            log.info("package %s=%s", pkg, version(pkg))

        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        log.info("Audio cog loaded=%s", audio is not None)
        if audio:
            try:
                conf = await audio.config.guild(ctx.guild).all()
                wanted = ("dc", "disconnect", "empty", "volume", "dj", "jukebox")
                log.info("Audio settings: %s", {k: v for k, v in conf.items() if any(w in k for w in wanted)})
            except Exception:
                log.warning("Reading Audio settings", exc_info=True)

        try:
            log.info("own app commands=%s", [c.qualified_name for c in self.get_app_commands()])
            log.info("tree commands=%s", [c.qualified_name for c in self.bot.tree.get_commands()])
            log.info("tree disabled=%s", str(getattr(self.bot.tree, "_disabled_global_commands", None))[:500])
        except Exception:
            log.warning("Reading slash command state", exc_info=True)

        log.info(
            "voice mode=%s available=%d total=%d",
            await self.config.voice_mode(),
            len(await self._available_voices()),
            len(self._voices),
        )
        log.info("speech volume=%s", await self.config.guild(ctx.guild).tts_volume())
        log.info("data path=%s exists=%s", self.data_path, self.data_path.exists())
        log.info("cache dir=%s (wanted %s) files=%d", self.cache_dir, CACHE_DIR, len(list(self.cache_dir.glob("*.mp3"))))
        me_voice = ctx.guild.me.voice
        author_voice = getattr(ctx.author, "voice", None)
        log.info("bot voice channel=%s", me_voice.channel.id if me_voice and me_voice.channel else None)
        log.info("author voice channel=%s", author_voice.channel.id if author_voice and author_voice.channel else None)

    # ----------------------------------------------------------------- playback

    async def _speak(self, ctx: commands.Context, text: str, voice: Optional[str], monitor: bool = False):
        try:
            await self._speak_inner(ctx, text, voice, monitor)
        except Exception:
            log.critical("TTS failed", exc_info=True)
            try:
                await ctx.send("Something went wrong while speaking. Try again, and ask the bot owner to check the log.")
            except discord.HTTPException:
                pass

    async def _speak_inner(self, ctx: commands.Context, text: str, voice: Optional[str], monitor: bool):
        assert ctx.guild

        audio: Optional[Audio] = self.bot.get_cog("Audio")  # type: ignore
        if audio is None:
            return await ctx.send("Audio cog is not loaded!")

        voice = voice or DEFAULT_VOICE
        log.info("TTS request: guild=%s user=%s voice=%s chars=%d", ctx.guild.id, ctx.author.id, voice, len(text))
        available = {v["ShortName"] for v in await self._available_voices()}
        if available and voice not in available:
            mode = await self.config.voice_mode()
            log.warning("Voice %s is not available in %s mode", voice, mode)
            return await ctx.send(f"`{voice}` isn't available (voice mode is **{mode}**). Pick one from the autocomplete list.")

        author_voice = getattr(ctx.author, "voice", None)
        if not ctx.guild.me.voice and not (author_voice and author_voice.channel):
            return await ctx.send("Join a voice channel first.")

        guild_id = ctx.guild.id
        if self._pending.get(guild_id, 0) >= MAX_PENDING:
            return await ctx.send("There are already a lot of speech requests waiting. Try again in a moment.")
        self._pending[guild_id] = self._pending.get(guild_id, 0) + 1
        try:
            # Generating (or finding it in the cache) happens before waiting for our turn, so a queue stays quick
            try:
                path, used_voice = await self._get_audio(text, voice)
            except Exception:
                log.critical("Could not generate speech with %s", voice, exc_info=True)
                return await ctx.send("Edge's speech service isn't responding right now. Try again in a moment.")

            # One speech at a time per server, in the order requested, so spam can't cut itself off
            async with self._locks.setdefault(guild_id, asyncio.Lock()):
                await self._play(ctx, audio, path, text, used_voice, monitor)
        finally:
            self._pending[guild_id] -= 1

    async def _play(self, ctx: commands.Context, audio: Audio, path: Path, text: str, voice: str, monitor: bool):
        guild = ctx.guild
        assert guild

        if not guild.me.voice:
            author_voice = getattr(ctx.author, "voice", None)
            if not (author_voice and author_voice.channel):
                return await ctx.send("Join a voice channel first.")
            log.info("Bot is not in voice, invoking Audio summon")
            try:
                failed = await ctx.invoke(audio.command_summon)
            except Exception:
                log.critical("Audio summon failed", exc_info=True)
                return await ctx.send("I couldn't join your voice channel.")
            log.info("Summon returned %r", failed)
            if failed:
                return  # failed to join voicechat
        else:
            log.info("Bot already in voice channel %s", guild.me.voice.channel.id)

        try:
            os.utime(path, None)  # make sure the cache doesn't drop it while it's being played
        except OSError:
            pass

        player = None
        for attempt in range(3):
            try:
                player = lavalink.get_player(guild.id)
                break
            except Exception:
                log.warning("No Lavalink player yet (attempt %d)", attempt + 1, exc_info=True)
                await asyncio.sleep(0.7)
        if player is None:
            raise RuntimeError("The voice connection never became ready")

        log.info("Player before load: %s", player_state(player))
        player.store("channel", ctx.channel.id)
        load_result = None
        loaded = False
        for attempt in range(2):
            load_result = await player.load_tracks(str(path))
            loaded = not load_result.has_error and load_result.load_type == lavalink.enums.LoadType.TRACK_LOADED
            log.info(
                "load_tracks (attempt %d): load_type=%s has_error=%s tracks=%d raw=%s",
                attempt + 1,
                load_result.load_type,
                load_result.has_error,
                len(load_result.tracks),
                str(getattr(load_result, "_raw", None))[:500],
            )
            if loaded:
                break
            await asyncio.sleep(0.5)
        if not loaded or load_result is None:
            log.critical("Failed to load the TTS track: %s", getattr(load_result, "_raw", None))
            return await ctx.send("There was an error playing the voice message. Try again in a moment.")

        # Put the current song back at the front of the queue so it resumes after the speech
        if player and player.current:
            log.info("Re-queueing the interrupted track: %s", player.current)
            player.current.start_timestamp = player.position
            player.queue.insert(0, player.current)

        # Speech has its own volume (ttsvolume). The music volume is put back as soon as the speech ends.
        speech_volume = await self.config.guild(guild).tts_volume()
        music_volume = getattr(player, "volume", None)
        state = {"changed": False}

        async def restore_music_volume():
            if state["changed"] and getattr(player, "volume", None) == speech_volume:
                state["changed"] = False  # (if someone changed the volume meanwhile, theirs is kept)
                try:
                    await player.set_volume(music_volume)
                    log.info("Music volume restored to %s", music_volume)
                except Exception:
                    log.warning("Could not restore the music volume", exc_info=True)
            state["changed"] = False

        if speech_volume and music_volume is not None and speech_volume != music_volume:
            try:
                await player.set_volume(speech_volume)
                state["changed"] = True
                log.info("Speech volume %s (music volume is %s)", speech_volume, music_volume)
            except Exception:
                log.warning("Could not set the speech volume", exc_info=True)

        try:
            tts_track = load_result.tracks[0]
            tts_track.requester = ctx.author  # type: ignore
            player.queue.insert(0, tts_track)
            log.info("Calling player.play(), state: %s", player_state(player))
            await player.play()
            log.info("player.play() returned, state: %s", player_state(player))

            if ctx.interaction:
                await ctx.send("🗣 Playing speech...")
            else:
                await ctx.react_quietly("🗣")

            started = await self._wait_until_done(guild, player, tts_track, monitor, restore_music_volume)
        finally:
            await restore_music_volume()

        shown = text if len(text) <= 1500 else text[:1500] + "…"
        if started:
            log.info("Finished speaking %d characters with %s", len(text), voice)
            message = f"🗣 `{voice}` said:\n>>> {shown}"
        else:
            log.warning("The TTS track never showed up as playing")
            message = f"⚠️ I couldn't confirm that this played (`{voice}`):\n>>> {shown}"
        try:
            await ctx.channel.send(message, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not post the spoken text", exc_info=True)

    async def _wait_until_done(self, guild: discord.Guild, player, track, monitor: bool, on_done=None) -> bool:
        """Wait until the speech has finished playing. Returns False if it never started."""

        def is_ours() -> bool:
            current = player.current
            if current is None:
                return False
            if current is track:
                return True
            ident = getattr(track, "track_identifier", None)
            return ident is not None and getattr(current, "track_identifier", None) == ident

        def snapshot(label: str):
            voice_state = guild.me.voice
            try:
                state = player_state(lavalink.get_player(guild.id))
            except Exception as error:
                state = f"no player ({error!r})"
            log.info(
                "monitor %s bot_in_voice=%s player=%s",
                label,
                voice_state.channel.id if voice_state and voice_state.channel else None,
                state,
            )

        begin = time.monotonic()
        length = (getattr(track, "length", 0) or 0) / 1000
        deadline = begin + length + 20
        grace = begin + 8  # how long to wait for it to start at all
        next_log = begin + 1
        started = False
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            now = time.monotonic()
            if monitor and now >= next_log:
                snapshot(f"t={now - begin:.0f}s")
                next_log += 1
            if is_ours():
                started = True
            elif started:
                break  # the player moved on, so the speech is done
            elif now > grace:
                break

        if on_done:
            await on_done()
        if monitor:
            for second in range(1, 6):
                await asyncio.sleep(1)
                snapshot(f"after+{second}s")
        return started
