import asyncio
import logging
import random
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.commands import Cog
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import box, pagify

log = logging.getLogger("red.dailyholiday")

# These are only the starting values. Change them later with [p]holiday channel / time / timezone.
DEFAULT_CHANNEL_ID = 1566941868304891944
DEFAULT_TIME = "08:00"
DEFAULT_TIMEZONE = "America/New_York"

CATCH_UP_HOURS = 12  # if the bot was down at post time, still post when it's back up within this many hours
MAX_SLEEP = 3600  # the waiter re-checks the real clock at least this often (seconds)
MAX_LISTED = 6  # most holidays listed in one morning message
SEED_VERSION = 1  # raise this when DEFAULT_HOLIDAYS gets new entries, they are added on the next start

PALETTE = [0xD52D00, 0xEF7627, 0xFF9A56, 0xD162A4, 0xB55690, 0xA30262]  # lesbian flag colours
FUN_LINES = [
    "Hope your day is a good one 🐾",
    "Go celebrate however you like 💖",
    "Make it a nice one, everyone 🌸",
    "Enjoy it, cuties ✨",
    "Be kind to each other today 🎀",
]
SOLEMN_LINES = [
    "Taking a moment for this one 🤍",
    "Be gentle with yourselves and each other today 🕯️",
]

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ------------------------------------------------------------------ the dates


