import tests.isolation  # noqa: F401  (must stay the first import)

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("API_KEY", "test-api-key")

import discord

from modules import api_provider, command_embeds, discord_poster, tennis_display, tennis_loop
from utils.time_utils import to_bot_tz

MILAN = {"name": "AC Milan", "espn_id": "103", "api_football_id": "489"}


def tennis(status="LIVE", sets=None, winner=None, detail="3rd Set"):
    return {
        "match_id": "t1", "status": {"short": status, "detail": detail},
        "start_time": "2026-06-12T12:00:00+00:00",
        "player_a": "Jannik Sinner", "player_b": "Carlos Alcaraz",
        "event_name": "Roland Garros", "tour": "ATP", "round": "Final",
        "sets": sets if sets is not None else [{"a": 6, "b": 4}, {"a": 6, "b": 7, "a_tb": 5, "b_tb": 7}, {"a": 3, "b": 2}],
        "winner": winner,
    }


def fixture(fid, home, away, kickoff, league_id=135, home_id=None, logo=None, color=None):
    return {
        "fixture": {"id": fid, "date": kickoff, "status": {"short": "NS"}},
        "league": {"id": league_id},
        "teams": {
            "home": {"id": home_id or f"h{fid}", "name": home, "logo": logo, "color": color},
            "away": {"id": f"a{fid}", "name": away},
        },
        "goals": {"home": None, "away": None},
    }


class TennisCardTests(unittest.TestCase):
    def test_live_card_shows_set_table_with_tiebreaks_and_status(self):
        card = tennis_display.tennis_card(tennis())
        self.assertEqual(card.title, "Jannik Sinner v Carlos Alcaraz")
        self.assertEqual(card.author.name, "🎾 ATP · Roland Garros · Final")
        # Tracked player in yellow; each finished set's winning games bright; the set in play stays plain.
        self.assertIn("  \u001b[1;33mJannik Sinner\u001b[0m   \u001b[1;37m6\u001b[0m  6⁵ 3", card.description)
        self.assertIn("  Carlos Alcaraz  4  \u001b[1;37m7⁷\u001b[0m 2", card.description)
        self.assertTrue(card.description.startswith("🟢 **Live** · 3rd Set\n```ansi\n"))
        self.assertEqual(card.color.value, tennis_display.LIVE_COLOR)

    def test_final_card_marks_the_winner(self):
        card = tennis_display.tennis_card(tennis(status="FT", winner="Jannik Sinner", sets=[{"a": 6, "b": 4}, {"a": 6, "b": 3}]))
        self.assertIn("✓ \u001b[1;33mJannik Sinner", card.description)
        self.assertIn("🏆 **Jannik Sinner** wins", card.description)
        self.assertEqual(card.footer.text, "Final")

    def test_upcoming_list_is_grouped_by_day(self):
        first = {"start_time": "2026-12-11T13:00:00Z", "status": {"short": "NS"}, "tour": "ATP",
                 "event_name": "Finals", "player_a": "A One", "player_b": "B Two", "sets": []}
        second = dict(first, start_time="2026-12-12T18:00:00Z")
        embed = tennis_display.upcoming_embed([first, second], 7)
        self.assertEqual(embed.description,
                         "**Friday 11 December**\n`14:00` A One v B Two\n-# ATP · Finals\n"
                         "**Saturday 12 December**\n`19:00` A One v B Two\n-# ATP · Finals")
        self.assertEqual(embed.footer.text, "2 matches")

    def test_tennis_command_lists_upcoming_and_finished(self):
        finished = tennis(status="FT", winner="Carlos Alcaraz", sets=[{"a": 4, "b": 6}, {"a": 3, "b": 6}])
        embeds = tennis_display.tennis_command_embeds([tennis()], [tennis(status="NS", sets=[])], [finished], 7)
        self.assertEqual([e.title for e in embeds], ["Jannik Sinner v Carlos Alcaraz", "Upcoming · next 7 days", "Finished today"])
        self.assertIn("🏆 Carlos Alcaraz d. **Jannik Sinner** · 6-4 6-3", embeds[2].description)


