# UI components: consistent views, mobile fixed in one place

Status: **phases 0–7 done**: the component layer is in place. Next, the
behavioural and phone fixes on the acceptance list. Code references are pinned
to `10a8685`.

## Goal

Make every page build its common pieces (tables, two-column layouts, badges,
messages, forms, page heads) the same way, so that a fix, above all a phone
fix, is made once and reaches every page that uses the piece.

**Not a visual redesign.** The look stays as it is: the tokens, colours,
system fonts and button roles in `static/css/style.css` are the design
language, and they are kept. At laptop width every phase should render the
same pages as before, apart from the deliberate changes it lists.

## Where things stand

Measured at `10a8685`:

- 91 templates, about 4,300 lines; one stylesheet, `static/css/style.css`,
  2,554 lines, opening with a token block (colour, spacing, radii, type,
  layout). Only 14 inline `style=` attributes in the templates.
- 32 partials (`_*.html`), included 69 times. Nearly all are *feature*
  partials (`_standings_table`, `_result_card`, `_pairing_actions`). The only
  generic ones are `_empty_state` (15 users), `_settings_field`,
  `_tabulator_head` and editgrid's `_table`. No include uses `only`, so every
  partial depends silently on its caller's context.
- **Mobile is fixed page by page.** 15 media queries at five widths (340,
  600, 900, 980, 1200px), each next to the page-specific class it fixes
  (`.standings-table`, `.explore-compare`, `.pairings-body--split`,
  `.playoff-bracket`, ...). A fix to one table or layout reaches no other.
- **Tables:** 32 `<table>`s, 21 of them bare. Only 14 sit in the
  `.table-scroll` wrapper that lets a wide table scroll sideways instead of
  widening the page. Files with a table and no wrapper (some may be wrapped by
  their caller; phase 2 checks): `_division_management`, `_explore_table`,
  `_published_pairings_table`, `_register_results`, `_results_table`,
  `_round_tab_content`, `_standings_table`, `_stats_table`,
  `_tournament_table`, `division_playoff`, `division_playoff_setup`,
  `division_register`, `player_merge`, `roster_import`, `user_list`,
  `wespa_import`.
- **Two-column layouts:** four separate ones (`.split-main-side`,
  `.pairings-body--split`, `.explore-compare`, `.editgrid-columns`), which
  collapse to one column at 900 or 980px depending on the page.
- **Badges:** three families for one idea (`.tag`/`.tag-*`,
  `.round-status-badge`/`.badge-*`, `.playoff-tag`/`.badge-*`), plus
  `.test-badge`.
- **Forms:** 47 forms in 31 files. Nine render with `{{ form.as_p }}` or
  `as_div`; the rest lay out fields by hand (`.field-row`,
  `.settings-fields`, `_settings_field`).
- **Buttons:** 87 `<button>`s in 40 files. A bare `<button>` is the primary
  action; classes give the other roles (`btn-secondary` 16, `btn-primary` 11,
  `btn-save` 5, `btn-danger` 2, plus one-offs: `btn-sim`, `btn-forfeit`,
  `btn-unpublish-round`, `btn-reset-round`, `btn-small`, `nav-link-btn`).
  The role rules (grey means disabled, so `.btn-save` only on a real save) are
  written down nowhere but CSS comments.
- Accessibility attributes are rare: 8 `aria-` attributes in the whole app.
- The HTML is tightly coupled to tests: 305 `assertContains`/`assertInHTML`
  assertions (23 of them on class names) and 6 Playwright specs.

## Decisions

