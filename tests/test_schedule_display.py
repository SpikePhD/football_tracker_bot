import tests.isolation  # noqa: F401  (must stay the first import)

import asyncio
import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ["BOT_IGNORE_LOCAL_CONFIG"] = "1"
os.environ.setdefault("API_KEY", "test-api-key")

import discord

from modules import api_provider, schedule_display, tennis_display

MILAN = {"name": "AC Milan", "espn_id": "103", "api_football_id": "489"}
NOW = datetime(2026, 12, 10, 6, 30, tzinfo=ZoneInfo("Europe/Rome"))


def fixture(fid, home, away, kickoff, *, league_id=3, status="NS", score=(None, None), elapsed=None, home_id=None):
    return {
        "fixture": {"id": fid, "date": kickoff, "status": {"short": status, "elapsed": elapsed}},
        "league": {"id": league_id},
        "teams": {"home": {"id": home_id or f"h{fid}", "name": home}, "away": {"id": f"a{fid}", "name": away}},
        "goals": {"home": score[0], "away": score[1]},
        "events": [],
    }


TODAY = [
    fixture("1", "Anderlecht", "TSG Hoffenheim", "2026-12-10T17:45:00Z"),
    fixture("2", "Marseille", "Celta Vigo", "2026-12-10T17:45:00Z"),
    fixture("3", "AC Milan", "Sunderland", "2026-12-10T20:00:00Z", home_id="103"),
    fixture("4", "Kairat Almaty", "Universitatea Craiova", "2026-12-10T15:30:00Z", league_id=848),
]


class ScheduleEmbedTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(api_provider, "SPOTLIGHT_TEAMS", [MILAN])
        p.start()
        self.addCleanup(p.stop)

    def test_spotlight_first_then_competitions_by_first_kickoff(self):
        embeds = schedule_display.build_schedule_embeds(TODAY, [])
        self.assertEqual([e.title for e in embeds], ["⭐ Spotlight", "Conference League", "Europa League"])
        self.assertEqual(embeds[0].description, "`21:00` **AC Milan** v Sunderland\n-# Europa League")

    def test_competition_groups_matches_by_kickoff_and_marks_spotlight(self):
        europa = schedule_display.build_schedule_embeds(TODAY, [])[2]
        self.assertEqual(
            europa.description,
            "```ansi\n"
            "18:45 Anderlecht  v  TSG Hoffenheim\n"
            "      Marseille   v  Celta Vigo\n"
            "\n"
            "21:00 \u001b[1;33mAC Milan    v  Sunderland ⭐\u001b[0m\n"
            "```",
        )
        self.assertEqual(europa.footer.text, "3 matches · 18:45 / 21:00")

    def test_matches_in_a_slot_are_alphabetical_ignoring_capitals(self):
        rows = [fixture("7", "AZ Alkmaar", "Sturm Graz", "2026-12-10T17:45:00Z"),
                fixture("8", "Anderlecht", "Hoffenheim", "2026-12-10T17:45:00Z")]
        description = schedule_display.build_schedule_embeds(rows, [])[0].description
        self.assertLess(description.index("Anderlecht"), description.index("AZ Alkmaar"))

    def test_live_and_finished_matches_show_score_and_state(self):
        rows = [
            fixture("5", "Lens", "Bodo/Glimt", "2026-12-10T17:45:00Z", status="2H", score=(2, 0), elapsed=67),
            fixture("6", "PSV", "Atlético", "2026-12-10T17:45:00Z", status="FT", score=(1, 1)),
        ]
        description = schedule_display.build_schedule_embeds(rows, [])[0].description
        self.assertIn("\u001b[32m67'  \u001b[0m Lens 2-0 Bodo/Glimt", description)
        self.assertIn("\nFT    PSV  1-1 Atlético", description)

    def test_tennis_embed_only_when_there_is_tennis(self):
        self.assertNotIn("🎾 Tennis", [e.title for e in schedule_display.build_schedule_embeds(TODAY, [])])
        upcoming = {"start_time": "2026-12-10T13:00:00Z", "status": {"short": "NS"}, "tour": "ATP",
                    "event_name": "Finals", "player_a": "Jannik Sinner", "player_b": "Carlos Alcaraz", "sets": []}
        finished = dict(upcoming, status={"short": "FT"}, winner="Jannik Sinner",
                        sets=[{"a": 6, "b": 4}, {"a": 7, "b": 6, "a_tb": 7, "b_tb": 5}])
        with patch.object(tennis_display, "TRACKED_TENNIS_PLAYERS", ["jannik sinner"]):
            tennis = schedule_display.build_schedule_embeds([], [upcoming, finished])[0]
        self.assertEqual(tennis.title, "🎾 Tennis")
        self.assertEqual(tennis.description,
                         "`14:00` **Jannik Sinner** v Carlos Alcaraz\n-# ATP · Finals\n"
                         "`FT` 🏆 **Jannik Sinner** d. Carlos Alcaraz · 6-4 7-6⁵\n-# ATP · Finals")
        self.assertEqual(tennis.footer.text, "2 matches")

    def test_header_summarises_the_day(self):
        with patch.object(schedule_display, "bot_now", return_value=NOW):
            header = schedule_display.header_text("Good morning!", TODAY)
        self.assertEqual(header, "Good morning!\n**Thursday 10 December**\n"
                                 "-# 4 matches in 2 competitions · first kick-off 16:30")

    def test_long_team_names_are_shortened_in_the_table(self):
        row = [fixture("9", "Kairat Almaty", "Universitatea Craiova", "2026-12-10T15:30:00Z", league_id=848)]
        row[0]["teams"]["away"]["short_name"] = "U Craiova"
        description = schedule_display.build_schedule_embeds(row, [])[0].description
        self.assertIn("16:30 Kairat Almaty  v  U Craiova", description)

    def test_empty_day(self):
        embeds = schedule_display.build_schedule_embeds([], [])
        self.assertEqual(embeds[0].description, "No tracked football or tennis today.")

    def test_long_days_are_split_within_discord_limits(self):
        embeds = [discord.Embed(title=str(i), description="x" * 900) for i in range(14)]
        chunks = schedule_display.chunk_embeds(embeds)
        self.assertTrue(all(len(c) <= 10 and sum(len(e) for e in c) <= 5800 for c in chunks))
        self.assertEqual(sum(len(c) for c in chunks), 14)


