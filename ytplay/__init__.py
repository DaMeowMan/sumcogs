from redbot.core.bot import Red

from .ytplay import YtPlay


async def setup(bot: Red) -> None:
    await bot.add_cog(YtPlay(bot))
