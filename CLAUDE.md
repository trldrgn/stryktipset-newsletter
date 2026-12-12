# Stryktipset Newsletter — Claude Code Guide

## What this project is

An automated Python app that runs every Friday at 18:00 Europe/Stockholm (ready for Saturday morning). It fetches the week's Stryktipset coupon (13 Swedish football pool matches), enriches each game with structured stats and live news, sends everything to Claude for editorial analysis, then emails a premium HTML newsletter to subscribers.

The long-term goal is to **beat bookmaker odds** through systematic signal tracking — not gambling luck. Every prediction is stored and evaluated so the model gets smarter over time.

---

## Architecture at a glance

```
Svenska Spel API → 13 Match objects
       ↓
API-Football (suspended — degrades to nothing)
       ↓
Bzzoiro / BSD (primary) → xG, injuries/suspensions, H2H, home/away records, referee, schedule
       ↓   (every step below only fills fields still empty = per-field backups)
football-data.co.uk CSVs → form, standings, shots, H2H backup
       ↓
Football-Data.org (free tier) → form, league position, points (PL/Championship/etc.)
       ↓
Understat (free, web scraping) → xG for/against averages (Big 5 leagues)
       ↓
Perplexity Sonar (13 queries, parallel) → injury news, rotation risk, press conferences
       ↓
Claude API (1 call, extended thinking) → analysis + predictions JSON
       ↓
Coupon Optimizer → 4 singles / 8 doubles / 1 full = 768 SEK
       ↓
Jinja2 template → HTML email → send guard (thin data → owner only) → Gmail SMTP → subscribers
       ↓
Evaluator → score last week → append to data/performance/history.json
```

**Key file map:**
| Concern | File |
|---|---|
| All data models | `models/match.py` |
| Config / env | `config.py` |
| Svenska Spel fetch | `fetchers/svenska_spel.py` |
| Bzzoiro / BSD (primary data) | `fetchers/bsd.py` |
| Team-name matching | `fetchers/team_names.py` |
| FotMob (dead since 2026-12, uncalled) | `fetchers/fotmob.py` |
| API-Football fetch | `fetchers/api_football.py` |
| Football-Data.org | `fetchers/football_data.py` |
| Understat xG | `fetchers/understat_xg.py` |
| Perplexity news | `fetchers/perplexity.py` |
| Claude analysis | `analysis/claude_analyst.py` |
| Coupon allocation | `analysis/coupon_optimizer.py` |
| Weekly scoring | `analysis/evaluator.py` |
| HTML template | `email_sender/templates/report.html` |
| Gmail send | `email_sender/gmail.py` |
| xG collector (lower leagues) | `fetchers/xg_collector.py` |
| Orchestrator + scheduler | `main.py` |
| API documentation | `docs/api-reference.md` |

---

## Running the app

```bash
# Activate venv first
source .venv/Scripts/activate   # Windows
source .venv/bin/activate       # Mac/Linux

# Test run — saves HTML locally, no email sent
python main.py --dry-run

# Test a specific draw number
python main.py --dry-run --draw 4945

# Run the full pipeline and send email
python main.py --run

# Full run, but email only the reviewer; then send that exact HTML to everyone
python main.py --run --review-to you@example.com
python main.py --send-archived

# Start the weekly scheduler (local; production uses the GitHub workflow)
python main.py

# Print model improvement analysis prompt (use monthly)
python main.py --improve

# Collect xG data for last 7 days (run Tue + Fri, or automated via GitHub Actions)
python main.py --collect-xg

# Backfill xG data for last 5 weeks (first-time setup)
python main.py --backfill-xg
```

---

## API constraints — always respect these

### API-Football (free tier)
- **Hard limit: 100 requests/day** — enforced in `fetchers/api_football.py` via `_request_count`
- All responses are **disk-cached** (7 days TTL) via `utils/cache.py` — never bypass the cache
- Current budget per run: ~60–80 calls. Do not add new endpoints without checking the budget
- If you're adding a new API-Football call, use the `@cached(...)` decorator

