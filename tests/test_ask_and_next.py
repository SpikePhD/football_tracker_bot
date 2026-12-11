import tests.isolation  # noqa: F401  (must stay the first import)

import asyncio
import json
import os
import unittest
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ["BOT_IGNORE_LOCAL_CONFIG"] = "1"
os.environ.setdefault("API_KEY", "test-api-key")

from cogs import ask as ask_module
from modules import api_provider
from utils import espn_client, team_aliases

MEMORY = {
    "metadata": {},
    "leagues": {
        "135": {"name": "Serie A", "last_updated": "2026-12-11T10:00:00", "standings": [
            {"position": 1, "name": "Lazio", "points": 36, "played": 14, "won": 11, "drawn": 3, "lost": 0, "goals_for": 32, "goals_against": 12},
            {"position": 4, "name": "AC Milan", "points": 33, "played": 14, "won": 10, "drawn": 3, "lost": 1, "goals_for": 30, "goals_against": 14},
        ]},
        "15": {"name": "Club World Cup", "standings": [
            {"position": 1, "name": "AC Milan", "points": 7, "played": 3, "won": 2, "drawn": 1, "lost": 0, "goals_for": 5, "goals_against": 2},
        ]},
    },
    "teams": {
        "103": {"name": "AC Milan", "coach": "Unknown", "last_updated": "2026-12-06T09:30:00",
                "stats": {"wins": 13, "draws": 3, "losses": 4, "goals_for": 41, "goals_against": 23},
                "players": {"Cissè": {"goals": 10}, "Pulisic": {"goals": 6}, "Maignan": {"goals": 0}}},
        "110": {"name": "Internazionale", "players": {}},
        "111": {"name": "Juventus", "players": {}},
    },
}


class TeamAliasTests(unittest.TestCase):
    def test_nicknames_resolve_to_espn_names(self):
        names = [t["name"] for t in MEMORY["teams"].values()]
        self.assertEqual(team_aliases.best_name_match("Milan", names), "AC Milan")
        self.assertEqual(team_aliases.best_name_match("inter", names), "Internazionale")
        self.assertEqual(team_aliases.best_name_match("Juve", names), "Juventus")
        self.assertIsNone(team_aliases.best_name_match("Arsenal", names))
        self.assertEqual(team_aliases.expand("Spurs"), ["Tottenham Hotspur", "Spurs"])

    def test_mentions_in_a_sentence(self):
        names = [t["name"] for t in MEMORY["teams"].values()]
        self.assertEqual(team_aliases.mentioned_names("How is Inter Milan doing?", names), ["Internazionale"])
        self.assertCountEqual(team_aliases.mentioned_names("milan vs juve tonight", names), ["Juventus", "AC Milan"])
        self.assertEqual(team_aliases.mentioned_names("Is that real?", ["Real Madrid"]), [])


class AskDataTests(unittest.TestCase):
    def test_team_text_skips_unknown_coach_and_old_tournament_tables(self):
        text = ask_module._team_text(MEMORY, MEMORY["teams"]["103"])
        self.assertIn("Serie A: position 4, 33 pts", text)
        self.assertNotIn("Club World Cup", text)
        self.assertNotIn("Coach", text)
        self.assertIn("Top scorers, all competitions: Cissè 10, Pulisic 6", text)

    def test_competition_names_and_nicknames(self):
        self.assertEqual(ask_module._league_id_for("Serie A"), 135)
        self.assertEqual(ask_module._league_id_for("epl"), 39)
        self.assertEqual(ask_module._league_id_for("champions league"), 2)
        self.assertIsNone(ask_module._league_id_for("Bundesliga 3"))

    def test_question_context_includes_mentioned_team_and_league_top(self):
        cog = ask_module.Ask(SimpleNamespace(http_session=None))
        context = cog._memory_context("How are Milan doing in Serie A?", MEMORY)
        self.assertIn("AC Milan (bot data", context)
        self.assertIn("Serie A table", context)


