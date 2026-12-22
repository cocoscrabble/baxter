# CLAUDE.md

Baxter is a scrabble tournament manager (Django 6.0, Python 3.14) with a Rust
pairing engine. Design/implementation plans live in `plans/` (index in
`plans/README.md`); put new plans there, not in the repo root. The sections
below are the rules that are easy to break — the plans hold the reasoning.

## Development commands

```bash
npm install        # Tabulator for the edit grids; without it dev grids render blank
make test          # fast suite (excludes slow); `make test-all` for everything
make rust-engine   # rebuild the PyO3 extension after editing scrabble-pairing*/
uv run ruff check . && uv run ruff format --check .   # CI fails on either
cargo fmt --manifest-path scrabble-pairing/Cargo.toml  # after Rust edits; CI runs --check
```

## Code standards

- Don't add tests that only exercise Django itself.
- `round` is used as a variable name throughout (a tournament round). Don't
  rename it to avoid shadowing the builtin.
- Views are the `tournaments/views/` package, one module per area. A module
  imports only `views.base` (shared mixins, resolvers, the grid base view);
  anything two areas need goes in `base` or out to a presenter. The package
  re-exports nothing: import from the submodule, and patch it there
  (`tournaments.views.entrants.get_player_source`).
- Pages are built from the components in `templates/components/` (catalogue in
  its README): `{% data_table %}`, `{% split %}`, `{% page_head %}`,
  `{% message %}`, badges, empty states, and forms through the project form
  renderer. Layout and phone fixes go in the component, not the page.
  `test_ui_components` fails on the hand-built version and says which to use.

## Commit as you go

Commit each piece of work as soon as it is done and its tests pass, before
starting the next — even if the user hasn't asked. Changes here usually span
model, command, view, template and plan together, so batched work entangles and
is painful to split. The repo is `jj` (colocated with git): `jj commit -m "..."`,
or `jj commit <paths> -m "..."` to commit only some paths.

## Pairing diagrams

`tournaments/pairing_diagram/` draws a names column with bracket lines per round
(SVG/HTML). `render.py` is standard library only — **no Django or Baxter
imports** (a test enforces it) — and takes a plain spec (format in its
docstring); `driver.py` builds the spec from the engine or a division. Frontends:
`manage.py pairing_diagram` and the public `/pairing-diagram/` page, which is
deliberately unlinked for now (early testers have the URL).

## Pairing engine (Rust)

The engine is the `scrabble-pairing` crate (kept wasm-clean), exposed through the
`scrabble-pairing-py` PyO3 crate as `pair_json(str) -> str`.
`tournaments/pairing/engine.py::pair_with_engine` is the single Python entry
point. There is no Python engine: engine changes go in `scrabble-pairing/src/`
with a `cargo test`. Python keeps only the ORM-facing layer (`PairingData`,
standings/seedings display, `Repeats`/`Starts`, `PairingError`, the
publish/regenerate lifecycle). `tests/corpus/cases.json` is a frozen regression
fixture — don't regenerate it.

**COP is an exact port of liwords' Go COP** (`strategies/cop_go/`, upstream
pinned in `tools/cop-go-oracle/go.mod`), including RNG and sim seeding. A change
to COP is a change upstream first, or a documented departure in `cop_go/mod.rs`
(the only Baxter-shaped file). Check with `tools/cop-go-oracle/compare.py`
(`--stages` for stage-by-stage); `tests/cop_go_parity.rs` freezes cases for CI;
the `cop_request` example prints upstream's request for a Baxter round. See
`plans/PLAN_COP_GO_PORT.md`.

## Playoffs

The bracket is **derived, never stored** (`tournaments/playoff.py`); the only
recorded intent is the playoff config plus its seed snapshot (`playoff_created`).
See `plans/PLAN_PLAYOFFS.md`.

- A game is generated only when it is certainly necessary — no placeholder games.
- `regenerate_pairings` repairs a published window both ways (adds a needed
  decider, deletes a retired game).
- `PlayoffSeries` rows are structure only; never store a score or winner on them.
- Concurrent mode reserves bracket players via the engine's `inactive_players`;
  never touch `Entrant.dropped`.
- A forfeit in a series game is a result on that game (opponent wins by the
  forfeit spread), never the bye-and-forfeit rows an ordinary forfeit becomes:
  the bracket counts only results between the series' players. A player still
  in an unfinished bracket cannot withdraw (`forfeits.in_unfinished_bracket`).

## Starts

A published pairing **owns the start** from the moment it is published: a result
slip keyed the other way is rewritten to match (`result_starts_corrected`). The
policy is two constants that must agree: `PUBLISHED_PAIRING_OWNS_THE_START`
(`tournaments/starts.py`) and `PUBLISHED_ORIENTATION_WINS`
(`scrabble-pairing/src/pair.rs`).

- The board owns the start, not who played whom: a saved pairing whose players
  appear in another game that round is stale and dropped.
- Bye rows are stored real-player-first for display, the reverse of the ledger
  convention; `PairingData.for_division` flips them back.
- Unpublished rounds orient greedily, except a whole RR/quads/sixes block
  (`pairs_whole_block`), which `orient_block` balances across the block. Only
  first meetings flip; a rematch reverses the last one.

## Event log

Every state change is an append-only `TournamentEvent` (`plans/PLAN_EVENT_LOG.md`).

