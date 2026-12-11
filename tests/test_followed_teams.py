import tests.isolation  # noqa: F401  (must stay the first import)

import asyncio
import json
import os
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ["BOT_IGNORE_LOCAL_CONFIG"] = "1"
os.environ.setdefault("API_KEY", "test-api-key")

from tests.regression_helpers import espn_match, reset_api_provider_state


class FollowedTeamConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.base = json.loads(Path("config.example.json").read_text(encoding="utf-8-sig"))
        self.team = {"name": "Arsenal", "espn_id": "359", "api_football_id": "42"}

    def test_defaults_preserve_full_coverage_and_allow_team_only_or_no_coverage(self):
        from modules.configuration import validate_config

        self.assertEqual(self.base["tracking"]["followed_teams"], [])
        validate_config(self.base)
        self.base["tracking"]["tracked_league_ids"] = []
        validate_config(self.base)
        self.base["tracking"]["followed_teams"] = [self.team]
        validate_config(self.base)

    def test_provider_ids_are_validated_independently(self):
        from modules.configuration import ConfigurationError, validate_config

        for field, value in (("espn_id", 359), ("espn_id", "0"), ("espn_id", "0359"),
                             ("api_football_id", True), ("api_football_id", "Arsenal")):
            with self.subTest(field=field, value=value):
                cfg = deepcopy(self.base)
                cfg["tracking"]["followed_teams"] = [{**self.team, field: value}]
                with self.assertRaises(ConfigurationError):
                    validate_config(cfg)
        for teams in ([{**self.team, "name": ""}],
                      [{"name": "Arsenal", "espn_id": None, "api_football_id": None}],
                      [self.team, {**self.team, "api_football_id": "99"}],
                      [self.team, {**self.team, "espn_id": "99"}],
                      [{**self.team, "typo": "42"}]):
            with self.subTest(teams=teams), self.assertRaises(ConfigurationError):
                cfg = deepcopy(self.base)
                cfg["tracking"]["followed_teams"] = teams
                validate_config(cfg)
        # Equal IDs in different namespaces are valid; missing fallback is explicit.
        for api_id in ("359", None):
            cfg = deepcopy(self.base)
            cfg["tracking"]["followed_teams"] = [{**self.team, "api_football_id": api_id}]
            validate_config(cfg)

    def test_local_save_reload_and_restart_config_keep_team_ids_and_cup_catalog(self):
        from modules import configuration

        with tempfile.TemporaryDirectory() as tmp:
            defaults, local = Path(tmp) / "config.json", Path(tmp) / "config.local.json"
            defaults.write_text(json.dumps(self.base), encoding="utf-8")
            local.write_text(json.dumps({"bot": {"name": "Host Bot"}}), encoding="utf-8")
            cfg = configuration.load_effective_config(defaults, local)
            cfg["tracking"]["tracked_league_ids"] = [39]
            cfg["tracking"]["followed_teams"] = [self.team]
            revision = configuration.configuration_revision(configuration.load_effective_config(defaults, local))
            configuration.save_complete_config(cfg, expected_revision=revision, default_path=defaults, local_path=local)
            reloaded = configuration.load_effective_config(defaults, local)
            self.assertEqual(reloaded["bot"]["name"], "Host Bot")
            self.assertEqual(reloaded["tracking"]["followed_teams"], [self.team])
            self.assertEqual(reloaded["tracking"]["tracked_league_ids"], [39])
            self.assertEqual(reloaded["tracking"]["league_slug_map"]["45"], "eng.fa")
            with self.assertRaisesRegex(configuration.ConfigurationError, "changed since"):
                configuration.save_complete_config(self.base, expected_revision=revision, default_path=defaults, local_path=local)
            self.assertEqual(configuration.load_effective_config(defaults, local), reloaded)

    def test_guided_editors_are_exposed_by_configuration_metadata(self):
        from modules.configuration import configuration_catalog

        fields = {field["path"]: field for field in configuration_catalog(self.base)}
        self.assertEqual(fields["tracking.followed_teams"]["editor"], "teams")
        self.assertEqual(fields["tracking.tracked_league_ids"]["editor"], "competitions")



class SpotlightTeamConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.base = json.loads(Path("config.example.json").read_text(encoding="utf-8-sig"))
        self.milan = {"name": "AC Milan", "espn_id": "103", "api_football_id": "489"}
        self.arsenal = {"name": "Arsenal", "espn_id": "359", "api_football_id": "42"}

    def test_spotlight_teams_default_empty_and_validate_like_followed_teams(self):
        from modules.configuration import ConfigurationError, validate_config

        self.assertEqual(self.base["tracking"]["spotlight_teams"], [])
        cfg = deepcopy(self.base)
        cfg["tracking"]["spotlight_teams"] = [self.milan]
        validate_config(cfg)
        for teams in ([{**self.milan, "espn_id": 103}],
                      [{"name": "AC Milan", "espn_id": None, "api_football_id": None}],
                      [self.milan, {**self.milan, "name": "Milan again"}],
                      [{**self.milan, "colour": "red"}]):
            with self.subTest(teams=teams), self.assertRaises(ConfigurationError):
                bad = deepcopy(self.base)
                bad["tracking"]["spotlight_teams"] = teams
                validate_config(bad)

    def test_a_team_may_be_both_followed_and_spotlighted(self):
        from modules.configuration import validate_config

        cfg = deepcopy(self.base)
        cfg["tracking"]["followed_teams"] = [self.milan]
        cfg["tracking"]["spotlight_teams"] = [self.milan]
        validate_config(cfg)

    def test_spotlight_teams_are_always_followed_once(self):
        from modules.configuration import effective_followed_teams

        tracking = {"followed_teams": [self.arsenal], "spotlight_teams": [self.milan, self.arsenal]}
        self.assertEqual(effective_followed_teams(tracking), [self.arsenal, self.milan])
        self.assertEqual(effective_followed_teams({"followed_teams": [], "spotlight_teams": [self.milan]}), [self.milan])

    def test_running_config_follows_spotlight_teams(self):
        import config
        from modules.configuration import effective_followed_teams

        self.assertEqual(config.FOLLOWED_TEAMS, effective_followed_teams(config.tracking_cfg))
        self.assertEqual(config.SPOTLIGHT_TEAMS, config.tracking_cfg["spotlight_teams"])

    def test_spotlight_team_matches_are_selected_outside_tracked_competitions(self):
        from modules import api_provider

        fa_cup_match = {"provider": "espn", "league": {"id": 45},
                        "teams": {"home": {"id": "103"}, "away": {"id": "999"}}}
        with patch.object(api_provider, "TRACKED_LEAGUE_IDS", [39]), \
             patch.object(api_provider, "FOLLOWED_TEAMS", [self.milan]):
            self.assertTrue(api_provider.is_fixture_followed(fa_cup_match))
        with patch.object(api_provider, "TRACKED_LEAGUE_IDS", [39]), \
             patch.object(api_provider, "FOLLOWED_TEAMS", []):
            self.assertFalse(api_provider.is_fixture_followed(fa_cup_match))

