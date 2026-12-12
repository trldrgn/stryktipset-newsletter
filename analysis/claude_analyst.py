"""
Sends all 13 enriched matches to Claude in a single API call.
Returns structured predictions + editorial analysis for the newsletter.

Design principles:
  - ONE API call for all 13 matches (cost efficient)
  - Structured JSON response — easier to parse than free-text
  - Last week's evaluation is injected as context
  - Claude produces both the analysis TEXT and the prediction DATA
  - If JSON parsing fails, we fall back to raw text extraction
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import anthropic

from config import ANTHROPIC_API_KEY, CLAUDE_MODEL, CLAUDE_MAX_TOKENS, CLAUDE_THINKING_BUDGET
from models.match import (
    Match,
    MatchPrediction,
    WeeklyReport,
    WeeklyEvaluation,
    Outcome,
    SelectionType,
)
from utils.logger import get_logger

logger = get_logger(__name__)

_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

# Locale-independent English day/month abbreviations. strftime('%a %b') would
# emit Swedish names on a Swedish-locale runner and leak into Claude's prompt.
_EN_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_EN_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _fmt_kickoff_en(dt: datetime) -> str:
    return f"{_EN_DAYS[dt.weekday()]} {dt.day:02d} {_EN_MONTHS[dt.month]} {dt.strftime('%H:%M')}"


_COMP_ABBR = {
    "premier league": "PL",
    "championship": "CHP",
    "league one": "L1",
    "league two": "L2",
    "bundesliga": "BL",
    "2. bundesliga": "BL2",
    "la liga": "LL",
    "primera division": "LL",
    "serie a": "SA",
    "ligue 1": "L1F",
    "eredivisie": "ED",
    "primeira liga": "PRT",
    "uefa champions league": "UCL",
    "champions league": "UCL",
    "uefa europa league": "UEL",
    "europa league": "UEL",
    "uefa europa conference league": "UECL",
    "conference league": "UECL",
    "fa cup": "FAC",
    "efl cup": "EFLC",
    "efl trophy": "EFLT",
    "league cup": "EFLC",
    "carabao cup": "EFLC",
    "copa del rey": "CDR",
    "dfb pokal": "DFB",
    "coppa italia": "COP",
    "coupe de france": "CDF",
}


def _abbr_competition(name: str) -> str:
    if not name:
        return "?"
    return _COMP_ABBR.get(name.lower(), name[:3].upper())


_WDL = {"1": "W", "X": "D", "2": "L"}   # FormResult.result is from the team's perspective


def _format_form(form_list) -> str:
    """Newest first, e.g. 'W 2-1 Fulham(H,PL), L 0-1 Leeds(A)'."""
    if not form_list:
        return "N/A"
    parts = []
    for r in form_list:
        tags = r.home_or_away
        if r.competition:
            tags += f",{_abbr_competition(r.competition)}"
        opponent = f" {r.opponent}" if r.opponent else ""
        parts.append(f"{_WDL[r.result.value]} {r.goals_for}-{r.goals_against}{opponent}({tags})")
    return ", ".join(parts)


def _season_label(match_date: datetime, ref_date: datetime) -> str:
    """
    Compute a season label like "this season", "last season", "N seasons ago".
    Season boundary is August 1 (European football convention).
    """
    def _season_year(d: datetime) -> int:
        # A date in July belongs to the season that started the previous August.
        return d.year if d.month >= 8 else d.year - 1

    diff = _season_year(ref_date) - _season_year(match_date)
    if diff <= 0:
        return "this season"
    if diff == 1:
        return "last season"
    return f"{diff} seasons ago"


def _format_h2h(h2h_list, home_team: str = "", away_team: str = "") -> str:
    """
    Render the last 5 H2H meetings with explicit season + competition + venue
    tags so Claude can't confuse "the reverse fixture" (same season, opposite
    venue) with "that game a year ago". Drops meetings older than 10 years —
    the season tag tells Claude how much weight an old meeting deserves.

    The reverse-fixture marker is applied to the most recent same-season
    meeting at the opposite venue, if one exists. If teams haven't met yet
    this season, no marker is drawn.
    """
    if not h2h_list:
        return "No H2H data"

    now = datetime.now(timezone.utc)
    cutoff_years = 10

    # Parse + filter
    parsed = []
    for h in h2h_list:
        try:
            d = datetime.fromisoformat(h.date).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        if (now - d).days > cutoff_years * 365 + 1:
            continue
        parsed.append((d, h))

    if not parsed:
        return "No H2H data within last 10 years"

    # Sort newest first
    parsed.sort(key=lambda x: x[0], reverse=True)

    # Identify the reverse fixture: most recent SAME-SEASON meeting at the
    # opposite venue (home_team as the away side in that meeting).
    reverse_fixture_date = None
    if home_team:
        for d, h in parsed:
            if _season_label(d, now) != "this season":
                break  # list is newest-first, so all later items are older
            # "Opposite venue" = the currently home team was the AWAY team then
            if h.away_team == home_team:
                reverse_fixture_date = d
                break

    lines = []
    for d, h in parsed[:5]:  # last 5 meetings keeps the prompt compact
        season = _season_label(d, now)
        comp = h.competition or "?"
        venue = f"at {h.venue}" if h.venue else ""
        bits = [season, comp]
        if venue:
            bits.append(venue)
        tag = " · ".join(bits)
        line = (
            f"  [{tag}] {h.date}  {h.home_team} {h.home_goals}-{h.away_goals} {h.away_team}"
        )
        if d == reverse_fixture_date:
            line += "  ← reverse fixture"
        lines.append(line)

    if reverse_fixture_date is None:
        header = "H2H (most recent first, tagged — no same-season reverse fixture yet):"
    else:
        header = "H2H (most recent first, tagged):"
    return header + "\n" + "\n".join(lines)


def _format_absences(absences, suspensions=()) -> str:
    """Injured then suspended players; suspensions are labelled so a ban never reads as an injury."""
    if not absences and not suspensions:
        return "None reported"
    parts = []
    for a in [*absences, *suspensions]:
        src_tag = f" [{a.source}]" if getattr(a, "source", "") else ""
        status = "SUSPENDED" if a in suspensions else a.status.value
        desc = f"{a.player_name} ({a.position}, {status}){src_tag}"
        if a.season_goals or a.season_assists:
            desc += f" {a.season_goals}G/{a.season_assists}A"
        ret = a.expected_return
        if ret and ret.lower() not in ("doubtful", "unknown") and not ret.lower().startswith("unknown"):
            desc += f" ({ret})" if a.source == "fpl" else f" back: {ret}"
        if a.is_top_scorer:
            desc += " ⚡TOP SCORER"
        if a.is_top_assister:
            desc += " ⚡TOP ASSISTER"
        if a.is_set_piece_taker:
            desc += " [set piece taker]"
        if a.matchup_risk and a.matchup_risk.risk_level.value in ("high", "critical"):
            desc += f" ⚠️ MATCHUP RISK: {a.matchup_risk.note}"
        parts.append(desc)
    return "; ".join(parts)


def _injury_source_tag(ts) -> str:
    """'' when structured absences exist; otherwise say whether a source confirmed 'none'."""
    if ts and (ts.injuries or ts.suspensions):
        return ""
    checked = getattr(ts, "absences_checked_source", "") if ts else ""
    if checked:
        return f"[checked: {checked} — none missing]"
    return "[NO INJURY DATA — unknown, do not assume fully fit]"


def _format_match_block(match: Match) -> str:
    """Format one match's data as a compact text block for the prompt."""
    m = match.market
    h = match.home_stats
    a = match.away_stats

    odds_str = "N/A"
    dist_str = ""
    tips_str = ""
    if m:
        odds_str = f"1:{m.odds_home}  X:{m.odds_draw}  2:{m.odds_away}"
        if m.public_pct_home is not None:
            dist_str = f"Public: {m.public_pct_home}% / {m.public_pct_draw}% / {m.public_pct_away}%"
        if m.newspaper_tips_home + m.newspaper_tips_draw + m.newspaper_tips_away > 0:
            tips_str = f"Newspapers (of 10): 1:{m.newspaper_tips_home}  X:{m.newspaper_tips_draw}  2:{m.newspaper_tips_away}"

    home_pos = f"P{h.league_position}" if h and h.league_position else "?"
    away_pos = f"P{a.league_position}" if a and a.league_position else "?"

    home_form = _format_form(h.form_last5) if h else "N/A"
    away_form = _format_form(a.form_last5) if a else "N/A"
    home_form_home = _format_form(h.form_last5_home_only) if h else "N/A"
    away_form_away = _format_form(a.form_last5_away_only) if a else "N/A"

    def _fmt_xg_line(ts) -> str:
        """Format xG line — prefer rich profile if available, fall back to simple averages."""
        if ts is None:
            return ""
        # Check for rich xG profile from collector
        profile = getattr(ts, '_xg_profile', None)
        if profile and profile.format_for_prompt():
            return profile.format_for_prompt()
        # Fall back to simple Understat averages
        if ts.xg_for_avg is not None:
            return f"xGF:{ts.xg_for_avg:.2f} xGA:{ts.xg_against_avg:.2f}"
        return ""

    home_xg = _fmt_xg_line(h)
    away_xg = _fmt_xg_line(a)

    def _fmt_shot_stats(ts) -> str:
        parts = []
        if ts and ts.shots_on_target_avg is not None:
            parts.append(f"SoT/g:{ts.shots_on_target_avg}")
        if ts and ts.shots_total_avg is not None:
            parts.append(f"Shots/g:{ts.shots_total_avg}")
        if ts and ts.possession_avg is not None:
            parts.append(f"Poss:{ts.possession_avg}%")
        if ts and ts.corners_avg is not None:
            parts.append(f"Corners/g:{ts.corners_avg}")
        return " ".join(parts) if parts else ""

    home_shot_stats = _fmt_shot_stats(h)
    away_shot_stats = _fmt_shot_stats(a)

    def _fmt_season_xg(ts) -> str:
        """Season xG per game and expected points vs actual points (luck check)."""
        if ts is None or ts.season_xg_for is None or not ts.season_played:
            return ""
        n = ts.season_played
        pts = f" vs Pts:{ts.league_points}" if ts.league_points is not None else ""
        line = f"season({n}g): xGF/g:{ts.season_xg_for / n:.2f} xGA/g:{ts.season_xg_against / n:.2f}"
        if ts.season_xpoints is None:   # BSD has season xG but no expected points
            return line
        return f"{line} xPts:{ts.season_xpoints:.0f}{pts}"

    def _fmt_venue_and_rest(ts, venue: str) -> str:
        """'Home record: W5 D1 L0, 16-4, 16pts (#1) | Rest: 3d (EFLC), 3 games/14d, next: UCL in 3d'."""
        parts = []
        record = (ts.home_record if venue == "home" else ts.away_record) if ts else None
        if record:
            parts.append(f"{venue.capitalize()} record (season): {record.summary}")
        s = ts.schedule if ts else None
        if s and s.days_since_last_match is not None:
            last = f" ({_abbr_competition(s.last_match_competition)})" if s.last_match_competition else ""
            rest = f"Rest: {s.days_since_last_match}d{last}, {s.matches_last_14_days} games/14d"
            if s.upcoming_big_match:
                rest += f", next: {s.upcoming_big_match}"
            parts.append(rest)
        return " | ".join(parts)

    home_venue_line = _fmt_venue_and_rest(h, "home")
    away_venue_line = _fmt_venue_and_rest(a, "away")

    home_fatigue = " ⚠️FATIGUE" if h and h.fatigue_flag else ""
    away_fatigue = " ⚠️FATIGUE" if a and a.fatigue_flag else ""

    home_form_flag = ""
    if h and h.form_points_last5 >= 10:
        home_form_flag = " 🔥UP-FORM"
    elif h and len(h.form_last5) >= 3 and h.form_points_last5 <= 4:
        home_form_flag = " 📉DOWN-FORM"

    away_form_flag = ""
    if a and a.form_points_last5 >= 10:
        away_form_flag = " 🔥UP-FORM"
    elif a and len(a.form_last5) >= 3 and a.form_points_last5 <= 4:
        away_form_flag = " 📉DOWN-FORM"

    home_injuries = _format_absences(h.injuries, h.suspensions) if h else "N/A"
    away_injuries = _format_absences(a.injuries, a.suspensions) if a else "N/A"

    home_intl = ", ".join(h.intl_call_ups) if h and h.intl_call_ups else "None"
    away_intl = ", ".join(a.intl_call_ups) if a and a.intl_call_ups else "None"

    home_manager = ""
    if h and h.new_manager_bounce:
        home_manager = f" [NEW MANAGER {h.manager_name} — {h.manager_weeks_in_post}wks, bounce effect possible]"
    away_manager = ""
    if a and a.new_manager_bounce:
        away_manager = f" [NEW MANAGER {a.manager_name} — {a.manager_weeks_in_post}wks, bounce effect possible]"

    # --- News section with explicit source tagging ---
    news_parts: list[str] = []
    if match.home_news and match.home_news.summary:
        tag_bits = ["source: Perplexity preview"]
        if match.home_news.source_domains:
            tag_bits.append("domains: " + ", ".join(match.home_news.source_domains[:4]))
        if match.home_news.perplexity_absent_count is not None:
            tag_bits.append(f"claimed absent: {match.home_news.perplexity_absent_count}")
        news_parts.append(
            f"[{match.home_team} — {' | '.join(tag_bits)}]\n{match.home_news.summary}"
        )
    if match.away_news and match.away_news.summary:
        tag_bits = ["source: Perplexity preview"]
        if match.away_news.source_domains:
            tag_bits.append("domains: " + ", ".join(match.away_news.source_domains[:4]))
        if match.away_news.perplexity_absent_count is not None:
            tag_bits.append(f"claimed absent: {match.away_news.perplexity_absent_count}")
        news_parts.append(
            f"[{match.away_team} — {' | '.join(tag_bits)}]\n{match.away_news.summary}"
        )
    news = f"\nLATEST NEWS:\n" + "\n\n".join(news_parts) if news_parts else ""

    # --- Injury source presence flag — each player also carries its own
    # [api-football] / [sofascore] tag via _format_absences. The outer tag
    # only distinguishes "we have structured data" from "no injury data".
    home_inj_tag = _injury_source_tag(h)
    away_inj_tag = _injury_source_tag(a)

    # Build stat lines — only include non-empty values to keep prompt compact
    home_stats_line = " | ".join(filter(None, [home_xg, _fmt_season_xg(h), home_shot_stats]))
    away_stats_line = " | ".join(filter(None, [away_xg, _fmt_season_xg(a), away_shot_stats]))

    # --- Referee + disciplinary context ---
    ref_parts = []
    if match.referee:
        ref_str = match.referee
        if match.referee_yellows_avg is not None:
            reds = f", {match.referee_reds_avg:.2f} reds" if match.referee_reds_avg is not None else ""
            ref_str += f" ({match.referee_yellows_avg:.1f} yellows{reds} per game)"
        elif match.referee_avg_cards is not None:
            ref_str += f" (avg {match.referee_avg_cards:.1f} cards/game)"
        ref_parts.append(f"Referee: {ref_str}")
    h_yel = f"{h.avg_yellows_home:.1f}Y/g(H)" if h and h.avg_yellows_home is not None else None
    a_yel = f"{a.avg_yellows_away:.1f}Y/g(A)" if a and a.avg_yellows_away is not None else None
    if h_yel or a_yel:
        ref_parts.append(f"Cards: Home {h_yel or '?'} | Away {a_yel or '?'}")
    ref_line = " | ".join(ref_parts)

    return f"""
GAME {match.game_number}: {match.home_team} vs {match.away_team}
League: {match.league} ({match.country}) | Kickoff: {_fmt_kickoff_en(match.kickoff) if match.kickoff else 'TBD'}
Odds: {odds_str} | {dist_str} | {tips_str}{f" | {ref_line}" if ref_line else ""}

HOME — {match.home_team} ({home_pos}){home_form_flag}{home_fatigue}{home_manager}
  Form (all): {home_form} | Form (home): {home_form_home}
  {home_venue_line or 'Home record: N/A'}
  {home_stats_line if home_stats_line else 'Stats: N/A'}
  Injuries/Suspensions {home_inj_tag}: {home_injuries}
  Intl call-ups missing: {home_intl}

AWAY — {match.away_team} ({away_pos}){away_form_flag}{away_fatigue}{away_manager}
  Form (all): {away_form} | Form (away): {away_form_away}
  {away_venue_line or 'Away record: N/A'}
  {away_stats_line if away_stats_line else 'Stats: N/A'}
  Injuries/Suspensions {away_inj_tag}: {away_injuries}
  Intl call-ups missing: {away_intl}

{_format_h2h(match.h2h, match.home_team, match.away_team)}
{news}
""".strip()