1. **Django's built-in tools, not django-cotton.** With no redesign in view,
   Cotton's advantages are mostly syntax, and it would add a template loader
   and a dependency to every render. What we use instead:
   - **Leaf components** (badge, empty state, settings field, message): an
     include from `templates/components/`, always with `only`, so its inputs
     are explicit and it renders the same wherever it is used.
   - **Wrapper components** (table shell, two-column layout, page section):
     `{% include %}` cannot wrap content, so these are block tags in a new
     `tournaments/templatetags/ui.py`, built on Django's `simple_block_tag`
     (present in the installed 6.0.2).
   - **Datastar fragments:** Django 6's template partials (`{% partialdef %}`,
     rendering `page.html#name`) where a view returns part of a page, so the
     fragment and the full page share one copy of the markup.

   **Revisit if** the block tags become awkward in practice (many wrappers,
   many named slots). Moving from these to Cotton is mechanical; the reverse
   means removing a dependency.

2. **Attribute-heavy elements stay as plain HTML.** Buttons and links carry
   Datastar attributes (`data-on:click="@post(...)"`), which a template tag
   cannot take as keyword arguments, and wrapping them would hide the most
   page-specific line in a template. Consistency for these comes from a fixed
   class vocabulary checked by a test (phase 7), not from a component.

3. **A component is its markup plus its CSS.** Each component gets a labelled
   section in `style.css` holding all its rules, phone rules included. Still
   one stylesheet, no build step. CSS moves into those sections as each
   component is migrated, not before, so the cascade changes in small,
   checkable steps.

4. **Three breakpoints, named in one place.** Custom properties cannot be used
   in media queries, so the names are a comment block beside the tokens, and
   every media query uses one of them:
   - *phone*: `max-width: 600px`
   - *tablet*: `max-width: 900px` (980px merges into this)
   - *wide*: `min-width: 1200px`

   The 340px rule (the editor-only Firsts column) stays as a documented
   exception. The live display's orientation queries are not width
   breakpoints and are untouched.

5. **Feature partials stay feature partials.** `_standings_table` and the like
   keep their names and places; they are rebuilt *from* components. Only
   generic pieces go in `templates/components/`.

6. **Forms go through Django's form renderer.** Django renders `{{ form }}`
   and `{{ field }}` through templates a project can override (`FORM_RENDERER`
   with its own `div.html` and `field.html`). That is the native single place
   for form layout, errors and help text; hand-built field rows move onto it
   where they can.

7. **Out of scope:**
   - the Tabulator edit grids, which are built in JavaScript (they keep
     reading the tokens through `tabulator_overrides.css`);
   - the live display pages, whose heights are computed in Python
     (`live_layout.py`) and which run on venue screens, not phones;
   - the Django admin.

## Phases

Each phase is markup and CSS only, is committed on its own, and is verified as
described under Verification.

### Phase 0: a screenshot sweep

A Playwright script, committed under `tools/ui-sweep/`, that logs in on an
isolated database seeded with a realistic division (byes, a published round,
results, a playoff, a withdrawn entrant) and captures every page at 375px and
1280px wide, as an editor and logged out. It uses the URL list from the views
split's route sweep.

Its first run gives the baseline images and a written list of the phone
problems it shows. That list is the acceptance list for the phases below.

**Done.** `tools/ui-sweep/run.sh [out-dir]` (default `tools/ui-sweep/out/`,
gitignored) seeds a temp database with `seed.py`, serves it on port 8017, and
runs `sweep.js`, about a minute in all. The seed is deterministic: an odd
13-player field with long and accented names, a withdrawal, a round in
progress, a test division, and a Final Four part-way through. Pages come from
the URL resolver, kept if they answer a whole HTML page, so new views are swept
automatically: 122 as an editor, 38 logged out. Output: a full-page PNG per page
per width, `report.md`/`report.json` with the phone measurements, and the
server log.

At 375px the sweep records three kinds of finding: an element sticking out
past the screen (and so widening the page), one that would stick out when its
closed `<details>` menu is opened, and a scrolling container hiding part of its
content.

### Phase 0 findings: the acceptance list

From the first sweep, at `10a8685`. 29 of 160 phone captures are wider than the
screen. Each item names the phase that should fix it.

