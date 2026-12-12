"""
Bzzoiro Sports Data (BSD) — primary source for xG, absences, H2H, tables, referee and schedule.

Took over FotMob's slot on 2026-12-12, after FotMob put its JSON endpoints behind
authorisation. Free plan, token auth, 7,500 requests/day (a run uses about 350):
  GET events/?date_from&date_to        → every fixture in a window (resolve ids)
  GET events/{id}/lineups/             → unavailable players for the match
  GET events/{id}/h2h/                 → past meetings
  GET events/{id}/stats/               → team xG of a finished match
  GET teams/{id}/squad/                → positions, availability, expected return
  GET teams/{id}/fixtures/             → results and upcoming games, all competitions
  GET leagues/{id}/standings/          → table with season xG for / against
  GET leagues/{id}/top/{scorers|assists}/
  GET referees/{id}/                   → cards per match

Coverage measured 2026-12-12: Premier League and Championship have everything.
League One and League Two have xG, H2H and results but NO injury or referee data,
and they report it as "all 32 players available" with an empty unavailable list,
which looks exactly like a fit squad. So an empty list only counts as "checked,
none missing" when the league demonstrably has injury data this round
(see _league_has_absence_data). Otherwise the field stays empty = "no data".

Like every source, this module only fills fields that are still empty, so one
failed field falls back alone to the next source.
"""

from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import requests

from config import BSD_API_KEY
from fetchers.team_names import MIN_NAME_SCORE, _name_score
from models.match import (
    FormResult,
    H2HResult,
    InjuryStatus,
    Match,
    Outcome,
    PlayerAbsence,
    ScheduleContext,
    TeamStats,
    VenueRecord,
)
from utils.cache import get_cache
from utils.logger import get_logger

logger = get_logger(__name__)

_BASE_URL = "https://sports.bzzoiro.com/api/v2/"
_TIMEOUT = 30
_MIN_INTERVAL_S = 0.2           # the API allows 25 requests/second; stay far below
_MAX_CONSECUTIVE_FAILURES = 4   # then stop calling BSD for the rest of the run
_PAGE_SIZE = 200                # API maximum
_MAX_PAGES = 10

_TTL_LIVE = 3 * 3600            # fixtures, squads, tables: availability must be fresh
_TTL_STATIC = 7 * 24 * 3600     # league list
_TTL_FINISHED = 60 * 24 * 3600  # stats of finished games never change

_FORM_GAMES = 5
_XG_GAMES = 5
_H2H_MAX = 5
_MAX_KICKOFF_GAP = timedelta(hours=36)
_PROBE_FIXTURES = 8             # fixtures sampled to decide if a league has injury data
_PROBE_MIN_FIXTURES = 4

_POSITIONS = {"G": "GK", "D": "DEF", "M": "MID", "F": "FWD"}

_SESSION = requests.Session()
_SESSION.headers.update({"Accept": "application/json"})

_last_request_at = 0.0
_consecutive_failures = 0


class BSDUnavailable(Exception):
    """Raised once BSD has failed repeatedly — callers skip the remaining calls."""


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _get_json(url: str, params: dict[str, Any]) -> Optional[dict]:
    """One live request. Returns None on any non-200 / non-JSON response."""
    global _last_request_at, _consecutive_failures
    if _consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
        raise BSDUnavailable(f"{_consecutive_failures} consecutive failures")

    wait = _MIN_INTERVAL_S - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()

    try:
        resp = _SESSION.get(
            url, params=params, timeout=_TIMEOUT,
            headers={"Authorization": f"Token {BSD_API_KEY}"},
        )
        content_type = resp.headers.get("content-type", "")
        if resp.status_code != 200 or "json" not in content_type:
            logger.warning("BSD %s %s → HTTP %d (%s)", url, params, resp.status_code, content_type)
            _consecutive_failures += 1
            return None
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning("BSD %s %s failed: %s", url, params, e)
        _consecutive_failures += 1
        return None

    _consecutive_failures = 0
    return data if isinstance(data, dict) else None