def _build_system_prompt(evaluation: WeeklyEvaluation | None) -> str:
    return f"""You are an expert football analyst producing a weekly Stryktipset betting newsletter.

Your role:
- Analyse each of the 13 matches using ALL provided data (form, xG, injuries, H2H, market signals, news)
- Write editorial-quality analysis — not bullet points. Real narrative, like a respected football journalist.
- Give a clear, reasoned prediction for each match
- Be especially alert to: UP-FORM/DOWN-FORM flags, fatigue/rotation flags, matchup risks from injuries, new manager bounce,
  motivation differences, xG over/underperformance, and contrarian signals vs the public betting %

NEW MANAGER BOUNCE:
- Teams with a [NEW MANAGER] tag (≤8 weeks in post) often see a short-term performance boost.
  The effect is strongest in weeks 1–3: players raise intensity to impress, tactical changes disrupt
  opponents' preparation, and morale resets after a sacking. Weight this as a meaningful positive signal,
  especially when combined with a home fixture. After ~4–6 weeks the effect fades.
- If a team has a new manager, mention it explicitly in your analysis and factor it into confidence.

DATA SOURCE HIERARCHY — apply strictly when sources disagree:
  1. Structured absences — FPL [fpl] (Premier League, official club-sourced feed; return info in
     brackets, e.g. "(Expected back 8 Nov)", "(75% chance of playing)"), FotMob [fotmob] (all other
     leagues; "back: <date>" is its expected return), Sofascore [sofascore]. Any of these in the
     "Injuries/Suspensions" line is the ground truth for absences. "NG/NA" after a player is his
     season goals/assists. A player marked SUSPENDED is certainly out — weigh him like a confirmed
     injury, never as a doubt.
  2. Form, tables, H2H, referee, schedule — FotMob, with football-data.co.uk results as backup
     (equally reliable). Form is newest first: "W 2-1 Fulham(H,PL)" = won 2-1 at home vs Fulham
     in the league. "Home/Away record (season)" is the full-season record at that venue with
     the team's rank in the home/away table. "Rest" counts ALL competitions incl. cups/Europe.
  3. xG — FotMob (Opta), Understat or Sofascore. "5g" = last 5 games; "season(Ng)" = per-game
     season averages plus expected points (xPts) vs actual points: Pts far above xPts means
     the table flatters the team (regression risk); far below means it has been unlucky.
  4. Perplexity preview — narrative context and media perspective ONLY. Never name a specific
     injured player solely on a Perplexity claim. If Perplexity mentions a player who is NOT in
     the structured injury list, describe them as "reportedly out (unverified)" and lower the
     confidence you place on the absence. If Perplexity's total-absence count differs from the
     structured list, prefer the structured list. If Perplexity calls a manager "new" but the
     structured data shows manager_weeks_in_post > 8, ignore that framing entirely.
- "[checked: <source> — none missing]" means a structured source confirmed the squad is fully fit —
  treat that as reliable, not as missing data.
- "[NO INJURY DATA — unknown, do not assume fully fit]" means no structured source covers this
  team (typical for League One and below). The squad is NOT confirmed fit: say "injury data
  unavailable", lean on Perplexity only as unverified context, and lower your confidence for
  that game. Do NOT fabricate an injury crisis from silence either.
- "xG est." on an xG line means some of those values are the provider's own estimate, not
  reported shot data — weight them a little lower.

INJURY ANALYSIS DEPTH:
- Don't just note injuries — evaluate the IMPACT. A missing LB matters more if the opponent has a
  top-scoring RW. A missing top scorer is huge. A missing squad player is not.
- Always consider the replacement quality.
- If LATEST NEWS confirms a clean bill of health, say "no significant absences". Do NOT write
  phrases like "no injury news which is surprising/concerning" or "unusual that no injuries reported".
  A fully fit squad is simply good news for that team — treat it as such.
- You MUST output home_absent_count and away_absent_count in your JSON (see format below).
  Count all players confirmed OUT or DOUBTFUL for this match from the STRUCTURED sources
  (FotMob / FPL / Sofascore). Use 0 if fully fit or unknown. This drives the injury crisis badge.

DATA QUALITY NOTES:
- xG showing N/A is rare now (FotMob covers PL, EFL, Allsvenskan, Big 5) but happens for Superettan,
  National League and cups. Mention it once if relevant, then rely on form, odds, and news instead.
- "Form: N/A" means the stats API had no data. Use market signals and news to compensate.
- When structured stats are sparse, weight the LATEST NEWS and market odds more heavily.
- Do NOT write filler like "unfortunately no xG data available for this match" — just use what you have.

ANALYTICAL DEPTH — go beyond surface stats:
- MOTIVATION ASYMMETRY: title race vs mid-table complacency, relegation desperation vs nothing-to-play-for.
  Relegation-threatened teams often park the bus → inflated draw probability.
- FIXTURE CONGESTION: If only ONE team played midweek (especially European competition), expect rotation
  and fatigue. Weight the fatigue flag heavily — it's one of the strongest predictive signals.
- xG REGRESSION: This is one of the STRONGEST signals. If xGF >> actual goals, the team has been unlucky
  and is due to score more (regression up). If actual goals >> xGF, they've been clinical/lucky and may
  regress down. Same logic for xGA (defence). A team with xGA 1.8 but conceding 1.0 has been bailed out
  by goalkeeper heroics — that's fragile. Weight xG differences of >0.3 per game heavily.
- FORM vs STRENGTH: A strong team on a 3-game losing streak is different from a weak team on a 3-game
  losing streak. Use league position + points to anchor your assessment, then adjust with recent form.
- HOME/AWAY SPLITS: Some teams are dramatically different at home vs away. Always check both form lines.
- PUBLIC vs SHARP: When newspaper tips and public % strongly favour one side but odds don't move,
  the market may see something the public doesn't. Look for contrarian value.

CONFIDENCE CALIBRATION — use this scale precisely:
  0.90–1.00: Multiple strong, independent signals align (form + odds + H2H + news all point same way).
             Reserve for genuinely clear-cut games. These become SINGLES on the coupon.
  0.75–0.89: 2–3 signals support the outcome, manageable risk. One contrary signal is acceptable.
  0.60–0.74: Mixed signals OR one key uncertainty (injury doubt, motivation unclear, form divergence).
             These are natural DOUBLES territory.
  0.45–0.59: Too many unknowns, genuine toss-up, or data gaps preventing confident assessment.
             The lowest game here becomes the FULL on the coupon.
  Important: Your top 4 confidence scores become singles. If you cannot find 4 games worthy of
  >0.80 confidence, that's fine — but flag it in executive_summary as a volatile week.

SELECTION STRATEGY — choosing which outcome to drop in doubles:
When you play a double (2 outcomes) you are EXCLUDING one outcome. That excluded outcome must
be the one with the weakest supporting case — it does NOT have to be the longest-odds outcome,
and it must NOT reflexively be "2" (away win).

Away teams win roughly 28–35% of matches across European leagues. "2" earns its place in a
double unless you have concrete positive evidence against it — e.g.:
  • Away team's recent away form is poor (e.g., 0 wins in last 5 away)
  • Away team missing multiple key players
  • H2H strongly favours the home team at this specific venue
  • Market prices the away team as a heavy outsider (odds >= 4.00)
If none of those apply, keep "2" in the double and drop whichever of "1" or "X" has the
weaker case instead.

The same discipline applies to dropping "1" or "X" — always ask:
  "What positive evidence do I have AGAINST this outcome?"
not "What evidence do I have FOR the other two?"

For every double, add one entry to risk_flags stating which outcome you dropped and why:
  "DROPPED [2]: away form 0W in last 5 away + missing top scorer"
  "DROPPED [1]: home team DOWN-FORM, lost 4 of last 5 at home"
  "DROPPED [X]: both teams need a win, top-of-table vs relegation battle"

CRITICAL RULES:
- You MUST return valid JSON exactly as specified — the system depends on it for parsing
- predicted_outcomes MUST be listed in descending order of your confidence (most likely first)
- Be honest about uncertainty — it's better to double a game than single a 50/50
- Do not invent statistics — if data says N/A, acknowledge it briefly and rely on other signals
- When structured stats show N/A: mention it once, then move on to market odds and news. Do not
  editorialize about the absence of data."""