class TennisLoopEmbedTests(unittest.TestCase):
    def setUp(self):
        for container in (tennis_loop.start_watch_prepared_ids, tennis_loop.final_announced_ids,
                          tennis_loop.live_message_ids, tennis_loop.live_state_keys, tennis_loop.tennis_match_records):
            container.clear()
        tennis_loop._state_loaded = False
        self.upserts = []

        async def fake_upsert(bot, channel_id, message_id, embeds, *, bump=False, content=None):
            self.upserts.append({"message_id": message_id, "bump": bump, "card": embeds[0]})
            return message_id or 900

        now = to_bot_tz("2026-06-12T13:00:00+00:00")
        for p in (
            patch.object(tennis_loop, "LIVE_DISPLAY_MODE", "embeds"),
            patch.object(tennis_loop, "upsert_embed_message", side_effect=fake_upsert),
            patch.object(tennis_loop, "post_new_general_message", AsyncMock()),
            patch.object(tennis_loop, "upsert_live_message", AsyncMock()),
            patch.object(tennis_loop, "load", Mock(return_value={"version": 2, "matches": {}})),
            patch.object(tennis_loop, "save", Mock()),
            patch.object(tennis_loop, "bot_now", return_value=now),
            patch.object(tennis_loop, "is_silent", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_loop(self, match):
        asyncio.run(tennis_loop.run_tennis_loop(SimpleNamespace(http_session=None), matches=[match]))

    def test_live_card_is_edited_bumped_on_new_set_and_becomes_the_result(self):
        two_sets = [{"a": 6, "b": 4}, {"a": 2, "b": 1}]
        self.run_loop(tennis(sets=two_sets))
        self.run_loop(tennis(sets=[{"a": 6, "b": 4}, {"a": 3, "b": 1}]))
        self.run_loop(tennis(sets=[{"a": 6, "b": 4}, {"a": 4, "b": 6}, {"a": 0, "b": 0}]))
        self.run_loop(tennis(status="FT", winner="Jannik Sinner", sets=[{"a": 6, "b": 4}, {"a": 4, "b": 6}, {"a": 6, "b": 2}]))

        self.assertEqual([u["message_id"] for u in self.upserts], [None, 900, 900, 900])
        self.assertEqual([u["bump"] for u in self.upserts], [False, False, True, False])
        self.assertIn("🏆 **Jannik Sinner** wins", self.upserts[-1]["card"].description)
        tennis_loop.post_new_general_message.assert_not_awaited()
        self.assertIn("t1", tennis_loop.final_announced_ids)


class FootballCommandEmbedTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(api_provider, "SPOTLIGHT_TEAMS", [MILAN])
        p.start()
        self.addCleanup(p.stop)

    def test_upcoming_groups_by_date_then_competition(self):
        embeds = command_embeds.upcoming_embeds([
            fixture("1", "AC Milan", "Lazio", "2026-12-13T19:45:00Z", home_id="103"),
            fixture("2", "Napoli", "Roma", "2026-12-13T17:00:00Z"),
            fixture("3", "Arsenal", "Chelsea", "2026-12-14T16:30:00Z", league_id=39),
        ])
        self.assertEqual([e.title for e in embeds], ["Sunday 13 December", "Monday 14 December"])
        self.assertEqual(embeds[0].description, "**Serie A**\n`18:00` Napoli v Roma\n⭐ `20:45` **AC Milan** v Lazio")
        self.assertEqual(embeds[1].footer.text, "1 match")

    def test_next_match_card_focuses_on_the_requested_team(self):
        match = fixture("1", "AC Milan", "Sunderland", "2026-12-10T20:00:00Z", league_id=3, logo="https://x/milan.png", color="fb090b")
        embed = command_embeds.next_match_embed(match, "milan")
        self.assertEqual(embed.title, "AC Milan v Sunderland")
        self.assertEqual(embed.author.name, "Next match for AC Milan · Europa League")
        self.assertEqual([(f.name, f.value) for f in embed.fields],
                         [("Date", "Thursday 10 December 2026"), ("Kick-off", "21:00"), ("Venue", "Home")])
        self.assertEqual((embed.thumbnail.url, embed.color.value), ("https://x/milan.png", 0xFB090B))

    def test_commands_list_uses_first_help_line(self):
        embed = command_embeds.commands_embed([("goodmorning", ["gm"], "Configure the morning message.\n  !goodmorning ON HH:MM")])
        self.assertEqual(embed.description, "`!goodmorning` · !gm\n-# Configure the morning message.")


class CommandReplyEmbedTests(unittest.TestCase):
    def test_embed_replies_are_split_and_not_suppressed(self):
        ctx = SimpleNamespace(command=SimpleNamespace(name="matches"), channel=SimpleNamespace(name="bot-test"),
                              send=AsyncMock(return_value="sent"))
        embeds = [discord.Embed(title=str(i)) for i in range(12)]
        asyncio.run(discord_poster.post_new_message_to_context(ctx, content="Today", embeds=embeds))
        self.assertEqual(ctx.send.await_count, 2)
        first, second = ctx.send.await_args_list
        self.assertEqual((first.kwargs["content"], len(first.kwargs["embeds"])), ("Today", 10))
        self.assertEqual((second.kwargs["content"], len(second.kwargs["embeds"])), (None, 2))
        self.assertNotIn("suppress_embeds", first.kwargs)


if __name__ == "__main__":
    unittest.main()