### Football-Data.org (free tier)
- **Rate limit: 10 req/min** — enforced via 6.5s sleep between calls
- Provides: standings, form (last 5), league position, points
- Covers: PL, Championship, League One, League Two, Bundesliga, 2.Bundesliga, La Liga, Serie A, Ligue 1, Eredivisie, Primeira Liga
- Auth: `X-Auth-Token` header
- Responses cached (7 days TTL)

### Understat (free, web scraping)
- Provides: **xG per match** — the strongest predictive signal we have
- Covers Big 5 only: EPL, La Liga, Bundesliga, Serie A, Ligue 1
- NOT covered: Championship, League One, Eredivisie, Primeira Liga
- Rate limit: 1.5s between requests (polite scraping)
- Responses cached (7 days TTL)
- Python library: `understatapi`

### Bzzoiro Sports Data (free plan)
- **7,500 requests/day**, reset at midnight UTC; 25 requests/second burst. A run uses about 350
- Auth: `Authorization: Token <BSD_API_KEY>`; base `https://sports.bzzoiro.com/api/v2/`
- Unknown query parameters return 400 — only send documented ones
- Responses cached (3 h live data, 60 days for finished-match stats)
- Licence: raw data may not be redistributed; derived output (our analysis) is fine

### Claude API
- **One call per pipeline run** (all 13 matches in one prompt) — do not add more calls
- Model: `claude-sonnet-4-6` (set in `.env` / `CLAUDE_MODEL`)
- **Extended thinking enabled** (10k token budget) — improves confidence calibration
- `CLAUDE_MAX_TOKENS` must stay at 32000 or more: thinking counts towards it and a full week's reply is about 16.4k tokens. A cut-off reply now raises a clear error
- Response must be JSON — the parser in `claude_analyst.py` depends on this

### Perplexity Sonar
- **One query per match** = 13 calls per run (parallelized, 4 workers)
- Rate limited: 2s between calls with thread-safe lock
- Use `sonar` model (cheapest tier) — do not upgrade without cost analysis
- Results are NOT cached (must be fresh each run)
- Focused on: injuries, rotation risk, press conferences (xG now from Understat)

### Gmail
- SMTP via App Password (no Google Cloud Console needed)
- Sender: dedicated Gmail account with 2-Step Verification + App Password

---

## Data source status (2026-12-12)

- **Bzzoiro Sports Data (BSD) is the primary source** (`fetchers/bsd.py`, step 3a2). Free plan, token in `BSD_API_KEY`, 7,500 requests/day; a run uses about 350. It took FotMob's slot on 2026-12-12.
  - Covers: last-5 xG (from each finished game's stats), season xG for/against (standings; no xPts), injuries + suspensions with expected return, H2H, home/away records (computed from the team's league results), referee cards, coach, schedule across all competitions.
  - **Premier League and Championship have everything. League One and League Two have xG, H2H and results but NO injury or referee data.** BSD reports those squads as all "available" with an empty list, which looks like a fit squad.
  - **"No data" rule:** an empty absence list only counts as "checked, none missing" when the league demonstrably has injury data that round (`_league_has_absence_data`: at least half of up to 8 fixtures list someone). Otherwise `absences_checked_source` stays empty, the prompt says `[NO INJURY DATA — unknown, do not assume fully fit]` and the email shows "No data".
  - xG values BSD estimated itself are counted and shown to Claude as "n of 5 xG est.".
  - **Per-field fallback:** BSD and every later source only fill fields that are still empty: CSV (form, tables, H2H), FPL (PL absences, runs first), Sofascore snapshot.
  - BSD must run **after** API-Football, which resets `TeamStats` when it fails.
  - A circuit breaker stops calling BSD after 4 consecutive failures. `BSD coverage:` and `DATA COVERAGE:` log lines show the gaps for each field.
  - `TeamStats.team_id` is NOT set from BSD ids (the renderer uses it for FotMob crest URLs).
  - Young service with unnamed upstream sources — treat as a trial; spot-check its numbers.
