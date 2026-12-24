# Ratings interchange: Baxter ↔ cocodb, automated both ways

**Program-level, both repos, one integrated design.** Both are owned by the
same person, so this document is the plan for both sides: no separate
ratings-side plan, and no cross-repo sign-off step. Replaces the push half of
`PLAN_COCO_PROGRAM.md` (decision 8, "Push = native artifacts as a download; a
human commits them") and changes how `T-` numbers are resolved (decision 3).
Everything else in that plan — the governing principles, the roster contract,
the live projection — stands, and this document assumes it.

The goal: once a tournament is over, the director presses **Submit** in Baxter
and their part is done. A cocodb staff member signs it off on one page in
cocodb, and everything after that (files, commit, checks, merge, deploy,
rating) is automatic. Nobody touches GitHub. Baxter then serves the **official** ratings, and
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
   cocodb staff make it once, at sign-off. The answer goes back to Baxter as an
   exact mapping (`T-7 → 0266`), which Baxter applies without asking anyone
   again.
9. **One human decision, made by cocodb staff, and everything else automatic.**
   Baxter accounts are self-registered, so what enters the official record is
   signed off on cocodb's side (§2). That sign-off is the only manual step. The
   director submits and is done, and nobody needs GitHub: cocodb drives the
   repo and reports back. Files in git can still be read, edited and reverted
   by anyone who wants to.

## The design

```
 Baxter                                cocodb                       GitHub
 ──────                                ──────                       ──────
 director: "Submit for rating"
   POST /api/submissions/  ──────────▶ validate + dry-run rate
   ◀── 201 {id, problems, preview} ─── (Submission row, persistent)
   director is done                     staff sign-off at /manage:
                                         guests, order, preview,
                                         "Approve"  ───────────────▶ branch + PR
                                                                     (auto-merge on)
                                                                     CI: test (required)
                                         progress shown here ◀──── squash-merge → deploy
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
  "source": {"system": "baxter", "tournament": "t_8k2m9q4x"},
  "supersedes": null,
  "tournament": {"name": "…", "location": "Seattle", "start_date": "2026-11-07",
                 "end_date": "2026-11-09", "director": "…"},
  "divisions": [
    {"division": "d_3hf7wa1c", "name": "D1", "digest": "…",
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
  becomes a cocodb player except by a staff decision at sign-off (§2). The old
  "push blocked until resolved" step becomes the sign-off itself.
- **cocodb answers immediately** with the problems it can see and a **dry run**:
  it renders the files in a scratch copy of the corpus it already ships in its
  image, runs `validate.check`, then rates the history with this tournament
  appended. The response carries the problems and the projected official
  ratings. Every mistake that used to surface as a failed CI run after a
  hand-made commit now surfaces at the moment of submission: data errors to the
  director, everything else on the sign-off page. A gap only staff can fill (a
  `T-` player, an ordering question) is not an error; it is what the sign-off
  page asks about.
- **Persistent on cocodb**: a `Submission` row (document, status, problems, the
  staff decisions, PR url). It's hand-entered data that no file reproduces,
  like `PlayerDetails`, so `build_db` never touches it.
- **Idempotent and supersedable.** Re-posting an identical document returns the
  existing submission. A correction after submission (a score fixed in Baxter)
  is a new submission with `supersedes`. If the earlier one is already merged
  and frozen in a milestone, cocodb writes the `manifest.json` amendment in the
  same PR, since the ratings repo is the only side that knows what freezing
  requires.

### 2. Sign-off and merge: one staff decision in cocodb, then automatic

**Settled 2026-11-28.** The director presses **Submit** and is done. A cocodb
staff member signs off once, in cocodb's own pages, and everything after that
is automatic. **Nobody has to use GitHub:** cocodb drives the repo itself (§2a)
and shows its progress, failures and the fixes for them on the same page.

**Why every submission needs a sign-off.** Baxter has open registration
(`/register/`), and every new account is a Director who can create a tournament
and enter results. Official ratings are a published record, so "is this a real
event, run by someone entitled to submit it" is a judgement that has to come
from cocodb's side, along with the identity decisions only cocodb can make.
The sign-off is that judgement. It is made once per submission, not per file
or per player, and the page does all the preparation.

**The director's part (Baxter).**
1. **Submit for rating** appears on the tournament page for its editors once
   every public division is finished. It is refused for sandbox tournaments
   (fake, what-if) and leaves out test divisions, as the public API does.
2. Baxter sends the submission (§1) and shows the receipt. If cocodb's dry run
   finds a problem in the director's own data (rare, since Baxter validates
   scores as they're entered), it is listed so they can fix it and submit
   again. Identity and ordering questions are **not** shown to the director.
   They are staff's.
3. From then on the tournament page shows read-only status. The director acts
   again only if staff reject the submission with a reason (for example, "round
   7 is missing a game"), or if they change a result after submitting, which
   Baxter detects by digest and offers as a resubmission.

**The sign-off page (cocodb, `/manage/submissions/<id>/`, `is_staff`).** One
screen with every decision on it:

- **The event:** name, dates, location, director, divisions, game counts, the
  submitting Baxter account, and a link to the tournament's public Baxter page.
  This is where staff judge legitimacy.
- **Each guest (`T-`):** candidate existing players ranked by name similarity,
  each with their last few tournaments to recognize them by. The choice is
  *existing player N* or *new player*. When nobody is a plausible match, "new
  player" is preselected, so the common case is a glance. A new number is
  reserved when the submission is approved, so two submissions in flight can't
  collide.
- **Rating order:** asked only when another tournament on the same date shares
  players. Inside one Baxter tournament the order comes from Baxter: a playoff
  division after the division it qualifies from, as with NACC 2026's D1/D1P.
- **Filename:** prefilled (`nacc2026-d1`), editable.
- **A correction to a frozen tournament:** the amendment reason, prefilled from
  the director's resubmission note, and a list of the games that changed.
- **Preview:** the dry run's official ratings, old → new for every player,
  **recomputed with the staff's choices** (picking "existing player 0123" gives
  the guest 0123's carried rating). Staff sign off on the numbers that will
  actually be published.

**Approve** is enabled only when every decision is made and the dry run with
those decisions passes the same checks CI will run (`validate.check` plus the
rating build). **Reject** takes a reason, which goes back to Baxter. Both are
plain POSTs on cocodb, so a script could drive them too, but the page is the
intended interface.

**After approval, nothing is manual:**
1. cocodb commits one change to a `submission/<id>` branch and opens a PR (§2a)
   with the results and ratings files per division, the `tournaments.csv` rows,
   any `players.csv` lines and any milestone amendment. It is opened with
   **auto-merge (squash)**, so it merges the moment the required `test` check
   passes (§2b). That is the same CI that already gates deploy. Squashing leaves
   **one commit on `main` per submission**.
2. Merging deploys through the existing `deploy` job, and `build_db` rebuilds
   the ratings.
3. cocodb marks the submission `rated` once its deployed ratings feed (§4)
   contains the submission's filenames at the submitted results' sha256. It
   notices this on its next request, so nothing has to be told about a deploy.
   Baxter's hourly sync then picks up the official ratings and the id map (§5).

The sign-off page keeps showing where it is: *approved → checks running →
merged → deployed → rated*.

**One PR at a time.** Approved submissions queue on cocodb, and the next PR
opens only once the previous one has merged or failed. Two open PRs would both
edit `tournaments.csv` and conflict; serializing them costs nothing at a
handful of tournaments a month. Every PR is built from the **current** head of
`main`, never from cocodb's image.

**When something goes wrong, it is handled in cocodb.** GitHub stays available
to anyone who prefers it, but no step requires it:

| Situation | What staff see and do in cocodb |
|---|---|
| A hand commit lands on `main` while a PR is open, and the PR goes `dirty` | Nothing: cocodb rebuilds the PR on the new head and auto-merge resumes. |
| The required check fails | `needs attention`, with the failing step's output pulled from the check run. Approval already required the same checks to pass, so this means the corpus moved underneath, or CI itself failed. **Retry** rebuilds on current `main` and re-runs; **Withdraw** closes it. |
| A mistake is found after it is rated | The director corrects it in Baxter and resubmits; staff sign off on the diff. Or anyone edits the files by hand, as today. |
| The whole tournament should not be rated | **Withdraw** on a rated submission: cocodb opens a revert PR of its one commit, also with auto-merge. When it deploys, the submission is `withdrawn`, and Baxter's mirror drops the official numbers and goes back to `projected`. |

**The freeze window.** A fix or withdrawal takes full effect only until the
tournament is frozen in a milestone. After that its *ratings* are fixed for
good, and only its record follows the file. A withdrawal or correction of a
frozen tournament is an amendment and asks for a reason. `coco-rate milestone`
should warn when it would freeze a submission rated in the last few weeks, so
cuts don't race fresh submissions. Before the freeze, a fix re-rates every
later tournament. Published ratings move, which is the normal consequence of a
corpus fix, and Baxter's feed diff and `last_modified` pass it on to consumers.

**Staff learn there is something to sign off** from the director, who tells
them directly (settled 2026-11-28 for the first pass). Baxter's receipt says so:
"Submitted. Let the CoCo ratings staff know it's waiting for sign-off." cocodb
also shows a count of waiting submissions on `/manage/`, which costs nothing.
Automatic notification is deferred.

The commit is made by a **GitHub App** owned by the `cocoscrabble` org (§2a).
Its credential lives **only in cocodb**. Baxter never writes to the ratings
repo.

### 2b. Prerequisite: protect the ratings repo's `main` — **DONE 2026-11-28**

Until now it had no protection at all: no rulesets, no branch protection, and
auto-merge disabled. CI ran, and `deploy` waited on `test`, but nothing stopped
a failing commit landing on `main`; it just didn't deploy. Auto-merge is
meaningless without a required check, since GitHub merges as soon as it is
enabled. So, mirroring Baxter's split between an integrity ruleset and an
access ruleset:

- **`main: integrity`** (ruleset 28309751): blocks deletion and force-pushes.
  **No bypass**, for anyone.
- **`main: required checks`** (ruleset 28309753): the `test` check (GitHub
  Actions, integration 15368) must pass. It is not strict, so a PR need not be
  up to date with `main`, and no reviews are required: the sign-off already
  happened in cocodb, a GitHub review would duplicate it and put staff in
  GitHub, and the App cannot approve its own PRs anyway.
  - **Bypass: the admin, maintain and write repository roles.** That is
    everyone who commits today: admins, `spherulitic` (maintain) and
    `davidwaynedyer` (write, who does most web-editor result uploads). The
    GitHub web editor and hand fixes keep working unchanged. **The App is not
    on the list.** An App is not a repository role, so the role bypasses don't
    cover it, and it goes through the check. Phase 4 verifies that against a
    deliberately failing submission. A hand commit that lands while a
    submission PR is open is absorbed by cocodb's rebuild (§2).
- **Repo settings:** `allow_auto_merge` and `delete_branch_on_merge` on; squash
  merge was already allowed.

What this changes for people today is only the integrity rules. Required checks
bind only non-bypass actors, which until phase 4 is nobody.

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
   write**, **Checks: read** and **Actions: read** (so the sign-off page can
   show a failing check's output), Metadata: read (mandatory). Nothing else,
   and no org permissions.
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

**`data/sources.csv`** (`Filename,Source`), one row per linked tournament:
`nacc2026-d1,baxter:d_3hf7wa1c`: the division's **public id**, never a
database key. *Changed 2026-11-28:* the first cut used Baxter pks
(`baxter:42:118`), which broke Baxter's rule that nothing outside the database
holds a pk. The event log replays into fresh databases with fresh pks, and a
pk-based link needed a date-window heuristic to stop a laptop's pks matching
production's. Public ids (`t_…`/`d_…`, minted at creation, carried in the
creating event so replay restores them; see Baxter's `CLAUDE.md`, "Public ids")
remove both problems. The public API uses the same ids.

*Changed from an appended `tournaments.csv` column while implementing:*
`TournamentEntry` (and `paths`) are part of the rating-engine fingerprint
(`milestone.engine_fingerprint`), so widening the row would fail
`test_engine_unchanged`. Getting past that means cutting a milestone, which
would freeze every tournament rated since the last one, for a column the
replay never reads. Provenance isn't a rating input, so it gets its own file,
read only by code outside the fingerprint: `validate.read_sources` /
`_check_sources` (the file is optional; each row must name a listed tournament,
match `baxter:d_<8 chars>`, and be the only row for its filename and for its
source) and `build_db`, which copies it onto `ratings.Tournament.source`.

cocodb writes a row on every submission. The Baxter tournaments already in the
corpus (Seattle Oct 2026, NACC 2026, any others with number columns) get theirs
added by hand once, reading each division's id off the foot of its Baxter
page. **Done 2026-11-28** for all eleven (phase 1 below). The footer has since
been removed (2026-12-23); a division's id is in the public API
(`/api/v1/tournaments/<id>/`) and on the model.

Baxter refuses a link to a test division or a sandbox, which can never have
been rated, and reports anything it cannot link (`official_ratings.link`).

### 4. Official ratings: cocodb → Baxter

`GET /api/ratings/`, a `coco.ratings/1` document. It's token-authenticated like
the roster, has no pagination (the whole corpus is ~140 tournaments and ~3,000
result rows), and is built from an explicit field whitelist like `roster.py`:

```json
{"schema": "coco.ratings/1", "generated_at": "…",
 "code_rev": "…", "milestone": "charlottesville-2026",
 "tournaments": [
   {"filename": "nacc2026-d1", "name": "…", "division": "D1",
    "date": "2026-11-08", "source": "baxter:d_3hf7wa1c",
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

### 4a. cocodb tells Baxter when the feed changed — **BUILT 2026-11-28**

So official ratings show in Baxter within seconds of a cocodb deploy, not at
the next hourly sync:

- **When:** cocodb's `app.json` **postdeploy** runs `notify_baxter`, not the
  release phase. The release phase runs before the new container takes
  traffic, so Baxter, told then, would fetch the old feed.
- **Only on a real change:** it compares the feed's ETag with the last one
  Baxter was successfully told about (`BaxterNotification`), so a deploy that
  changed no rating does not ping. That covers new tournaments and
  re-ratings alike.
- **Never fails a deploy:** it always exits 0, records the outcome, and the
  hourly cron remains the backstop.
- **Baxter:** `POST /api/sync/` (`SyncTriggerView`, `SYNC_TRIGGER_TOKEN`) runs
  the same `run_sync` as the cron, recorded as "requested by the ratings
  database", and answers with its summary.
- **Config:** `SYNC_TRIGGER_TOKEN` for both apps and `BAXTER_SYNC_URL`
  (`https://baxter.cocoscrabble.org/api/sync/`) for cocodb. Unset, it is a
  no-op on both sides.
- **Verified** across two local servers: a ping ran Baxter's sync against
  cocodb and recorded its summary; a second ping was skipped (feed unchanged);
  a wrong token was a recorded 401.
- **To confirm on the first production deploy:** that postdeploy runs after
  the new container is live, so Baxter reads the new feed. The sync record on
  `/players/roster/` shows what it got.

### 5. Submission status and the id map: cocodb → Baxter

`GET /api/submissions/<id>/` returns status (`awaiting_signoff`, `rejected` +
reason, `approved`, `merging`, `needs_attention`, `rated`, `withdrawn`),
problems meant for the director, and once approved, the **id map**:
`{"T-7": "0266", "T-9": "0123"}`. It never exposes PR urls or check output:
those are for staff on cocodb, and the director has nothing to do with them.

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
`performance`. **Adopted as the definition** (2026-11-28).

*Compared with WGPO/NASPA* (2026-11-29). Their performance rating is "the
rating you would have to have had going into the tourney to have your Expected
Wins equal to your Actual Wins": the same fixed point (the rating at which the
event changes nothing) in a win-based system. It is found by trial and error,
and needs the 5% and 95% rules for all-loss and all-win events because a
win-based answer runs off to infinity. Ours is spread-based, matching CoCo
ratings, so it has a closed form and stays finite. What it lacked was a floor:
across the 1,685 published results it ranged from −80 to 2551, with a
one-game loss at 78. It is now **floored at 300**, the floor new ratings
already had (`RATING_FLOOR`; ratings `eb91e9a`, milestone re-cut `76190f6`).
No rating moves. Phase 2 checks it
over the corpus (for example, that a player who gained rating has
performance above their old rating) before it is published, and it can be
revisited then.

### 7. One sync run on Baxter

`pull_roster` becomes the general cocodb sync (keep the command name, and the
cron entry in `app.json` moves to hourly): open submissions, roster, then
ratings feed, in that order. *Changed 2026-11-29, found running both apps
locally end to end:* the first cut put the roster first, "so an id map never
points at a number Baxter has not seen". But the deploy that rates a
tournament also publishes its new player on the roster, so the roster row
matched the still-unrenumbered guest by name and was held back for someone to
confirm what the id map did a moment later. Applying the id map first fixes
that: the guest already holds the new number, and the roster row updates them.
A number Baxter has not seen is no problem either way: `apply_id_map`
renumbers the guest onto it and the roster row fills them in. It's one `run_sync`, one `RosterSync`-style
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
  is finished (§2). After that, read-only status: *submitted, awaiting
  sign-off → approved → rated*, or *returned: <staff's reason>*. If a
  division's digest has moved since submission: "changed since submitted —
  resubmit". There is nothing else for the director to do.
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

### Phase 1 — the link and the ratings feed (read-only) — **DONE 2026-11-28**

- *ratings* (`07b3c42`, committed, **not yet pushed**: a push to `main`
  deploys): `data/sources.csv` + validator + `ratings.Tournament.source` (§3);
  `GET /api/ratings/` (`ratings/feed.py`, field whitelist pinned by a test);
  an ETag on both feeds, computed without `generated_at`
  (`ratings/documents.py`).
- *Baxter:* `OfficialRatings` / `OfficialResult` mirror, written only by
  `official_ratings.apply_feed`; the roster sync fetches the feed second, with
  `If-None-Match`, and records it on the same `RosterSync` row and admin-log
  entry (`feed_*` fields). The cron moves to hourly. `RATINGS_API_URL` defaults
  to the roster URL's sibling, so production needs no new config. The division
  ratings page leads with the official numbers once they exist, with the
  projection beside them. The public API side waits for `PLAN_PUBLIC_API.md`.
- *Verified* over real HTTP against a local cocodb built from the real corpus
  with a scratch `sources.csv`:
  - The first pull mirrored NACC 2026 D1's 28 results, with values identical to
    cocodb's feed.
  - A link to a nonexistent division was reported, not applied.
  - The second pull was a bodiless 304, logged "Official ratings: unchanged".
  - A bad token was recorded on the sync row and flagged in the admin log, and
    the mirror and the last good ETag were kept.
  - The page renders logged out.
- *Deployed 2026-11-28:* ratings `ad4cb9c` and `92bef47` (public-id sources),
  Baxter `07d97f46` (the mirror plus public ids).
- *Backfilled* (ratings `95f76f2`): `sources.csv` links all eleven tournaments
  Baxter ran (the number-keyed results files): Vancouver Sept, PDX 20/32,
  Charlottesville Autumn, both Seattle October one-days, the five NACC 2026
  divisions, and Providence November. Ids were read off the public division
  pages. Each pairing was checked by finding every game in the results file
  (winner, loser, both scores) on the Baxter division's results page: 716
  games, none unmatched. A negative control (Providence November against the
  September and December divisions) matched none.

### Phase 2 — performance rating — **DONE 2026-11-28**

- *Milestone first* (ratings `4f86cb9`): cut with the deployed code, freezing
  the eight tournaments rated since `charlottesville-2026` (140 in all). It was
  additive: every previous history row survived with identical ratings, and
  398 were only re-keyed from name to CoCo number.
- *Engine* (ratings `d531ca9`): `RatingsCalculator.performance_rating`, with
  the per-game ρ/ν terms extracted into one helper shared with the rating (a
  pure move; golden byte-identical). It is computed in `RatingsDB.update` for
  rated **and frozen** tournaments alike, since frozen ones are never re-rated.
  It uses opponents' deviations at the **published two places**: otherwise a
  frozen tournament, whose deviations come back rounded from `history.csv`,
  reported a performance 1 off its as-rated value, and the milestone's
  seeding-equivalence tests caught it. `TournamentResult.performance` and the
  feed's `performance` field carry it.
- *Re-cut* (ratings `172cf2d`) to record the new engine fingerprint. Only
  `code_rev` and `engine_sha256` changed.
- *Checked over the whole corpus:* every one of 1,685 results has a
  performance, and no rating change disagrees in sign with (performance −
  starting rating).
- *Baxter:* `coco-ratings` relocked to `172cf2d`; `Projection.performance`
  uses the same method at the same precision; `OfficialResult.performance`
  (optional in the feed, so an older feed still parses); a Performance column
  on the ratings page. `test_live_ratings_corpus` now compares performance
  exactly as well.

### Phase 3 — submission, dry run and sign-off (no GitHub yet) — **BUILT 2026-11-28, not yet deployed**

- *cocodb, 3a* (ratings `069fa9f`): a new `submissions` app, kept apart from
  the rebuildable `ratings` projection because sign-offs are hand-decided data.
  - `POST /api/submissions/` on `SUBMISSION_API_TOKEN` takes a
    `coco.submission/1` document. It is parsed strictly (`document.py`; a
    malformed one is a 400).
  - It is rendered into the native files (`render.py`, using cocodb's own
    spelling of every numbered player's name), laid over a scratch copy of the
    corpus, and checked and rated there by a subprocess
    (`dryrun_worker.py`), so the deployed corpus is never touched.
  - Same document again → same submission; a resubmission replaces one still
    waiting.
  - `GET /api/submissions/<id>/` (read token) reports status, the director's
    problems and the id map.
- *cocodb, 3b* (ratings `937028c`): `/manage/submissions/` and the sign-off
  page.
  - Guests are offered existing players with similar names (≥ 0.6
    similarity). Nothing is preselected when a candidate exists; "new player"
    is preselected when none does. A guest mapped onto someone already
    entered in that division is refused.
  - Filenames, order (asked only when other tournaments share the date), and
    a preview recomputed with the choices.
  - Approve reserves numbers under a lock on every open submission and
    re-runs with them. Return needs a reason.
  - Approved submissions offer a zip laid out like the repo. A submission
    becomes "rated" when the deployed build carries its filenames linked to
    its divisions.
- *Baxter, 3c:*
  - `RatingSubmission` and `rating_submission.py`: eligibility (refused for
    sandboxes and unfinished rounds; fewer rounds than scheduled is only a
    warning), the document, send/poll, and `apply_id_map`. That renumbers
    through `roster_import.renumber_player`, now shared with confirmed roster
    resolutions, or merges into an existing player.
  - The Rating panel and Submit button on the tournament page.
  - The hourly sync sends queued submissions, polls open ones and applies new
    id maps.
  - Not an event, and exempt in `test_event_completeness` for that reason.
- *Verified* end to end over real HTTP, scratch databases on both sides:
  1. Baxter pulled a local cocodb's roster.
  2. A tournament of real players plus one guest was submitted (201, dry run
     clean).
  3. Staff approved it in cocodb's UI in the browser.
  4. Baxter's next sync polled it, saw `{"T-1": "0266"}`, and renumbered the
     guest with a logged `player_number_changed`.
- *To deploy:* `SUBMISSION_API_TOKEN` and `SYNC_TRIGGER_TOKEN` must be set
  for both apps, and `BAXTER_SYNC_URL` for cocodb (§4a). These go in the
  `../vps` vault, like `ROSTER_API_TOKEN`. Then push ratings and deploy
  Baxter. Until the token is set, cocodb's endpoint answers 401 and
  Baxter keeps submissions queued with that error shown, so deploying
  first is safe.

### Phase 4 — automatic commit and merge — **BUILT AND REHEARSED 2026-11-29**

*Status:* ratings `0b69c78` (queue, `RepoWriter`, GitHub App adapter, staff
controls, postdeploy and cron), `4b63eb8` (key passed base64-encoded) and
`fe48e1c`; Baxter `29167461` (the needs-attention status); `../vps`
`d2a0e55` and its follow-up (the App's id, key and installation 187056216).
The App is `coco-ratings` (id 5975486), owned by `cocoscrabble`, installed
on `ratings` and `ratings-sandbox`.

*Rehearsed* on `cocoscrabble/ratings-sandbox`: a public copy, because the
free org plan allows rulesets and auto-merge only on public repos. It has the
same rulesets, and its deploy job is skipped by the CI repository guard. The
run used the real App and the real CI:
1. A clean submission's PR merged itself about 40 s after opening.
2. A sabotaged one failed `test`, became needs-attention quoting the failing
   line, and the App's own merge attempt was refused by GitHub ("Required
   status check 'test' is failing").
3. A hand commit made an open PR dirty; cocodb rebuilt the same PR on the new
   main, and it merged with the hand edit intact.
4. Withdraw removed the first again through an auto-merging PR.

Each landed as one squash commit by `coco-ratings[bot]`.



- *ratings repo:* the §2b rulesets and settings. **Done 2026-11-28.**
- *org owner:* create and install the `coco-ratings` App (§2a setup); the
  three values go in the `../vps` vault for cocodb.
- *ratings:*
  - `RepoWriter` + `GitHubAppWriter`: one commit via the Git Data API, a PR
    with squash auto-merge;
  - the one-open-PR queue and automatic rebuild of a `dirty` PR;
  - progress on the sign-off page, `needs_attention` with the failing check's
    output, Retry and Withdraw (a revert PR);
  - `rated` / `withdrawn` detection from the feed;
  - the milestone-cut warning for recent submissions.
  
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
  - Withdraw marks the submission `withdrawn` and drops Baxter back to
    `projected`.

  Then, against the real repo: a tournament with one new guest goes from
  Submit, through one sign-off, to rated, with **no one opening GitHub**; the
  guest becomes `0266` in Baxter with no director confirmation; and a replay of
  the Baxter log still verifies.

### Phase 5 — corrections — **BUILT AND REHEARSED 2026-11-29**

- A resubmission whose predecessor is approved or rated is a **correction**.
  It keeps the predecessor's filenames, order and guests' numbers; the
  predecessor is superseded only once the correction is rated. Before this,
  a correction would have been rated a second time under new filenames.
- `overlay.py` is the one place a submission meets a repository (dry run,
  PR, zip). It never appends a row twice. A frozen tournament's changed
  results file gets its `manifest.json` amendment (sha256, date, reason) in
  the milestone's own format, so the diff is only the new entry. Approving a
  frozen correction requires the reason, prefilled from the director's
  "What changed?" note on Baxter's Submit again.
- "Rated" is now by **content**: approval records each results file's
  sha256, and the submission is rated once the deployed file matches. That
  is the only test that works for a correction, whose filename was deployed
  all along.
- The sign-off page lists what a correction changed, game by game.
- *Verified:* a frozen correction of the real providence-nov2026 dry-runs
  clean, with its record following the new score and its ratings exactly as
  published. On ratings-sandbox with the real App and CI, an unfrozen
  correction merged as a one-line change, and a frozen one merged with its
  amendment, the manifest diff being the entry alone.
- *Not covered:* withdrawing a frozen tournament (removing frozen history is
  a milestone question, not an amendment); a correction that changes who
  played (the milestone refuses a frozen file whose players differ from its
  history, and the dry run reports it).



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
  human decision", "deliberately not an API") **holds**: staff still decide
  every new number, now on the sign-off page instead of by editing
  `players.csv`. That plan and the ratings `plans/README.md` get a pointer
  here when the work starts. This document is the plan for both repos.
- `PLAN_PUBLIC_API.md` takes its ratings and players from this plan.

## Open questions

1. ~~**Ratings-side sign-off**~~: **not needed** (2026-11-28). One owner for
   both repos, so the submission queue, the `Source` column and the
   performance definition (§6) are adopted as designed and iterated on here.
2. ~~**GitHub App or fine-grained token**~~ — **settled 2026-11-28: a GitHub
   App** owned by `cocoscrabble`, behind the `RepoWriter` seam (§2a).
3. ~~**Who signs off in cocodb**~~ — **settled 2026-11-28:** any staff
   account (`is_staff`), on the existing `/manage` gate.
4. ~~**Ruleset bypass for admins**~~ — **settled 2026-11-28:** admins keep
   committing directly to `main`, and so do maintainers and writers, since
   the main web-editor user has write (§2b). Applied.
5. ~~**How staff hear about a pending submission**~~ — **deferred
   2026-11-28:** the director tells the staff themselves for the first pass
   (§2). Designing real notification comes later; cocodb has no outbound mail
   yet (`ratings/CLAUDE.md`).
6. **Non-Baxter tournaments** (the Google Form path) stay manual here. Should
   `coco.submission/1` later accept a name-keyed form, so every tournament
   goes through the same review? Out of scope for now.