def _cached_get(key: str, ttl: int, path: str, params: Optional[dict[str, Any]] = None) -> Optional[dict]:
    store = get_cache()
    value = store.get(key)
    if value is not None:
        return value
    value = _get_json(_BASE_URL + path, params or {})
    if value is not None:
        store.set(key, value, expire=ttl)
    return value


def _cached_list(key: str, ttl: int, path: str, params: dict[str, Any]) -> Optional[list[dict]]:
    """Every row of a paginated list ({count, next, results}). None if the first page fails."""
    store = get_cache()
    rows = store.get(key)
    if rows is not None:
        return rows
    rows = []
    for page in range(_MAX_PAGES):
        data = _get_json(_BASE_URL + path, {**params, "limit": _PAGE_SIZE, "offset": page * _PAGE_SIZE})
        if data is None:
            if page == 0:
                return None
            break
        rows.extend(data.get("results") or [])
        if not data.get("next"):
            break
    store.set(key, rows, expire=ttl)
    return rows


def _leagues() -> dict[int, dict]:
    """league id → {name, is_women}."""
    rows = _cached_list("bsd_leagues", _TTL_STATIC, "leagues/", {}) or []
    return {int(r["id"]): r for r in rows if "id" in r}


def _events_between(date_from: str, date_to: str) -> Optional[list[dict]]:
    return _cached_list(
        f"bsd_events_{date_from}_{date_to}", _TTL_LIVE, "events/",
        {"date_from": date_from, "date_to": date_to},
    )