class AskSourcesTests(unittest.TestCase):
    def setUp(self):
        self.cog = ask_module.Ask(SimpleNamespace(http_session=None))
        self.run = {"results": {
            "S1": {"domain": "gazzetta.it", "href": "https://gazzetta.it/a", "trusted": True},
            "S2": {"domain": "blog.example", "href": "https://blog.example/b", "trusted": False},
        }, "queries": [], "used_bot_data": False}

    def test_only_cited_results_become_sources(self):
        answer, sources = self.cog._finish("Amorim coaches Milan.\nSOURCES: S2", self.run)
        self.assertEqual(answer, "Amorim coaches Milan.")
        self.assertEqual(sources, "-# Sources: [blog.example](<https://blog.example/b>)")

    def test_inline_marker_is_removed_and_parsed(self):
        answer, sources = self.cog._finish("Modric is 41 years old. SOURCES: S1", self.run)
        self.assertEqual(answer, "Modric is 41 years old.")
        self.assertIn("gazzetta.it", sources)

    def test_unsure_answers_cite_nothing(self):
        self.assertEqual(self.cog._finish("I am not sure.\nSOURCES: S1", self.run), ("I am not sure.", None))

    def test_free_text_marker_is_stripped(self):
        answer, sources = self.cog._finish("Il Milan ha vinto nel 2007. SOURCES: memoria storica.", self.run)
        self.assertEqual(answer, "Il Milan ha vinto nel 2007.")

    def test_bot_data_and_no_sources(self):
        run = {"results": {}, "queries": [], "used_bot_data": True}
        self.assertEqual(self.cog._finish("Lazio are top.\nSOURCES: bot data", run), ("Lazio are top.", "-# Source: bot data"))
        self.assertEqual(self.cog._finish("Milan won in 2007.\nSOURCES: none", {"results": {}, "queries": [], "used_bot_data": False}),
                         ("Milan won in 2007.", None))

    def test_model_written_source_lists_and_stray_punctuation_are_dropped(self):
        answer, sources = self.cog._finish("He is fit.\n.\nSources:\n- https://x.example/1", self.run)
        self.assertEqual(answer, "He is fit.")
        self.assertIn("gazzetta.it", sources)  # nothing cited: fall back to trusted results


class AskSearchTests(unittest.TestCase):
    def setUp(self):
        self.cog = ask_module.Ask(SimpleNamespace(http_session=None))
        self.run = {"results": {}, "queries": [], "used_bot_data": False}
        self.cog._search = lambda q: [{"title": "T", "body": "B", "href": f"https://gazzetta.it/{len(q)}", "domain": "gazzetta.it", "trusted": True}]

    def test_results_get_ids_and_similar_queries_are_not_repeated(self):
        first = asyncio.run(self.cog._web_search("Milan head coach December 2026", self.run))
        self.assertIn("[S1]", first)
        again = asyncio.run(self.cog._web_search("AC Milan head coach December 2026", self.run))
        self.assertIn("You already searched", again)
        self.assertEqual(len(self.run["results"]), 1)

    def test_search_limit(self):
        for query in ("pulisic injury", "juventus coach", "modric age"):
            asyncio.run(self.cog._web_search(query, self.run))
        self.assertIn("Search limit reached", asyncio.run(self.cog._web_search("sinner ranking", self.run)))

    def test_search_drops_relative_links_and_puts_trusted_first(self):
        raw = [{"title": "a", "href": "/go/v1/xyz"}, {"title": "b", "href": "https://blog.example/b"},
               {"title": "c", "href": "https://www.gazzetta.it/c"}]
        cog = ask_module.Ask(SimpleNamespace(http_session=None))

        class FakeDDGS:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def text(self, q, max_results): return raw
            def news(self, q, max_results, timelimit): return [{"title": "n", "url": "https://blog.example/n", "date": "2026-12-09T10:00:00"}]

        with patch.object(ask_module, "DDGS", FakeDDGS):
            results = cog._search("x")
        self.assertEqual([r["href"] for r in results],
                         ["https://www.gazzetta.it/c", "https://blog.example/n", "https://blog.example/b"])
        self.assertEqual(results[1]["date"], "2026-12-09")


