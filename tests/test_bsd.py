"""Tests for the Bzzoiro (BSD) primary source — parsers run against saved (trimmed) responses."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import fetchers.bsd as bsd
import fetchers.fpl as fpl
from models.match import InjuryStatus, Match, Outcome, PlayerAbsence, TeamStats

_FIXTURES = Path(__file__).parent / "fixtures"
_KICKOFF = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
_LINCOLN, _NORWICH, _WOLVES = 1415, 209, 11
_CHAMPIONSHIP, _LEAGUE_ONE, _SEASON = 12, 86, 1111
_LEAGUES = {
    12: {"id": 12, "name": "Championship", "is_women": False},
    86: {"id": 86, "name": "League One", "is_women": False},
    40: {"id": 40, "name": "Carabao Cup", "is_women": False},
    79: {"id": 79, "name": "Club Friendlies", "is_women": False},
    115: {"id": 115, "name": "Women's Super League", "is_women": True},
}


def _load(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def events() -> list[dict]:
    return _load("bsd_events.json")["results"]


@pytest.fixture(scope="module")
def fixtures() -> list[dict]:
    return _load("bsd_team_fixtures.json")["results"]


@pytest.fixture(scope="module")
def squad() -> dict:
    return _load("bsd_squad.json")


@pytest.fixture(scope="module")
def listed() -> list[dict]:
    return _load("bsd_lineups.json")["unavailable_players"]["home"]


def _match(home: str = "Lincoln", away: str = "Norwich", league: str = "Championship") -> Match:
    return Match(game_number=5, draw_number=4983, home_team=home, away_team=away,
                 league=league, country="England", kickoff=_KICKOFF)


class _FakeCache(dict):
    def set(self, key, value, expire=None):
        self[key] = value


def _fake_api(url: str, params: dict) -> dict | None:
    """Routes a BSD URL to the saved response for it."""
    path = url.removeprefix(bsd._BASE_URL)
    if path == "leagues/":
        return {"results": list(_LEAGUES.values()), "next": None}
    if path == "events/":
        return _load("bsd_events.json")
    if m := re.fullmatch(r"events/(\d+)/lineups/", path):
        league_one = int(m.group(1)) in (224273, 224272)
        return _load("bsd_lineups_league_one.json" if league_one else "bsd_lineups.json")
    if re.fullmatch(r"events/\d+/h2h/", path):
        return _load("bsd_h2h.json")
    if re.fullmatch(r"events/\d+/stats/", path):
        return _load("bsd_stats.json")
    if re.fullmatch(r"teams/\d+/squad/", path):
        return _load("bsd_squad.json") if path == f"teams/{_LINCOLN}/squad/" else {"players": []}
    if re.fullmatch(r"teams/\d+/fixtures/", path):
        return _load("bsd_team_fixtures.json")
    if re.fullmatch(r"leagues/\d+/standings/", path):
        return _load("bsd_standings.json")
    if m := re.fullmatch(r"leagues/\d+/top/(scorers|assists)/", path):
        return _load(f"bsd_top_{m.group(1)}.json")
    if re.fullmatch(r"leagues/\d+/", path):
        return {"current_season": {"start_date": "2026-07-01"}}
    if re.fullmatch(r"referees/\d+/", path):
        return _load("bsd_referee.json")
    return None


@pytest.fixture
def api():
    """BSD with a key, an in-memory cache and saved responses in place of HTTP."""
    with patch.object(bsd, "BSD_API_KEY", "test"), \
         patch.object(bsd, "get_cache", return_value=_FakeCache()), \
         patch.object(bsd, "_get_json", side_effect=_fake_api) as get:
        yield get


# ---------------------------------------------------------------------------
# Fixture resolution
# ---------------------------------------------------------------------------

def test_best_event_matches_coupon_short_names(events):
    ev = bsd.best_event(_match("Lincoln", "Norwich"), events, _LEAGUES)
    assert ev["id"] == 214218
    ev = bsd.best_event(_match("Sheffield U", "Burnley"), events, _LEAGUES)
    assert (ev["home_team"], ev["away_team"]) == ("Sheffield United", "Burnley")
    assert bsd.best_event(_match("Leeds", "Ipswich"), events, _LEAGUES) is None


def test_best_event_skips_womens_and_wrong_day(events):
    womens = {**events[0], "id": 1, "league_id": 115}
    assert bsd.best_event(_match(), [womens], _LEAGUES) is None
    last_month = {**events[0], "id": 2, "event_date": "2026-11-13T14:00:00+00:00"}
    assert bsd.best_event(_match(), [last_month], _LEAGUES) is None


# ---------------------------------------------------------------------------
# Absences — and the "no data is not fully fit" rule
# ---------------------------------------------------------------------------

def test_parse_absences_joins_match_list_with_squad(listed, squad):
    injuries, suspensions = bsd.parse_absences(listed, squad, _KICKOFF, {}, {})
    by_name = {a.player_name: a for a in injuries}
    # three from the match list plus Ladefoged, who is only "doubtful" in the squad
    assert set(by_name) == {"Conor McGrandles", "Ivan Varfolomeev", "Tendayi Darikwa", "Mikkel Ladefoged"}
    assert suspensions == []
    darikwa = by_name["Tendayi Darikwa"]
    assert (darikwa.position, darikwa.status, darikwa.expected_return) == ("DEF", InjuryStatus.OUT, "20 Dec")
    assert darikwa.source == "bsd"
    assert by_name["Mikkel Ladefoged"].status is InjuryStatus.DOUBT
    assert by_name["Mikkel Ladefoged"].position == "FWD"


def test_parse_absences_suspension_return_date_and_top_scorer():
    squad = {"players": [
        {"id": 1, "name": "Banned", "position": "M", "availability": "suspended", "injury_expected_return": None},
        {"id": 2, "name": "Nearly Back", "position": "F", "availability": "injured", "injury_expected_return": "2026-12-12"},
        {"id": 3, "name": "Fit", "position": "G", "availability": "available", "injury_expected_return": None},
    ]}
    listed = [{"id": 2, "name": "Nearly Back", "status": "injured"},
              {"id": 99, "name": "Not In Squad", "status": "injured"}]
    injuries, suspensions = bsd.parse_absences(listed, squad, _KICKOFF, goals={2: 7, 3: 1}, assists={1: 1})
    assert [a.player_name for a in suspensions] == ["Banned"]
    assert suspensions[0].is_top_assister is False            # 1 assist is a tie, not a signal
    assert [a.player_name for a in injuries] == ["Nearly Back", "Not In Squad"]   # most output first
    assert injuries[0].status is InjuryStatus.DOUBT           # due back the day before kickoff
    assert (injuries[0].season_goals, injuries[0].is_top_scorer) == (7, True)
    assert injuries[1].position == ""


def test_league_one_all_available_is_no_data_not_fully_fit():
    """BSD reports League One squads as 32/32 available with an empty list."""
    squad = {"players": [{"id": i, "name": f"P{i}", "position": "D", "availability": "available",
                          "injury_expected_return": None} for i in range(32)]}
    stats = TeamStats(team_name="Peterborough")
    filled = bsd._fill_absences(stats, [], squad, _KICKOFF, {}, {}, league_covered=lambda: False)
    assert filled is False
    assert stats.absences_checked_source == ""     # stays open for the Sofascore snapshot
    assert stats.injuries == [] and stats.suspensions == []


def test_empty_list_in_a_covered_league_is_checked_none_missing():
    stats = TeamStats(team_name="Norwich")
    assert bsd._fill_absences(stats, [], {"players": []}, _KICKOFF, {}, {}, league_covered=lambda: True)
    assert stats.absences_checked_source == "bsd"
    assert stats.injuries == []


def test_league_coverage_probe(events):
    championship = [e for e in events if e["league_id"] == _CHAMPIONSHIP]          # 4 fixtures
    with_list = _load("bsd_lineups.json")
    empty = _load("bsd_lineups_league_one.json")

    with patch.object(bsd, "_lineups", return_value=with_list):
        assert bsd._league_has_absence_data(_CHAMPIONSHIP, championship, {}) is True
    with patch.object(bsd, "_lineups", return_value=empty):
        assert bsd._league_has_absence_data(_CHAMPIONSHIP, championship, {}) is False
    # half the fixtures listing someone is enough; fewer than 4 fixtures is never enough
    with patch.object(bsd, "_lineups", side_effect=[with_list, with_list, empty, empty]):
        assert bsd._league_has_absence_data(_CHAMPIONSHIP, championship, {}) is True
    with patch.object(bsd, "_lineups", return_value=with_list):
        assert bsd._league_has_absence_data(_CHAMPIONSHIP, championship[:3], {}) is False
        assert bsd._league_has_absence_data(None, championship, {}) is False


def test_league_coverage_probe_is_cached_per_league(events):
    cache: dict[int, bool] = {}
    with patch.object(bsd, "_lineups", return_value=_load("bsd_lineups.json")) as lineups:
        bsd._league_has_absence_data(_CHAMPIONSHIP, events, cache)
        calls = lineups.call_count
        bsd._league_has_absence_data(_CHAMPIONSHIP, events, cache)
    assert lineups.call_count == calls


# ---------------------------------------------------------------------------
# Results: form, venue records, schedule
# ---------------------------------------------------------------------------

def test_form_excludes_friendlies_and_keeps_venue(fixtures):
    results = bsd.competitive_results(fixtures, _KICKOFF, _LEAGUES)
    assert all(f["league_id"] != 79 for f in results)
    assert len(results) == 23      # 20 league + 3 cup; 6 friendlies and the unplayed game dropped

    form = bsd.parse_form(results, _LINCOLN, _LEAGUES)
    assert [(r.opponent, r.home_or_away, r.goals_for, r.goals_against) for r in form[:2]] == [
        ("Stoke City", "H", 2, 0), ("Cardiff City", "A", 2, 3),
    ]
    assert [r.result for r in form] == [Outcome.HOME, Outcome.AWAY, Outcome.DRAW, Outcome.AWAY, Outcome.AWAY]
    assert form[0].competition == "Championship"
    assert {r.home_or_away for r in bsd.parse_form(results, _LINCOLN, _LEAGUES, venue="A")} == {"A"}


def test_venue_records_add_up_to_the_table(fixtures):
    results = bsd.competitive_results(fixtures, _KICKOFF, _LEAGUES)
    home = bsd.parse_venue_record(results, _LINCOLN, _CHAMPIONSHIP, _SEASON, "H")
    away = bsd.parse_venue_record(results, _LINCOLN, _CHAMPIONSHIP, _SEASON, "A")
    assert (home.played, home.wins, home.draws, home.losses, home.goals_for, home.goals_against) == (10, 2, 3, 5, 10, 17)
    assert (away.played, away.wins, away.draws, away.losses, away.goals_for, away.goals_against) == (10, 3, 1, 6, 9, 17)
    assert home.points + away.points == 19          # Lincoln's points in the standings fixture
    assert bsd.parse_venue_record(results, _LINCOLN, 999, None, "H") is None


def test_schedule_counts_all_competitions(fixtures):
    sched = bsd.parse_schedule(fixtures, _KICKOFF, _CHAMPIONSHIP, _LEAGUES)
    assert sched.days_since_last_match == 3
    assert sched.last_match_competition == "Championship"
    assert sched.matches_last_14_days == 2
    assert sched.upcoming_big_match == ""

    cup_tie = {"id": 9, "league_id": 40, "status": "notstarted", "event_date": "2026-12-16T19:45:00+00:00",
               "home_team_id": _LINCOLN, "away_team_id": 1, "home_score": None, "away_score": None}
    league_game = {**cup_tie, "id": 10, "league_id": _CHAMPIONSHIP}
    assert bsd.parse_schedule(fixtures + [cup_tie], _KICKOFF, _CHAMPIONSHIP, _LEAGUES).upcoming_big_match == "Carabao Cup in 3d"
    assert bsd.parse_schedule(fixtures + [league_game], _KICKOFF, _CHAMPIONSHIP, _LEAGUES).upcoming_big_match == ""


# ---------------------------------------------------------------------------
# xG
# ---------------------------------------------------------------------------

def test_parse_match_xg_both_perspectives_and_estimate_flag():
    stats = _load("bsd_stats.json")
    assert bsd.parse_match_xg(stats, is_home=True) == (1.15, 0.52, False)
    assert bsd.parse_match_xg(stats, is_home=False) == (0.52, 1.15, False)
    estimated = {"stats": {"home": {"xg": {"actual": 1.0, "estimated": True}},
                           "away": {"xg": {"actual": 2.0, "estimated": False}}}}
    assert bsd.parse_match_xg(estimated, is_home=True) == (1.0, 2.0, True)
    assert bsd.parse_match_xg({"stats": {"home": {}, "away": {}}}, True) is None
    assert bsd.parse_match_xg(None, True) is None


def test_rolling_xg_needs_three_games_and_counts_estimates(fixtures):
    results = bsd.competitive_results(fixtures, _KICKOFF, _LEAGUES)
    est = {"stats": {"home": {"xg": {"actual": 1.0, "estimated": True}},
                     "away": {"xg": {"actual": 2.0, "estimated": False}}}}
    real = _load("bsd_stats.json")

    stats = TeamStats(team_name="Lincoln")
    with patch.object(bsd, "_stats", side_effect=[est, real, real, real, real]):
        assert bsd._fill_rolling_xg(stats, results, _LINCOLN) is True
    profile = stats._xg_profile
    assert (profile.matches_available, profile.estimated_games) == (5, 1)
    assert "1 of 5 xG est." in profile.format_for_prompt()
    assert stats.xg_for_avg == profile.xg_for_5g

    thin = TeamStats(team_name="Lincoln")
    with patch.object(bsd, "_stats", side_effect=[real, real] + [None] * 6):
        assert bsd._fill_rolling_xg(thin, results, _LINCOLN) is False
    assert thin.xg_for_avg is None


def test_season_xg_from_standings_without_xpoints():
    row = bsd._standing_row(_load("bsd_standings.json"), _LINCOLN)
    stats = TeamStats(team_name="Lincoln")
    assert bsd._fill_season_xg(stats, row) is True
    assert (stats.season_played, stats.season_xg_for, stats.season_xg_against) == (20, 23.2, 29.1)
    assert stats.season_xpoints is None

    from analysis.claude_analyst import _format_match_block
    match = _match()
    match.home_stats = stats
    block = _format_match_block(match)          # must not crash on the missing xPts
    assert "season(20g): xGF/g:1.16 xGA/g:1.46" in block and "xPts" not in block


# ---------------------------------------------------------------------------
# H2H and referee
# ---------------------------------------------------------------------------

def test_parse_h2h_keeps_last_five_from_the_coupon_teams_view():
    h2h = _load("bsd_h2h.json")
    match = _match("Wolverhampton", "Millwall")
    rows = bsd.parse_h2h(h2h, match, _WOLVES, _KICKOFF)
    assert len(rows) == 5
    assert (rows[0].date, rows[0].home_team, rows[0].home_goals, rows[0].away_goals) == ("2017-12-26", "Millwall", 2, 2)
    assert (rows[1].home_team, rows[1].away_team, rows[1].home_goals) == ("Wolverhampton", "Millwall", 1)
    assert bsd.parse_h2h({"recent_matches": []}, match, _WOLVES, _KICKOFF) == []


def test_parse_h2h_skips_unplayed_and_future_meetings():
    h2h = {"recent_matches": [
        {"date": "2026-12-13T14:00:00+00:00", "home_team_id": 1, "home_score": None, "away_score": None},
        {"date": "2027-01-01T15:00:00+00:00", "home_team_id": 1, "home_score": 1, "away_score": 0},
    ]}
    assert bsd.parse_h2h(h2h, _match(), 1, _KICKOFF) == []


def test_parse_referee():
    assert bsd.parse_referee(_load("bsd_referee.json")) == ("Lewis Smith", 3.54, 0.08)
    assert bsd.parse_referee(None) == ("", None, None)


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------

def test_enrich_fills_every_field(api):
    match = _match()
    bsd.enrich_with_bsd([match])
    h, a = match.home_stats, match.away_stats

    assert h.absences_checked_source == "bsd" and len(h.injuries) == 4
    assert a.absences_checked_source == "bsd" and len(a.injuries) == 3     # Norwich: match list only
    assert (h.league_position, h.league_points) == (19, 19)
    assert h.home_record.played == 10 and h.away_record.played == 10
    assert h.season_xg_for == 23.2
    assert len(h.form_last5) == 5 and h.schedule.days_since_last_match == 3
    assert h.xg_for_avg is not None
    assert (h.manager_name, a.manager_name) == ("Alan Sheehan", "Philippe Clement")
    assert match.referee == "Lewis Smith" and match.referee_avg_cards == 3.62
    assert len(match.h2h) == 5
    assert h.team_id is None        # team_id drives FotMob crest URLs — BSD ids must not leak in


def test_league_one_game_gets_xg_but_no_injury_or_referee_claim(api):
    match = _match("Peterborough", "Barnsley", league="League One")
    match.kickoff = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
    bsd.enrich_with_bsd([match])
    for stats in (match.home_stats, match.away_stats):
        assert stats.absences_checked_source == "" and not stats.injuries
        assert stats.form_last5                      # results still come through
    assert match.referee == ""


def test_does_not_overwrite_existing_fields(api):
    match = _match()
    kept = PlayerAbsence(player_name="From FPL", position="MID", source="fpl")
    match.home_stats = TeamStats(team_name="Lincoln", league_position=1, league_points=99,
                                 injuries=[kept], absences_checked_source="fpl", manager_name="Someone")
    match.referee = "Existing Ref"
    bsd.enrich_with_bsd([match])
    h = match.home_stats
    assert h.injuries == [kept] and h.absences_checked_source == "fpl"
    assert (h.league_position, h.league_points, h.manager_name) == (1, 99, "Someone")
    assert match.referee == "Existing Ref"
    assert h.home_record is not None             # empty fields are still filled


def test_fpl_backup_respects_bsd_fully_fit():
    match = _match("Arsenal", "Chelsea", league="Premier League")
    match.home_stats = TeamStats(team_name="Arsenal", absences_checked_source="bsd")
    bootstrap = {"teams": [{"id": 1, "name": "Arsenal"}, {"id": 2, "name": "Chelsea"}],
                 "elements": [{"team": 1, "element_type": 3, "web_name": "Odegaard", "status": "i",
                               "chance_of_playing_next_round": 0, "news": "Knee injury"}]}
    with patch.object(fpl, "_fetch_bootstrap", return_value=bootstrap):
        fpl.enrich_with_fpl_absences([match])
    assert match.home_stats.injuries == []
    assert match.home_stats.absences_checked_source == "bsd"


def test_unauthorised_trips_circuit_breaker_and_pipeline_continues():
    resp = MagicMock(status_code=401, headers={"content-type": "application/json"})
    match = _match()
    with patch.object(bsd, "BSD_API_KEY", "test"), \
         patch.object(bsd, "get_cache", return_value=_FakeCache()), \
         patch.object(bsd, "_MIN_INTERVAL_S", 0), \
         patch.object(bsd._SESSION, "get", return_value=resp) as get:
        result = bsd.enrich_with_bsd([match])
    assert result == [match]
    assert get.call_count <= bsd._MAX_CONSECUTIVE_FAILURES
    assert match.home_stats is None or not match.home_stats.absences_checked_source


def test_without_a_key_nothing_is_called():
    with patch.object(bsd, "BSD_API_KEY", ""), patch.object(bsd._SESSION, "get") as get:
        match = _match()
        assert bsd.enrich_with_bsd([match]) == [match]
    get.assert_not_called()