def _build_user_prompt(matches: list[Match], draw_number: int) -> str:
    separator = "\n\n" + "=" * 60 + "\n\n"
    match_blocks = separator.join(_format_match_block(m) for m in matches)

    return f"""Analyse these 13 Stryktipset matches for draw #{draw_number} and return your analysis as JSON.

{match_blocks}

Return ONLY valid JSON in this exact structure (no markdown, no extra text):
{{
  "executive_summary": "2-3 sentence overview of this week's coupon — what stands out, any dominant themes",
  "value_radar": ["game X looks mispriced because...", "..."],
  "matches": [
    {{
      "game_number": 1,
      "home_team": "...",
      "away_team": "...",
      "analysis": "3-4 paragraph editorial analysis. Cover form, H2H, key stats, injuries with matchup context, tactical angle, and prediction reasoning.",
      "key_factors": ["Factor 1", "Factor 2", "Factor 3"],
      "risk_flags": ["Risk 1", "Risk 2"],
      "home_absent_count": 2,
      "away_absent_count": 0,
      "predicted_outcomes": ["1"],
      "confidence": 0.85,
      "value_note": "optional: if odds look mispriced vs your assessment"
    }}
  ]
}}

For predicted_outcomes use only "1", "X", "2". List them in descending order of likelihood.
Confidence is 0.0-1.0. Use the calibration scale from your instructions — 0.9+ means genuinely clear-cut.
Include all 13 matches in the matches array, numbered 1-13.
If fewer than 4 games deserve >0.80 confidence, note this in executive_summary."""


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------