class DailyScheduleMessageTests(unittest.TestCase):
    def setUp(self):
        self.saved = {}
        self.calls = []

        async def fake_upsert(bot, channel_id, message_id, embeds, *, bump=False, content=None):
            self.calls.append({"message_id": message_id, "content": content, "embeds": embeds})
            return message_id or 700 + len(self.calls)

        patches = [
            patch.object(schedule_display, "upsert_embed_message", side_effect=fake_upsert),
            patch.object(schedule_display.storage, "load", side_effect=lambda name, default: dict(self.saved) or default),
            patch.object(schedule_display.storage, "save", side_effect=lambda name, data: self.saved.update(data)),
            patch.object(schedule_display, "bot_now", return_value=NOW),
            patch.object(api_provider, "SPOTLIGHT_TEAMS", [MILAN]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def post(self, refresh, greeting="Good morning!"):
        return asyncio.run(schedule_display.post_schedule(SimpleNamespace(), greeting, TODAY, [], refresh=refresh))

    def test_morning_post_creates_todays_message_with_greeting_and_date(self):
        self.assertTrue(self.post(refresh=False))
        self.assertIsNone(self.calls[0]["message_id"])
        self.assertEqual(self.calls[0]["content"], "Good morning!\n**Thursday 10 December**\n-# 4 matches in 2 competitions · first kick-off 16:30")
        self.assertEqual(self.saved["message_ids"], [701])

    def test_restart_refreshes_todays_message_instead_of_posting_again(self):
        self.post(refresh=False)
        self.post(refresh=True, greeting="I'm back!")
        self.assertEqual(self.calls[1]["message_id"], 701)
        self.assertEqual(self.calls[1]["content"], "Good morning!\n**Thursday 10 December**\n-# 4 matches in 2 competitions · first kick-off 16:30")

    def test_restart_with_no_schedule_today_posts_one(self):
        self.saved.update(date="2026-12-09", message_ids=[555], content="old")
        self.post(refresh=True)
        self.assertIsNone(self.calls[0]["message_id"])
        self.assertEqual(self.saved["date"], "2026-12-10")

    def test_next_morning_posts_a_new_message(self):
        self.post(refresh=False)
        self.post(refresh=False)
        self.assertIsNone(self.calls[1]["message_id"])


if __name__ == "__main__":
    unittest.main()
