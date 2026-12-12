"""Tests for the send guard: a week with thin data goes to the owner only, never to subscribers."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import main
from models.match import Match, PlayerAbsence, TeamStats


def _matches(with_xg: int, with_absences: int, games: int = 13) -> list[Match]:
    """`games` matches whose first `with_xg` / `with_absences` teams have that data."""
    out = []
    for i in range(games):
        m = Match(game_number=i + 1, draw_number=4983, home_team=f"H{i}", away_team=f"A{i}",
                  league="Championship", country="England",
                  kickoff=datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc))
        for side, n in (("home_stats", 2 * i), ("away_stats", 2 * i + 1)):
            ts = TeamStats(team_name=f"T{n}")
            if n < with_xg:
                ts.xg_for_avg, ts.xg_against_avg = 1.2, 1.1
            if n < with_absences:
                ts.absences_checked_source = "bsd"
            setattr(m, side, ts)
        out.append(m)
    return out


def test_healthy_week_is_not_thin():
    assert main.thin_data_reason(_matches(with_xg=26, with_absences=22)) is None
    assert main.thin_data_reason(_matches(with_xg=13, with_absences=13)) is None   # exactly half passes


def test_thin_week_names_what_is_missing():
    assert main.thin_data_reason(_matches(with_xg=0, with_absences=8)) == (
        "xG for only 0/26 teams; absences known for only 8/26 teams"
    )
    assert main.thin_data_reason(_matches(with_xg=12, with_absences=26)) == "xG for only 12/26 teams"
    assert main.thin_data_reason(_matches(with_xg=26, with_absences=12)) == "absences known for only 12/26 teams"


def test_a_listed_injury_counts_as_known_absences_and_missing_stats_do_not():
    matches = _matches(with_xg=26, with_absences=12)
    matches[12].away_stats.injuries = [PlayerAbsence(player_name="X", position="DEF")]   # the 13th known team
    assert main.thin_data_reason(matches) is None
    matches[0].home_stats = None
    assert main.thin_data_reason(matches) == "absences known for only 12/26 teams"
    assert main.thin_data_reason([]) == "no matches"


def _run(matches: list[Match], tmp_path, monkeypatch, owner: str = "owner@example.com", **kwargs) -> MagicMock:
    """run_pipeline with every external step stubbed; returns the send_newsletter mock."""
    monkeypatch.setattr(main, "NEWSLETTERS_DIR", tmp_path)
    monkeypatch.setattr(main, "PREDICTIONS_DIR", tmp_path)
    monkeypatch.setattr(main, "OWNER_EMAIL", owner)
    report = MagicMock()
    with patch.object(main, "get_current_draw_number", return_value=4983), \
         patch.object(main, "evaluate_last_week", return_value=None), \
         patch.object(main, "fetch_current_coupon", return_value=(4983, matches)), \
         patch.object(main, "enrich_matches", return_value=matches), \
         patch.object(main, "fetch_all_match_news", return_value=matches), \
         patch.object(main, "analyse_matches", return_value=report), \
         patch.object(main, "optimise_coupon", return_value=report), \
         patch.object(main, "render_newsletter", return_value=("Stryktipset #4983", "<p>html</p>")), \
         patch.object(main, "save_predictions") as save, \
         patch("preview.save_snapshot"), \
         patch.object(main, "send_newsletter", return_value=1) as send:
        main.run_pipeline(**kwargs)
    assert save.called        # predictions are saved either way, so scheduled re-runs skip
    return send


def test_thin_week_is_held_and_sent_to_the_owner_only(tmp_path, monkeypatch):
    send = _run(_matches(with_xg=0, with_absences=8), tmp_path, monkeypatch)
    send.assert_called_once_with(
        "[HOLD – thin data] Stryktipset #4983", "<p>html</p>", recipients=["owner@example.com"],
    )


def test_force_does_not_bypass_the_guard(tmp_path, monkeypatch):
    send = _run(_matches(with_xg=0, with_absences=8), tmp_path, monkeypatch, force=True)
    assert send.call_args.kwargs == {"recipients": ["owner@example.com"]}


def test_healthy_week_goes_to_everyone(tmp_path, monkeypatch):
    send = _run(_matches(with_xg=26, with_absences=22), tmp_path, monkeypatch)
    send.assert_called_once_with("Stryktipset #4983", "<p>html</p>")


def test_allow_thin_sends_to_everyone(tmp_path, monkeypatch):
    send = _run(_matches(with_xg=0, with_absences=8), tmp_path, monkeypatch, allow_thin=True)
    send.assert_called_once_with("Stryktipset #4983", "<p>html</p>")


def test_held_week_without_an_owner_address_sends_nothing(tmp_path, monkeypatch):
    send = _run(_matches(with_xg=0, with_absences=0), tmp_path, monkeypatch, owner="")
    send.assert_not_called()