def _lineups(event_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_lineups_{event_id}", _TTL_LIVE, f"events/{event_id}/lineups/")


def _h2h(event_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_h2h_{event_id}", _TTL_LIVE, f"events/{event_id}/h2h/")


def _stats(event_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_stats_{event_id}", _TTL_FINISHED, f"events/{event_id}/stats/")


def _squad(team_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_squad_{team_id}", _TTL_LIVE, f"teams/{team_id}/squad/")


def _team_fixtures(team_id: int, date_from: str, date_to: str) -> Optional[list[dict]]:
    return _cached_list(
        f"bsd_fixtures_{team_id}_{date_from}_{date_to}", _TTL_LIVE, f"teams/{team_id}/fixtures/",
        {"date_from": date_from, "date_to": date_to},
    )


def _standings(league_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_standings_{league_id}", _TTL_LIVE, f"leagues/{league_id}/standings/")


def _leaders(league_id: int, stat: str) -> Optional[dict]:
    return _cached_get(f"bsd_top_{stat}_{league_id}", _TTL_LIVE, f"leagues/{league_id}/top/{stat}/", {"limit": 50})


def _referee(referee_id: int) -> Optional[dict]:
    return _cached_get(f"bsd_referee_{referee_id}", _TTL_LIVE, f"referees/{referee_id}/")


# ---------------------------------------------------------------------------
# Parsing helpers (pure — unit tested against saved responses)
# ---------------------------------------------------------------------------

def _parse_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _is_friendly(league_id: Any, leagues: dict[int, dict]) -> bool:
    return "friendl" in (leagues.get(league_id) or {}).get("name", "").lower()


def _league_name(league_id: Any, leagues: dict[int, dict]) -> str:
    return (leagues.get(league_id) or {}).get("name", "")


def best_event(match: Match, events: list[dict], leagues: dict[int, dict]) -> Optional[dict]:
    """The fixture in `events` that is this coupon game: both names match, men's, near kickoff."""
    best: Optional[tuple[float, dict]] = None
    for ev in events:
        if (leagues.get(ev.get("league_id")) or {}).get("is_women"):
            continue
        when = _parse_utc(ev.get("event_date"))
        if match.kickoff and when and abs(when - match.kickoff) > _MAX_KICKOFF_GAP:
            continue
        score = min(
            _name_score(match.home_team, ev.get("home_team") or ""),
            _name_score(match.away_team, ev.get("away_team") or ""),
        )
        if score >= MIN_NAME_SCORE and (best is None or score > best[0]):
            best = (score, ev)
    return best[1] if best else None


def competitive_results(fixtures: list[dict], before: datetime, leagues: dict[int, dict]) -> list[dict]:
    """Finished non-friendly games with a score, played before `before`, newest first."""
    out = []
    for f in fixtures:
        when = _parse_utc(f.get("event_date"))
        if (
            f.get("status") != "finished" or when is None or when >= before
            or f.get("home_score") is None or f.get("away_score") is None
            or _is_friendly(f.get("league_id"), leagues)
        ):
            continue
        out.append(f)
    out.sort(key=lambda f: f["event_date"], reverse=True)
    return out


def _to_form_result(f: dict, team_id: int, leagues: dict[int, dict]) -> FormResult:
    is_home = f.get("home_team_id") == team_id
    gf, ga = (f["home_score"], f["away_score"]) if is_home else (f["away_score"], f["home_score"])
    result = Outcome.HOME if gf > ga else Outcome.DRAW if gf == ga else Outcome.AWAY
    return FormResult(
        opponent=(f.get("away_team") if is_home else f.get("home_team")) or "?",
        home_or_away="H" if is_home else "A",
        goals_for=gf, goals_against=ga, result=result,
        competition=_league_name(f.get("league_id"), leagues),
    )


def parse_form(
    results: list[dict], team_id: int, leagues: dict[int, dict], venue: Optional[str] = None,
) -> list[FormResult]:
    form: list[FormResult] = []
    for f in results:
        r = _to_form_result(f, team_id, leagues)
        if venue is None or r.home_or_away == venue:
            form.append(r)
        if len(form) == _FORM_GAMES:
            break
    return form


def parse_venue_record(
    results: list[dict], team_id: int, league_id: Optional[int], season_id: Optional[int], venue: str,
) -> Optional[VenueRecord]:
    """Season record at home ('H') or away ('A') in the match's own league."""
    wins = draws = losses = gf = ga = 0
    for f in results:
        if f.get("league_id") != league_id or (season_id and f.get("season_id") != season_id):
            continue
        is_home = f.get("home_team_id") == team_id
        if is_home != (venue == "H"):
            continue
        scored, conceded = (f["home_score"], f["away_score"]) if is_home else (f["away_score"], f["home_score"])
        gf += scored
        ga += conceded
        wins += scored > conceded
        draws += scored == conceded
        losses += scored < conceded
    played = wins + draws + losses
    if not played:
        return None
    return VenueRecord(played=played, wins=wins, draws=draws, losses=losses,
                       goals_for=gf, goals_against=ga, points=3 * wins + draws)


def parse_schedule(
    fixtures: list[dict], kickoff: datetime, league_id: Optional[int], leagues: dict[int, dict],
) -> Optional[ScheduleContext]:
    """
    Rest days and congestion across ALL competitions. upcoming_big_match flags a
    cup/European game within 4 days (rotation risk), not a routine game in the
    match's own league.
    """
    results = competitive_results(fixtures, kickoff, leagues)
    if not results:
        return None
    last = results[0]
    last_at = _parse_utc(last["event_date"])
    window = kickoff - timedelta(days=14)

    upcoming = ""
    for f in sorted(fixtures, key=lambda f: f.get("event_date") or ""):
        when = _parse_utc(f.get("event_date"))
        if (
            when and kickoff + timedelta(hours=3) < when <= kickoff + timedelta(days=4)
            and f.get("status") != "finished"
            and not _is_friendly(f.get("league_id"), leagues) and f.get("league_id") != league_id
        ):
            days = (when - kickoff).days or 1
            upcoming = f"{_league_name(f.get('league_id'), leagues) or '?'} in {days}d"
            break

    return ScheduleContext(
        days_since_last_match=(kickoff - last_at).days if last_at else None,
        last_match_competition=_league_name(last.get("league_id"), leagues),
        matches_last_14_days=sum(
            1 for f in results if (w := _parse_utc(f["event_date"])) and w >= window
        ),
        upcoming_big_match=upcoming,
    )


def parse_match_xg(stats: Optional[dict], is_home: bool) -> Optional[tuple[float, float, bool]]:
    """(xG for, xG against, estimated) from a finished game's stats. `estimated` is
    True when either side's value is BSD's own estimate, not a reported figure."""
    sides = (stats or {}).get("stats") or {}
    home = (sides.get("home") or {}).get("xg") or {}
    away = (sides.get("away") or {}).get("xg") or {}
    if home.get("actual") is None or away.get("actual") is None:
        return None
    estimated = bool(home.get("estimated") or away.get("estimated") or (stats or {}).get("xg_estimated"))
    h, a = float(home["actual"]), float(away["actual"])
    return (h, a, estimated) if is_home else (a, h, estimated)


def _standing_row(standings: Optional[dict], team_id: int) -> Optional[dict]:
    return next((r for r in (standings or {}).get("standings") or [] if r.get("team_id") == team_id), None)


def _leader_values(leaders: Optional[dict], team_id: int) -> dict[int, int]:
    """player id → value for one team, from a league leaderboard."""
    return {
        r["player_id"]: int(r.get("value") or 0)
        for r in (leaders or {}).get("leaders") or []
        if r.get("team_id") == team_id and "player_id" in r
    }


def _expected_return(value: Optional[str]) -> str:
    """'2026-12-20' → '20 Dec'."""
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return ""


def parse_absences(
    listed: list[dict], squad: Optional[dict], kickoff: Optional[datetime],
    goals: dict[int, int], assists: dict[int, int],
) -> tuple[list[PlayerAbsence], list[PlayerAbsence]]:
    """
    (injuries, suspensions) for one team: the match's unavailable list joined with
    every squad player not marked "available" (the squad has doubtful players and
    return dates the match list lacks).

    An empty result is NOT proof of a fit squad — the caller decides that from
    the league's coverage.
    """
    players = {p["id"]: p for p in (squad or {}).get("players") or [] if "id" in p}
    merged: dict[Any, dict] = {}
    for p in players.values():
        if p.get("availability") not in (None, "", "available"):
            merged[p["id"]] = {
                "name": p.get("name"), "status": p.get("availability"),
                "return": p.get("injury_expected_return"), "position": p.get("position"),
            }
    for u in listed:
        info = players.get(u.get("id"), {})
        entry = merged.setdefault(u.get("id") or u.get("name"), {
            "name": u.get("name"), "return": info.get("injury_expected_return"),
            "position": info.get("position"),
        })
        entry["status"] = u.get("status") or entry.get("status")   # the match list is the fresher one

    # A "top scorer" on 1 goal is one of many tied — not a signal
    top_goals = max(goals.values(), default=0)
    top_assists = max(assists.values(), default=0)
    top_goals = top_goals if top_goals >= 2 else -1
    top_assists = top_assists if top_assists >= 2 else -1

    ranked: list[tuple[int, PlayerAbsence, bool]] = []
    for pid, e in merged.items():
        g, a = goals.get(pid, 0), assists.get(pid, 0)
        status_text = (e.get("status") or "").lower()
        status = InjuryStatus.DOUBT if status_text == "doubtful" else InjuryStatus.OUT
        back = _parse_utc(e.get("return"))
        if status is InjuryStatus.OUT and back and kickoff and back <= kickoff and status_text != "suspended":
            status = InjuryStatus.DOUBT   # due back before kickoff, but still listed
        absence = PlayerAbsence(
            player_name=e.get("name") or "Unknown",
            position=_POSITIONS.get(e.get("position") or "", ""),
            status=status,
            season_goals=g, season_assists=a,
            is_top_scorer=g == top_goals, is_top_assister=a == top_assists,
            source="bsd",
            expected_return=_expected_return(e.get("return")),
        )
        ranked.append((g + a, absence, status_text == "suspended"))

    ranked.sort(key=lambda r: r[0], reverse=True)
    return [a for _, a, banned in ranked if not banned], [a for _, a, banned in ranked if banned]


def parse_h2h(h2h: Optional[dict], match: Match, home_id: int, kickoff: Optional[datetime]) -> list[H2HResult]:
    """Played meetings, newest first. BSD gives no competition name."""
    out: list[H2HResult] = []
    for m in (h2h or {}).get("recent_matches") or []:
        when = _parse_utc(m.get("date"))
        if when is None or m.get("home_score") is None or m.get("away_score") is None:
            continue
        if kickoff and when >= kickoff:
            continue
        was_home = m.get("home_team_id") == home_id
        out.append(H2HResult(
            date=when.date().isoformat(),
            home_team=match.home_team if was_home else match.away_team,
            away_team=match.away_team if was_home else match.home_team,
            home_goals=int(m["home_score"]), away_goals=int(m["away_score"]),
        ))
    out.sort(key=lambda r: r.date, reverse=True)
    return out[:_H2H_MAX]


def parse_referee(ref: Optional[dict]) -> tuple[str, Optional[float], Optional[float]]:
    """(name, yellows per match, reds per match)."""
    if not ref or not ref.get("name"):
        return "", None, None

    def num(key: str) -> Optional[float]:
        return round(float(ref[key]), 2) if ref.get(key) is not None else None

    return ref["name"], num("avg_yellow_per_match"), num("avg_red_per_match")


def lineup_has_absences(lineups: Optional[dict]) -> bool:
    listed = (lineups or {}).get("unavailable_players") or {}
    return bool(listed.get("home") or listed.get("away"))


# ---------------------------------------------------------------------------
# League injury coverage — an empty list is only "fully fit" in a covered league
# ---------------------------------------------------------------------------

def _league_has_absence_data(league_id: Optional[int], events: list[dict], cache: dict[int, bool]) -> bool:
    """
    True when at least half of up to 8 of the league's fixtures in the window list
    at least one unavailable player. Leagues BSD doesn't track return empty lists
    for every team; with fewer than 4 fixtures to judge by, assume no coverage.
    """
    if league_id is None:
        return False
    if league_id not in cache:
        sample = [e for e in events if e.get("league_id") == league_id][:_PROBE_FIXTURES]
        with_data = sum(1 for e in sample if lineup_has_absences(_lineups(int(e["id"]))))
        cache[league_id] = len(sample) >= _PROBE_MIN_FIXTURES and with_data * 2 >= len(sample)
        logger.info(
            "BSD injury coverage, %s: %d of %d fixtures list absences → %s",
            league_id, with_data, len(sample), "covered" if cache[league_id] else "NO DATA",
        )
    return cache[league_id]


# ---------------------------------------------------------------------------
# Field fillers — each fills one field only if empty, and fails alone
# ---------------------------------------------------------------------------

def _fill(field: str, coverage: Counter, fn: Callable[[], bool]) -> None:
    try:
        if fn():
            coverage[field] += 1
    except BSDUnavailable:
        raise
    except Exception as e:
        logger.warning("BSD: %s failed: %s", field, e)


def _fill_absences(
    stats: TeamStats, listed: list[dict], squad: Optional[dict], kickoff: Optional[datetime],
    goals: dict[int, int], assists: dict[int, int], league_covered: Callable[[], bool],
) -> bool:
    if stats.injuries or stats.suspensions or stats.absences_checked_source:
        return False
    injuries, suspensions = parse_absences(listed, squad, kickoff, goals, assists)
    if not injuries and not suspensions and not league_covered():
        return False   # no data — NOT "fully fit"; leave it for the next source
    stats.injuries, stats.suspensions = injuries, suspensions
    stats.absences_checked_source = "bsd"
    return True


def _fill_table(stats: TeamStats, row: Optional[dict], results: list[dict], team_id: int,
                league_id: Optional[int], season_id: Optional[int]) -> bool:
    filled = False
    if row and stats.league_position is None:
        stats.league_position, stats.league_points = row.get("position"), row.get("pts")
        filled = True
    if stats.home_record is None:
        stats.home_record = parse_venue_record(results, team_id, league_id, season_id, "H")
        filled |= stats.home_record is not None
    if stats.away_record is None:
        stats.away_record = parse_venue_record(results, team_id, league_id, season_id, "A")
        filled |= stats.away_record is not None
    return filled


def _fill_season_xg(stats: TeamStats, row: Optional[dict]) -> bool:
    if stats.season_xg_for is not None or not row:
        return False
    if row.get("xgf") is None or row.get("xga") is None or not row.get("xg_games"):
        return False
    stats.season_played = int(row["xg_games"])
    stats.season_xg_for = round(float(row["xgf"]), 2)
    stats.season_xg_against = round(float(row["xga"]), 2)
    return True   # BSD has no expected points: season_xpoints stays None


def _fill_form(stats: TeamStats, results: list[dict], team_id: int, leagues: dict[int, dict]) -> bool:
    if stats.form_last5:
        return False
    stats.form_last5 = parse_form(results, team_id, leagues)
    if not stats.form_last5_home_only:
        stats.form_last5_home_only = parse_form(results, team_id, leagues, venue="H")
    if not stats.form_last5_away_only:
        stats.form_last5_away_only = parse_form(results, team_id, leagues, venue="A")
    return bool(stats.form_last5)


def _fill_schedule(stats: TeamStats, fixtures: list[dict], kickoff: Optional[datetime],
                   league_id: Optional[int], leagues: dict[int, dict]) -> bool:
    if stats.schedule is not None or kickoff is None:
        return False
    stats.schedule = parse_schedule(fixtures, kickoff, league_id, leagues)
    return stats.schedule is not None


def _fill_rolling_xg(stats: TeamStats, results: list[dict], team_id: int) -> bool:
    """Last-5 xG from finished games' stats (cached long — they never change)."""
    if stats.xg_for_avg is not None:
        return False
    from fetchers.xg_collector import TeamXGProfile

    xgf: list[float] = []
    xga: list[float] = []
    gf: list[int] = []
    ga: list[int] = []
    estimated = 0
    for f in results[: _XG_GAMES + 3]:   # a few spare: some cup games have no xG
        if not f.get("has_xg"):
            continue
        is_home = f.get("home_team_id") == team_id
        xg = parse_match_xg(_stats(int(f["id"])), is_home)
        if xg is None:
            continue
        xgf.append(xg[0])
        xga.append(xg[1])
        estimated += xg[2]
        gf.append(f["home_score"] if is_home else f["away_score"])
        ga.append(f["away_score"] if is_home else f["home_score"])
        if len(xgf) == _XG_GAMES:
            break
    if len(xgf) < 3:
        return False

    n = len(xgf)
    profile = TeamXGProfile(
        team_name=stats.team_name, matches_available=n,
        xg_for_5g=round(sum(xgf) / n, 2), xg_against_5g=round(sum(xga) / n, 2),
        goals_for_5g=round(sum(gf) / n, 2), goals_against_5g=round(sum(ga) / n, 2),
        estimated_games=estimated,
    )
    stats.xg_for_avg, stats.xg_against_avg = profile.xg_for_5g, profile.xg_against_5g
    stats._xg_profile = profile
    return True


def _fill_manager(stats: TeamStats, coach: Optional[dict]) -> bool:
    if stats.manager_name or not (coach or {}).get("name"):
        return False
    stats.manager_name = coach["name"]
    return True


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

_FIELDS = (
    "absences", "xg_5g", "season_xg", "table", "form", "schedule", "manager", "h2h", "referee",
)
_PER_TEAM = {"absences", "xg_5g", "season_xg", "table", "form", "schedule", "manager"}


def _season_start(event: dict, kickoff: datetime) -> str:
    league = _cached_get(f"bsd_league_{event.get('league_id')}", _TTL_STATIC, f"leagues/{event.get('league_id')}/")
    start = ((league or {}).get("current_season") or {}).get("start_date")
    return start or (kickoff - timedelta(days=150)).date().isoformat()


def _enrich_match(
    match: Match, event: dict, events: list[dict], leagues: dict[int, dict],
    coverage: Counter, absence_coverage: dict[int, bool],
) -> None:
    event_id = int(event["id"])
    league_id, season_id = event.get("league_id"), event.get("season_id")
    kickoff = match.kickoff or _parse_utc(event.get("event_date"))
    lineups = _lineups(event_id)
    listed = (lineups or {}).get("unavailable_players") or {}
    standings = _standings(int(league_id)) if league_id else None
    try:
        scorers = _leaders(int(league_id), "scorers") if league_id else None
        assisters = _leaders(int(league_id), "assists") if league_id else None
    except BSDUnavailable:
        raise
    except Exception as e:   # only costs the goals/assists tags on absences
        logger.warning("BSD: league leaderboards failed: %s", e)
        scorers = assisters = None

    for side in ("home", "away"):
        attr = f"{side}_stats"
        stats: Optional[TeamStats] = getattr(match, attr)
        if stats is None:
            stats = TeamStats(team_name=match.home_team if side == "home" else match.away_team)
            setattr(match, attr, stats)

        team_id = event.get(f"{side}_team_id")
        if team_id is None:
            continue
        team_id = int(team_id)
        # stats.team_id is left alone: the renderer uses it for FotMob crest URLs.

        fixtures: list[dict] = []
        if kickoff:
            fixtures = _team_fixtures(
                team_id, _season_start(event, kickoff), (kickoff + timedelta(days=5)).date().isoformat(),
            ) or []
        results = competitive_results(fixtures, kickoff, leagues) if kickoff else []
        row = _standing_row(standings, team_id)

        _fill("absences", coverage, lambda: _fill_absences(
            stats, listed.get(side) or [], _squad(team_id), kickoff,
            _leader_values(scorers, team_id), _leader_values(assisters, team_id),
            lambda: lineups is not None and _league_has_absence_data(league_id, events, absence_coverage),
        ))
        _fill("table", coverage, lambda: _fill_table(stats, row, results, team_id, league_id, season_id))
        _fill("season_xg", coverage, lambda: _fill_season_xg(stats, row))
        _fill("form", coverage, lambda: _fill_form(stats, results, team_id, leagues))
        _fill("schedule", coverage, lambda: _fill_schedule(stats, fixtures, kickoff, league_id, leagues))
        _fill("xg_5g", coverage, lambda: _fill_rolling_xg(stats, results, team_id))
        _fill("manager", coverage, lambda: _fill_manager(stats, event.get(f"{side}_coach")))

    def _fill_h2h() -> bool:
        if match.h2h:
            return False
        match.h2h = parse_h2h(_h2h(event_id), match, int(event["home_team_id"]), kickoff)
        return bool(match.h2h)

    def _fill_referee() -> bool:
        if match.referee or not event.get("referee_id"):
            return False   # no referee id = no data; the field stays empty
        match.referee, yellows, reds = parse_referee(_referee(int(event["referee_id"])))
        match.referee_yellows_avg, match.referee_reds_avg = yellows, reds
        if yellows is not None:
            match.referee_avg_cards = round(yellows + (reds or 0), 2)
        return bool(match.referee)

    _fill("h2h", coverage, _fill_h2h)
    _fill("referee", coverage, _fill_referee)


def enrich_with_bsd(matches: list[Match]) -> list[Match]:
    """
    Fill every field BSD has, per field and only where still empty. Later
    fetchers fill whatever is left. Logs a coverage line so gaps are visible.
    """
    global _consecutive_failures
    _consecutive_failures = 0
    if not BSD_API_KEY:
        logger.warning("BSD_API_KEY not set — skipping Bzzoiro (primary source). Backups only.")
        return matches

    coverage: Counter = Counter()
    resolved = 0
    kickoffs = [m.kickoff for m in matches if m.kickoff]

    try:
        events: list[dict] = []
        if kickoffs:
            events = _events_between(
                (min(kickoffs) - timedelta(days=2)).date().isoformat(),
                (max(kickoffs) + timedelta(days=2)).date().isoformat(),
            ) or []
        leagues = _leagues()
        absence_coverage: dict[int, bool] = {}
        for match in matches:
            event = best_event(match, events, leagues)
            if event is None:
                logger.warning("BSD: no fixture found for game %d %s vs %s",
                               match.game_number, match.home_team, match.away_team)
                continue
            resolved += 1
            try:
                _enrich_match(match, event, events, leagues, coverage, absence_coverage)
            except BSDUnavailable:
                raise
            except Exception as e:
                logger.warning("BSD: game %d failed: %s", match.game_number, e)
    except BSDUnavailable as e:
        logger.error("BSD unreachable (%s) — remaining fields fall back to backup sources", e)

    teams, games = 2 * len(matches), len(matches)
    parts = [f"fixtures {resolved}/{games}"] + [
        f"{f} {coverage[f]}/{teams if f in _PER_TEAM else games}" for f in _FIELDS
    ]
    log = logger.info if resolved == games else logger.warning
    if not resolved and matches:
        log = logger.error
    log("BSD coverage: %s", " | ".join(parts))
    return matches
