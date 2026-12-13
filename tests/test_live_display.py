import tests.isolation  # noqa: F401  (must stay the first import)

import asyncio
import os
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ["BOT_IGNORE_LOCAL_CONFIG"] = "1"
os.environ.setdefault("API_KEY", "test-api-key")

import discord

from modules import api_provider, live_display

T0 = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
MILAN = {"name": "AC Milan", "espn_id": "103", "api_football_id": "489"}


def match(fixture_id, home, away, score=(0, 0), *, league_id=3, elapsed=30, status="1H",
          home_id=None, away_id=None, goals=()):
    events = [
        {"type": "Goal", "detail": detail, "player": {"name": player}, "team": {"name": team},
         "time": {"elapsed": minute}}
        for minute, player, team, detail in goals
    ]
    return {
        "fixture": {"id": fixture_id, "date": "2026-12-10T17:45Z", "status": {"short": status, "elapsed": elapsed}},
        "league": {"id": league_id},
        "teams": {
            "home": {"id": home_id or f"h{fixture_id}", "name": home, "color": "e4002b",
                     "logo": f"https://logos.example/{fixture_id}.png"},
            "away": {"id": away_id or f"a{fixture_id}", "name": away},
        },
        "goals": {"home": score[0], "away": score[1]},
        "events": events,
    }