1. **Tables with no scroll wrapper widen the page** (phase 2):
   - Pair Rounds, the round's table: 184px. It spills out of its tab panel.
   - Registration (`register/`): 163px.
   - Playoff setup, the qualifiers table: 139px.
   - Statistics (`statistics/`, public too): 71px.
   **Fixed:** a `scroll=False` table is wrapped in `.table-fit`, which has no
   style on a wide screen and scrolls sideways below the tablet breakpoint
   (so the boxless look is kept, and only phones and tablets change).
2. **Scrolling tables hide what matters** (phase 2, which decides the table
   shell's phone behaviour): Entrants hides the Withdraw buttons (72px, cut to
   a sliver); Ratings 264px (public too); Player 246px; Results 127px (public
   too); Activity about 30px.
   **The mechanism:** a column a phone can do without carries `phone-hide`;
   on a phone it is hidden and the table shell, finding it in its content,
   adds a "Show all columns: <names>" checkbox above the table (pure CSS,
   `:has`). Ticked, the columns return and the table scrolls sideways. A
   column is never hidden without a way back. Per table:
   - Every table: 6px of side padding in a cell on a phone, not 10px (this
     alone made Activity and the smaller Entrants tables fit).
   - Entrants: Payment (so Withdraw fits).
   - Ratings: W-L, Spread and Performance, and the official table's
     Projected (left: player, initial, new or projected, change).
   - Player: the rounds table hides Spread, Start, Record and Total spread
     (left: round, opponent, result, score, a score never breaking at its
     hyphen).
   - Pair Rounds: Repeats hidden, and the actions column pinned (`pin-end`:
     on a phone it stays at the box's right edge while the rest scrolls under
     it). Hiding cannot make it fit (table, two names and named forfeit
     buttons need about 400px), and the forfeit buttons name their player,
     so the actions read on their own. The trade: the second player is now
     the column that scrolls out of view.
   - Explore: both Record columns and Repeats (left: table, the two players
     and the ✓ that marks a pairing both sides share).
   - Registration's entered list: Source and Payment (left: number, player,
     rating, status, Edit).
   - Playoff setup's seeds: Record and Spread, and each seed's player select
     takes the cell's width rather than its longest name's.
   - Results: Started (87px to 5px: the Round heading and two names are
     the floor; hiding Round would lose which round a result is from).
   - Statistics: Round, in every category's table.
   Left scrolling on purpose: Pair Rounds (actions pinned), the live results
   screen (out of scope), player import's command line, and Results' 5px.
   Last sweep: no page wider than the screen, nothing sticking out, no menu
   opening off screen.
3. **Settings rows do not stack** (phase 5 or 6, wherever `_settings_field`
   lands; worth bringing forward, it is the worst): the label-and-control grid
   keeps two columns, so a long option widens playoff setup by 452px and
   Settings by 58px.
   **Fixed:** on a phone the grid is one column (label, control, help) and
   a select is capped at the screen width.
