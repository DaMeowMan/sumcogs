from redbot.core.bot import Red

from .edgespeech import EdgeSpeech


async def setup(bot: Red) -> None:
    await bot.add_cog(EdgeSpeech(bot))
