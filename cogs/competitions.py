# cogs/competitions.py
import logging
from discord.ext import commands
from config import FOLLOWED_TEAMS, TRACKED_LEAGUE_IDS, LEAGUE_NAME_MAP
from modules.discord_poster import post_new_message_to_context

logger = logging.getLogger(__name__)

class Competitions(commands.Cog):
    """Show the list of competitions the bot is tracking."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(
        name="competitions",
        help="List the competitions I'm currently tracking."
    )
    async def competitions(self, ctx: commands.Context):
        names = [LEAGUE_NAME_MAP.get(lid, f"Unknown League (ID: {lid})")
                 for lid in TRACKED_LEAGUE_IDS]

        comp_list = ", ".join(sorted(names)) if names else "None"
        teams = ", ".join(sorted(team["name"] for team in FOLLOWED_TEAMS)) or "None"
        message_content = (
            f"Competitions — all matches:\n{comp_list}\n\n"
            f"Followed teams — every supported official competition:\n{teams}\n\n"
            "Other catalog competitions include only matches involving followed teams. Friendlies are excluded."
        )
        missing_espn = [team["name"] for team in FOLLOWED_TEAMS if not team.get("espn_id")]
        missing_api = [team["name"] for team in FOLLOWED_TEAMS if not team.get("api_football_id")]
        if missing_espn:
            message_content += "\n⚠️ Missing ESPN team IDs: " + ", ".join(missing_espn)
        if missing_api:
            message_content += "\n⚠️ Missing API-Football fallback team IDs: " + ", ".join(missing_api)

        await post_new_message_to_context(ctx, content=message_content)

async def setup(bot: commands.Bot):
    await bot.add_cog(Competitions(bot))
    logger.info("✔ cogs.competitions loaded")