4. **Form controls wider than the screen** (phase 6): the result form's game
   picker, `select#id_pairing`, by 65px (public: the submit-a-result page)
   (**fixed:** every select is capped at its container's width);
   the board-tables editor's label and Generate button, by up to 316px.
   **Fixed (board tables):** the page is `{% split layout="main-fit" %}` (a
   side column as wide as its figure), so the explainer stacks under the
   editor at tablet width, and `.toolbar` wraps. On a wide screen the
   toolbar's labels now sit beside their inputs on two lines, where the
   squeezed single row had stacked each label over its input.
5. **The Settings ▾ menu opens off screen** (navigation, see the open
   question on the page head): on a playoff division the extra Playoff tab
   pushes Settings ▾ right, and its panel, anchored at its left edge, sticks
   out 59px when opened. Every editor division page.
   **Fixed:** on a phone a menu's panel hangs from the whole tab block, at its
   left edge, just below it.
6. **An unwrapped command line**: player import, a `<code>` line, 8px (phase 5,
   with the base text styles).
   **Fixed:** every `<pre>` scrolls sideways inside its own width.

7. **Found by later sweeps:** Explore's comparison (up to 203px) and the
   Pair Rounds landing page (36px) were wider than a phone: a collapsed
   `{% split %}` was a `1fr` column, which cannot shrink below its content,
   so a wide table widened it instead of scrolling. **Fixed:** collapsed
   columns are `minmax(0, 1fr)`.
8. **Between the sweep's two widths:** Explore's two tables side by side need
   about 1200px, so from 1000 to about 1180px (above its 980px collapse) the
   page was up to 178px too wide. **Fixed:** Explore collapses at the
   *wide* breakpoint (`collapse="wide"`, below 1200px).
9. **The legacy 980px breakpoint is gone.** Pair Rounds' panel layout and its
   Repeats cell moved to tablet (measured fitting from 600 to 1280px), so
   every width query is now one of the named breakpoints.

Recorded but out of scope (decision 7): the Tabulator grids scroll sideways on
every editor grid page (100–500px hidden), and the live results and statistics
tables are 24–75px too wide at phone width, though venue screens are the target.

The sweep's own database sometimes answers the presence heartbeat
(`editgrid/models.py`, `heartbeat`) with a 500: `sqlite3.OperationalError:
database is locked`, a heartbeat writing while a page load writes. It is an
artefact of running on SQLite (production is Postgres), seen in two sweeps out
of five; `run.sh` prints it so a real error is not missed among them.

### Phase 1: foundations

- `templates/components/`, `tournaments/templatetags/ui.py` (empty block-tag
  library with a docstring stating the rules above), and the breakpoint
  comment block in `style.css`.
- Move `_empty_state.html` and `_settings_field.html` into `components/`, with
  `only` and their inputs listed in a comment at the top.
- A short `components/README` or CLAUDE.md section (decided at the time)
  listing each component, its inputs and its phone behaviour.

**Done.** The catalogue is `templates/components/README.md`, beside the
components; CLAUDE.md gets its rule in phase 7, with the guard. Both moved
partials' CSS now sits in its own section under a "Components" heading at the
end of the stylesheet, which is where every component's rules go: last, so at
equal specificity a component beats the general rules it used to follow.

Checking a phase: sweep the commit before it and the phase itself, and compare
every capture pixel for pixel. Two sweeps of the same code match in all but a
few captures (a caret or focus ring a pixel or two wide, on the result and
register forms), so a difference anywhere else is real. Phase 1 changed no
capture outside that noise.

### Phase 2: the table shell

`{% data_table %}…{% enddata_table %}` renders the `.table-scroll` wrapper and
whatever the shell needs on a phone (sideways scrolling, optional sticky first
column, tighter cell padding). Variants (narrow, numeric alignment) are
arguments, not new classes. All 32 tables move onto it, the standings table's
own phone rules (`1348`, `1360`) become the shell's where they apply to every
table, and the rest stay on `.standings-table`.

This is first because it has the most bare uses and is where pages most often
break on a phone.

**Done, as a refactor only.** 31 tables are in the shell; the 32nd, the
standings embed's `coco-results`, is markup for other websites and is exempt.
To change no page, the shell takes `scroll=False` for the 22 tables that had no
wrapper and renders them as they were. That argument marks every table the
phone fix has to decide: `git grep "data_table scroll=False"`. The four feature
table partials whose wrapping depends on the page (standings, results, stats,
published pairings) take `table_scroll`/`table_narrow` from their includer,
following the `table_class` they already took. The standings table's own
phone rules stay on `.standings-table` until that fix. Sweep: no capture
changed outside the known noise.

### Phase 3: the two-column layout

`{% split %}` / `{% side %}` replaces `.split-main-side`,
`.pairings-body--split`, `.explore-compare` and `.editgrid-columns`. One
collapse point (*tablet*). Pages that collapsed at 980px now collapse at 900px;
this is a listed change.

**Done, as a refactor only** (the director's call: behaviour changes wait until
everything is on components). One block tag, `{% split layout=… %}`, with no
`{% side %}`: the two children are written as before, and the layout places
them. The four old layouts are four named shapes, because their columns
really differ: `main-side` (tournament page), `main-panel` (Pair Rounds'
fixed-pairings panel, written first and shown on the right), `halves`
(Explore's comparison) and `halves-shrink` (the edit-grid pages). Pair Rounds
and Explore keep their 980px collapse as `collapse=980`, the marker for the
fix that moves them to tablet; whether `halves` and `halves-shrink` should
merge is decided then too. `on=` covers the two layouts shown only sometimes,
and the pairings panel's condition is computed once, in
`_editor_pairings_context` (`fixed_pairings_panel`), not three times in the
template. The sweep gained the two states these appear in (a pairable draft,
`explore/?round=2`); no capture changed outside the known noise.

### Phase 4: badges and tags

One badge component (`components/badge.html`, inputs `kind` and `label`)
covering absence, dropped, round status, playoff and test-division badges. The
three class families merge into one (`.badge .badge-<kind>`), keeping the
status colours, which are tuned for contrast and must not change.

**Done, as a refactor only.** One component, `components/badge.html`, for all
24 badges. The families differed in size as well as colour (0.6em, 0.7em and
0.75em; two corner radii; some uppercase), so the component takes the colour as
`kind` and the old size and corners as `shape` (`status`, `series`, `tag`),
kept apart until the visual pass decides whether they merge. A badge with
neither is a plain label: Registration's "tentative" and "playing up" never had
a style, and still have none. The round-status presenter now hands the
template a kind (`finished`), not a class name. The entrants embed, which
carries its own styles for other sites, follows the renamed withdrew class.
The sweep shows withdrew, bye, round-status, series-state, test-division and
Explore badges; forfeit, "Start fixed", the admin log's OK/Failed and a tied
series are not in the seed, but their shape and kind rules are the old
declarations moved unchanged.

### Phase 5: page head, messages, empty states

- A page-head component (title, optional subtitle and actions), used by the 54
  pages that extend `base.html`.
- One message component for the flash messages, `.note`, `.error` and the
  neutral outcome report, so the four look and wrap the same.

**Done, as a refactor only.**

- `{% page_head %}` takes the title as its content, so a title can hold
  template logic, and `{% actions %}` starts the actions. It is a small
  custom tag, since `simple_block_tag` has one slot. Six pages had the
  head row; the other 47 headings had a bare `<h1>` with its own margins, and
  keep it as `plain=True`, the marker for the visual pass. The live display's
  and the standalone 500 page's headings stay as they are.
- `{% message kind="error"|"info" %}` is the box: 21 errors and one info, on a
  `p` (or `element="div"`/`"ul"` for the two that need it). Flash messages are
  their own component, `components/messages.html`, since Django queues them
  and they render as a list; the result-submitted page's hand-built
  confirmation uses it too. The flash error used to borrow its border from the
  inline `.error` rule; it now states it. No sweep page shows an error, info
  or warning flash, so their computed styles were compared under the old and
  new stylesheets in Chromium: identical.
- Not as planned: `.note` is not a message but a text style, a quieter
  paragraph, so it stays a class in the vocabulary. Three plain empty states
  joined the component; four hold links, script hooks or several sentences and
  keep the class.

Sweep: no capture changed outside the known noise.

### Phase 6: forms

A project `FORM_RENDERER` with `div.html`/`field.html` matching the current
look, then hand-built field rows moved onto it where the form is a Django
form. Datastar-driven inputs that are not Django forms keep their markup and
use the same CSS classes.

**Done.** `FORM_RENDERER` is `baxter.form_renderer.BaxterFormRenderer`
(`TemplatesSetting`, so `django.forms` joined INSTALLED_APPS for the widget
templates), with `components/form.html` for `{{ form }}` and
`components/form_field.html` for a row: `<p>` label, control, help `</p>`,
then the errors; a checkbox inside its label.

- The five `{{ form.as_p }}` pages (login, register, profile, password change,
  set password) are `{{ form }}`; Tournament create/edit, the fake
  tournament and the what-if import use `as_field_group` per row (the
  tournament form has the non-field Owner row between them, the fake form a
  `data-show` wrapper, the import its error box).
- Clean pages: no capture changed. The markup differs only where nothing
  shows: help text gained the id its input's `aria-describedby` already
  named, and the import's `span.help` became `span.helptext` (neither had a
  rule). The tournament form's help was `<small>`, everyone else's a plain
  span; `small_help = True` on `TournamentForm` keeps that until the visual
  pass picks one.
- **One change, with errors showing:** a field's errors now sit under it on
  every converted page. The `as_p` pages had them above; the hand-built rows
  had the list inside the `<p>`, which the browser split into the row, the
  list and a stray empty paragraph.
- Left alone, being layouts of their own: the settings rows (already a
  component), Registration's inline rows, the result slip (its selects are
  filtered client-side, so they are not the form's widgets), the
  pairing-diagram toolbar, and Playoff setup (not a Django form).

### Phase 7: the guard

- A test that fails on: a `<table>` outside the table shell; a button or link
  class not in the vocabulary (`btn-primary`, `btn-secondary`, `btn-danger`,
  `btn-save`, `unimportant`, plus the named one-offs, each with a reason in a
  comment); an inline `style=` attribute outside a short allow-list; a
  component include without `only`.
- A CLAUDE.md bullet under Code standards: new pages use the components, and
  the guard says which.

**Done.** `tournaments/tests/test_ui_components.py` reads every template
(comments stripped) and fails on: a `<table>` outside `{% data_table %}`; an
`<h1>` outside `{% page_head %}`; a component include without `only`; a
`<button>` class, or a `btn-*` class on a link, outside the vocabulary; an
inline `style=` that sets more than custom properties; a retired class name
(`error`, `info`, `tag-*`, the old badge and split classes); `form.as_p` and
friends. Each message names the component to use.

- Exceptions are allow-lists in the test, each with its reason:
  - the standings embed, markup for other websites;
  - the live display and the standalone 500 page for the heading rule;
  - eleven button one-offs;
  - the published-pairings colgroup widths and one input width.
  An allow-list entry that matches nothing fails, so the lists shrink as
  the visual pass removes exceptions.
- Every rule was checked against a planted violation of each kind.
- Found while writing it: five compact button sizes (`btn-small`, `btn-sim`,
  `btn-forfeit`, `btn-publish-round`, `btn-unpublish-round`) for one idea
  (merged: `btn-small` is the one compact size, in the vocabulary;
  `btn-unpublish-round` keeps only its muted colour); and `.btn-publish-current` in the CSS,
  which no template uses (removed: its last template use went with the
  tabbed pairings page).

## Verification (every phase)

- `make test-all` and the Playwright specs pass. A test that breaks because of
  a markup change is updated only after checking the page still does the same
  thing; a test asserting a class that no longer exists asserts the new one.
- The phase 0 sweep, rerun: at 1280px the images match the previous run except
  for the changes the phase lists; at 375px the items on the acceptance list
  that the phase covers are fixed, and nothing new is broken.
- Pages checked logged out as well as logged in (the public pages share these
  templates).
- `ruff check` and `ruff format --check` clean.

## Open questions

- Whether the sweep's 1280px comparison should be an exact image diff (fails on
  any pixel) or a reviewed side-by-side. Exact is stricter but the "Updated"
  clocks and random fake data need pinning first.
- Whether phase 5's page head should also own the round tabs and the
  "Settings ▾" menu, or leave navigation alone.