class AskLoopTests(unittest.TestCase):
    def test_tool_call_then_answer_and_forced_answer_on_the_last_round(self):
        cog = ask_module.Ask(SimpleNamespace(http_session=None))
        tool_reply = {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "t1", "function": {"name": "get_standings", "arguments": json.dumps({"competition": "Serie A"})}}]}}]}
        answer = {"choices": [{"message": {"content": "Lazio are top.\nSOURCES: bot data"}}]}
        calls = []

        async def fake_post(session, messages, *, tools):
            calls.append(tools)
            return tool_reply if len(calls) == 1 else answer

        cog._post_llm = fake_post
        with patch.object(ask_module, "LLM_API_KEY", "k"), patch.object(ask_module, "load_memory", return_value=MEMORY):
            result = asyncio.run(cog._run_llm("Who is top of Serie A?", deque()))
        self.assertEqual(result, ("Lazio are top.", "-# Source: bot data"))
        self.assertEqual(calls, [True, True])

        calls.clear()

        async def always_tools(session, messages, *, tools):
            calls.append(tools)
            return tool_reply if tools else answer

        cog._post_llm = always_tools
        with patch.object(ask_module, "LLM_API_KEY", "k"), patch.object(ask_module, "load_memory", return_value=MEMORY):
            result = asyncio.run(cog._run_llm("Who is top of Serie A?", deque()))
        self.assertEqual(result[0], "Lazio are top.")
        self.assertEqual(calls[-1], False)  # the last round may not call tools, so it must answer
        self.assertEqual(len(calls), ask_module._MAX_TOOL_ROUNDS + 1)


SCHEDULE_EVENT = {
    "id": "401875028", "date": "2026-12-13T19:45Z", "name": "AC Milan at Napoli",
    "league": {"slug": "ita.1", "abbreviation": "Serie A"},
    "competitions": [{
        "venue": {"fullName": "Stadio Diego Armando Maradona"},
        "status": {"type": {"state": "pre", "name": "STATUS_SCHEDULED", "description": "Scheduled"}},
        "competitors": [
            {"homeAway": "home", "team": {"id": "114", "displayName": "Napoli", "logos": [{"href": "https://logo/114.png"}]}},
            {"homeAway": "away", "team": {"id": "103", "displayName": "AC Milan", "logos": [{"href": "https://logo/103.png"}]}},
        ],
    }],
}
PLAYED_EVENT = {
    "id": "1", "date": "2026-12-10T20:00Z", "name": "Sunderland at AC Milan",
    "league": {"slug": "uefa.europa", "abbreviation": "UEFA Europa League"},
    "competitions": [{
        "status": {"type": {"state": "post", "name": "STATUS_FULL_TIME", "description": "Full Time"}},
        "competitors": [
            {"homeAway": "home", "winner": True, "score": {"value": 3.0, "displayValue": "3"}, "team": {"id": "103", "displayName": "AC Milan"}},
            {"homeAway": "away", "winner": False, "score": {"value": 0.0, "displayValue": "0"}, "team": {"id": "366", "displayName": "Sunderland"}},
        ],
    }],
}