- **Mutations go through commands** (`@records_event` in
  `tournaments/commands.py` and domain modules; grid saves via editgrid
  `on_saved`), never direct view writes. A new mutating POST view must be
  command-backed or exempted in `test_event_completeness.py` (CI fails otherwise).
- **Payloads are pk-free** (name-keyed) and record the values written, not the
  intent ("sync from roster"), so the log replays exactly into a fresh DB.
- Pieces: `events.py` (recorder, `division_digest` — excludes DRAFT rounds,
  `strict_write_guard`), `replay.py` + `replay_tournament --verify`, `fuzz.py` +
  `fuzz_tournament` (meta-invariant: replay reproduces the digest),
  `event_display.py` (the Activity page's wording; `events.py` must not import
  grids).
- **A publish records the board it printed**; replay installs it rather than
  re-running the engine, so engine fixes never rewrite a played tournament. A
  difference on regeneration is reported as drift (`ReplayContext.drift`), fatal
  only in the fuzzer.
- `code_rev` (from `GIT_REV`, else `git rev-parse HEAD`) and `digest_version`
  are stored per event, outside the payload/digest. Digest v3 excludes ratings;
  old v2 events are still checked under v2.
- The activity page and `export_event_log` are gated on
  `CanReadTournamentLogMixin` (tournament editors plus Supervisor and above).

## Public ids

Every tournament/division has a `public_id` (`t_…`/`d_…`). **It is the only id
anything outside this database may hold** (cocodb `sources.csv`, the public API)
— never expose a pk. It is minted at creation and carried in the creating
event's payload; a replay takes the recorded id only if free
(`claim_public_id`), so the id is outside the digest.

## Entrant numbers and ratings

`Entrant.number` is the entrant's **seed**, not a board or table (those are
`board_table_map`/`assign_tables`). The engine sees only the seed.

- **Nobody types it.** It is derived (highest pinned rating first, ties on player
  number) by `commands.reseed_entrants`, which every order-changing path calls.
- **Seeds and pinned ratings freeze once the division is under way** (first
  round leaves draft); after that late entrants are appended. `reseed_entrants`
  is a no-op then, so callers need no guard. Before that, rating changes re-pin
  and reseed (`plans/PLAN_ENTRANTS.md` decision 3).
- Reseeding is its own event, never folded into an add or grid save.
- **Every player-rating write goes through `player_ratings.save_players`**, which
  then calls `players_rerated` (→ `entrant_sync.refresh_upcoming`).
  `test_player_ratings` fails on a `Player.objects.bulk_update` elsewhere.
  **Never call either from inside a command** — replay would read the replay
  DB's player table.
- Publishing first runs `refresh_before_start`; if anything moved, drafts are
  re-paired and the director must publish again.
- Post-start, `/entrants/refresh-ratings/` re-pins ticked entrants on purpose.
  Manual ratings are never offered for refresh. The drift column is editor-only
  (`_entrants_table.html` is shared with the public embed).

## Roster sync, official ratings, WESPA

Player identity and CoCo ratings mirror the central database (`../ratings`)
via `roster_import.py`/`roster_sync.py`; WESPA's whole rating list mirrors into
`WespaPlayer` via `wespa_api.py`/`wespa_ratings.py`/`wespa_sync.py`. Both run
from Dokku cron in `app.json` (roster hourly, WESPA weekly) with
`uv run --no-sync` (plain `uv run` rebuilds the Rust extension in every one-off
container). See `PLAN_COCO_PROGRAM.md`, `PLAN_RATINGS_INTERCHANGE.md`,
`PLAN_WESPA.md`.

- All paths go through `run_sync`, which writes a sync record and exits non-zero
  for cron — unattended failures must be visible.
- **Name matches are never auto-applied.** A roster number matching one local
  guest is held back on the sync record for a human to confirm; two guests with
  one name are left for `/players/merge/` (`player_merged`). WESPA links
  (`Player.wespa_id`) are set by a human or when a name is unique on both sides;
  ambiguity goes to `WespaSync.pending`, absence is not reported.
- A WESPA pull creates no `Player` and deletes nothing.
- **Official ratings** (`official_ratings.py`, `OfficialRatings`/`OfficialResult`)
  are a mirror, not tournament state: no event, not in the digest, written only
  by `apply_feed`. Linked by division public id; test/sandbox links refused,
  unlinked rows reported (`feed_unlinked`). `updated_at` moves only when results
  change, and a division leaving the feed keeps its row (feeds the API's
  last-modified).

## Admin pages

- Every view gated on `IsAdminMixin` must be linked from `/tournaments/manage/`
  (`AdminIndexView`); `test_admin_index` enforces it.
- Every admin action runs inside `admin_log.logged(kind, actor)` (use
  `entry.fail(...)` for refusals); `test_admin_log` enforces it for POST views.
- `/manage/users/` password resets only for accounts strictly below the actor
  (`User.can_set_password_for`).
- `/admin/` is Django's own (gated on `is_staff`, not the role).

## Login throttling

django-axes: 10 failures → 5-minute lockout, keyed on username **and** client
address. The address is the right-most `X-Forwarded-For` entry (Dokku's nginx);
`test_login_throttling` guards this. Axes is off under `manage.py test`; tests
re-enable it with `override_settings`. Lift a lockout with
`manage.py axes_reset_username <username>`.
