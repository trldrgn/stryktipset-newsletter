"""
Stryktipset Newsletter — main entry point.

Usage:
  python main.py                  # Start the scheduler (runs every Saturday 07:30 Stockholm)
  python main.py --run            # Run the newsletter pipeline immediately (for testing)
  python main.py --dry-run        # Run pipeline but don't send email (saves HTML locally)
  python main.py --draw 4945      # Run for a specific draw number
  python main.py --test-email     # Send the most recent newsletter HTML via email (test delivery)
  python main.py --run --review-to me@example.com   # Full run, but email only the reviewer
  python main.py --send-archived  # Send the reviewed newsletter for the current draw to everyone
  python main.py --rerender --review-to me@example.com   # Rebuild from saved picks (no Claude), email reviewer
  python main.py --improve        # Print model improvement analysis prompt (monthly use)
  python main.py --collect-xg     # Collect xG data for last 7 days (run Fridays)
  python main.py --backfill-xg    # Backfill xG data for last 5 weeks (first-time setup)
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytz
from apscheduler.schedulers.blocking import BlockingScheduler

from analysis.claude_analyst import analyse_matches
from analysis.coupon_optimizer import optimise_coupon
from analysis.evaluator import (
    backfill_evaluations,
    build_improvement_prompt,
    evaluate_last_week,
    latest_evaluated_draw_before,
    load_saved_evaluation,
    load_saved_report,
    save_predictions,
)
from config import (
    NEWSLETTERS_DIR,
    OWNER_EMAIL,
    PREDICTIONS_DIR,
    SCHEDULE_DAY,
    SCHEDULE_HOUR,
    SCHEDULE_MINUTE,
    SCHEDULE_TIMEZONE,
)
from email_sender.gmail import send_newsletter
from email_sender.renderer import render_newsletter
from fetchers.api_football import enrich_all_matches
from fetchers.bsd import enrich_with_bsd
from fetchers.football_data import enrich_with_football_data
from fetchers.football_data_csv import enrich_with_csv_h2h, enrich_with_csv_stats
from fetchers.fpl import enrich_with_fpl_absences
from fetchers.perplexity import fetch_all_match_news
from fetchers.sofascore_collector import apply_sofascore_snapshot
from fetchers.understat_xg import enrich_with_understat_xg
from fetchers.svenska_spel import fetch_current_coupon, fetch_coupon, get_current_draw_number
from models.match import Match
from utils.logger import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------

# Send guard: below these shares of the 26 teams the newsletter is held for the owner
_MIN_XG_SHARE = 0.5
_MIN_ABSENCE_SHARE = 0.5


def thin_data_reason(matches: list[Match]) -> str | None:
    """
    Why this week's data is too thin to send to subscribers, or None when it is fine.
    Thin = last-5 xG for fewer than half the teams, or absences known (a list, or a
    source that confirmed "none missing") for fewer than half.
    """
    sides = [ts for m in matches for ts in (m.home_stats, m.away_stats)]
    teams = len(sides)
    if not teams:
        return "no matches"
    with_xg = sum(1 for ts in sides if ts and ts.xg_for_avg is not None)
    with_absences = sum(
        1 for ts in sides if ts and (ts.injuries or ts.suspensions or ts.absences_checked_source)
    )
    problems = []
    if with_xg < teams * _MIN_XG_SHARE:
        problems.append(f"xG for only {with_xg}/{teams} teams")
    if with_absences < teams * _MIN_ABSENCE_SHARE:
        problems.append(f"absences known for only {with_absences}/{teams} teams")
    return "; ".join(problems) or None


def log_data_coverage(matches: list[Match]) -> None:
    """One line per data field after all sources ran — gaps must not be silent."""
    sides = [ts for m in matches for ts in (m.home_stats, m.away_stats)]
    teams = len(sides)
    abs_sources = Counter(ts.absences_checked_source or "none" for ts in sides if ts)
    counts = {
        "xG 5g": sum(1 for ts in sides if ts and ts.xg_for_avg is not None),
        "season xG": sum(1 for ts in sides if ts and ts.season_xg_for is not None),
        "form": sum(1 for ts in sides if ts and ts.form_last5),
        "home/away record": sum(1 for ts in sides if ts and (ts.home_record or ts.away_record)),
        "schedule": sum(1 for ts in sides if ts and ts.schedule),
    }
    parts = [f"{k} {v}/{teams}" for k, v in counts.items()]
    parts.append("absences " + ", ".join(f"{s}:{n}" for s, n in abs_sources.most_common()))
    parts.append(f"H2H {sum(1 for m in matches if m.h2h)}/{len(matches)}")
    parts.append(f"referee {sum(1 for m in matches if m.referee)}/{len(matches)}")
    logger.info("DATA COVERAGE: %s", " | ".join(parts))


def enrich_matches(matches: list[Match], current_draw: int) -> list[Match]:
    """All data sources in order. Each later source only fills fields still empty."""
    # Determine season (year of the draw)
    season = matches[0].kickoff.year if matches and matches[0].kickoff else datetime.now().year

    # --- Step 3: API-Football enrichment ---
    logger.info("[3/9] Enriching matches with API-Football stats...")
    matches = enrich_all_matches(matches, season)

    # --- Step 3a: FPL structured absences (Premier League primary, official feed) ---
    # Runs before Bzzoiro so the official club-sourced list wins for PL teams;
    # Bzzoiro then only fills absences for PL teams FPL could not cover.
    logger.info("[3a] Enriching with FPL availability (Premier League)...")
    matches = enrich_with_fpl_absences(matches)

    # --- Step 3a2: Bzzoiro (primary: xG, absences outside PL, H2H, tables, referee, schedule) ---
    # Took FotMob's slot when FotMob closed its endpoints (2026-12). Runs after
    # API-Football, which resets TeamStats when it fails. Every later step only
    # fills fields that are still empty, so if Bzzoiro misses a field, only that
    # field falls back to the backup source.
    logger.info("[3a2] Enriching with Bzzoiro (primary source)...")
    matches = enrich_with_bsd(matches)

    # --- Step 3b: CSV stats enrichment (standings, form, shots — all leagues) ---
    logger.info("[3b] Enriching with football-data.co.uk CSV stats...")
    matches = enrich_with_csv_stats(matches)

    # --- Step 3b2: CSV head-to-head (current + 3 previous seasons, all divisions) ---
    logger.info("[3b2] Building H2H from football-data.co.uk CSVs...")
    matches = enrich_with_csv_h2h(matches)

    # --- Step 3c: Football-Data.org enrichment (fallback for gaps) ---
    logger.info("[3c] Enriching with Football-Data.org (fallback)...")
    matches = enrich_with_football_data(matches)

    # --- Step 3d: Understat xG enrichment (Big 5 leagues) ---
    logger.info("[3d] Enriching with Understat xG data...")
    matches = enrich_with_understat_xg(matches)

    # --- Step 3f: Sofascore snapshot (xG + missing players, collected locally) ---
    # Sofascore blocks GitHub runners; scripts/collect_sofascore.ps1 collects it
    # on a local machine and commits data/sofascore/draw_{N}.json.
    logger.info("[3f] Applying Sofascore snapshot (xG + missing players)...")
    matches = apply_sofascore_snapshot(matches, current_draw)
    log_data_coverage(matches)
    return matches


def run_pipeline(
    draw_number: int | None = None, dry_run: bool = False, force: bool = False,
    review_to: str | None = None, allow_thin: bool = False,
) -> None:
    """
    Full newsletter pipeline:
      1. Evaluate last week's predictions
      2. Fetch this week's coupon (13 matches)
      3. Enrich with API-Football stats
      4. Fetch Perplexity news context
      5. Analyse with Claude
      6. Optimise coupon (4 singles / 8 doubles / 1 full)
      7. Render HTML email
      8. Send via Gmail
      9. Save this week's predictions for next week's evaluation
    """
    start_time = datetime.now(timezone.utc)
    logger.info("=" * 60)
    logger.info("STRYKTIPSET PIPELINE STARTED at %s", start_time.isoformat())
    if dry_run:
        logger.info("DRY RUN — email will not be sent")
    logger.info("=" * 60)

    # --- Already-run guard (skips duplicate runs for the same draw) ---
    # Applies to real runs only — dry runs always proceed so you can test freely.
    # --force re-runs anyway (e.g. to resend with updated data).
    check_draw = draw_number or get_current_draw_number()
    if not dry_run and not force:
        existing = list(PREDICTIONS_DIR.glob(f"draw_{check_draw}_*.json"))
        if existing:
            logger.info(
                "Predictions already exist for draw %d (%s) — skipping. "
                "Delete the file to force a re-run.",
                check_draw, existing[0].name,
            )
            return

    # --- Step 1: Evaluate last week ---
    logger.info("[1/9] Evaluating last week's predictions...")
    evaluation = evaluate_last_week(before_draw=check_draw)
    if evaluation:
        logger.info(
            "Last week: %d/%d correct (%.1f%%)",
            evaluation.total_correct,
            len(evaluation.evaluations),
            evaluation.accuracy_pct,
        )
    else:
        # evaluate_last_week() already logged the specific reason
        # (no predictions file / no results yet / fetch error).
        logger.info("No evaluation this run — see preceding log line for reason")

    # --- Step 2: Fetch this week's coupon ---
    logger.info("[2/9] Fetching Stryktipset coupon...")
    if draw_number:
        matches = fetch_coupon(draw_number)
        current_draw = draw_number
    else:
        current_draw, matches = fetch_current_coupon()

    logger.info("Draw #%d — %d matches fetched", current_draw, len(matches))

    # --- Step 3: data enrichment (all sources, per-field fallback) ---
    matches = enrich_matches(matches, current_draw)

    # --- Step 4: Perplexity news ---
    logger.info("[4/9] Fetching Perplexity news context...")
    matches = fetch_all_match_news(matches)

    # --- Step 5: Claude analysis ---
    logger.info("[5/9] Sending to Claude for analysis...")
    report = analyse_matches(matches, current_draw, evaluation)

    # --- Step 6: Optimise coupon ---
    logger.info("[6/9] Optimising coupon allocation...")
    report = optimise_coupon(report, matches)

    # --- Step 7: Render email ---
    logger.info("[7/9] Rendering HTML email...")
    subject, html_body = render_newsletter(report, matches, evaluation)
    if force:
        subject += " (uppdaterad)"

    # --- Step 8: Save & send ---
    logger.info("[8/9] Saving and sending newsletter...")
    draw_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    archive_path = NEWSLETTERS_DIR / f"draw_{current_draw}_{draw_date}.html"
    archive_path.write_text(html_body, encoding="utf-8")
    # Kept next to the HTML so --send-archived can send this exact email later
    archive_path.with_suffix(".subject.txt").write_text(subject, encoding="utf-8")
    logger.info("Newsletter archived to %s", archive_path)

    if dry_run:
        # Also save a convenient copy in project root for quick preview
        local_path = f"newsletter_draw_{current_draw}.html"
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(html_body)
        logger.info("DRY RUN: HTML also saved to %s", local_path)
        print(f"\nDry run complete. Newsletter saved to: {local_path}")
        print(f"Archived copy: {archive_path}")
    elif review_to:
        # Review mode: everything is saved as in a real run, but only the reviewer
        # gets the email. --send-archived then sends this exact HTML to everyone.
        _send_review(subject, html_body, review_to)
    elif (thin := thin_data_reason(matches)) and not allow_thin:
        # Send guard: thin data never reaches subscribers by accident. Everything is
        # saved as in a real run; fix the data and re-run with --force, or release
        # this exact email with --send-archived (or re-run with --allow-thin).
        logger.error("SEND GUARD: %s — newsletter HELD, not sent to subscribers", thin)
        if OWNER_EMAIL and send_newsletter(f"[HOLD – thin data] {subject}", html_body, recipients=[OWNER_EMAIL]):
            logger.error("Held copy sent to the owner only (%s)", OWNER_EMAIL)
        else:
            logger.error("Held copy could NOT be sent to the owner (OWNER_EMAIL=%r)", OWNER_EMAIL)
    else:
        sent = send_newsletter(subject, html_body)
        logger.info("Newsletter sent to %d recipients", sent)

    # --- Step 9: Save predictions + snapshot for next week's evaluation ---
    logger.info("[9/9] Saving predictions and snapshot...")
    save_predictions(
        current_draw, draw_date, report.predictions,
        executive_summary=report.executive_summary,
        value_radar=report.value_radar,
    )
    # Save full pipeline snapshot for template preview (preview.py)
    from preview import save_snapshot
    save_snapshot(current_draw, report, matches)

    elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
    logger.info("=" * 60)
    logger.info("PIPELINE COMPLETE in %.1f seconds", elapsed)
    logger.info("=" * 60)


def _send_review(subject: str, html_body: str, review_to: str) -> bool:
    """Email the review copy to one address and log whether it actually arrived."""
    if send_newsletter(f"[REVIEW] {subject}", html_body, recipients=[review_to]):
        logger.info("Review copy sent to %s. Approve, then run --send-archived.", review_to)
        return True
    logger.error("Review copy to %s FAILED — retry with --rerender --review-to (no Claude call).", review_to)
    return False


def rerender_newsletter(draw_number: int | None = None, review_to: str | None = None) -> Path | None:
    """
    Re-render a draw's newsletter from its saved predictions and analysis, with
    freshly fetched data and the current template. No Claude call, so the picks
    stay exactly as reviewed. Overwrites the archived HTML that --send-archived sends.
    """
    draw = draw_number or get_current_draw_number()
    report = load_saved_report(draw)
    if report is None:
        logger.error("No saved predictions for draw %d — nothing to re-render", draw)
        return None

    matches = enrich_matches(fetch_coupon(draw), draw)
    previous = latest_evaluated_draw_before(draw)
    evaluation = load_saved_evaluation(previous) if previous else None
    subject, html_body = render_newsletter(report, matches, evaluation)

    archived = sorted(NEWSLETTERS_DIR.glob(f"draw_{draw}_*.html"))
    archive_path = archived[-1] if archived else NEWSLETTERS_DIR / f"draw_{draw}_{datetime.now(timezone.utc):%Y-%m-%d}.html"
    if archive_path.with_suffix(".sent").exists():
        logger.warning("Draw %d was already sent to everyone; this only updates the archive", draw)
    archive_path.write_text(html_body, encoding="utf-8")
    archive_path.with_suffix(".subject.txt").write_text(subject, encoding="utf-8")
    logger.info("Re-rendered %s from saved predictions", archive_path.name)

    if review_to:
        _send_review(subject, html_body, review_to)
    return archive_path


def send_archived(draw_number: int | None = None, force: bool = False) -> int:
    """
    Send the archived newsletter for a draw (the one a review run produced) to
    all recipients, without re-running the pipeline or calling Claude again.
    A `.sent` marker next to the HTML stops an accidental second send.
    """
    draw = draw_number or get_current_draw_number()
    archived = sorted(NEWSLETTERS_DIR.glob(f"draw_{draw}_*.html"))
    if not archived:
        logger.error("No archived newsletter for draw %d — run the pipeline (review mode) first", draw)
        return 0
    html_path = archived[-1]
    marker = html_path.with_suffix(".sent")
    if marker.exists() and not force:
        logger.error("Draw %d was already sent (%s). Use --force to send again.", draw, marker.name)
        return 0

    subject_path = html_path.with_suffix(".subject.txt")
    subject = subject_path.read_text(encoding="utf-8").strip() if subject_path.exists() else f"Stryktipset #{draw}"
    sent = send_newsletter(subject, html_path.read_text(encoding="utf-8"))
    if sent:
        marker.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    logger.info("Sent archived newsletter %s to %d recipients", html_path.name, sent)
    return sent


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def start_scheduler() -> None:
    tz = pytz.timezone(SCHEDULE_TIMEZONE)
    scheduler = BlockingScheduler(timezone=tz)

    # Map day string to APScheduler day_of_week value
    day_map = {
        "mon": "mon", "tue": "tue", "wed": "wed", "thu": "thu",
        "fri": "fri", "sat": "sat", "sun": "sun",
    }
    day = day_map.get(SCHEDULE_DAY.lower(), "sat")

    scheduler.add_job(
        run_pipeline,
        trigger="cron",
        day_of_week=day,
        hour=SCHEDULE_HOUR,
        minute=SCHEDULE_MINUTE,
        id="stryktipset_newsletter",
        name="Stryktipset Newsletter",
        misfire_grace_time=3600,   # allow up to 1h late if system was sleeping
    )

    logger.info(
        "Scheduler started. Next run: every %s at %02d:%02d (%s)",
        day.upper(), SCHEDULE_HOUR, SCHEDULE_MINUTE, SCHEDULE_TIMEZONE,
    )
    print(f"\nScheduler running. Next newsletter: every {day.upper()} at "
          f"{SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} {SCHEDULE_TIMEZONE}")
    print("Press Ctrl+C to stop.\n")

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped by user")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stryktipset Newsletter — automated football betting analysis"
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run the newsletter pipeline now",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pipeline but save HTML locally instead of sending email",
    )
    parser.add_argument(
        "--improve",
        action="store_true",
        help="Print model improvement analysis prompt for manual Claude session",
    )
    parser.add_argument(
        "--draw",
        type=int,
        metavar="NUMBER",
        help="Run pipeline for a specific draw number (e.g. --draw 4945)",
    )
    parser.add_argument(
        "--collect-xg",
        action="store_true",
        help="Collect xG data from API-Football (free tier: last 3 days)",
    )
    parser.add_argument(
        "--backfill-xg",
        action="store_true",
        help="Backfill xG data for last 5 weeks",
    )
    parser.add_argument(
        "--backfill-eval",
        action="store_true",
        help="Evaluate all prediction files not yet in history.json (backfill)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run even if predictions for this draw already exist (resends the newsletter)",
    )
    parser.add_argument(
        "--allow-thin",
        action="store_true",
        help="Send to all subscribers even when the send guard judges the data too thin",
    )
    parser.add_argument(
        "--collect-sofascore",
        action="store_true",
        help="LOCAL ONLY: collect Sofascore xG + missing players for the current draw via headless browser",
    )
    parser.add_argument(
        "--review-to",
        metavar="EMAIL",
        help="Real run (predictions saved), but email only this address for review",
    )
    parser.add_argument(
        "--rerender",
        action="store_true",
        help="Re-render the current draw (or --draw) from saved predictions with fresh data; no Claude call",
    )
    parser.add_argument(
        "--send-archived",
        action="store_true",
        help="Send the archived (reviewed) newsletter for the current draw (or --draw) to all recipients",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Send the most recent newsletter HTML to configured recipients (test delivery)",
    )

    args = parser.parse_args()

    if args.collect_xg or args.backfill_xg:
        from fetchers.xg_collector import collect_xg, _load_history
        days = 35 if args.backfill_xg else 3
        logger.info("Collecting xG data for last %d days...", days)
        new = collect_xg(days=days)
        print(f"\nCollected {new} new fixtures.")
        history = _load_history()
        if history["fixtures"]:
            leagues: dict[str, int] = {}
            for f in history["fixtures"].values():
                league = f.get("league", "Unknown")
                leagues[league] = leagues.get(league, 0) + 1
            print("\nxG database:")
            for league, count in sorted(leagues.items(), key=lambda x: -x[1]):
                print(f"  {league}: {count} fixtures")
        return

    if args.collect_sofascore:
        from fetchers.sofascore_collector import SofascoreCollectionEmpty, collect_sofascore_snapshot
        try:
            path = collect_sofascore_snapshot(args.draw or None)
        except SofascoreCollectionEmpty as e:
            logger.error("%s", e)
            sys.exit(2)
        print(f"\nSofascore snapshot saved: {path}")
        return

    if args.backfill_eval:
        n = backfill_evaluations()
        print(f"\nBackfilled {n} draw(s) into history.json.")
        return

    if args.improve:
        prompt = build_improvement_prompt()
        print("\n" + "=" * 60)
        print("MODEL IMPROVEMENT PROMPT")
        print("=" * 60)
        print(prompt)
        print("=" * 60)
        print("\nCopy the above and paste it into a Claude conversation to get model improvement recommendations.")
        return

    if args.rerender:
        path = rerender_newsletter(args.draw or None, review_to=args.review_to)
        sys.exit(0 if path else 1)

    if args.send_archived:
        sent = send_archived(args.draw or None, force=args.force)
        sys.exit(0 if sent else 1)

    if args.test_email:
        # Find the most recent archived newsletter
        html_files = sorted(NEWSLETTERS_DIR.glob("draw_*.html"))
        if not html_files:
            # Fall back to project root dry-run files
            html_files = sorted(Path(".").glob("newsletter_draw_*.html"))
        if not html_files:
            print("No newsletter HTML found. Run --dry-run first.")
            sys.exit(1)
        latest = html_files[-1]
        html_body = latest.read_text(encoding="utf-8")
        subject = f"[TEST] Stryktipset Newsletter — {latest.stem}"
        print(f"Sending test email using: {latest}")
        sent = send_newsletter(subject, html_body)
        print(f"Test email sent to {sent} recipient(s).")
        return

    if args.run or args.dry_run or args.draw:
        draw_number = args.draw or None
        run_pipeline(draw_number=draw_number, dry_run=args.dry_run, force=args.force,
                     review_to=args.review_to, allow_thin=args.allow_thin)
        return

    # Default: start scheduler
    start_scheduler()


if __name__ == "__main__":
    main()