class EspnTeamScheduleTests(unittest.TestCase):
    def setUp(self):
        espn_client._team_schedule_cache.clear()
        espn_client._team_search_cache.clear()

    def test_schedule_events_are_normalized_with_league_venue_and_scores(self):
        upcoming = espn_client._normalize_schedule_event(SCHEDULE_EVENT, {"ita.1": 135})
        self.assertEqual(upcoming["league"], {"id": 135, "name": "Serie A", "slug": "ita.1"})
        self.assertEqual(upcoming["teams"]["away"]["logo"], "https://logo/103.png")
        self.assertEqual(upcoming["fixture"]["venue"], "Stadio Diego Armando Maradona")
        self.assertEqual(upcoming["fixture"]["status"]["state"], "pre")
        played = espn_client._normalize_schedule_event(PLAYED_EVENT, {"uefa.europa": 3})
        self.assertEqual(played["goals"], {"home": 3, "away": 0})
        self.assertEqual(played["fixture"]["status"]["short"], "FT")

    def test_schedule_is_one_request_and_cached(self):
        get = AsyncMock(return_value={"events": [SCHEDULE_EVENT, PLAYED_EVENT]})
        with patch.object(espn_client, "_get_json", get):
            first = asyncio.run(espn_client.fetch_team_schedule_espn(None, "103", fixtures=True))
            asyncio.run(espn_client.fetch_team_schedule_espn(None, "103", fixtures=True))
        self.assertEqual(get.await_count, 1)
        self.assertIn("/all/teams/103/schedule", get.await_args.args[1])
        self.assertEqual([m["fixture"]["id"] for m in first], ["1", "401875028"])  # sorted by date

    def test_search_accepts_untracked_teams_and_prefers_tracked_on_ties(self):
        items = {"items": [
            {"type": "team", "id": "1", "displayName": "Celtic", "defaultLeagueSlug": "sco.1"},
            {"type": "player", "id": "9", "displayName": "Celtic"},
        ]}
        with patch.object(espn_client, "_get_json", AsyncMock(return_value=items)):
            self.assertEqual(asyncio.run(espn_client.search_team_espn(None, "Celtic", {"ita.1"})), ("1", "sco.1", "Celtic"))
        espn_client._team_search_cache.clear()
        tie = {"items": [
            {"type": "team", "id": "2", "displayName": "Arsenal", "defaultLeagueSlug": "aus.1"},
            {"type": "team", "id": "359", "displayName": "Arsenal", "defaultLeagueSlug": "eng.1"},
        ]}
        with patch.object(espn_client, "_get_json", AsyncMock(return_value=tie)):
            self.assertEqual(asyncio.run(espn_client.search_team_espn(None, "Arsenal", {"eng.1"}))[0], "359")

    def test_nickname_is_searched_by_its_full_name(self):
        get = AsyncMock(return_value={"items": [{"type": "team", "id": "367", "displayName": "Tottenham Hotspur", "defaultLeagueSlug": "eng.1"}]})
        with patch.object(espn_client, "_get_json", get):
            found = asyncio.run(espn_client.search_team_espn(None, "Spurs", {"eng.1"}))
        self.assertEqual(found[0], "367")
        self.assertEqual(get.await_args_list[0].args[2]["query"], "Tottenham Hotspur")

    def test_recent_results_newest_first(self):
        with patch.object(api_provider, "find_team", AsyncMock(return_value=("103", "ita.1", "AC Milan"))), \
             patch.object(espn_client, "fetch_team_schedule_espn", AsyncMock(return_value=[
                 espn_client._normalize_schedule_event(dict(PLAYED_EVENT, id="0", date="2026-12-01T20:00Z"), {}),
                 espn_client._normalize_schedule_event(PLAYED_EVENT, {}),
             ])):
            name, matches = asyncio.run(api_provider.fetch_team_matches(None, "Milan", upcoming=False, limit=5))
        self.assertEqual(name, "AC Milan")
        self.assertEqual([m["fixture"]["id"] for m in matches], ["1", "0"])


if __name__ == "__main__":
    unittest.main()


def tennis_match(a, b, winner, sets, *, state="post", start="2026-07-12T13:00Z", event="Wimbledon", round_name="Final"):
    return {"player_a": a, "player_b": b, "winner": winner, "start_time": start, "event_name": event, "round": round_name,
            "status": {"state": state, "short": "FT" if state == "post" else "NS"}, "sets": sets}