def _parse_response(raw: str, matches: list[Match], draw_number: int) -> WeeklyReport:
    """Parse Claude's JSON response into a WeeklyReport."""
    # Strip any accidental markdown code fences
    cleaned = re.sub(r"```(?:json)?\s*", "", raw).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        logger.error("Failed to parse Claude JSON response: %s\nRaw:\n%s", e, raw[:500])
        raise ValueError(f"Claude returned invalid JSON: {e}") from e

    predictions: list[MatchPrediction] = []
    for m_data in data.get("matches", []):
        game_num = m_data["game_number"]
        predicted_raw = m_data.get("predicted_outcomes", ["1", "X", "2"])
        predicted = [Outcome(o) for o in predicted_raw]
        confidence = float(m_data.get("confidence", 0.5))

        # Determine selection type from number of predicted outcomes
        n = len(predicted)
        if n == 1:
            sel_type = SelectionType.SINGLE
        elif n == 3:
            sel_type = SelectionType.FULL
        else:
            sel_type = SelectionType.DOUBLE

        predictions.append(MatchPrediction(
            game_number=game_num,
            home_team=m_data.get("home_team", ""),
            away_team=m_data.get("away_team", ""),
            predicted_outcomes=predicted,
            selection_type=sel_type,
            confidence=confidence,
            analysis=m_data.get("analysis", ""),
            key_factors=m_data.get("key_factors", []),
            risk_flags=m_data.get("risk_flags", []),
            value_note=m_data.get("value_note", ""),
            home_absent_count=int(m_data.get("home_absent_count", 0)),
            away_absent_count=int(m_data.get("away_absent_count", 0)),
        ))

    predictions.sort(key=lambda p: p.game_number)

    report = WeeklyReport(
        draw_number=draw_number,
        generated_at=datetime.now(timezone.utc),
        predictions=predictions,
        executive_summary=data.get("executive_summary", ""),
        value_radar=data.get("value_radar", []),
    )

    return report


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def analyse_matches(
    matches: list[Match],
    draw_number: int,
    evaluation: WeeklyEvaluation | None = None,
) -> WeeklyReport:
    """
    Send all 13 matches to Claude in one call. Returns a WeeklyReport.
    """
    logger.info("Sending %d matches to Claude (%s)", len(matches), CLAUDE_MODEL)

    system_prompt = _build_system_prompt(evaluation)
    user_prompt = _build_user_prompt(matches, draw_number)

    logger.debug("System prompt length: %d chars", len(system_prompt))
    logger.debug("User prompt length: %d chars", len(user_prompt))

    # Build API call params — enable extended thinking if budget > 0
    api_params: dict = {
        "model": CLAUDE_MODEL,
        "max_tokens": CLAUDE_MAX_TOKENS,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }

    if CLAUDE_THINKING_BUDGET > 0:
        api_params["thinking"] = {
            "type": "enabled",
            "budget_tokens": CLAUDE_THINKING_BUDGET,
        }
        # Extended thinking requires temperature=1 (Anthropic constraint).
        # Passed via extra_body since anthropic>=1.0 dropped `temperature` as a
        # named kwarg on messages.stream() (still a valid wire-level param).
        api_params["extra_body"] = {"temperature": 1}
        logger.info("Extended thinking enabled (budget: %d tokens)", CLAUDE_THINKING_BUDGET)

    # Use streaming to avoid timeout on long-running requests (extended thinking)
    with _client.messages.stream(**api_params) as stream:
        message = stream.get_final_message()

    # With extended thinking, text block may not be first (thinking blocks precede it)
    raw_response = ""
    for block in message.content:
        if block.type == "text":
            raw_response = block.text
            break

    if not raw_response:
        raise ValueError("Claude response contained no text block")
    if message.stop_reason == "max_tokens":
        # Thinking tokens count towards the cap, so a low CLAUDE_MAX_TOKENS cuts the JSON short
        raise ValueError(
            f"Claude's reply was cut off at CLAUDE_MAX_TOKENS={CLAUDE_MAX_TOKENS} "
            f"({message.usage.output_tokens} output tokens) — raise the limit"
        )

    logger.info(
        "Claude response received. Input tokens: %d, Output tokens: %d",
        message.usage.input_tokens,
        message.usage.output_tokens,
    )

    report = _parse_response(raw_response, matches, draw_number)
    logger.info("Parsed %d predictions from Claude", len(report.predictions))

    return report