def easter(year: int) -> date:
    """Western Easter Sunday (the standard anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th weekday of a month (Monday is 0). n = -1 means the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = (date(year + (month == 12), month % 12 + 1, 1)) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def date_in_year(rule: str, p1: int, p2: int, p3: int, year: int) -> Optional[date]:
    """When a holiday falls in a given year (None if it doesn't, like Leap Day in 2027).

    Rules: fixed (p1 month, p2 day), nth (p1 month, p2 weekday, p3 which one, -1 = last),
    easter (p1 days from Easter), yday (p1 day of the year), once (p1 year, p2 month, p3 day).
    """
    try:
        if rule == "fixed":
            return date(year, p1, p2)
        if rule == "nth":
            return nth_weekday(year, p1, p2, p3)
        if rule == "easter":
            return easter(year) + timedelta(days=p1)
        if rule == "yday":
            return date(year, 1, 1) + timedelta(days=p1 - 1)
        if rule == "once":
            return date(p1, p2, p3) if p1 == year else None
    except ValueError:
        return None
    return None


def falls_on(holiday: dict, day: date) -> bool:
    return date_in_year(holiday["rule"], holiday["p1"], holiday["p2"], holiday["p3"], day.year) == day


def next_run(now: datetime, tz: tzinfo, hour: int, minute: int) -> datetime:
    """The next time it is hour:minute on the clock in that timezone (a real, absolute moment)."""
    local = now.astimezone(tz)
    candidate = datetime.combine(local.date(), dtime(hour, minute), tzinfo=tz)
    if candidate <= local:
        candidate = datetime.combine(local.date() + timedelta(days=1), dtime(hour, minute), tzinfo=tz)
    return candidate


def parse_clock(text: str) -> Optional[Tuple[int, int]]:
    """'8:00', '08:30', '8am', '7:15pm' -> (hour, minute)."""
    text = text.strip().lower().replace(" ", "")
    suffix = ""
    for ending in ("am", "pm"):
        if text.endswith(ending):
            suffix, text = ending, text[: -len(ending)]
    try:
        hour_text, _, minute_text = text.partition(":")
        hour, minute = int(hour_text), int(minute_text or 0)
    except ValueError:
        return None
    if suffix:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if suffix == "pm" else 0)
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def parse_day(text: str) -> Optional[Tuple[Optional[int], int, int]]:
    """'03-14', '3/14' or '2027-03-14' -> (year or None, month, day)."""
    parts = text.strip().replace("/", "-").split("-")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    if len(numbers) == 2:
        year, month, day = None, numbers[0], numbers[1]
    elif len(numbers) == 3:
        year, month, day = numbers
    else:
        return None
    try:
        date(year or 2024, month, day)  # 2024 is a leap year, so 02-29 is allowed
    except ValueError:
        return None
    return year, month, day


# ---------------------------------------------------------------- the built-in list


def F(month, day, name, emoji, tone="fun"):
    return (name, emoji, "fixed", month, day, 0, tone)


def N(month, weekday, which, name, emoji, tone="fun"):
    return (name, emoji, "nth", month, weekday, which, tone)


def E(offset, name, emoji):
    return (name, emoji, "easter", offset, 0, 0, "fun")


def Y(day_of_year, name, emoji):
    return (name, emoji, "yday", day_of_year, 0, 0, "fun")


def O(year, month, day, name, emoji):
    return (name, emoji, "once", year, month, day, "fun")


# (name, emoji, rule, p1, p2, p3, tone). Weekdays: Monday = 0 ... Sunday = 6. tone "solemn" gets a gentler message.
DEFAULT_HOLIDAYS = [
    # January
    F(1, 1, "New Year's Day", "🎆"), F(1, 4, "World Braille Day", "📖"), F(1, 6, "Three Kings Day", "👑"),
    F(1, 6, "National Cuddle Up Day", "🫂"), F(1, 19, "National Popcorn Day", "🍿"), F(1, 21, "National Hugging Day", "🤗"),
    F(1, 24, "International Day of Education", "📚"), F(1, 28, "Data Privacy Day", "🔒"), F(1, 29, "National Puzzle Day", "🧩"),
    N(1, 0, 3, "Martin Luther King Jr. Day", "✊"), N(1, 0, -1, "Bubble Wrap Appreciation Day", "🫧"),
    # February
    F(2, 1, "Black History Month begins", "✊🏿"), F(2, 2, "Groundhog Day", "🦫"), F(2, 9, "National Pizza Day", "🍕"),
    F(2, 11, "International Day of Women and Girls in Science", "🔬"), F(2, 12, "Darwin Day", "🧬"),
    F(2, 13, "Galentine's Day", "💐"), F(2, 13, "World Radio Day", "📻"), F(2, 14, "Valentine's Day", "💘"),
    F(2, 17, "Random Acts of Kindness Day", "💝"), F(2, 20, "World Day of Social Justice", "⚖️"),
    F(2, 21, "International Mother Language Day", "🗣️"), F(2, 27, "Pokémon Day", "⚡"), F(2, 29, "Leap Day", "🐸"),
    N(2, 0, 3, "Presidents' Day", "🏛️"), N(2, 1, 2, "Safer Internet Day", "🛡️"),
    # Easter and friends (they move every year), Lunar New Year (listed for the next few years)
    E(-47, "Shrove Tuesday (Pancake Day)", "🥞"), E(-46, "Ash Wednesday", "✝️"), E(-7, "Palm Sunday", "🌿"),
    E(-2, "Good Friday", "✝️"), E(0, "Easter", "🐣"),
    O(2027, 2, 6, "Lunar New Year", "🧧"), O(2028, 1, 26, "Lunar New Year", "🧧"), O(2029, 2, 13, "Lunar New Year", "🧧"),
    O(2030, 2, 3, "Lunar New Year", "🧧"),
    # March
    F(3, 1, "Zero Discrimination Day", "🤝"), F(3, 1, "Women's History Month begins", "👩"), F(3, 3, "World Wildlife Day", "🦊"),
    F(3, 4, "National Grammar Day", "✏️"), F(3, 6, "National Oreo Day", "🍪"), F(3, 8, "International Women's Day", "💜"),
    F(3, 10, "Mario Day", "🍄"), F(3, 14, "Pi Day", "🥧"), F(3, 17, "St. Patrick's Day", "☘️"),
    F(3, 20, "International Day of Happiness", "😊"), F(3, 21, "World Poetry Day", "📜"), F(3, 22, "World Water Day", "💧"),
    F(3, 23, "National Puppy Day", "🐶"), F(3, 25, "Tolkien Reading Day", "💍"), F(3, 27, "World Theatre Day", "🎭"),
    F(3, 31, "International Transgender Day of Visibility", "🏳️‍⚧️"), F(3, 31, "World Backup Day", "💾"),
    # April
    F(4, 1, "April Fools' Day", "🃏"), F(4, 2, "International Children's Book Day", "📖"), F(4, 2, "World Autism Awareness Day", "💙"),
    F(4, 5, "Star Trek First Contact Day", "🖖"), F(4, 6, "International Asexuality Day", "🖤"), F(4, 7, "World Health Day", "🩺"),
    F(4, 11, "National Pet Day", "🐾"), F(4, 12, "Yuri's Night", "🚀"), F(4, 18, "World Heritage Day", "🏛️"),
    F(4, 22, "Earth Day", "🌍"), F(4, 23, "World Book Day", "📚"), F(4, 26, "Lesbian Visibility Day", "🧡"),
    F(4, 29, "International Dance Day", "💃"), F(4, 30, "International Jazz Day", "🎷"),
    # May
    F(5, 1, "May Day", "🌷"), F(5, 4, "Star Wars Day", "✨"), F(5, 5, "Cinco de Mayo", "🌮"), F(5, 9, "Europe Day", "🇪🇺"),
    F(5, 12, "International Nurses Day", "🩹"), F(5, 15, "International Day of Families", "👨‍👩‍👧"),
    F(5, 17, "International Day Against Homophobia, Biphobia and Transphobia", "🏳️‍🌈"), F(5, 18, "International Museum Day", "🖼️"),
    F(5, 20, "World Bee Day", "🐝"), F(5, 21, "International Tea Day", "🍵"), F(5, 22, "Harvey Milk Day", "🌈"),
    F(5, 25, "Towel Day", "🧣"), F(5, 25, "Geek Pride Day", "🤓"), N(5, 3, 1, "World Password Day", "🔑"),
    N(5, 6, 2, "Mother's Day", "💐"), N(5, 0, -1, "Memorial Day", "🇺🇸", "solemn"),
    # June
    F(6, 1, "Pride Month begins", "🏳️‍🌈"), F(6, 3, "World Bicycle Day", "🚲"), F(6, 5, "World Environment Day", "🌱"),
    F(6, 8, "World Oceans Day", "🌊"), F(6, 9, "Donald Duck Day", "🦆"), F(6, 12, "Loving Day", "💞"), F(6, 14, "Flag Day", "🇺🇸"),
    F(6, 19, "Juneteenth", "✊🏾"), F(6, 21, "International Yoga Day", "🧘"), F(6, 21, "World Music Day", "🎶"),
    F(6, 23, "Sonic the Hedgehog's Birthday", "💨"), F(6, 28, "Stonewall Anniversary", "🏳️‍🌈"), F(6, 28, "Tau Day", "🌀"),
    F(6, 30, "International Asteroid Day", "☄️"), N(6, 4, 1, "National Donut Day", "🍩"), N(6, 6, 3, "Father's Day", "👔"),
    # July
    F(7, 1, "Canada Day", "🇨🇦"), F(7, 4, "Independence Day (US)", "🎇"), F(7, 6, "World Kissing Day", "💋"),
    F(7, 7, "World Chocolate Day", "🍫"), F(7, 10, "National Kitten Day", "🐱"), F(7, 14, "Bastille Day", "🇫🇷"),
    F(7, 14, "International Non-Binary People's Day", "💛"), F(7, 17, "World Emoji Day", "😀"),
    F(7, 18, "Nelson Mandela International Day", "🕊️"), F(7, 20, "Moon Landing Anniversary", "🌕"),
    F(7, 20, "International Chess Day", "♟️"), F(7, 22, "Pi Approximation Day", "🥧"), F(7, 29, "International Tiger Day", "🐯"),
    F(7, 30, "International Day of Friendship", "🤝"), N(7, 4, -1, "System Administrator Appreciation Day", "🖥️"),
    N(7, 6, 3, "National Ice Cream Day", "🍨"),
    # August
    F(8, 1, "National Girlfriend Day", "💕"), F(8, 4, "National Chocolate Chip Cookie Day", "🍪"), F(8, 8, "International Cat Day", "🐈"),
    F(8, 9, "International Day of the World's Indigenous Peoples", "🪶"), F(8, 10, "National S'mores Day", "🔥"),
    F(8, 12, "World Elephant Day", "🐘"), F(8, 13, "International Left-Handers Day", "🖐️"), F(8, 16, "Debian Day", "🌀"),
    F(8, 19, "World Photography Day", "📷"), F(8, 24, "National Waffle Day", "🧇"), F(8, 25, "Linux Anniversary", "🐧"),
    F(8, 26, "International Dog Day", "🐕"),
    # September
    N(9, 0, 1, "Labor Day", "🛠️"), F(9, 8, "International Literacy Day", "📚"), Y(256, "Programmers' Day", "💻"),
    F(9, 15, "Hispanic Heritage Month begins", "🌎"), F(9, 19, "International Talk Like a Pirate Day", "🏴‍☠️"),
    F(9, 21, "International Day of Peace", "☮️"), F(9, 22, "Hobbit Day", "🏡"), F(9, 23, "Bisexual Visibility Day", "💗"),
    F(9, 29, "National Coffee Day", "☕"), F(9, 30, "International Translation Day", "🌐"), N(9, 5, 3, "Software Freedom Day", "🆓"),
    # October
    F(10, 1, "International Coffee Day", "☕"), F(10, 1, "LGBTQ+ History Month begins", "🌈"), F(10, 4, "World Animal Day", "🐾"),
    F(10, 4, "National Taco Day", "🌮"), F(10, 4, "Cinnamon Roll Day", "🍥"), F(10, 8, "International Lesbian Day", "🧡"),
    F(10, 10, "World Mental Health Day", "🧠"), F(10, 11, "National Coming Out Day", "🏳️‍🌈"),
    N(10, 0, 2, "Indigenous Peoples' Day / Columbus Day (US)", "🪶"), N(10, 1, 2, "Ada Lovelace Day", "🧮"),
    N(10, 3, 3, "Spirit Day (wear purple)", "💜"), F(10, 21, "Back to the Future Day", "🛹"), F(10, 23, "Mole Day", "🧪"),
    F(10, 26, "Intersex Awareness Day", "💛"), F(10, 28, "National Chocolate Day", "🍫"), F(10, 29, "National Cat Day", "🐱"),
    F(10, 29, "Internet Day", "🌐"), F(10, 31, "Halloween", "🎃"),
    # November
    F(11, 1, "World Vegan Day", "🥦"), F(11, 1, "Native American Heritage Month begins", "🪶"), F(11, 1, "Día de los Muertos begins", "🌼"),
    F(11, 3, "National Sandwich Day", "🥪"), F(11, 5, "Guy Fawkes Night", "🎆"), F(11, 10, "Sesame Street Day", "📺"),
    F(11, 11, "Veterans Day", "🎖️"), F(11, 11, "Singles' Day", "🛍️"), F(11, 13, "World Kindness Day", "💖"),
    F(11, 18, "Mickey Mouse's Birthday", "🐭"), F(11, 19, "International Men's Day", "🧔"),
    F(11, 20, "Transgender Day of Remembrance", "🕯️", "solemn"), N(11, 3, 4, "Thanksgiving (US)", "🦃"),
    # December
    F(12, 1, "World AIDS Day", "🎗️", "solemn"), F(12, 3, "International Day of Persons with Disabilities", "♿"),
    F(12, 4, "National Cookie Day", "🍪"), F(12, 8, "Pansexual and Panromantic Pride Day", "💖"), F(12, 10, "Human Rights Day", "🕊️"),
    F(12, 14, "Monkey Day", "🐒"), F(12, 23, "Festivus", "🪧"), F(12, 24, "Christmas Eve", "🎄"), F(12, 25, "Christmas Day", "🎁"),
    F(12, 26, "Boxing Day", "📦"), F(12, 31, "New Year's Eve", "🥂"),
]


# ------------------------------------------------------------------ the database

SCHEMA = """
CREATE TABLE IF NOT EXISTS holidays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '',
    rule TEXT NOT NULL,
    p1 INTEGER NOT NULL DEFAULT 0,
    p2 INTEGER NOT NULL DEFAULT 0,
    p3 INTEGER NOT NULL DEFAULT 0,
    tone TEXT NOT NULL DEFAULT 'fun',
    builtin INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class HolidayDB:
    """A small SQLite file. Every call opens and closes its own connection, so nothing stays running."""

    def __init__(self, path: Path):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def setup(self):
        """Create the tables, then add any built-in holiday that isn't in the database yet."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con, con:
            con.executescript(SCHEMA)
            for key, value in (
                ("channel_id", str(DEFAULT_CHANNEL_ID)),
                ("post_time", DEFAULT_TIME),
                ("timezone", DEFAULT_TIMEZONE),
                ("enabled", "1"),
            ):
                con.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (key, value))
            row = con.execute("SELECT value FROM meta WHERE key = 'seed_version'").fetchone()
            if row is None or row["value"] != str(SEED_VERSION):
                for name, emoji, rule, p1, p2, p3, tone in DEFAULT_HOLIDAYS:
                    exists = con.execute(
                        "SELECT 1 FROM holidays WHERE builtin = 1 AND name = ? AND rule = ? AND p1 = ? AND p2 = ? AND p3 = ?",
                        (name, rule, p1, p2, p3),
                    ).fetchone()
                    if not exists:
                        con.execute(
                            "INSERT INTO holidays (name, emoji, rule, p1, p2, p3, tone, builtin) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                            (name, emoji, rule, p1, p2, p3, tone),
                        )
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seed_version', ?)", (str(SEED_VERSION),))

    def get_meta(self) -> Dict[str, str]:
        with closing(self._connect()) as con:
            return {row["key"]: row["value"] for row in con.execute("SELECT key, value FROM meta")}

    def set_meta(self, key: str, value: str):
        with closing(self._connect()) as con, con:
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def holidays(self, enabled_only: bool = True) -> List[dict]:
        query = "SELECT * FROM holidays" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY id"
        with closing(self._connect()) as con:
            return [dict(row) for row in con.execute(query)]

    def get(self, holiday_id: int) -> Optional[dict]:
        with closing(self._connect()) as con:
            row = con.execute("SELECT * FROM holidays WHERE id = ?", (holiday_id,)).fetchone()
            return dict(row) if row else None

    def add(self, name: str, emoji: str, rule: str, p1: int, p2: int, p3: int, tone: str = "fun") -> int:
        with closing(self._connect()) as con, con:
            cursor = con.execute(
                "INSERT INTO holidays (name, emoji, rule, p1, p2, p3, tone, builtin) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (name, emoji, rule, p1, p2, p3, tone),
            )
            return int(cursor.lastrowid)

    def remove(self, holiday_id: int) -> Optional[str]:
        """Custom holidays are deleted. Built-in ones are only switched off, so an update can't bring them back."""
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT builtin FROM holidays WHERE id = ?", (holiday_id,)).fetchone()
            if row is None:
                return None
            if row["builtin"]:
                con.execute("UPDATE holidays SET enabled = 0 WHERE id = ?", (holiday_id,))
                return "disabled"
            con.execute("DELETE FROM holidays WHERE id = ?", (holiday_id,))
            return "deleted"

    def enable(self, holiday_id: int) -> bool:
        with closing(self._connect()) as con, con:
            return con.execute("UPDATE holidays SET enabled = 1 WHERE id = ?", (holiday_id,)).rowcount > 0


@dataclass
class Settings:
    channel_id: int
    hour: int
    minute: int
    tz: tzinfo
    tz_name: str
    tz_ok: bool
    enabled: bool
    last_posted: str


def load_tz(name: str) -> Tuple[tzinfo, bool]:
    try:
        return ZoneInfo(name), True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        log.warning("Unknown timezone %r (is the tzdata package installed?), using UTC", name)
        return timezone.utc, False


# ------------------------------------------------------------------- the message


def build_embed(holidays: List[dict], day: date) -> discord.Embed:
    """'Hey, it's X!' for one holiday, a short list when there are several."""
    all_solemn = all(h["tone"] == "solemn" for h in holidays)

    def label(h: dict) -> str:
        return f"{h['emoji']} {h['name']}".strip()

    if len(holidays) == 1:
        h = holidays[0]
        title = f"{h['emoji']} Hey, it's {h['name']}!" if h["tone"] != "solemn" else f"{h['emoji']} Today is {h['name']}"
        description = random.choice(SOLEMN_LINES if all_solemn else FUN_LINES)
    else:
        shown = holidays[:MAX_LISTED]
        names = " and ".join(h["name"] for h in shown[:2]) if len(shown) == 2 else None
        title = f"🐾 Hey, it's {names}!" if names and len(names) <= 120 else "🐾 Hey, it's a big day!"
        lines = [f"• **{label(h)}**" for h in shown]
        if len(holidays) > len(shown):
            lines.append(f"…and {len(holidays) - len(shown)} more")
        description = "\n".join(lines) + "\n\n" + random.choice(SOLEMN_LINES if all_solemn else FUN_LINES)
    embed = discord.Embed(title=title[:250], description=description, color=0x95A5A6 if all_solemn else random.choice(PALETTE))
    embed.set_footer(text=f"{day:%A, %B} {day.day}")
    return embed


# --------------------------------------------------------------------------- cog


class DailyHoliday(Cog):
    """Posts the day's holiday in one channel every morning."""

    def __init__(self, bot: Red, now: Optional[Callable[[], datetime]] = None):
        self.bot = bot
        self.db = HolidayDB(cog_data_path(cog_instance=self).joinpath("holidays.db"))
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._task: Optional[asyncio.Task] = None

    async def cog_load(self):
        await asyncio.to_thread(self.db.setup)
        await self._restart()

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, *args, **kwargs):
        """Nothing to delete"""
        pass

    # ---------------------------------------------------------------- settings

    async def _settings(self) -> Settings:
        meta = await asyncio.to_thread(self.db.get_meta)
        hour, minute = parse_clock(meta.get("post_time", DEFAULT_TIME)) or parse_clock(DEFAULT_TIME)  # type: ignore
        tz, ok = load_tz(meta.get("timezone", DEFAULT_TIMEZONE))
        return Settings(
            channel_id=int(meta.get("channel_id", DEFAULT_CHANNEL_ID)),
            hour=hour,
            minute=minute,
            tz=tz,
            tz_name=meta.get("timezone", DEFAULT_TIMEZONE),
            tz_ok=ok,
            enabled=meta.get("enabled", "1") == "1",
            last_posted=meta.get("last_posted", ""),
        )

    async def _holidays_on(self, day: date) -> List[dict]:
        everything = await asyncio.to_thread(self.db.holidays, True)
        return [h for h in everything if falls_on(h, day)]

    # -------------------------------------------------------------- the schedule

    async def _restart(self):
        """(Re)start the one background task. When the poster is switched off, nothing runs at all."""
        if self._task:
            self._task.cancel()
            self._task = None
        if (await self._settings()).enabled:
            self._task = asyncio.create_task(self._runner())

    async def _runner(self):
        while True:
            try:
                await self.bot.wait_until_red_ready()
                await self._catch_up()
                while True:
                    settings = await self._settings()
                    await self._sleep_until(next_run(self._now(), settings.tz, settings.hour, settings.minute))
                    await self._post()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("The holiday poster hit an error, trying again in a minute")
                await asyncio.sleep(60)

    async def _sleep_until(self, target: datetime):
        """Sleep until an absolute time. It looks at the real clock again after every nap."""
        while True:
            remaining = target.timestamp() - self._now().timestamp()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, MAX_SLEEP))

    async def _catch_up(self):
        """If the bot was down at post time (a restart, a docker update), still post once it's back, within the same day."""
        settings = await self._settings()
        local = self._now().astimezone(settings.tz)
        due = datetime.combine(local.date(), dtime(settings.hour, settings.minute), tzinfo=settings.tz)
        if due <= local < due + timedelta(hours=CATCH_UP_HOURS) and settings.last_posted != local.date().isoformat():
            await self._post()

    async def _channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        return channel

    async def _post(self, force: bool = False) -> bool:
        """Post today's holidays. Without force, it only ever posts once per day."""
        settings = await self._settings()
        today = self._now().astimezone(settings.tz).date()
        if not force and settings.last_posted == today.isoformat():
            return False
        if not force:
            # Remembered before sending, so a crash or restart can never cause a double post
            await asyncio.to_thread(self.db.set_meta, "last_posted", today.isoformat())
        holidays = await self._holidays_on(today)
        if not holidays:
            return False
        channel = await self._channel(settings.channel_id)
        if channel is None:
            log.warning("Can't find the holiday channel %s", settings.channel_id)
            return False
        try:
            await channel.send(embed=build_embed(holidays, today), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not post the holiday message", exc_info=True)
            return False
        return True

    # --------------------------------------------------------------- commands

    async def _today_embed(self, day: date) -> discord.Embed:
        holidays = await self._holidays_on(day)
        if not holidays:
            return discord.Embed(title="🌸 Nothing special on the calendar", description=f"No holiday on {day:%B} {day.day}.", color=0x95A5A6)
        return build_embed(holidays, day)

    async def _local_today(self) -> date:
        return self._now().astimezone((await self._settings()).tz).date()

    @commands.group(name="holiday", invoke_without_command=True)
    async def holiday(self, ctx: commands.Context):
        """What's today's holiday? Subcommands: next, list, preview and (owner) add, remove, status, channel, time..."""
        await ctx.send(embed=await self._today_embed(await self._local_today()))

    @holiday.command(name="today")
    async def holiday_today(self, ctx: commands.Context):
        """Show today's holiday(s)."""
        await ctx.send(embed=await self._today_embed(await self._local_today()))

    @holiday.command(name="next")
    async def holiday_next(self, ctx: commands.Context, count: int = 8):
        """Show the next few holidays."""
        count = max(1, min(count, 25))
        today = await self._local_today()
        upcoming = []
        for h in await asyncio.to_thread(self.db.holidays, True):
            for year in (today.year, today.year + 1):
                found = date_in_year(h["rule"], h["p1"], h["p2"], h["p3"], year)
                if found and found >= today:
                    upcoming.append((found, h))
        upcoming.sort(key=lambda item: (item[0], item[1]["id"]))
        lines = [f"{d:%b} {d.day:>2}  {h['emoji']} {h['name']}  (#{h['id']})" for d, h in upcoming[:count]]
        await ctx.send(box("\n".join(lines)) if lines else "Nothing coming up.")

    @holiday.command(name="list")
    async def holiday_list(self, ctx: commands.Context, month: Optional[int] = None):
        """List holidays for a month (1-12), with their ids. Without a month it shows how many each month has."""
        today = await self._local_today()
        entries = []
        for h in await asyncio.to_thread(self.db.holidays, False):
            found = date_in_year(h["rule"], h["p1"], h["p2"], h["p3"], today.year)
            if found:
                entries.append((found, h))
        if month is None:
            counts = [sum(1 for d, h in entries if d.month == m and h["enabled"]) for m in range(1, 13)]
            summary = "\n".join(f"{date(2000, m, 1):%B}: {counts[m - 1]}" for m in range(1, 13))
            return await ctx.send(box(summary) + "\nUse `holiday list <month number>` to see one month.")
        if not 1 <= month <= 12:
            return await ctx.send("Pick a month from 1 to 12.")
        rows = sorted((d, h) for d, h in entries if d.month == month)
        lines = [f"#{h['id']:<4} {d.day:>2}  {h['emoji']} {h['name']}{'' if h['enabled'] else '  (off)'}" for d, h in rows]
        if not lines:
            return await ctx.send("Nothing that month.")
        for page in pagify("\n".join(lines), page_length=1800):
            await ctx.send(box(page))

    @holiday.command(name="preview")
    async def holiday_preview(self, ctx: commands.Context, day: Optional[str] = None):
        """Show what the message looks like for a date (MM-DD), here in this channel. Nothing is posted anywhere else."""
        if day is None:
            target = await self._local_today()
        else:
            parsed = parse_day(day)
            if parsed is None:
                return await ctx.send("Use a date like `03-14` or `2027-03-14`.")
            year, month, number = parsed
            try:
                target = date(year or (await self._local_today()).year, month, number)
            except ValueError:
                return await ctx.send("That date doesn't exist that year.")
        await ctx.send(embed=await self._today_embed(target))

    @holiday.command(name="add")
    @commands.is_owner()
    async def holiday_add(self, ctx: commands.Context, day: str, *, name: str):
        """Add your own holiday: `holiday add 03-14 Pi Day` (every year) or `holiday add 2027-06-01 Something` (once).

        Start the name with an emoji to pick the emoji.
        """
        parsed = parse_day(day)
        if parsed is None:
            return await ctx.send("Use a date like `03-14` (every year) or `2027-03-14` (once).")
        year, month, number = parsed
        emoji = "🎉"
        first, _, rest = name.partition(" ")
        if rest and not first[0].isalnum() and len(first) <= 8:
            emoji, name = first, rest.strip()
        rule = ("once", year, month, number) if year else ("fixed", month, number, 0)
        holiday_id = await asyncio.to_thread(self.db.add, name[:150], emoji, *rule)
        await ctx.send(f"Added #{holiday_id}: {emoji} **{name}** on {'%04d-%02d-%02d' % (year, month, number) if year else '%02d-%02d' % (month, number)}.")

    @holiday.command(name="remove")
    @commands.is_owner()
    async def holiday_remove(self, ctx: commands.Context, holiday_id: int):
        """Remove a holiday by id (see `holiday list`). Built-in ones are switched off, `holiday enable` turns them back on."""
        holiday = await asyncio.to_thread(self.db.get, holiday_id)
        result = await asyncio.to_thread(self.db.remove, holiday_id)
        if result is None or holiday is None:
            return await ctx.send("There's no holiday with that id.")
        await ctx.send(f"{'Deleted' if result == 'deleted' else 'Switched off'} **{holiday['name']}**.")

    @holiday.command(name="enable")
    @commands.is_owner()
    async def holiday_enable(self, ctx: commands.Context, holiday_id: int):
        """Turn a switched-off holiday back on."""
        if await asyncio.to_thread(self.db.enable, holiday_id):
            await ctx.send("Switched on.")
        else:
            await ctx.send("There's no holiday with that id.")

    @holiday.command(name="channel")
    @commands.is_owner()
    async def holiday_channel(self, ctx: commands.Context, channel: discord.TextChannel):
        """Choose the channel the daily message goes to."""
        if not channel.permissions_for(channel.guild.me).send_messages:
            return await ctx.send("I can't send messages in that channel.")
        await asyncio.to_thread(self.db.set_meta, "channel_id", str(channel.id))
        await ctx.send(f"Holiday messages will go to {channel.mention}.")

    @holiday.command(name="time")
    @commands.is_owner()
    async def holiday_time(self, ctx: commands.Context, clock: str):
        """Set the posting time, like `8:00`, `07:30` or `8am`."""
        parsed = parse_clock(clock)
        if parsed is None:
            return await ctx.send("Use a time like `8:00` or `8am`.")
        await asyncio.to_thread(self.db.set_meta, "post_time", f"{parsed[0]:02d}:{parsed[1]:02d}")
        await self._restart()
        await ctx.send(f"It will post at **{parsed[0]:02d}:{parsed[1]:02d}**.")

    @holiday.command(name="timezone")
    @commands.is_owner()
    async def holiday_timezone(self, ctx: commands.Context, name: str):
        """Set the timezone, like `America/New_York` or `Europe/London`."""
        _, ok = load_tz(name)
        if not ok:
            return await ctx.send("I don't know that timezone. Use a name like `America/Chicago`.")
        await asyncio.to_thread(self.db.set_meta, "timezone", name)
        await self._restart()
        await ctx.send(f"Timezone is now **{name}**.")

    @holiday.command(name="on")
    @commands.is_owner()
    async def holiday_on(self, ctx: commands.Context):
        """Turn the daily post on."""
        await asyncio.to_thread(self.db.set_meta, "enabled", "1")
        await self._restart()
        await ctx.send("The daily holiday post is **on**.")

    @holiday.command(name="off")
    @commands.is_owner()
    async def holiday_off(self, ctx: commands.Context):
        """Turn the daily post off. While it's off nothing runs in the background."""
        await asyncio.to_thread(self.db.set_meta, "enabled", "0")
        await self._restart()
        await ctx.send("The daily holiday post is **off**.")

    @holiday.command(name="post")
    @commands.is_owner()
    async def holiday_post(self, ctx: commands.Context):
        """Post today's holiday in the real channel right now (handy for testing)."""
        sent = await self._post(force=True)
        await ctx.send("Posted." if sent else "Nothing was posted (no holiday today, or I can't reach the channel).")

    @holiday.command(name="status")
    @commands.is_owner()
    async def holiday_status(self, ctx: commands.Context):
        """Show the settings and when the next post happens."""
        settings = await self._settings()
        everything = await asyncio.to_thread(self.db.holidays, False)
        enabled = sum(1 for h in everything if h["enabled"])
        upcoming = next_run(self._now(), settings.tz, settings.hour, settings.minute)
        lines = [
            f"Daily post: {'on' if settings.enabled else 'OFF'}",
            f"Channel: <#{settings.channel_id}>",
            f"Time: {settings.hour:02d}:{settings.minute:02d} ({settings.tz_name})"
            + ("" if settings.tz_ok else "  ⚠️ unknown timezone, using UTC"),
            f"Next post: <t:{int(upcoming.timestamp())}:F> (<t:{int(upcoming.timestamp())}:R>)",
            f"Last post: {settings.last_posted or 'never'}",
            f"Holidays: {enabled} on, {len(everything) - enabled} off",
        ]
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())
