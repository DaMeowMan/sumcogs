from redbot.core.bot import Red

from .dailyholiday import DailyHoliday


async def setup(bot: Red) -> None:
    await bot.add_cog(DailyHoliday(bot))