- **Send guard** (`thin_data_reason` in `main.py`): if fewer than half the teams have last-5 xG, or fewer than half have known absences, a real run emails only the owner (`OWNER_EMAIL`, default first recipient) with subject `[HOLD – thin data]`. Predictions are still saved. Release with `send_archived`, re-run with `force_rerun` after fixing data, or override with `--allow-thin` / `allow_thin=true`. `--force` does not bypass it.
- **FotMob: dead.** Every `/api/data/` endpoint returns HTTP 401 since 2026-12-04, from home and from runners. `fetchers/fotmob.py` is kept but no longer called.
- **Understat: broken** since at least 2026-11-20 — its data endpoint returns an HTML error page (library `understatapi` 0.7.1 is the latest). Still called; it fails fast.
- **API-Football: account suspended** (still, 2026-10-29). Its free plan only reaches the 2022–2024 seasons anyway. The xG collector (same key) collects nothing.
- **H2H backup:** football-data.co.uk past-season CSVs (`enrich_with_csv_h2h`, current + 3 seasons, all divisions).
- **Premier League injuries backup:** official FPL feed (`fetchers/fpl.py`).
- **Sofascore:** blocks GitHub runners by IP, and challenges headless sessions from home connections after a few runs. Live calls are no longer made in the pipeline. Instead `apply_sofascore_snapshot()` reads `data/sofascore/draw_{N}.json`, written locally by `python main.py --collect-sofascore` (or `scripts/collect_sofascore.ps1`; setup in `requirements-local.txt`). A missing snapshot is a warning, not an error. The collector refuses to write an empty (blocked) snapshot.
- `TeamStats.absences_checked_source` separates "checked, fully fit" from "no data" in the prompt.
- **Re-sending a draw:** run the workflow with `force_rerun=true` (`--force`). It evaluates the previous draw, replaces rather than duplicates its `history.json` entry, and appends "(uppdaterad)" to the subject.

---

## Newsletter design