class TennisToolTests(unittest.TestCase):
    def setUp(self):
        from utils import espn_tennis_client
        self.client = espn_tennis_client
        for cache in (espn_tennis_client._rankings_cache, espn_tennis_client._profile_cache, espn_tennis_client._range_cache):
            cache.clear()

    def test_scores_read_from_the_winners_side_with_the_losers_tiebreak(self):
        from modules.tennis_display import sets_inline
        final = tennis_match("Alexander Zverev", "Jannik Sinner", "Jannik Sinner",
                             [{"a": 7, "b": 6, "a_tb": 9, "b_tb": 7}, {"a": 3, "b": 6}, {"a": 4, "b": 6}])
        self.assertEqual(sets_inline(final), "7-6⁷ 3-6 4-6")
        self.assertEqual(sets_inline(final, winner_first=True), "6-7⁷ 6-3 6-4")
        text = ask_module._tennis_match_text(final)
        self.assertIn("Jannik Sinner beat Alexander Zverev · 6-7⁷ 6-3 6-4 · Wimbledon · Final", text)

    def test_player_text_says_when_nothing_is_scheduled(self):
        player = {"name": "Carlos Alcaraz", "tour": "ATP", "rank": 3, "points": 7600, "age": 23, "hand": "Right",
                  "live": [], "upcoming": [], "recent": [], "searched_back_to": "2026-06-14", "complete": True,
                  "news": [{"date": "2026-11-29", "headline": "Alcaraz bid for first Davis Cup ends"}]}
        text = ask_module._tennis_player_text(player)
        self.assertIn("ATP no. 3 (7600 pts), age 23, right-handed", text)
        self.assertIn("Upcoming: no match scheduled in the next 14 days", text)
        self.assertIn("No singles results since 2026-06-14.", text)
        self.assertIn("- 2026-11-29: Alcaraz bid for first Davis Cup ends", text)

    def test_range_scoreboard_keeps_every_singles_match_and_skips_doubles(self):
        def comp(a, b):
            return {"id": a, "date": "2026-07-12T13:00Z", "status": {"type": {"state": "post"}},
                    "competitors": [{"athlete": {"displayName": a}, "winner": True, "linescores": [{"value": 6}]},
                                    {"athlete": {"displayName": b}, "linescores": [{"value": 4}]}]}
        payload = {"events": [{"id": "1", "name": "Wimbledon", "groupings": [
            {"grouping": {"slug": "mens-singles"}, "competitions": [comp("Player One", "Player Two")]},
            {"grouping": {"slug": "mens-doubles"}, "competitions": [comp("Pair A", "Pair B")]},
        ]}]}
        with patch.object(self.client, "_get_json", AsyncMock(return_value=payload)) as get:
            matches = asyncio.run(self.client.fetch_singles_matches_in_range(None, "atp", "20260601", "20260731"))
            asyncio.run(self.client.fetch_singles_matches_in_range(None, "atp", "20260601", "20260731"))
        self.assertEqual([(m["player_a"], m["winner"]) for m in matches], [("Player One", "Player One")])
        self.assertEqual(get.await_count, 1)  # cached

    def test_player_lookup_walks_back_a_month_at_a_time_until_it_finds_results(self):
        from datetime import datetime, timezone
        rankings = [{"rank": 2, "points": 7950, "name": "Jannik Sinner", "id": "3623", "tour": "ATP"}]
        old = tennis_match("Alexander Zverev", "Jannik Sinner", "Jannik Sinner", [{"a": 4, "b": 6}])
        ranges = []

        async def fake_range(session, tour, start, end):
            ranges.append((tour, start, end))
            return [old] if len(ranges) == 3 else []

        with patch.object(api_provider, "utc_now", return_value=datetime(2026, 12, 11, tzinfo=timezone.utc)), \
             patch.object(self.client, "fetch_rankings", AsyncMock(side_effect=[rankings, []])), \
             patch.object(self.client, "fetch_player_profile", AsyncMock(return_value={"age": 25, "news": []})), \
             patch.object(self.client, "fetch_singles_matches_in_range", side_effect=fake_range):
            player = asyncio.run(api_provider.fetch_tennis_player(None, "sinner", recent=1))
        self.assertEqual(player["name"], "Jannik Sinner")
        self.assertEqual(player["recent"], [old])
        self.assertEqual(ranges, [("atp", "20261111", "20261225"), ("atp", "20261011", "20261110"), ("atp", "20260910", "20261010")])
        self.assertEqual(player["searched_back_to"], "2026-09-10")

    def test_unknown_player(self):
        with patch.object(self.client, "fetch_rankings", AsyncMock(return_value=[])):
            self.assertIsNone(asyncio.run(api_provider.fetch_tennis_player(None, "Nobody")))
