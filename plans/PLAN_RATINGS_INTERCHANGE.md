# Ratings interchange: Baxter ↔ cocodb, automated both ways

**Program-level, both repos.** Replaces the push half of
`PLAN_COCO_PROGRAM.md` (decision 8, "Push = native artifacts as a download; a
human commits them") and changes how `T-` numbers are resolved (decision 3).
Everything else in that plan — the governing principles, the roster contract,
the live projection — stands, and this document assumes it.

The goal: once a tournament is over, getting it rated takes one click in Baxter
and, in the common case, nothing else. A clean submission is committed and
merged automatically; a human is asked only about genuinely ambiguous
identities or rating order. Baxter then serves the **official** ratings, and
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
tournament blocked. Four more:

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
8. **Identity decisions are made once, at the authority.** Matching a guest by
   name is a guess. Today it is made twice: by whoever edits `players.csv`, and
   again by a Baxter director confirming the pull's suggestion. Under this plan
   cocodb makes it once. It assigns a number itself when the name resembles
   nobody on file, and holds the submission for staff when there is a plausible
   match. The answer goes back to Baxter as an exact mapping (`T-7 → 0266`),
   which Baxter applies without asking anyone again.
9. **Automatic by default; a human only where a fix after the fact isn't
   cheap.** Files in git can be read, edited and reverted, so a clean
   submission merges itself (§2). Review is reserved for identity ambiguity,
   rating-order ambiguity and frozen records.

## The design

```
 Baxter                                cocodb                       GitHub
 ──────                                ──────                       ──────
 director: "Submit for rating"
   POST /api/submissions/  ──────────▶ validate + dry-run rate
   ◀── 201 {id, problems, preview} ─── (Submission row, persistent)
                                        clean? ─────────────────────▶ branch + PR
                                        held? staff review at           (auto-merge on)
                                         /manage, then "Approve" ──▶  CI: test (required)
                                                                     squash-merge → deploy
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

### 2. Commit and merge: cocodb → GitHub, merged automatically

**Settled 2026-11-28: a clean submission merges itself.** Git as the source
of truth is what makes this safe. The files are human-readable and editable,
and every change has history. So the common case (everything checks out) needs
no human, and the uncommon case (something was wrong) is fixed afterwards the
same way any corpus mistake is fixed today: edit the file, or revert the
commit.

A human is held in the loop **only where a fix after the fact is not cheap**:

| Held for staff review | Why it is not a "fix it later" case |
|---|---|
| A `T-` guest with a **plausible match** among existing players (name similarity over `players.Player`) | Choosing wrongly either splits one career in two or merges two people's histories. Undoing that means editing results files *and* merging or renaming in Baxter, in two systems. A guest with **no** plausible match is assigned the next number automatically (see below). |
| **Order ambiguity**: another tournament on the same date shares players, and the order isn't implied by Baxter | Order changes ratings, and a wrong guess shows up silently as slightly wrong numbers rather than as a failure. (Divisions *within* one Baxter tournament take their order from Baxter: a playoff division after the division it qualifies from, as with NACC 2026's D1/D1P.) |
| A correction to a **frozen** (milestoned) tournament | It needs a `manifest.json` amendment with a reason, which is a deliberate act on a published record. |
| The dry run reported **problems** | Nothing to merge until they are fixed, in Baxter (resubmit) or by staff. |

Everything else goes straight through:

1. On a clean submission, cocodb commits to a `submission/<id>` branch and opens
   a PR (§2a) containing the results and ratings files per division, the
   `tournaments.csv` rows, and any `players.csv` lines. It is opened with
   **auto-merge (squash) enabled**, so it merges the moment the required check
   passes. Squashing leaves **one commit on `main` per submission**, which is
   what makes "revert it" a single action.
2. The required `test` check is the same CI that gates deploy today
   (`coco-rate check` + the full build + both test suites). Merging deploys
   through the existing `deploy` job.
3. A held submission waits at `/manage/submissions/<id>/` (staff, `is_staff`,
   already gated by `ManageAccessTest`). Staff resolve the guests, set Order, or
   write the amendment reason, then **Approve**, which takes the same path as
   step 1, auto-merge included. A held submission never opens a PR, so no
   half-decided files sit on GitHub.

**Guests with no plausible match** get the next free number automatically. That
is a guess the system can make well: the cost of being wrong (a real existing
player wasn't recognized) is the same split career, but the case only arises
when the name resembles nobody on file. So it is rare, and the fix is ordinary
file editing plus a `player_merged` in Baxter. The similarity threshold should
be generous, so that "hold" is the default whenever there is doubt; it can be
tuned from the review queue. A reservation table on cocodb hands out numbers,
so two submissions in flight can't collide.

**One PR at a time.** Submissions are queued on cocodb, and the next PR is opened
only once the previous one has merged (or failed). Two open PRs would both edit
`tournaments.csv` and conflict; serializing them costs nothing at a handful of
tournaments a month and needs no merge queue. Every PR is built from the
**current** head of `main`, never from cocodb's image. If a hand commit lands
in between and the PR goes `dirty`, cocodb rebuilds it on the new head itself.

**When it goes wrong:**
- **A failing check** leaves the PR open and unmerged, which is the point of
  requiring it. The submission becomes `needs_attention` on both sides (cocodb's
  queue, Baxter's status line) with a link to the failed run. Fix it in Baxter
  and resubmit (the new PR replaces the old one), or push a fix to the branch.
- **A mistake found after merge** is fixed in the files: edit them by hand, or
  correct the result in Baxter and resubmit (§1, `supersedes`). To withdraw a
  whole tournament, `git revert` its one commit. cocodb notices that the
  submission's results have left the deployed feed and marks it `reverted`.
  Baxter's mirror drops the official numbers and the division goes back to
  `projected`.
- **The freeze window.** A fix takes full effect only until the tournament is
  frozen in a milestone (after that its *ratings* are fixed for good, and only
  its record follows the file). So "fix it after the fact" really means "before
  the next milestone cut". `coco-rate milestone` should warn when it would freeze
  a tournament merged automatically in the last few weeks, so cuts don't race
  fresh submissions. Before the freeze, a fix re-rates every later tournament.
  Published ratings move, which is the normal consequence of a corpus fix, and
  Baxter's feed diff and `last_modified` pass it on to consumers.
- **Knowing it happened.** Auto-merged PRs notify repo watchers like any other
  PR. cocodb's `/manage/submissions/` lists every submission with how it got in
  (auto / approved by whom), so there is one place to look.

A submission is `rated` once the deployed ratings feed (§4) contains its
filenames at the submitted results' sha256. cocodb notices that itself on its
next request, so nothing has to be told about a deploy.

The commit is made by a **GitHub App** owned by the `cocoscrabble` org (§2a).
Its credential lives **only in cocodb**. Baxter never writes to the ratings
repo.

### 2b. Prerequisite: protect the ratings repo's `main`

**Today it has no protection at all** (checked 2026-11-28: no rulesets, no
branch protection, auto-merge disabled). CI runs, and `deploy` waits on
`test`, but nothing stops a failing commit landing on `main`. It just doesn't
deploy. Auto-merge is meaningless without a required check: GitHub merges as
soon as it is enabled. So, before phase 4:

- **Ruleset on `main`:** require the `test` status check to pass; block
  force-pushes and deletion. No required reviews. The App cannot approve its own
  PRs, and requiring one would bring the human click back.
- **Bypass list: repo admins (people), not the App.** Admins can still commit
  straight to `main` for hand fixes and the Google Form path, as they do
  today. If that bypass is not wanted, the GitHub web editor offers "create a
  branch and open a PR" on a protected branch, which is little extra friction.
  *(Owner's call.)*
- **Repo settings:** `allow_auto_merge` on, `delete_branch_on_merge` on, squash
  merge allowed.

This is worth doing on its own merits, since today a bad hand commit breaks
`main` silently. It costs nothing to do first.

### 2a. How cocodb writes to the repo: a GitHub App behind a host-neutral seam

**Settled 2026-11-28: a GitHub App, not a personal access token.**

Why not a fine-grained token:
- It belongs to whoever created it. Their name is on every commit, and it
  stops working if they leave the org.
- Fine-grained tokens normally expire within a year, so a rotation would
  silently break submissions.

What the App gives instead:
- It is a bot identity owned by the org (commits show as `coco-ratings[bot]`).
- cocodb holds a private key that cannot be used against GitHub directly. Each
  approval mints a token that lasts one hour and reaches only this repo.
- PRs opened with an App token **trigger workflows**, unlike Actions' own
  `GITHUB_TOKEN`. So the required `coco-rate check` + build still gates every
  merge.

**Setup (once, by an org owner):**

1. Org settings → Developer settings → GitHub Apps → New. Name
   `coco-ratings`. Webhook **inactive**: cocodb only calls GitHub, never
   listens.
2. Repository permissions: **Contents: read & write**, **Pull requests: read &
   write**, Metadata: read (mandatory). Nothing else, and no org permissions.
3. Install it on **only** `cocoscrabble/ratings`.
4. Record the **App ID** and **installation ID**, and generate a **private key**
   (PEM).
5. Do **not** add the App to the `main` ruleset's bypass list (§2b). It must
   go through the required check like anyone else, and auto-merge is how it
   waits for that check.

The three values go to cocodb only, through `../vps` `cocodb_extra_config`:
`GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID`, `GITHUB_APP_PRIVATE_KEY` (the
PEM, in the vault-encrypted `secrets.yml`). As with the API tokens, an unset
value disables approval-to-PR, and approval falls back to the phase 3 download.
It never fails open. Rotation: generate a new key in the App settings, update
the vault, deploy, then delete the old key. Both keys are valid in between.

**Per submission (clean, or approved after hold):**

1. Sign a JWT (RS256; `iss` = App ID, `iat` backdated 60 s for clock skew, `exp`
   ≤ 10 min) with the private key.
2. `POST /app/installations/{installation_id}/access_tokens` → an installation
   token, valid one hour. It is minted per approval and never stored.
3. Build **one commit** with the Git Data API, so a submission is one reviewable
   commit rather than a commit per file (the GitHub web-UI pattern the log shows
   today):
   - `GET /repos/{repo}/git/ref/heads/main` → base commit sha, and its tree;
   - `POST /git/trees` with `base_tree` and every changed file inline (results,
     ratings, `tournaments.csv`, `players.csv`, `manifest.json`);
   - `POST /git/commits` (parent = base);
   - `POST /git/refs` → `refs/heads/submission/<id>`;
   - `POST /pulls` (title from the tournament, body = submission summary, link
     back to `/manage/submissions/<id>/`);
   - enable auto-merge, which is GraphQL-only on GitHub:
     `enablePullRequestAutoMerge(pullRequestId, mergeMethod: SQUASH)`. This is
     covered by the same two permissions. GitHub then merges once `test`
     passes, and never earlier.
4. Store the PR url on the `Submission`. Later syncs read the PR's state
   (merged, open with failing check, `dirty`) to drive `needs_attention` and
   the automatic rebuild.

The read-modify-write of `tournaments.csv` and `players.csv` races against any
other commit to `main`. cocodb reads those files **from the base commit it just
fetched**, not from its own image. Submissions are serialized, one open PR at a
time (§2), so they never race each other. A hand commit that lands in between
turns the PR `dirty`, and cocodb rebuilds it on the new head.

**The seam.** Only this step knows about GitHub. Baxter talks to cocodb alone;
cocodb learns that a submission is `rated` from its own deployed feed (§2),
never by asking GitHub whether the PR merged; and files in git are the truth
wherever git lives. So the GitHub code sits behind one interface in cocodb:

```python
class RepoWriter(Protocol):
    def propose_change(self, branch: str, files: dict[str, bytes],
                       title: str, body: str, auto_merge: bool) -> str:
        """Open a change for review; with auto_merge, merge (squashed) once
        the required checks pass. Returns the review URL."""
    def change_state(self, url: str) -> ChangeState: ...  # open/merged/failing/dirty
    def read_file(self, path: str, ref: str = "main") -> bytes: ...
```

Implementations:
- `GitHubAppWriter`, the only one built now. About 100–150 lines, tested
  against faked HTTP. The JWT needs PyJWT with `cryptography`, added to the
  `web` extra so `coco_ratings` itself stays dependency-free.
- `DownloadWriter`: the phase 3 fallback, which returns a link to the generated
  files.

Leaving GitHub would cost the interchange **one new adapter**, about a day's
work:
- **Forgejo/Gitea** (e.g. Codeberg): its API is close to GitHub's, and it
  has "auto merge when checks succeed".
- **GitLab:** a project access token plus the merge-requests API, where
  auto-merge is "merge when pipeline succeeds".

The real cost of a move would be elsewhere and exists regardless of this plan:
- both repos' CI workflows (Forgejo Actions is largely GitHub-compatible;
  GitLab CI would be a rewrite);
- the `dokku/github-action` deploys, Baxter's `main:deploy` ruleset and
  production environment;
- the `coco-ratings` git dependency URL in Baxter's `pyproject.toml`;
- issue/PR history (Forgejo's migrator imports it).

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
| GitHub contents + PR | `coco-ratings` GitHub App (§2a): App ID, installation ID, private key | cocodb only |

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
  status (`held for review`, `needs attention`, `rated`, `reverted`), the PR
  link and any failing check. If a division's digest has moved since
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

### Phase 4 — automatic commit and merge

- *ratings repo admin, first:* the §2b ruleset (`test` required, admins
  bypass or not, per the owner) and repo settings (`allow_auto_merge`,
  `delete_branch_on_merge`). This is worth doing even before the rest.
- *org owner:* create and install the `coco-ratings` App (§2a setup); the
  three values go in the `../vps` vault for cocodb.
- *ratings:*
  - the hold rules (§2 table), the plausible-match threshold and automatic
    number assignment with reservations;
  - the review page for held submissions;
  - filename/Order suggestion (Order inside one Baxter tournament taken from
    Baxter);
  - `RepoWriter` + `GitHubAppWriter`: one commit via the Git Data API, a PR
    with squash auto-merge;
  - the one-open-PR queue, automatic rebuild of a `dirty` PR, and
    `needs_attention` on a failing check;
  - `rated` / `reverted` detection from the feed;
  - the milestone-cut warning for recent auto-merges.
  
  With the App unconfigured, everything falls back to `DownloadWriter`.
- *Baxter:* apply id maps automatically (`player_number_changed` /
  `player_merged`).
- *Verify:* end to end against a scratch repo first, with a second
  installation of the same App on a throwaway repo, so production config only
  swaps the installation ID. Check that:
  - the PR triggers CI;
  - auto-merge waits for it and **never merges past a failing check** (submit
    a deliberately bad file);
  - a hand commit in between gets the PR rebuilt;
  - reverting the squash commit marks the submission `reverted` and drops
    Baxter back to `projected`.

  Then, against the real repo: a clean tournament goes from submit to rated
  with nobody touching it; a tournament with an unmatched guest does the same,
  and the guest becomes `0266` in Baxter with no confirmation; a guest who
  resembles an existing player is held; and a replay of the Baxter log still
  verifies.

### Phase 5 — corrections

- Resubmission with `supersedes`; cocodb writes the follow-up PR, including a
  milestone amendment when the tournament is frozen. Baxter's "changed since
  submitted" detection by digest.

## Changes to existing plans

- `PLAN_COCO_PROGRAM.md` decision 8 (manual push) is **superseded**, and
  decision 3 (resolution by pull + director confirm) becomes the fallback path.
  Mark both there, with a pointer here, when phase 3 lands. The roster contract
  is unchanged.
- `../ratings/plans/baxter-integration.md` "Out of scope: any ingest endpoint"
  is reversed, with the reason: every submission still ends as a commit
  of ordinary files that CI has checked, so the committed-files model it was
  protecting survives. The same plan's phase 4 ("number assignment stays a
  human decision", "deliberately not an API") is relaxed: cocodb assigns a
  number itself when a guest resembles nobody on file, and holds for staff
  otherwise (principle 8).
  That repo needs its own phase plan for §1–§4. **Not yet written there.**
- `PLAN_PUBLIC_API.md` takes its ratings and players from this plan.

## Open questions

1. **Ratings owner sign-off** on: a submission queue writing PRs into their
   repo; the `Source` column; the performance-rating definition.
2. ~~**GitHub App or fine-grained token**~~ — **settled 2026-11-28: a GitHub
   App** owned by `cocoscrabble`, behind the `RepoWriter` seam (§2a).
3. **Who reviews held submissions in cocodb:** any staff account, or a
   narrower role? Approving decides identities.
4. **Ruleset bypass for admins** on the ratings repo's `main` (§2b): keep
   direct hand commits for admins, or require PRs from everyone?
5. **The plausible-match threshold** for holding a guest. Start generous and
   tune from the queue.
6. **Non-Baxter tournaments** (the Google Form path) stay manual here. Should
   `coco.submission/1` later accept a name-keyed form, so every tournament
   goes through the same review? Out of scope for now.
