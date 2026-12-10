# cogs/competitions.py
import logging
from discord.ext import commands
from config import CONFIG_REVISION, FOLLOWED_TEAMS, LIVE_DISPLAY_MODE, SPOTLIGHT_TEAMS, TRACKED_LEAGUE_IDS, LEAGUE_NAME_MAP
from modules.configuration import ConfigurationError, configuration_revision
from modules.discord_poster import post_new_message_to_context

logger = logging.getLogger(__name__)

RESTART_PENDING_NOTICE = (
    "⚠️ Settings were changed after the bot started and are not active yet. "
    "This list shows what the bot is using now. Restart the bot to apply the saved settings."
)


def saved_settings_differ_from_running() -> bool:
    """True when config.json/config.local.json no longer match the loaded settings."""
    try:
        return configuration_revision() != CONFIG_REVISION
    except (ConfigurationError, OSError) as exc:
        logger.warning("Could not compare saved settings with running settings: %s", exc)
        return False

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
        spotlight_keys = {(team.get("espn_id"), team.get("api_football_id")) for team in SPOTLIGHT_TEAMS}
        spotlight = ", ".join(sorted(team["name"] for team in SPOTLIGHT_TEAMS)) or "None"
        teams = ", ".join(sorted(
            team["name"] for team in FOLLOWED_TEAMS
            if (team.get("espn_id"), team.get("api_football_id")) not in spotlight_keys
        )) or "None"
        if LIVE_DISPLAY_MODE == "embeds":
            from modules import command_embeds

            warnings = []
            missing_espn = [team["name"] for team in FOLLOWED_TEAMS if not team.get("espn_id")]
            missing_api = [team["name"] for team in FOLLOWED_TEAMS if not team.get("api_football_id")]
            if missing_espn:
                warnings.append("Missing ESPN team IDs: " + ", ".join(missing_espn))
            if missing_api:
                warnings.append("Missing API-Football fallback team IDs: " + ", ".join(missing_api))
            embed = command_embeds.competitions_embed(
                sorted(names),
                sorted(team["name"] for team in SPOTLIGHT_TEAMS),
                [name for name in teams.split(", ") if name != "None"],
                warnings,
                RESTART_PENDING_NOTICE if saved_settings_differ_from_running() else None,
            )
            await post_new_message_to_context(ctx, embeds=[embed])
            return

        message_content = (
            f"Competitions — all matches:\n{comp_list}\n\n"
            f"Spotlight teams — own match card, followed in every supported official competition:\n{spotlight}\n\n"
            f"Other followed teams — every supported official competition:\n{teams}\n\n"
            "Other catalog competitions include only matches involving followed teams. Friendlies are excluded."
        )
        missing_espn = [team["name"] for team in FOLLOWED_TEAMS if not team.get("espn_id")]
        missing_api = [team["name"] for team in FOLLOWED_TEAMS if not team.get("api_football_id")]
        if missing_espn:
            message_content += "\n⚠️ Missing ESPN team IDs: " + ", ".join(missing_espn)
        if missing_api:
            message_content += "\n⚠️ Missing API-Football fallback team IDs: " + ", ".join(missing_api)

        if saved_settings_differ_from_running():
            message_content = f"{RESTART_PENDING_NOTICE}\n\n{message_content}"

        await post_new_message_to_context(ctx, content=message_content)

async def setup(bot: commands.Bot):
    await bot.add_cog(Competitions(bot))
    logger.info("✔ cogs.competitions loaded")
