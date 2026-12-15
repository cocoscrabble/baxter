# Split `tournaments/views.py` into a package

Status: **implemented** (all four phases). Code references are pinned to
`b1e2d7e6`.

## Goal

`tournaments/views.py` is 5,055 lines: 138 top-level classes and functions
covering about a dozen unrelated areas (tournament CRUD, pairings, live display,
playoffs, results, scorecards, the sync/import admin pages, user admin). It also
holds code that is not a view:

- ~80 lines of pure layout maths for the live display (`live_shape`,
  `live_columns`, `split_columns`, `live_bracket_layout`, ...) and the
  constants they read;
- context builders that are presenters in all but location
  (`division_standings`, `entrants_for_display`, `results_newest_first`,
  `_playoff_context`, `_series_row`);
- an account policy rule, `can_set_password_for`.

The end state is a `tournaments/views/` package of modules, each a few hundred
lines, depending only on a shared `base` module. Non-view code moves out to
where its kind lives. **No behaviour changes**: the URL map, templates,
permissions and event recording stay exactly as they are.

## Decisions

1. **A package with an empty `__init__.py`, not a re-export shim.** Each class
   is importable from exactly one place. A shim would keep `from
   tournaments.views import X` working, but it would silently break `mock.patch`:
   patching `tournaments.views.get_player_source` would replace the shim's name
   while the submodule keeps calling the real one. Every importer is updated
   instead. There are few of them: `tournaments/urls.py`, `baxter/urls.py`
   (`SyncTriggerView`), nine test files, and three `patch(...)` targets in
   `test_registration.py`.

2. **The guard tests need no change.** `test_event_completeness` walks the
   URL resolver and checks `view_class.__module__.startswith("tournaments")`;
   `test_admin_index` and `test_admin_log` find views through the resolver and
   `inspect.getsource`. They keep working against submodules, and they are part
   of the verification.

3. **Moves first, improvements second.** Phase 2 moves code verbatim, so that
   commit can be reviewed by checking that every top-level definition is
   unchanged (see its verification step). Anything that changes code
   (presenters, the layout module) goes in a phase of its own.

4. **Private helpers may be imported across modules inside the package** during
   phase 2 (`from .pairings import _pairings_body_response`); phase 4 removes
   the cases that remain. Renaming them in the move commit would make the move
   unreviewable.

5. **Group by feature, not by kind.** A director's mental model is "the pairings
   tab", "playoffs", "admin". Every module depends only on `base`. The one
   exception, `live`, depends on `division` and `playoff` until phase 4 turns
   those dependencies into presenters.

## Target layout

