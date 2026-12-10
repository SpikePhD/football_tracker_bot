import tests.isolation  # noqa: F401  (must stay the first import)

import unittest

from utils.espn_client import ESPN_STANDINGS_BASE, _normalize_standings


def _entry(team_id, name, **stats):
    return {
        "team": {"id": team_id, "displayName": name},
        "stats": [{"name": key, "value": value} for key, value in stats.items()],
    }


ARSENAL = _entry(
    "359", "Arsenal", rank=1.0, points=31.0, gamesPlayed=14.0, wins=9.0, ties=4.0,
    losses=1.0, pointsFor=21.0, pointsAgainst=11.0, pointDifferential=10.0,
)


class EspnStandingsTests(unittest.TestCase):
    def test_standings_use_the_apis_v2_endpoint(self):
        # /apis/site/v2/.../standings returns 404; /apis/v2/... serves the tables.
        self.assertEqual(ESPN_STANDINGS_BASE, "https://site.api.espn.com/apis/v2/sports/soccer")

    def test_single_table_league_maps_current_stat_names(self):
        data = {"children": [{"name": "Premier League", "standings": {"entries": [ARSENAL]}}]}
        self.assertEqual(_normalize_standings(data), [{
            "team_id": "359", "name": "Arsenal", "position": 1, "points": 31, "played": 14,
            "won": 9, "drawn": 4, "lost": 1, "goals_for": 21, "goals_against": 11,
            "goal_difference": 10,
        }])

    def test_group_stage_entries_are_labelled_by_group(self):
        data = {"children": [
            {"name": "Group A", "standings": {"entries": [ARSENAL]}},
            {"name": "Group B", "standings": {"entries": [_entry("83", "Barcelona", rank=1.0, points=6.0)]}},
        ]}
        rows = _normalize_standings(data)
        self.assertEqual([(row["name"], row["group"]) for row in rows], [("Arsenal", "Group A"), ("Barcelona", "Group B")])

    def test_each_table_is_sorted_by_position(self):
        data = {"children": [{"name": "League", "standings": {"entries": [
            _entry("2", "Second", rank=2.0), _entry("0", "Unranked"), ARSENAL,
        ]}}]}
        self.assertEqual([row["name"] for row in _normalize_standings(data)], ["Arsenal", "Second", "Unranked"])

    def test_competition_without_a_table_returns_empty_list(self):
        data = {"id": "2192", "name": "Coppa Italia", "season": {"year": 2026}, "seasons": []}
        self.assertEqual(_normalize_standings(data), [])

    def test_legacy_flat_layout_and_stat_names_still_parse(self):
        legacy = _entry("100", "Milan", rank="2", points="60", matchesPlayed="25", draws="3",
                        goalsFor="40", goalsAgainst="20", goalDifferential="20")
        row = _normalize_standings({"standings": [legacy]})[0]
        self.assertEqual((row["position"], row["played"], row["drawn"], row["goal_difference"]), (2, 25, 3, 20))


if __name__ == "__main__":
    unittest.main()