- **Palette:** Dark Teal & Ivory (from @346eur) on an Alabaster (#E6E5E0) page, in `THEME` in `email_sender/renderer.py`. The signal colours are fixed: positive green, caution amber, danger red, special violet. All pairs are contrast-checked to WCAG AA.
- **Design language:** off-white page, white cards, ink text, square boxes with a hard offset shadow.
  - The coupon grid is the hero. Filled 1/X/2 boxes are our picks, so single, double and full need no colour code.
- **Gmail clips at about 102 KB.** The template keeps meaning-carrying colours inline (pick fills) and moves layout into short `<style>` classes. `_compact()` strips indentation.
  - The renderer logs a warning above 98 KB. A full week renders at about 89–91 KB. The public % bar was dropped for size (the numbers stay in the odds columns).
- **Display logic lives in `renderer.py`** (`_card`, `_odds`, `_h2h`, `_chips`) so `report.html` stays a layout file.
- **Images:** team badges and the referee whistle (`static/icons/whistle.png`, MDI, Apache-2.0) are served from GitHub Pages. Teams with no local badge fall back to FotMob's crest by team id.

---

## Data models

All dataclasses live in `models/match.py`. Before modifying any fetcher or analyser, read this file — every field is documented.

Key classes:
- `Match` — one game, populated in 5 stages (Svenska Spel → API-Football → Football-Data.org → Understat → Perplexity)
- `TeamStats` — form, standings, xG, injuries, schedule for one team
- `PlayerAbsence` — injured/suspended player with impact assessment and `MatchupRisk`
- `MatchPrediction` — Claude's output for one game
- `WeeklyReport` — full week's predictions + coupon allocation
- `WeeklyEvaluation` — scored last week, used as Claude context + newsletter Section 1

---

## Injury analysis philosophy

Don't just flag "player is injured". Evaluate **impact**:
- Is this player the top scorer, top assister, set piece taker?
- What is the replacement quality?
- Does the opponent have a player who directly exploits the positional gap?
  (e.g. missing LB + opponent has dominant top-scoring RW = `RiskLevel.CRITICAL`)

The `MatchupRisk` dataclass captures this. The `_assess_matchup_risk()` function in `api_football.py` handles the positional matchup logic. Extend the `exploit_map` dict there to add more position pairs.

---

## Coupon system

13 games, 1 SEK per row:
- **4 singles** (1 outcome) — top 4 by Claude confidence score
- **8 doubles** (2 outcomes) — middle 8
- **1 full** (3 outcomes) — least confident game

Total: 1⁴ × 2⁸ × 3¹ = **768 SEK**

Logic in `analysis/coupon_optimizer.py`. Confidence scores come from Claude's JSON response (`"confidence": 0.0–1.0`).

---

## Prediction evaluation and model improvement

Every run saves predictions to `data/predictions/draw_{N}_{date}.json`.
The next run scores them against results and appends to `data/performance/history.json`.

This history is the most valuable asset in the project. It allows `python main.py --improve` to generate a prompt that identifies systematic biases (leagues we're bad at, signals we underweight, overconfident singles etc).

**Never delete `data/performance/history.json`.**

---

## Development conventions

- **Python 3.12** — use `match` statements, `|` union types, `datetime.fromisoformat()`
- **Type hints everywhere** — all function signatures must be typed
- **Dataclasses over dicts** — if data crosses module boundaries, it should be a dataclass
- **Logging over print** — use `get_logger(__name__)` from `utils/logger.py`
- **No hardcoded API keys** — always read from `config.py` which reads from `.env`
- **Fail gracefully** — fetchers must catch exceptions and return partial data, not crash the pipeline
- **Keep Claude's prompt compact** — token cost matters. `_format_match_block()` in `claude_analyst.py` controls what Claude sees. Don't bloat it.

---

## Testing

```bash
source .venv/Scripts/activate
pytest tests/ -v
```

- Tests live in `tests/`
- Saved API response fixtures are in `tests/fixtures/*.json`
- Mock all external HTTP calls with `pytest-mock` / `responses`
- Never make real API calls in tests
- Use `/gen-tests` slash command to generate tests for a module

---

## Custom slash commands

| Command | What it does |
|---|---|
| `/review` | Pythonic code review of changed files |
| `/review-email` | Email template + Jinja2 UX review |
| `/gen-tests` | Generate pytest tests for a module |

---

## Environment setup

**Local development:**
```bash
cp .env.example .env
# Fill in all keys. For Gmail:
#   1. Create a dedicated Gmail account
#   2. Enable 2-Step Verification → myaccount.google.com → Security
#   3. Generate App Password → Security → App Passwords → Mail
#   4. Paste the 16-char code as GMAIL_APP_PASSWORD
python main.py --dry-run   # test without sending email
```

**GitHub Actions (production):**
Add these to repo Settings → Secrets and variables → Actions:
```
ANTHROPIC_API_KEY
PERPLEXITY_API_KEY
API_FOOTBALL_KEY
FOOTBALL_DATA_API_KEY
BSD_API_KEY
GMAIL_SENDER
GMAIL_APP_PASSWORD
NEWSLETTER_RECIPIENTS
```

**Workflows:**
| Workflow | Schedule | What it does |
|---|---|---|
| `newsletter.yml` | Friday 17:00 UTC (+ backups Fri 19:00, 21:00, Sat 06:30) | Full pipeline → send newsletter → commit predictions |
| `xg-collector.yml` | Manual only (schedule off: needs the suspended API-Football key) | Collect xG for Championship/League One/Allsvenskan |

**Review before sending (manual weeks):**
1. Run `newsletter.yml` with `review_to=<your email>`. The full pipeline runs and saves predictions, but only you get the email (subject starts with "[REVIEW]"). Saved predictions make that week's scheduled runs skip.
   To change the design or data without new picks, run with `rerender=true` (plus `review_to`). It rebuilds from the saved predictions with fresh data and makes no Claude call.
2. When it looks right, run `newsletter.yml` with `send_archived=true`. That exact HTML goes to all subscribers. There's no new Claude call, and a `.sent` marker blocks a second send (`force_rerun` overrides).

Healthchecks.io: the check's expected schedule lives on healthchecks.io and must match the Friday cron.

Both workflows commit data back to the repo automatically.
Both support `workflow_dispatch` for manual triggering.

**Detailed API docs:** See `docs/api-reference.md`

Secrets that must never be committed: `.env`