Sizes are measured from `b1e2d7e6` (lines including spacing, before each
module's own imports).

| Module | ~Lines | Contents |
|---|---|---|
| `views/base.py` | 280 | The permission and URL mixins (`TournamentURLMixin`, `CanEditTournamentMixin`, `DivisionURLMixin`, `CanEditDivisionMixin`, `IsAdminMixin`, `VisibleDivisionMixin`, `PubliclyVisibleDivisionMixin`, `DivisionNavMixin`, `CanReadTournamentLogMixin`, `CanDeleteTournamentMixin`), `_resolve_tournament`, `_resolve_division`, `_redirect_to_canonical`, `_ensure_visible_division`, `edit_key`, `_read_int`, and `DivisionEditGridView` (the base for the entrants and results grids as well as the setup grids) |
| `views/tournament.py` | 475 | `TournamentListView`, `TournamentCreateView`, `FakeTournamentCreateView`, `WhatIfImportView`, `TournamentDetailView`, `SyncTriggerView`, `TournamentSubmitRatingView`, `TournamentUpdateView`, `TournamentActivityView`, `TournamentEventLogExportView`, `TournamentDeleteView`, plus `_tournament_payload`, `_default_whatif_name`, `_rating_submission_context` |
| `views/division.py` | 490 | Division CRUD (`DivisionCreateView`, `DivisionDeleteView`, `DivisionRestoreView`, `DivisionRenameView`, `DivisionRootRedirectView`), the public tabs (`DivisionAllResultsView`, `DivisionStatisticsView`, `DivisionPlayerView`, `DivisionEntrantsView`, `DivisionStandingsView`, `DivisionStandingsTableView`, `DivisionLiveRatingsView`), the embeds, and (until phase 4) `division_standings`, `entrants_for_display`, `results_newest_first`, `playerdb_url` |
| `views/entrants.py` | 555 | `DivisionRegisterView`, `BulkImportEntrantsView`, `DivisionEntrantsEditView`, `DivisionRefreshRatingsView`, `DivisionReseedEntrantsView`, `_EntrantAbsenceView`, `DivisionWithdrawEntrantView`, `DivisionRejoinEntrantView` |
| `views/pairings.py` | 710 | The Pair Rounds tab and its actions (`DivisionPairingsView`, `RoundPairingsTabView`, `PublishPairingsView`, `PublishRoundView`, `UnpublishRoundView`, `RedrawDraftsView`, `AddFixedPairingView`, `RemoveFixedPairingView`, `RemoveFixedPairingsView`, `FixPlayoffStartView`, `ForfeitGameView`, `SimulateMatchView`, `SimulateRoundView`), the public pairings (`_PublishedPairingsMixin`, `PublishedPairingsView`, `DivisionPublishedPairingsView`), and their helpers (`_pairings_body_response`, `_repaired_before_start`, `_unseen_drafts`, `_draft_boards`, `_rounds_phrase`, `_editor_pairings_context`, `_autogenerate_pairable_rounds`, `_entrants_for_editing`, `_read_request_data`, `_simulation_response`, `_require_published_round`) |
| `views/explore.py` | 120 | `DivisionExploreView`, `_int_or`, `_division_seed` |
| `views/setup.py` | 330 | `DivisionSettingsEditView`, `DivisionRoundPairingsEditView`, `DivisionRoundPairingsPreviewView`, `DivisionPairingMethodPreviewView`, the fixed pairings/tables/fixtures/board-table grids, `EditPresenceView`, `_validate_blocks` |
| `views/results.py` | 520 | `DivisionEditResultsView`, `ResultSlipAccessMixin`, `ResultSlipCreateView`, `ResultSlipSubmittedView`, `DivisionScorecardsView`, `DivisionScorecardsDownloadView`, `DivisionResultsExportView`, `DOCX_CONTENT_TYPE`, `_BLANK_RESULT_SIGNALS`, and the result-card helpers |
| `views/playoff.py` | 335 | `DivisionPlayoffView`, `PlayoffSetupView`, and (until phase 4) `_playoff_context`, `_series_row` |
| `views/live.py` | 300 | `_LiveDisplayMixin`, the five `Live*View`s, `_live_series_card`, `LIVE_REFRESH_SECONDS`, `LIVE_RECENT_RESULTS` |
| `views/admin.py` | 620 | `AdminIndexView`, `AdminLogView`, `AdminActionAttachmentView`, `DatabaseExportView`, `UserListView`, `UserSetPasswordView`, `PlayerImportView`, `RosterImportView`, `PlayerMergeView`, `WespaImportView`, and (until phase 4) `can_set_password_for` |

Two helpers move away from the neighbours they sit next to today, because of
who calls them: `_entrants_for_editing` is used only by the pairings tab's
editor context, and the simulate views re-render the pairings body through
`_pairings_body_response`. With those two moves, plus `DivisionEditGridView` in
`base`, every module except `live` depends only on `base`.

## Phases

### Phase 1: the live layout maths leaves views — done

Move `ceil_div`, `live_overhead`, `live_shape`, `live_columns`,
`split_columns`, `live_card_ems`, `live_bracket_layout` and the layout
constants (`LIVE_ROW_EMS` through `LIVE_UPDATED_EMS`; not
`LIVE_REFRESH_SECONDS`/`LIVE_RECENT_RESULTS`, which the views read) to a new
`tournaments/live_layout.py`. It is standard library only, like
`pairing_diagram/render.py`; add it to that module's import-purity test, or
give it a test of its own.

`LivePlayoffView` computes column heights inline from `LIVE_COLUMN_HEADING_EMS`
and `LIVE_PLACE_ROW_EMS` (`views.py:2576–2589`). Move that arithmetic into
`live_layout` as two functions (a bracket column's height from its cards, a
placements column's from its row count), so no layout constant is read outside
the module.

*Verify:* `test_live_display` (update its import), plus the live pages
rendered by `/verify` at the usual sizes; the layout must be pixel-identical.
One commit.

*Done:* `tournaments/live_layout.py`, with `bracket_column_ems` and
`placements_column_ems` for the bracket's heights, and a stdlib-only test in
`test_live_display`. Checked by rendering all five live pages (full page and
Datastar fragment) for a 37-player field and a placed bracket, before and
after: byte-identical apart from the "Updated" clock.

### Phase 2: the move (no code changes) — done

Done by a script, not by hand, so it can be re-run if `views.py` changes before
this lands:

1. Parse `views.py` with `ast`. Assign every top-level definition and
   module-level constant to a module using the table above; the script fails
   if anything is unassigned or assigned twice.
2. Write each module as: a one-paragraph docstring, the whole original import
   header, `from .base import ...` (and, for `live`, its imports from
   `.division` and `.playoff`) for the names it uses, then its definitions in
   their original order, with their source text sliced exactly (comments
   included).
3. `uv run ruff check --fix tournaments/views/` removes the unused imports
   (F401); `ruff format` tidies the result. Check the original header for
   side-effect imports (`# noqa: F401`) before trusting this step.
4. Delete `views.py`. Point `tournaments/urls.py` at the submodules
   (`from .views.pairings import ...`), and the same for `baxter/urls.py` and
   the tests. The three `patch("tournaments.views.get_player_source")` calls
   become `tournaments.views.entrants.get_player_source`.

*Verify:*

- **Same definitions.** A one-off check that every top-level name in the old
  file exists in exactly one new module with an identical `ast.dump`. This is
  what makes the commit reviewable without reading 5,000 moved lines.
- **Same URL map.** For every pattern under `get_resolver()`, the view class's
  `__qualname__` is unchanged (only its `__module__` changes).
- `make test-all`, `ruff check`, `ruff format --check`, and
  `manage.py check`.
- `/verify` smoke test: a tournament through create → register → pair → publish
  → result → live display → playoff, plus the admin index logged in as an
  admin and the public pages logged out.

One commit, its message marked as move only.

*Done:* 135 definitions, identical ASTs; URL map identical (171 patterns).
Two things the script had to handle that the plan did not foresee: relative
imports gain a dot (including `from . import wespa_sync`), and a patch target
can be an imported name rather than a definition (`get_player_source`, now
patched in `views.entrants`). The route sweep (GET every route as admin and
logged out, empty POST to every POST-only one) found no 500s.

### Phase 3: imports tidy-up — done

Each module ends phase 2 with the original header's imports that it actually
uses. Confirm that none still imports another feature module except the
documented `live` edges. Update CLAUDE.md where it names `views.py` (the event
log section's "direct view writes" rule still reads correctly). The references
in `plans/PLAN.md` are historical, pinned to their own commit, and stay as
they are.

*Done:* the sibling imports are as planned (every module imports `base` only;
`live` also `division` and `playoff`). CLAUDE.md's code standards now state the
package's rules.

### Phase 4: presenters out of the views — done

Each step is its own commit:

- `division_standings`, `entrants_for_display`, `results_newest_first` →
  a presenter module next to `pairings_view.py` (say `division_view.py`).
  Callers: `division.py`, `live.py`, `test_public_api`, `test_registration`.
- `_playoff_context`, `_series_row` → `playoff_view.py`, made public.
  Callers: `playoff.py`, `live.py`, `test_playoff_rounds`.
- `can_set_password_for` → a method on `users.models.User` beside
  `has_role_at_least`, which it is defined in terms of. CLAUDE.md names it
  (Admin pages section); update that line.

After this, `live` depends only on `base` and the presenters, and no view
module imports another feature module.

*Done:* `tournaments/division_view.py` and `tournaments/playoff_view.py` (the
playoff builders are now the public `playoff_context` and `series_row`), and
`User.can_set_password_for`. Each moved body is unchanged (checked by AST). The
package's module docstrings were rewrapped in the same pass.

## Risks

- **Open branches that edit `views.py` will conflict**, and the conflict is not
  textual: their hunks have to be re-applied in the new module. Land phase 2
  when nothing else touching views is in flight, and rebase anything left
  before it lands. The script in phase 2 exists so the move can be redone on a
  newer `views.py` rather than rebased.
- **Import cycles.** The package's modules import only `base` (and `live` its
  two neighbours), and none of them imports `urls`, so none can form. Lazy
  imports inside view methods stay as they are.
- **Template names and URL names do not change**, so neither do the templates
  and `reverse()` calls. Nothing outside Python refers to `views.py`.