class FollowedTeamBehaviorTests(unittest.TestCase):
    def setUp(self):
        from modules import api_provider

        self.provider = api_provider
        self.now = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
        self.team = {"name": "Arsenal", "espn_id": "359", "api_football_id": "42"}
        for name, value in (("TRACKED_LEAGUE_IDS", [39]), ("FOLLOWED_TEAMS", [self.team]), ("_espn_healthy", True)):
            patcher = patch.object(api_provider, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        reset_api_provider_state()
        self.addCleanup(reset_api_provider_state)

    def match(self, fixture_id="cup", league_id=45, team_id="359", provider="espn", side="home", status="NS"):
        match = espn_match(fixture_id=fixture_id, league_id=league_id)
        match["provider"] = provider
        match["teams"][side] = {"id": team_id, "name": "Arsenal"}
        match["fixture"]["date"] = self.now.isoformat()
        match["fixture"]["status"]["short"] = status
        match["goals"] = {"home": 0, "away": 0}
        return match

    def test_home_away_full_coverage_overlap_and_catalog_boundary(self):
        p = self.provider
        for side in ("home", "away"):
            self.assertTrue(p.is_fixture_followed(self.match(side=side)))
        self.assertTrue(p.is_fixture_followed(self.match(league_id=39, team_id="999")))
        self.assertTrue(p.is_fixture_followed(self.match(league_id=39)))
        self.assertFalse(p.is_fixture_followed(self.match(team_id="999")))
        self.assertFalse(p.is_fixture_followed(self.match(league_id=999999)))
        with patch.object(p, "FOLLOWED_TEAMS", []):
            self.assertFalse(p.is_fixture_followed(self.match()))
            self.assertTrue(p.is_fixture_followed(self.match(league_id=39)))
        with patch.object(p, "TRACKED_LEAGUE_IDS", []):
            self.assertTrue(p.is_fixture_followed(self.match()))
            self.assertFalse(p.is_fixture_followed(self.match(league_id=39, team_id="999")))

    def test_provider_namespaces_canonical_aliases_and_names_do_not_change_selection(self):
        api_match = self.match(provider="api_football", team_id="359")
        api_match["canonical_fixture_id"] = "espn-fixture"
        api_match["provider_ids"] = {"espn": "espn-fixture", "api_football": "42"}
        self.assertFalse(self.provider.is_fixture_followed(api_match))
        api_match["teams"]["away"]["id"] = 42
        self.assertTrue(self.provider.is_fixture_followed(api_match))
        with patch.object(self.provider, "FOLLOWED_TEAMS", [{**self.team, "api_football_id": None}]):
            self.assertFalse(self.provider.is_fixture_followed(api_match))
        espn = self.match()
        del espn["provider"]
        self.assertTrue(self.provider.is_fixture_followed(espn))
        self.assertFalse(self.provider.is_fixture_followed(self.match(provider="unknown")))

    def test_display_lifecycle_and_upcoming_share_selection_and_deduplication(self):
        p = self.provider
        selected = self.match()
        other = self.match(fixture_id="ignored", team_id="999")
        league = self.match(fixture_id="league", league_id=39, team_id="999")
        fixtures = [selected, other, league, deepcopy(selected)]
        with patch.object(p, "utc_now", return_value=self.now), \
             patch.object(p, "_get_discovery_scoreboard_for_date", AsyncMock(return_value=fixtures)), \
             patch.object(p, "_get_active_scoreboard_for_date", AsyncMock(return_value=fixtures)):
            for matches in (asyncio.run(p.fetch_day(None)),
                            asyncio.run(p.fetch_relevant_football(None, self.now)),
                            asyncio.run(p.fetch_upcoming_football_schedule(None, self.now, 24))):
                self.assertEqual({m["fixture"]["id"] for m in matches}, {"cup", "league"})
                self.assertEqual(len(matches), 2)

    def test_public_matches_and_daily_summary_exclude_unrelated_cup_matches(self):
        from cogs import matches

        selected = self.match()
        ignored = self.match(fixture_id="ignored", team_id="999")
        ignored["teams"]["home"]["name"] = "Unfollowed Club"

        async def enrich(session, fixtures):
            return fixtures

        with patch.object(self.provider, "utc_now", return_value=self.now), \
             patch.object(matches, "utc_now", return_value=self.now), \
             patch.object(self.provider, "_get_discovery_scoreboard_for_date", AsyncMock(return_value=[selected, ignored])), \
             patch.object(self.provider, "fetch_tennis_day", AsyncMock(return_value=[])), \
             patch.object(self.provider, "enrich_fixtures", side_effect=enrich), \
             patch.object(matches, "_apply_persisted_ft_events", side_effect=lambda fixtures: fixtures):
            football, _, content = asyncio.run(matches.fetch_combined_matches_snapshot(None))
        self.assertEqual([match["fixture"]["id"] for match in football], ["cup"])
        self.assertIn("Arsenal", content)
        self.assertNotIn("Unfollowed Club", content)

    def test_fallback_date_and_live_select_cup_teams_before_alias_work(self):
        p = self.provider
        selected = self.match(provider="api_football", team_id="42", status="1H")
        ignored = self.match(fixture_id="ignored", provider="api_football", team_id="359", status="1H")
        league = self.match(fixture_id="league", league_id=39, provider="api_football", team_id="999", status="1H")
        with patch.object(p, "_espn_healthy", False), \
             patch.object(p, "_should_try_espn_now", return_value=False), \
             patch.object(p.api_client, "is_quota_exceeded_today", return_value=False), \
             patch.object(p.api_client, "fetch_fixtures_by_date", AsyncMock(return_value=[selected, ignored, league])), \
             patch.object(p.api_client, "fetch_live_fixtures", AsyncMock(return_value=[selected, ignored, league])), \
             patch.object(p, "_annotate_api_football_fixtures", side_effect=lambda matches: [{**m, "provider": "api_football"} for m in matches]):
            date = asyncio.run(p.fetch_football_window(None, self.now, self.now, now_utc=self.now))
            live = asyncio.run(p.fetch_live(None, self.now, relevant_matches=[]))
        for matches in (date, live):
            self.assertEqual({m["fixture"]["id"] for m in matches}, {"cup", "league"})

    def test_fallback_client_discovers_cups_outside_full_coverage(self):
        from utils import api_client

        fixtures = [self.match(provider="api_football", team_id="42"), self.match(league_id=999999)]
        with patch.object(api_client, "_make_request", AsyncMock(return_value={"response": fixtures})):
            self.assertEqual(asyncio.run(api_client.fetch_fixtures_by_date(None, "2026-11-04")), [fixtures[0]])
            self.assertEqual(asyncio.run(api_client.fetch_live_fixtures(None)), [fixtures[0]])

    def test_unrelated_live_cups_do_not_trigger_active_refresh_or_scheduler(self):
        from modules import scheduler
        from modules.football_cycle import FootballCycleSnapshot

        selected = self.match(status="1H")
        ignored = self.match(team_id="999", status="1H")
        self.assertEqual(self.provider._active_espn_league_ids({"matches": [ignored]}, self.now), set())
        self.assertEqual(self.provider._active_espn_league_ids({"matches": [ignored, selected]}, self.now), {45})
        with patch.object(scheduler, "expected_ft_due_fixture_ids", return_value=[]):
            for matches, needed in (([ignored], False), ([selected], True)):
                snapshot = FootballCycleSnapshot(self.now, tuple(matches), ())
                decision = asyncio.run(scheduler._football_poll_decision(SimpleNamespace(http_session=None), self.now, snapshot))
                self.assertEqual(decision[0], needed)

    def test_full_discovery_retains_cup_catalog_but_warm_refresh_skips_unselected_live_cups(self):
        p = self.provider
        ignored = self.match(fixture_id="ignored", team_id="999", status="1H")
        summary = {"matches": [ignored], "success_count": len(p.LEAGUE_SLUG_MAP),
                   "failure_count": 0, "succeeded_league_ids": list(p.LEAGUE_SLUG_MAP), "failed_league_ids": []}
        with patch.object(p, "bot_now", return_value=self.now), \
             patch.object(p.espn_client, "fetch_all_leagues_with_summary", AsyncMock(return_value=summary)) as fetch:
            asyncio.run(p._get_cached_scoreboard_for_date(None, "2026-11-04"))
            self.assertIn(45, fetch.await_args.args[1])
            self.assertEqual(p._football_scoreboard_cache["2026-11-04"]["matches"], [ignored])
            fetch.reset_mock()
            asyncio.run(p._get_active_scoreboard_for_date(None, "2026-11-04", self.now))
            fetch.assert_not_awaited()

    def test_saved_ft_work_is_reselected_after_configuration_changes(self):
        from modules import match_state

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for fixture_id, team_id in (("selected", "359"), ("ignored", "999")):
                match = self.match(fixture_id=fixture_id, team_id=team_id, status="1H")
                match["fixture"]["date"] = (self.now - timedelta(hours=3)).isoformat()
                match_state.upsert_fixture_from_match(match, self.now, memory_dir=directory)
            kwargs = {"memory_dir": directory, "fixture_filter": self.provider.is_persisted_fixture_followed}
            self.assertEqual(match_state.expected_ft_due_fixture_ids(self.now, **kwargs), ["selected"])
            self.assertIsNone(match_state.next_unresolved_expected_ft_utc(self.now, **kwargs))
            with patch.object(self.provider, "FOLLOWED_TEAMS", []):
                self.assertEqual(match_state.expected_ft_due_fixture_ids(self.now, **kwargs), [])
            self.assertEqual(len(match_state.load_match_state(directory)["fixtures"]), 2)
            # Reloading persisted JSON has retained the provider-specific selection data.
            state = match_state.get_fixture_state("selected", directory)
            self.assertEqual(state["selection_fixture"]["teams"]["home"]["id"], "359")

    def test_unknown_legacy_ft_identity_waits_for_discovery_under_selective_coverage(self):
        self.assertFalse(self.provider.is_persisted_fixture_followed({"fixture_id": "legacy"}))
        with patch.object(self.provider, "TRACKED_LEAGUE_IDS", list(self.provider.LEAGUE_SLUG_MAP)):
            self.assertTrue(self.provider.is_persisted_fixture_followed({"fixture_id": "legacy"}))

    def test_sleep_planning_ignores_unfollowed_persisted_ft_checks(self):
        from modules import match_state, scheduler

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for fixture_id, team_id, offset in (("selected", "359", 60), ("ignored", "999", 10)):
                match_state.save_match_state({"version": 1, "fixtures": {
                    **match_state.load_match_state(directory)["fixtures"],
                    fixture_id: {"fixture_id": fixture_id, "last_status": "1H",
                                 "expected_ft_utc": (self.now + timedelta(minutes=offset)).isoformat(),
                                 "selection_fixture": self.match(team_id=team_id)},
                }}, memory_dir=directory)
            original = match_state.next_unresolved_expected_ft_utc
            with patch.object(self.provider, "fetch_upcoming_football_schedule", AsyncMock(return_value=[])), \
                 patch.object(match_state, "next_unresolved_expected_ft_utc", side_effect=lambda now, **kwargs: original(now, directory, **kwargs)):
                wake = asyncio.run(scheduler._plan_sleep_until_next_fixture(SimpleNamespace(http_session=None), self.now))
            self.assertEqual(wake, self.now + timedelta(minutes=60))

    def test_ignored_terminal_fixture_does_not_enrich_post_or_update_memory(self):
        from modules import football_memory, ft_handler

        ignored = self.match(team_id="999", status="FT")
        with patch.object(self.provider, "enrich_fixture_events", AsyncMock()) as enrich, \
             patch.object(ft_handler, "post_new_general_message", AsyncMock()) as post, \
             patch.object(ft_handler, "update_match_in_memory", AsyncMock()) as memory, \
             patch.object(football_memory, "load_memory") as load:
            asyncio.run(ft_handler.process_terminal_fixture(SimpleNamespace(http_session=None), ignored))
            result = asyncio.run(football_memory.update_match_in_memory(None, ignored))
        enrich.assert_not_awaited()
        post.assert_not_awaited()
        memory.assert_not_awaited()
        load.assert_not_called()
        self.assertEqual(result["reason"], "not_followed")

    def test_ignored_live_fixture_does_not_enrich_or_post(self):
        from modules import live_loop

        with patch.object(live_loop, "is_silent", return_value=False), \
             patch.object(live_loop, "_cleanup_missing_live_state"), patch.object(live_loop, "prune_live_state"), \
             patch.object(self.provider, "enrich_fixture_events", AsyncMock()) as enrich:
            asyncio.run(live_loop.run_live_loop(SimpleNamespace(http_session=None), matches=[self.match(team_id="999", status="1H")], now_utc=self.now))
            enrich.assert_not_awaited()

    def test_selected_cup_terminal_fixture_posts_and_updates_memory(self):
        from modules import ft_handler

        for provider, team_id in (("espn", "359"), ("api_football", "42")):
            match = self.match(provider=provider, team_id=team_id, status="FT")
            if provider == "api_football":
                match["canonical_fixture_id"] = "espn-cup"
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(self.provider, "enrich_fixture_events", AsyncMock(return_value=match)), \
                 patch.object(ft_handler, "post_new_general_message", AsyncMock(return_value=SimpleNamespace(id=321))) as post, \
                 patch.object(ft_handler, "update_match_in_memory", AsyncMock(return_value={"updated": True})) as memory:
                asyncio.run(ft_handler.process_terminal_fixture(SimpleNamespace(http_session=None), match, now_utc=self.now, memory_dir=Path(tmp)))
            post.assert_awaited_once()
            memory.assert_awaited_once()

    def test_old_results_are_recorded_without_posting(self):
        from datetime import timedelta
        from modules import ft_handler, match_state

        cases = (
            ("finished yesterday", timedelta(hours=20), {"updated": True, "reason": "updated"}, False),
            ("already in football memory", timedelta(hours=2), {"updated": True, "reason": "updated_existing"}, False),
            ("fresh result", timedelta(hours=2), {"updated": True, "reason": "updated"}, True),
        )
        for label, age, memory_result, should_post in cases:
            match = self.match(status="FT")
            match["fixture"]["date"] = (self.now - age).isoformat()
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(self.provider, "enrich_fixture_events", AsyncMock(return_value=match)), \
                 patch.object(ft_handler, "post_new_general_message", AsyncMock(return_value=SimpleNamespace(id=321))) as post, \
                 patch.object(ft_handler, "update_match_in_memory", AsyncMock(return_value=memory_result)):
                asyncio.run(ft_handler.process_terminal_fixture(SimpleNamespace(http_session=None), match, now_utc=self.now, memory_dir=Path(tmp)))
                self.assertEqual(post.await_count, 1 if should_post else 0)
                self.assertTrue(match_state.get_fixture_state("cup", memory_dir=Path(tmp))["ft_announced"])

    def test_explicit_next_team_lookup_is_independent_of_full_coverage(self):
        p = self.provider
        upcoming = self.match()
        upcoming["fixture"]["date"] = "2026-05-03T15:00Z"
        upcoming["fixture"]["status"]["state"] = "pre"
        with patch.object(p, "TRACKED_LEAGUE_IDS", []), patch.object(p, "FOLLOWED_TEAMS", []), \
             patch.object(p.espn_client, "search_team_espn", AsyncMock(return_value=("359", "eng.1", "Arsenal"))), \
             patch.object(p, "utc_now", return_value=datetime(2026, 5, 1, tzinfo=timezone.utc)), \
             patch.object(p.espn_client, "fetch_team_schedule_espn", AsyncMock(return_value=[upcoming])) as fetch:
            found = asyncio.run(p.fetch_next_match_for_team(None, "Arsenal"))
            self.assertEqual(found["query_team_id"], "359")
            self.assertEqual(fetch.await_args.args[1], "359")
            self.assertEqual(fetch.await_count, 1)  # one schedule request, every competition


if __name__ == "__main__":
    unittest.main()