class LiveDisplayTests(unittest.TestCase):
    def setUp(self):
        live_display.reset_state_for_tests()
        self.posts = []

        async def fake_upsert(bot, channel_id, message_id, embeds, *, bump=False):
            self.posts.append({"message_id": message_id, "embeds": embeds, "bump": bump})
            return message_id or 1000 + len(self.posts)

        patches = [
            patch.object(live_display.storage, "save"),
            patch.object(live_display, "upsert_embed_message", side_effect=fake_upsert),
            patch.object(api_provider, "SPOTLIGHT_TEAMS", [MILAN]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def flush(self, now):
        asyncio.run(live_display.flush(None, now))

    def groups(self):
        return live_display._load()["groups"]

    def open_groups(self):
        """Open groups by readable name: "spotlight" or "board:<league id>"."""
        return {
            ("spotlight" if g["kind"] == "spotlight" else f"board:{g['league_id']}"): g
            for g in self.groups().values() if not g.get("closed_utc")
        }

    def test_spotlight_match_gets_a_card_with_score_status_and_scorers(self):
        live_display.observe(match("1", "AC Milan", "Sunderland", (2, 1), elapsed=78, home_id="103",
                                   goals=[(12, "Leão", "AC Milan", "Normal Goal"),
                                          (41, "Isidor", "Sunderland", "Normal Goal"),
                                          (77, "Pulisic", "AC Milan", "Penalty")]), T0)
        self.flush(T0)

        self.assertEqual(list(self.open_groups()), ["spotlight"])
        card = self.posts[-1]["embeds"][0]
        self.assertEqual(card.title, "AC Milan 2 – 1 Sunderland")
        self.assertEqual(card.author.name, "Europa League · 🟢 LIVE 78'")
        self.assertEqual([(f.name, f.value) for f in card.fields],
                         [("AC Milan", "Leão 12'\nPulisic 77' (pen)"), ("Sunderland", "Isidor 41'")])
        self.assertTrue(card.footer.text.startswith("Updated "))
        self.assertEqual(card.thumbnail.url, "https://logos.example/1.png")
        self.assertEqual(card.colour.value, 0xE4002B)

    def test_card_logo_and_colour_follow_the_spotlight_team_when_it_plays_away(self):
        m = match("9", "Borussia Dortmund", "AC Milan", away_id="103")
        m["teams"]["home"]["color"] = "ffee00"
        m["teams"]["away"].update(color="e4002b", logo="https://logos.example/milan.png")
        live_display.observe(m, T0)
        self.flush(T0)
        card = self.posts[-1]["embeds"][0]
        self.assertEqual(card.thumbnail.url, "https://logos.example/milan.png")
        self.assertEqual(card.colour.value, 0xE4002B)

    def test_competition_board_uses_a_table_above_two_matches_and_cards_up_to_two(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim", (1, 0)), T0)
        live_display.observe(match("2", "Marseille", "Celta Vigo", (3, 1)), T0)
        self.flush(T0)
        self.assertEqual(len(self.posts[-1]["embeds"]), 2)  # two small cards

        live_display.observe(match("3", "Omonia", "Celtic", (1, 2)), T0)
        self.flush(T0)
        embeds = self.posts[-1]["embeds"]
        self.assertEqual(len(embeds), 1)
        self.assertEqual(embeds[0].title, "Europa League · 3 live")
        self.assertIn("Anderlecht 1-0 Hoffenheim", embeds[0].description)
        self.assertTrue(embeds[0].description.startswith("```ansi\n"))
        self.assertEqual(self.posts[-1]["message_id"], self.posts[0]["message_id"] or 1001)

    def test_each_competition_gets_its_own_board(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim", league_id=3), T0)
        live_display.observe(match("2", "Freiburg", "Panathinaikos", league_id=848), T0)
        self.assertEqual(sorted(self.open_groups()), ["board:3", "board:848"])

    def test_goal_flashes_its_row_bumps_once_and_fades(self):
        for fid, home, away in (("1", "Anderlecht", "Hoffenheim"), ("2", "Marseille", "Celta Vigo"), ("3", "Omonia", "Celtic")):
            live_display.observe(match(fid, home, away), T0)
        self.flush(T0)
        self.assertFalse(self.posts[-1]["bump"])

        later = T0 + timedelta(minutes=1)
        live_display.observe(match("3", "Omonia", "Celtic", (0, 1), elapsed=31,
                                   goals=[(31, "Idah", "Celtic", "Normal Goal")]), later)
        self.flush(later)
        board = self.posts[-1]["embeds"][0]
        self.assertTrue(self.posts[-1]["bump"])
        self.assertIn("\u001b[1;33m", board.description)
        self.assertIn("Omonia 0-1 Celtic", board.footer.text)

        faded = later + timedelta(minutes=4)
        live_display.observe(match("3", "Omonia", "Celtic", (0, 1), elapsed=35,
                                   goals=[(31, "Idah", "Celtic", "Normal Goal")]), faded)
        self.flush(faded)
        self.assertFalse(self.posts[-1]["bump"])
        self.assertNotIn("\u001b[1;33m", self.posts[-1]["embeds"][0].description)

    def test_unchanged_rendering_is_not_edited_but_a_new_minute_is(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0)
        self.flush(T0)
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0 + timedelta(seconds=60))
        self.flush(T0 + timedelta(seconds=60))
        self.assertEqual(len(self.posts), 1)

        live_display.observe(match("1", "Anderlecht", "Hoffenheim", elapsed=31), T0 + timedelta(seconds=120))
        self.flush(T0 + timedelta(seconds=120))
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[1]["message_id"], 1001)

    def test_confirmed_results_close_the_group_and_late_sightings_are_ignored(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim", (1, 0)), T0)
        self.flush(T0)
        final = match("1", "Anderlecht", "Hoffenheim", (2, 0), status="FT", elapsed=90)
        asyncio.run(live_display.finalize_fixture(None, final, T0 + timedelta(minutes=100)))

        self.assertIn("Full time", self.posts[-1]["embeds"][0].author.name)
        self.assertEqual(self.posts[-1]["embeds"][0].footer.text, "Final")
        self.assertEqual(self.open_groups(), {})
        self.assertTrue(live_display.has_fixture("1"))
        live_display.observe(match("1", "Anderlecht", "Hoffenheim", (2, 0), elapsed=90), T0 + timedelta(minutes=101))
        self.assertEqual(self.open_groups(), {})

    def test_late_correction_edits_the_closed_record_without_moving_it(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim", (1, 0)), T0)
        self.flush(T0)
        final = match("1", "Anderlecht", "Hoffenheim", (1, 0), status="FT",
                      goals=[(12, "Unknown", "Anderlecht", "Normal Goal")])
        self.assertTrue(asyncio.run(live_display.finalize_fixture(None, final, T0 + timedelta(minutes=95))))
        fixed = match("1", "Anderlecht", "Hoffenheim", (1, 0), status="FT",
                      goals=[(12, "Dendoncker", "Anderlecht", "Normal Goal")])
        asyncio.run(live_display.finalize_fixture(None, fixed, T0 + timedelta(minutes=120)))
        self.assertIn("Dendoncker 12'", self.posts[-1]["embeds"][0].fields[0].value)
        self.assertEqual(self.posts[-1]["message_id"], 1001)
        self.assertFalse(self.posts[-1]["bump"])

    def test_closed_records_are_forgotten_after_the_retention_period(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0)
        asyncio.run(live_display.finalize_fixture(None, match("1", "Anderlecht", "Hoffenheim", status="FT"), T0))
        self.flush(T0 + timedelta(hours=13))
        self.assertFalse(live_display.has_fixture("1"))

    def test_next_kickoff_slot_opens_a_new_board_after_the_first_closes(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0)
        asyncio.run(live_display.finalize_fixture(None, match("1", "Anderlecht", "Hoffenheim", status="FT"), T0))
        live_display.observe(match("2", "Milan", "Sunderland"), T0 + timedelta(hours=2))
        self.flush(T0 + timedelta(hours=2))
        self.assertEqual(list(self.open_groups()["board:3"]["fixtures"]), ["2"])
        self.assertEqual(self.posts[-1]["message_id"], None)  # a new message

    def test_finalizing_a_match_never_shown_reports_false(self):
        self.assertFalse(asyncio.run(live_display.finalize_fixture(None, match("404", "A", "B", status="FT"), T0)))

    def test_board_keeps_finished_rows_until_the_whole_competition_ends(self):
        for fid, home, away in (("1", "Anderlecht", "Hoffenheim"), ("2", "Marseille", "Celta Vigo"), ("3", "Omonia", "Celtic")):
            live_display.observe(match(fid, home, away), T0)
        asyncio.run(live_display.finalize_fixture(None, match("1", "Anderlecht", "Hoffenheim", status="FT"), T0))
        board = self.posts[-1]["embeds"][0]
        self.assertEqual(board.title, "Europa League · 2 live · 1 finished")
        self.assertIn("\nFT   Anderlecht 0-0 Hoffenheim\n", board.description)
        self.assertIn("board:3", self.open_groups())

    def test_goal_just_before_full_time_is_not_left_highlighted(self):
        for fid, home, away in (("1", "Anderlecht", "Hoffenheim"), ("2", "Marseille", "Celta Vigo"), ("3", "Omonia", "Celtic")):
            live_display.observe(match(fid, home, away), T0)
        goal = [(90, "Idah", "Celtic", "Normal Goal")]
        live_display.observe(match("3", "Omonia", "Celtic", (0, 1), elapsed=90, goals=goal), T0)
        self.flush(T0)
        self.assertIn("\u001b[1;33m", self.posts[-1]["embeds"][0].description)
        for fid, home, away, score, goals in (("1", "Anderlecht", "Hoffenheim", (0, 0), []),
                                              ("2", "Marseille", "Celta Vigo", (0, 0), []),
                                              ("3", "Omonia", "Celtic", (0, 1), goal)):
            final = match(fid, home, away, score, status="FT", goals=goals)
            asyncio.run(live_display.finalize_fixture(None, final, T0 + timedelta(minutes=1)))
        board = self.posts[-1]["embeds"][0]
        self.assertNotIn("\u001b[1;33m", board.description)
        self.assertIn("Omonia     0-1 \u001b[1;37mCeltic\u001b[0m", board.description)
        self.assertEqual(board.title, "Europa League · full time")
        self.assertEqual(board.footer.text, "3 matches · 1 goal · Final")

    def test_card_hides_the_goal_banner_once_the_match_is_over(self):
        goal = [(90, "Leão", "AC Milan", "Normal Goal")]
        live_display.observe(match("1", "AC Milan", "Sunderland", elapsed=89, home_id="103"), T0)
        live_display.observe(match("1", "AC Milan", "Sunderland", (1, 0), elapsed=90, home_id="103", goals=goal), T0)
        self.flush(T0)
        self.assertIn("GOAL", self.posts[-1]["embeds"][0].description)
        final = match("1", "AC Milan", "Sunderland", (1, 0), status="FT", home_id="103", goals=goal)
        asyncio.run(live_display.finalize_fixture(None, final, T0 + timedelta(minutes=1)))
        card = self.posts[-1]["embeds"][0]
        self.assertIsNone(card.description)
        self.assertEqual(card.author.name, "Europa League · Full time")
        self.assertEqual(card.fields[0].value, "Leão 90'")

    def test_repeat_scorers_share_one_line(self):
        goals = [(14, "Éderson", "Atalanta", "Normal Goal"), (38, "Rowe", "Atalanta", "Normal Goal"),
                 (64, "Rowe", "Atalanta", "Normal Goal"), (90, "Éderson", "Atalanta", "Penalty")]
        live_display.observe(match("1", "Riga FC", "Atalanta", (0, 4), elapsed=90, away_id="103", goals=goals), T0)
        self.flush(T0)
        fields = self.posts[-1]["embeds"][0].fields
        self.assertEqual([(f.name, f.value) for f in fields],
                         [("Riga FC", "–"), ("Atalanta", "Éderson 14', 90' (pen)\nRowe 38', 64'")])

    def test_match_not_seen_for_45_minutes_is_shown_as_ended_and_closed(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0)
        self.flush(T0)
        self.flush(T0 + timedelta(minutes=46))
        self.assertIn("Full time", self.posts[-1]["embeds"][0].author.name)
        self.assertEqual(self.open_groups(), {})

    def test_spotlight_overflow_goes_to_the_competition_board(self):
        with patch.object(api_provider, "SPOTLIGHT_TEAMS", [
            {"name": f"T{i}", "espn_id": str(500 + i), "api_football_id": None} for i in range(11)
        ]):
            for i in range(11):
                live_display.observe(match(str(i), f"Home{i}", f"Away{i}", home_id=str(500 + i)), T0)
        self.assertEqual(len(self.open_groups()["spotlight"]["fixtures"]), 10)
        self.assertEqual(list(self.open_groups()["board:3"]["fixtures"]), ["10"])

    def test_failed_post_is_retried_on_the_next_flush(self):
        live_display.observe(match("1", "Anderlecht", "Hoffenheim"), T0)
        with patch.object(live_display, "upsert_embed_message", AsyncMock(return_value=None)):
            self.flush(T0)
        self.assertIsNone(self.open_groups()["board:3"]["message_id"])
        self.flush(T0)
        self.assertEqual(self.open_groups()["board:3"]["message_id"], 1001)


class LiveLoopEmbedModeTests(unittest.TestCase):
    def test_embed_mode_observes_and_flushes_instead_of_posting_text(self):
        from modules import live_loop

        live = match("77", "Anderlecht", "Hoffenheim", (1, 0))
        bot = SimpleNamespace(http_session=None)
        with (
            patch.object(live_loop, "LIVE_DISPLAY_MODE", "embeds"),
            patch.object(live_loop, "is_silent", return_value=False),
            patch.object(live_loop.api_provider, "is_fixture_followed", return_value=True),
            patch.object(live_loop.api_provider, "enrich_fixture_events", AsyncMock(side_effect=lambda s, m: deepcopy(m))),
            patch.object(live_loop, "is_tracked_for_ft", return_value=True),
            patch.object(live_loop.match_state, "upsert_fixture_from_match", return_value={}),
            patch.object(live_loop.match_state, "update_event_completeness"),
            patch.object(live_loop, "prune_live_state", return_value=[]),
            patch.object(live_loop.live_display, "observe") as observe,
            patch.object(live_loop.live_display, "flush", AsyncMock()) as flush,
            patch.object(live_loop, "upsert_live_message", AsyncMock()) as text_post,
        ):
            asyncio.run(live_loop.run_live_loop(bot, matches=[live], now_utc=T0))
        observe.assert_called_once()
        flush.assert_awaited_once()
        text_post.assert_not_awaited()



class FullTimeOnDisplayTests(unittest.TestCase):
    """In embeds mode a displayed match's card or board row is its full-time record."""

    def run_ft(self, *, displayed, finalize_result=True, announced_before=False):
        import tempfile
        from pathlib import Path
        from modules import ft_handler, match_state

        final = match("ft-1", "Anderlecht", "Hoffenheim", (2, 0), status="FT", elapsed=90)
        final["fixture"]["status"]["long"] = "Full Time"
        bot = SimpleNamespace(http_session=None)
        fake_message = SimpleNamespace(id=321)

        async def run(memory_dir):
            if announced_before:
                match_state.upsert_fixture_from_match(final, T0, source="espn", memory_dir=memory_dir)
                match_state.mark_ft_announced("ft-1", memory_dir=memory_dir)
            with (
                patch.object(ft_handler, "LIVE_DISPLAY_MODE", "embeds"),
                patch.object(api_provider, "is_fixture_followed", return_value=True),
                patch.object(api_provider, "enrich_fixture_events", AsyncMock(return_value=final)),
                patch.object(live_display, "has_fixture", return_value=displayed),
                patch.object(live_display, "finalize_fixture", AsyncMock(return_value=finalize_result)) as finalize,
                patch.object(ft_handler, "post_new_general_message", AsyncMock(return_value=fake_message)) as post,
                patch.object(ft_handler, "update_match_in_memory", AsyncMock(return_value={"updated": True})),
            ):
                await ft_handler.process_terminal_fixture(bot, final, now_utc=T0, memory_dir=memory_dir)
                return match_state.get_fixture_state("ft-1", memory_dir=memory_dir), finalize, post

        with tempfile.TemporaryDirectory() as tmp:
            return asyncio.run(run(Path(tmp)))

    def test_displayed_match_shows_its_result_without_a_separate_post(self):
        state, finalize, post = self.run_ft(displayed=True)
        finalize.assert_awaited_once()
        post.assert_not_awaited()
        self.assertTrue(state["ft_announced"])
        self.assertIsNone(state.get("ft_message_id"))

    def test_match_never_displayed_still_gets_the_classic_ft_post(self):
        state, finalize, post = self.run_ft(displayed=False)
        finalize.assert_not_awaited()
        post.assert_awaited_once()
        self.assertEqual(state["ft_message_id"], 321)

    def test_failed_display_update_falls_back_to_the_classic_ft_post(self):
        state, finalize, post = self.run_ft(displayed=True, finalize_result=False)
        post.assert_awaited_once()
        self.assertTrue(state["ft_announced"])

    def test_already_announced_displayed_match_is_corrected_on_the_display(self):
        state, finalize, post = self.run_ft(displayed=True, announced_before=True)
        finalize.assert_awaited_once()
        post.assert_not_awaited()

class EmbedUpsertTests(unittest.TestCase):
    def setUp(self):
        from modules import discord_poster

        self.poster = discord_poster
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.name = "football"
        self.partial = MagicMock()
        self.partial.edit = AsyncMock()
        self.partial.delete = AsyncMock()
        self.channel.get_partial_message.return_value = self.partial
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=555))
        self.bot = SimpleNamespace(get_channel=lambda _id: self.channel)
        self.embeds = [discord.Embed(title="x")]

    def run_upsert(self, message_id, bump, recent):
        with patch.object(self.poster, "_find_recent_message", AsyncMock(return_value=recent)):
            return asyncio.run(self.poster.upsert_embed_message(self.bot, 1, message_id, self.embeds, bump=bump))

    def test_new_display_is_sent(self):
        self.assertEqual(self.run_upsert(None, False, None), 555)
        self.channel.send.assert_awaited_once()

    def test_existing_display_is_edited_in_place_without_a_goal(self):
        self.assertEqual(self.run_upsert(42, False, None), 42)
        self.partial.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()

    def test_goal_moves_a_buried_display_to_the_bottom(self):
        self.assertEqual(self.run_upsert(42, True, None), 555)
        self.partial.delete.assert_awaited_once()
        self.channel.send.assert_awaited_once()

    def test_goal_on_a_visible_display_just_edits(self):
        self.assertEqual(self.run_upsert(42, True, object()), 42)
        self.partial.delete.assert_not_awaited()

    def test_missing_display_is_replaced(self):
        self.partial.edit.side_effect = discord.NotFound(MagicMock(status=404), "gone")
        self.assertEqual(self.run_upsert(42, False, None), 555)


class LiveDisplayConfigTests(unittest.TestCase):
    def test_mode_must_be_embeds_or_text(self):
        import json
        from pathlib import Path
        from modules.configuration import ConfigurationError, validate_config

        cfg = json.loads(Path("config.example.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(cfg["operations"]["live_display_mode"], "text")
        for mode in ("embeds", "text"):
            cfg["operations"]["live_display_mode"] = mode
            validate_config(cfg)
        cfg["operations"]["live_display_mode"] = "flash"
        with self.assertRaises(ConfigurationError):
            validate_config(cfg)


if __name__ == "__main__":
    unittest.main()


class MissingPlayerNameTests(unittest.TestCase):
    def test_staff_red_card_and_unknown_scorer_are_labelled(self):
        from utils.event_formatter import display_player_name, format_match_events

        m = match("7", "Lazio", "AS Roma", (1, 1), elapsed=49)
        m["events"] = [
            {"time": {"elapsed": 45, "extra": 4}, "player": {"name": "N/A"}, "team": {"name": "AS Roma"},
             "type": "Card", "detail": "Red Card"},
            {"time": {"elapsed": 31}, "player": {"name": "N/A"}, "team": {"name": "AS Roma"},
             "type": "Goal", "detail": "Normal Goal"},
        ]
        view = live_display.build_view(m)
        self.assertEqual([(e["kind"], e["player"]) for e in view["events"]],
                         [("red", "Coach or bench"), ("goal", "Scorer TBC")])
        card = live_display.render_card(view, flash=False, updated="13:43")
        self.assertIn("🟥 Coach or bench 45+4'", card.fields[1].value)
        self.assertEqual(display_player_name("Donyell Malen"), "Donyell Malen")
        self.assertIn("45+4' - Coach or bench (Red Card) (A)", format_match_events(m["events"], "Lazio", "AS Roma"))
