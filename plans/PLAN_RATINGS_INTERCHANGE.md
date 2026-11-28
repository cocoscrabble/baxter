# Ratings interchange: Baxter ↔ cocodb, automated both ways

**Program-level, both repos.** Replaces the push half of
`PLAN_COCO_PROGRAM.md` (decision 8, "Push = native artifacts as a download; a
human commits them") and changes how `T-` numbers are resolved (decision 3).
Everything else in that plan — the governing principles, the roster contract,
the live projection — stands, and this document assumes it.

The goal: once a tournament is over, getting it rated takes one click in Baxter
and one review in cocodb. Baxter then serves the **official** ratings, and
anything else cocodb publishes about players, from its own public API
(`PLAN_PUBLIC_API.md`), with its mirror kept current on its own.

References: Baxter `6af3405`, ratings `f2609ff`.

## How it works today

The **pull** is automated: `pull_roster` runs every six hours, mirrors
`coco.roster/1` into `Player`, and holds back name-matched guests for a
director to confirm (`roster_sync.py`, `RosterSync`).

The **push** is entirely by hand, and the ratings repo's log shows what that
costs. For NACC 2026 a director:

1. downloaded each division's results CSV from Baxter
   (`division_results_export`, number-bearing);
2. put together a ratings CSV (`"Name","Rating"`). Baxter does not produce one;
3. uploaded both through the GitHub web UI, one commit per file;
4. hand-wrote a `data/tournaments.csv` row per division, in a separate commit
   ("Update tournaments.csv with seattle-oct242026 again, to maybe get it right",
   "fix typo", "correction of Chris Sitler line");
5. for a new player, hand-edited `data/players.csv` to assign the next number,
   then waited for a deploy, a roster pull, and a director to confirm the
   name match in Baxter.

Nothing checks any of it until CI runs `coco-rate check` after the commit, and
nothing tells Baxter the tournament was rated. Baxter has no record of which
cocodb tournament a division became, so it has no way to show the official
result even if it fetched one.

## Governing principles (additions)

The five principles in `PLAN_COCO_PROGRAM.md` stand. In particular, **Baxter
never needs cocodb while a tournament is live**: everything here happens after
the event, and an unreachable cocodb leaves a submission queued, never a
tournament blocked. Three more:

6. **Files in git stay the ratings source of truth.** The milestone machinery
   (sha-pinned frozen files, amendments, `engine_sha256`), the corpus checks,
   `build_db`'s rebuild-on-deploy and the git history as audit trail are all
   built on it, and none of it is what makes the process manual. What's manual
   is the people assembling the files. So automation **writes the same files**,
   through a pull request, and leaves the model alone.
7. **The ratings repo owns its file formats.** Baxter sends a structured JSON
   submission; cocodb renders `results/*.csv`, `*-ratings.csv`, the
   `tournaments.csv` row and any `players.csv` lines. No Baxter code ever learns
   a ratings file layout again. `results_export.py`'s byte-compatibility promise
   becomes a legacy path, not the contract.
8. **Identity decisions are made once, by cocodb staff, at review.** Matching a
   guest by name is a guess. Today it is made twice: by whoever edits
   `players.csv`, and again by a Baxter director confirming the pull's
   suggestion. Under this plan it is made once, at the authority, and the
   answer goes back to Baxter as an exact mapping (`T-7 → 0266`), which Baxter
   applies without asking anyone again.

## The design

```
 Baxter                                cocodb                       GitHub
 ──────                                ──────                       ──────
 director: "Submit for rating"
   POST /api/submissions/  ──────────▶ validate + dry-run rate
   ◀── 201 {id, problems, preview} ─── (Submission row, persistent)
                                        staff review at /manage:
                                         resolve guests, set Order
                                         "Approve"  ───────────────▶ branch + PR
                                                                     CI: coco-rate check
                                                                     merge → deploy
                                        build_db (release phase)
 hourly sync:                           
   GET /api/roster/        ◀────────── players + current ratings
   GET /api/ratings/       ◀────────── per-tournament official results
   GET /api/submissions/…  ◀────────── status + id_map
 apply id_map, refresh mirror,
 public API serves "official"
```

### 1. Submission: Baxter → cocodb

`POST /api/submissions/` with a `coco.submission/1` document, one per Baxter
tournament:

```json
{
  "schema": "coco.submission/1",
  "source": {"system": "baxter", "tournament_id": 42},
  "supersedes": null,
  "tournament": {"name": "…", "location": "Seattle", "start_date": "2026-11-07",
                 "end_date": "2026-11-09", "director": "…"},
  "divisions": [
    {"division_id": 118, "name": "D1", "digest": "…",
     "entrants": [{"player_number": "0263", "name": "Timothy Adamson",
                   "rating": 1702, "rating_source": "coco"},
                  {"player_number": "T-7", "name": "New Person",
                   "rating": 0, "rating_source": "none"}],
     "games": [{"round": 1, "winner": "0263", "winner_score": 523,
                "loser": "0157", "loser_score": 460, "winner_started": true},
               {"round": 4, "winner": "0263", "winner_score": 50,
                "loser": "BYE", "loser_score": 0, "winner_started": true}]}]
}
```

- Built by `tournament_export.py`, which already assembles most of this. It
  grows source ids, the digest, the new tournament fields, and byes/forfeits as
  `BYE` rows (`PLAN_UNPLAYED_GAMES.md`).
- **`T-` numbers are allowed in a submission.** This is the change to principle
  3's *mechanism*. Its *intent* still holds: a provisional identity never
  becomes a cocodb player except by a staff decision at review (§3). The old
  "push blocked until resolved" step becomes the review itself.
- **cocodb answers immediately** with the problems it can see and a **dry run**:
  it renders the files in a scratch copy of the corpus it already ships in its
  image, runs `validate.check`, then rates the history with this tournament
  appended. The response carries the problems and the projected official
  ratings. Every mistake that used to surface as a failed CI run after a
  hand-made commit now surfaces on the director's screen at the moment they
  submit. A dry run that would leave a gap (a `T-` player, an unknown number)
  reports it as `needs_review`, not as an error.
- **Persistent on cocodb**: a `Submission` row (document, status, problems, the
  staff decisions, PR url). It's hand-entered data that no file reproduces,
  like `PlayerDetails`, so `build_db` never touches it.
- **Idempotent and supersedable.** Re-posting an identical document returns the
  existing submission. A correction after submission (a score fixed in Baxter)
  is a new submission with `supersedes`. If the earlier one is already merged
  and frozen in a milestone, cocodb writes the `manifest.json` amendment in the
  same PR, since the ratings repo is the only side that knows what freezing
  requires.

### 2. Review and commit: cocodb → GitHub

`/manage/submissions/<id>/` (staff, `is_staff`, already gated by
`ManageAccessTest`):

- **Guests.** Each `T-` entrant shows its likely matches (name similarity over
  `players.Player`). Staff choose *existing player 0123* or *new player*. A new
  player gets the next number at approval, recorded on the submission. That
  makes it a reservation, so two submissions approved together cannot collide.
- **Order and filename.** The `Filename` slug and `Order` are suggested
  (same-day tournaments sharing players get flagged, since order changes
  ratings) and editable.
- **Approve** commits to a branch with the GitHub API and opens a PR against
  `main` containing: the results and ratings files per division, the
  `tournaments.csv` rows, any `players.csv` lines, any milestone amendment. The
  ruleset's required CI check runs `coco-rate check` and the full build, so a
  bad file still cannot reach production. Merging deploys, as it does today.
- The GitHub credential (a fine-grained token, or a GitHub App, scoped to
  `cocoscrabble/ratings`: contents + pull requests) lives **only in cocodb**.
  Baxter never writes to the ratings repo.
- A submission is `rated` once the deployed ratings feed (§4) contains its
  filenames at the submitted results' sha256. cocodb notices that itself on its
  next request, so nothing has to be told about a deploy.

Merging stays a human click in v1. Once a few submissions have gone through
clean, **auto-merge on green CI** for submissions with no new players and no
amendments is a small, optional final step (phase 6). It's left out of v1
because the review is where identity gets decided.

### 3. The link: which cocodb tournament is which Baxter division

`data/tournaments.csv` gains an appended, optional **`Source`** column:
`baxter:42:118` (tournament id : division id). Both are Baxter pks, which are
stable (`PLAN_PUBLIC_API.md` uses the tournament pk as the public id). It's
appended for the same positional reason as the results columns:
`TournamentDB.__init__` does `TournamentEntry(*row)`, so it needs a defaulted
dataclass field and nothing else. `ratings.Tournament` mirrors it.

cocodb writes it on every submission. The Baxter tournaments already in the
corpus (Seattle Oct 2026, NACC 2026, any others with number columns) get it
added by hand once. Baxter can list its candidates, since it knows which of its
divisions were exported.

### 4. Official ratings: cocodb → Baxter

`GET /api/ratings/`, a `coco.ratings/1` document. It's token-authenticated like
the roster, has no pagination (the whole corpus is ~140 tournaments and ~3,000
result rows), and is built from an explicit field whitelist like `roster.py`:

```json
{"schema": "coco.ratings/1", "generated_at": "…",
 "code_rev": "…", "milestone": "charlottesville-2026",
 "tournaments": [
   {"filename": "nacc2026-d1", "name": "…", "division": "D1",
    "date": "2026-11-08", "source": "baxter:42:118",
    "results_sha256": "…",
    "results": [{"player_number": "0263", "old_rating": 1702,
                 "new_rating": 1731, "old_deviation": 81.2,
                 "new_deviation": 79.9, "games": 14, "wins": 9,
                 "losses": 5, "spread": 812, "performance": 1788}]}]}
```

- Exactly `ratings.TournamentResult`, plus `performance` (§6).
- **The whole feed every time, and Baxter diffs it.** Official ratings of a
  post-milestone tournament *can* change (a late addition or an amendment
  re-rates everything after it), and cocodb's projection is truncated and
  rebuilt on every deploy, so it has no meaningful per-row modified time.
  Baxter compares what it holds with what arrives and records what changed.
- `ETag` (a hash of the body) and `If-None-Match` on both feeds, so an unchanged
  poll is a 304 with no work on either side. That's what makes an hourly sync
  cheap. Hourly, not more often: each tick is a one-off container on Baxter's
  side, and ratings change only on a cocodb deploy.

**On Baxter**, a mirror table holds the official results for each division
that has a `source`: `OfficialResult(division, player, old/new rating,
old/new deviation, games, wins, losses, spread, performance)`, plus
`Division.official_ratings_at`, set whenever the diff changes that division.

- It's a mirror of external data, like `WespaPlayer`. It goes in **no event
  payload and no digest**. Ratings are already outside the digest (v3), and
  this is cocodb's answer, not Baxter's state. Rebuilding Baxter from its event
  log rebuilds everything except the mirror, which the next sync refills.
- Rows that name a player Baxter doesn't have are reported in the sync record,
  never created. The roster is how players arrive.

### 5. Submission status and the id map: cocodb → Baxter

`GET /api/submissions/<id>/` returns status (`received`, `needs_review`,
`approved` + PR url, `rated`, `rejected` + reason), problems, and once approved,
the **id map**: `{"T-7": "0266", "T-9": "0123"}`.

The hourly sync polls open submissions. On an id map it runs the existing
`player_number_changed` command for each entry in every tournament the guest
played. That's the same code path as today's confirmed resolution, so the log
stays replayable. **No director confirmation**, since this is an exact mapping
staff already made (principle 8).

- A mapping onto an existing number that Baxter also has as a separate player
  (a guest and a real row for one human) is the merge case. It runs
  `player_merged`, which already exists for exactly this.
- The pull's name-match hold-back (`PendingResolution`) stays for guests that
  were never submitted. It just stops being the main path.

### 6. Performance rating

It's computed in `coco_ratings.core`, the one implementation, so the
official feed and Baxter's projection cannot disagree. The calculator already
forms per-game performances `ν` and weights `1/ρ` in
`calc_new_rating_for_player`. The tournament performance is their weighted
mean `Σ(ν/ρ) / Σ(1/ρ)`, the rating at which this tournament alone would leave
the player unchanged. It's a new value, so no published rating moves, but it
*is* a change to engine code: cut a milestone first
(`ratings/CLAUDE.md`, "Changing the rating code"). `TournamentResult` gains
`performance`. **The definition needs the ratings owner's sign-off before it is
built.**

### 7. One sync run on Baxter

`pull_roster` becomes the general cocodb sync (keep the command name, and the
cron entry in `app.json` moves to hourly): roster, ratings feed, then open
submissions, in that order. The roster goes first so an id map never points at
a number Baxter has not seen. It's one `run_sync`, one `RosterSync`-style
record (rename to `CocoSync`, or add the new counts), and one admin-log entry,
so all the existing failure visibility (non-zero exit for cron, flagged on
`/manage/` after a week of failure) covers the new feeds for free.

Submitting is also retried by this run. A submission made while cocodb is down
is stored `queued` on Baxter's `RatingSubmission` and sent on the next tick.

### Auth

| Call | Token | Holder |
|---|---|---|
| `GET /api/roster/`, `GET /api/ratings/`, `GET /api/submissions/<id>/` | `ROSTER_API_TOKEN` (existing, read) | both apps |
| `POST /api/submissions/` | `SUBMISSION_API_TOKEN` (new, write) | both apps |
| GitHub contents + PR | fine-grained token / App | cocodb only |

These are all in the vault-encrypted `../vps` `secrets.yml`, set with
`--no-restart` as today, so a rotation lands on the next deploy. As with the
roster token, an unset token disables its endpoint rather than opening it.

### What Baxter's public API gets out of this

- Division `ratings: "official"` with cocodb's numbers once `OfficialResult`
  exists for it, `"projected"` from `live_ratings` until then, and the same
  field names either way.
- `last_modified` = max(last event, `official_ratings_at`), so a consumer
  polling `modified_since` learns when official ratings land or are revised.
- `/api/v1/players/` serves the roster mirror: current official rating, games,
  last played. When cocodb decides which `PlayerDetails` fields are public,
  they join `coco.roster/1` (whitelisted there) and pass straight through. It's
  one place to change and one place to serve from.

## Baxter-side surfaces

- **Tournament page (editors):** "Submit for rating" once every public division
  is finished. It shows the dry-run problems and preview ratings, then the
  status, the PR link and "rated". If a division's digest has moved since
  submission: "changed since submitted — resubmit".
- **`RatingSubmission`** (tournament FK, document sent, digests, cocodb id,
  status, problems, id map, timestamps). Like `RosterSync`, it's a record of an
  outward action, not tournament state. Submitting is not a `TournamentEvent`:
  replaying a log must never re-submit. The submit view goes in
  `test_event_completeness.py`'s exempt set, with that reason. Every submit is
  logged in the admin log (`admin_log.logged`).
- The division ratings page shows official numbers once they exist, and keeps
  the projection as a "projected vs official" column. The difference is a
  useful check on the projection.

## Phases

Each phase delivers something on its own, and the first one gets official
ratings into Baxter without changing the push at all.

### Phase 1 — the link and the ratings feed (read-only)

- *ratings:* `Source` column (dataclass field, `ratings.Tournament`, reader +
  validator, mirrored by `build_db`), backfilled by hand for existing Baxter
  tournaments; `GET /api/ratings/` with whitelist + key-set test; ETag on both
  feeds.
- *Baxter:* `OfficialResult` + `official_ratings_at`; sync fetches and diffs
  the feed; the division ratings page shows official numbers; public API
  serves them.
- *Verify:* against live cocodb over real HTTP, as the roster pull was. NACC
  2026 divisions show official ratings matching cocodb's tournament pages, a
  re-sync is a 304, and a rebuilt cocodb with identical results leaves Baxter's
  mirror untouched.

### Phase 2 — performance rating

- *ratings:* milestone cut, then the `core` function with its own tests,
  `TournamentResult.performance`, and the feed field. The golden file must not
  move.
- *Baxter:* `uv lock --upgrade-package coco-ratings`; the projection and the
  mirror both carry it; `test_live_ratings_corpus` extended to compare it.

### Phase 3 — submission with validation and dry run (no GitHub yet)

- *ratings:* `Submission` model, `POST /api/submissions/`, status endpoint,
  the renderers (JSON → native files), validation + dry run in a scratch
  corpus, and a `/manage/submissions/` list where staff **download the generated
  files** to commit by hand.
- *Baxter:* `coco.submission/1` builder, `RatingSubmission`, the submit button
  and status, retry from the sync.
- This alone removes steps 1–4 of today's process: no hand-assembled files, no
  hand-written `tournaments.csv` rows, every error caught at submit time.

### Phase 4 — review and the pull request

- *ratings:* guest resolution and number reservation in the review page,
  filename/Order suggestion, the GitHub commit + PR, `rated` detection from the
  feed.
- *Baxter:* apply id maps automatically (`player_number_changed` /
  `player_merged`).
- *Verify:* end to end against a fork or a scratch branch of the ratings repo
  before the real one: a tournament with one new guest goes from submit to
  rated, the guest becomes `0266` in Baxter with no confirmation, and a replay
  of the Baxter log still verifies.

### Phase 5 — corrections

- Resubmission with `supersedes`; cocodb writes the follow-up PR, including a
  milestone amendment when the tournament is frozen. Baxter's "changed since
  submitted" detection by digest.

### Phase 6 (optional) — auto-merge

- Auto-merge on green for submissions with no new players and no amendment,
  once there's a track record. Driven by use, like the ratings plan's phase 4.

## Changes to existing plans

- `PLAN_COCO_PROGRAM.md` decision 8 (manual push) is **superseded**, and
  decision 3 (resolution by pull + director confirm) becomes the fallback path.
  Mark both there, with a pointer here, when phase 3 lands. The roster contract
  is unchanged.
- `../ratings/plans/baxter-integration.md` "Out of scope: any ingest endpoint"
  is reversed, with the reason: the endpoint ingests into a *review queue*
  that ends in a PR, so the committed-files model it was protecting survives.
  That repo needs its own phase plan for §1–§4. **Not yet written there.**
- `PLAN_PUBLIC_API.md` takes its ratings and players from this plan.

## Open questions

1. **Ratings owner sign-off** on: a submission queue writing PRs into their
   repo; the `Source` column; the performance-rating definition.
2. **GitHub App or fine-grained token** for cocodb's commits. A token is simpler
   but tied to a person's account; an App survives people leaving.
3. **Who reviews in cocodb:** any staff account, or a narrower role? Approving
   assigns player numbers.
4. **Non-Baxter tournaments** (the Google Form path) stay manual here. Should
   `coco.submission/1` later accept a name-keyed form, so every tournament
   goes through the same review? Out of scope for now.
