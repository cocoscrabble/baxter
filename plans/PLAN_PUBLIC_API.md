# Public read-only tournament API

A JSON API that serves the **public** facts about Baxter's tournaments: what a
logged-out visitor can already see on the site, in a shape a machine can read.
The first consumer is the CoCo website, which wants to list tournaments, pull
each one's results and standings, and keep its copy current without re-fetching
everything.

Code references are pinned to `6af3405`.

## Requirements (as given)

1. A master list of tournaments, each with a permanent unique ID and a
   last-modified date. Filterable by date ("the last 3 months"), with some way
   to learn that an *older* tournament has changed.
2. One tournament by ID: name, location, date(s), number of entrants, number of
   divisions, director name; per division, every player with CoCo ID, wins,
   losses, ties, byes, spread, and pre / performance / post ratings; and every
   game with its round number and scores (each game once, or each player's games
   in turn — the requester is fine either way).
3. A list of all players: permanent unique ID, name, city, state, country,
   rating.

## What the codebase already gives us, and what it doesn't

| Need | Have | Gap |
|---|---|---|
| Permanent tournament ID | `Tournament.public_id` (`t_…`; slug changes on rename, pk is per-database) | none — use the public id |
| Last-modified | `Tournament.updated_at` only moves when the tournament *row* is saved — not on a result. Every mutation is a `TournamentEvent`, though | derive it as `Max(events.created_at)` |
| Name, location, start date | `Tournament.name/location/start_date` | **no end date** |
| Director name | `Tournament.owner` is a login account | **no public director name** (see decision 4) |
| Entrants, divisions | `division.entrants` (bye hidden by `RealEntrantManager`) | none |
| W/L/T/spread | `standings_after_round` / `Results` in `pairing/base.py` | byes counted separately — easy, from `ResultSlip.not_played()` |
| CoCo ID | `Player.player_number` | guests carry `T-` numbers that are **not** permanent |
| Pre rating | `Entrant.rating` + `rating_source` (the frozen seed) | none |
| Post rating | `live_ratings.project_ratings` — a **non-binding projection** | the official one lives in `../ratings` (`TournamentResult`) once the event is rated |
| Performance rating | nothing computes one as a number | needs a `coco_ratings.core` addition (decision 6) |
| Games | `ResultSlip` (round, winner/loser, scores, `winner_started`) | none |
| Player city/state/country | **not in Baxter at all.** They live in `../ratings` `PlayerDetails`, which that repo treats as **private** (`PlayerDetailsPrivacyTest`; `roster.py` deliberately excludes it) | decision 7 |

## Design decisions

### 1. Plain Django views, versioned URL, schema-tagged documents

`/api/v1/…`, plain `JsonResponse` views, no Django REST Framework. Three
read-only GET endpoints don't justify a framework, and the sibling ratings site
already does it this way (`../ratings/web/ratings/api_urls.py`, kept separate
from human URLs "because the two have different audiences … and different
compatibility promises"). Same reasoning here: a new `tournaments/api_urls.py`
mounted at `/api/v1/`.

Each document carries a `schema` key, like the roster's `coco.roster/1`:
`baxter.tournaments/1`, `baxter.tournament/1`, `baxter.players/1`. Additive
changes keep the version; a breaking one bumps it and serves both for a while.

### 2. Builders separate from views, selecting fields explicitly

`tournaments/public_api.py` holds pure builder functions
(`tournament_index(...)`, `tournament_document(t)`, `players_document()`) that
return plain dicts; the views only parse query params, call a builder and
serialize. This mirrors `../ratings/web/ratings/roster.py` and for the same
reason: **every field is named on purpose**, never `model_to_dict` or a
serializer over a model, so a private field added later (`payment_note`,
`paid`, `tentative`, an email) cannot leak by default.

Builders are also what tests and any later bulk export (a static dump, a
webhook body) reuse.

### 3. Visibility is the logged-out site's, enforced in one place

A single queryset helper, `public_tournaments()` / `public_divisions(t)`, defines
what the API may show, and it must match what an anonymous user sees:

- **Tournaments:** exclude `is_fake` (test-tool) and what-if
  (`with_whatif_flag().is_whatif`) tournaments. The public list page shows fake
  tournaments in a separate "test" table; the API leaves them out — a consumer
  ingesting into a results archive must never see fabricated players.
- **Divisions:** exclude `is_test` and deleted (`Division.objects` already drops
  deleted; `is_test` is what `_ensure_visible_division` hides).
- **Rounds:** only published rounds. Draft pairings are director-only (the
  digest excludes them too). Results only ever exist for published rounds, so v1
  — which serves results, not upcoming pairings — gets this for free, but the
  helper states it.
- **Entrant fields:** number (seed), player number, name, withdrawn, pre-rating
  and its source. Never `paid`, `payment_note`, `tentative`, `playing_up`.
- **Tournament fields:** never `owner`/`editors` usernames (a username is half a
  login).

A test asserts the exact key set of each document (so adding a field is a
deliberate test edit), and another builds a tournament with every private
attribute populated and asserts none of it appears anywhere in the JSON.

### 4. Director name is a new public field

`Tournament.owner` is an account, often a helper's, and its username must not
be published. Add `Tournament.director` (free text, blank allowed), set on the
tournament form, defaulting to the owner's full name when blank. It goes through
the existing `tournament_created`/`tournament_updated` command payloads with a
default, so older logs replay unchanged.

Same treatment for **`end_date`** (nullable; `null` means a one-day event, and
the API reports `end_date = start_date`).

### 5. Last-modified is the event log

`last_modified = max(Max(TournamentEvent.created_at), Max(division.official_ratings_at))`
over the tournament, falling back to `updated_at` for a tournament with no
events. The second term is the official-ratings mirror (§6), which changes
without a tournament event. The log is append-only and
every state change goes through a command, so this is exact by construction —
nothing new has to remember to bump a timestamp.

It **over-reports**, harmlessly: a draft regenerate or an edit to a test
division bumps it although the public document didn't change. A spurious
refetch costs nothing; a missed change would. (If it ever matters, filter to
events whose division is public and whose type isn't draft-only.)

One thing it does not catch: a **player rename** (roster pull) changes names
embedded in tournament documents without a tournament event. Consumers should
treat `player_number` as the join key and names as display; documented.

The list endpoint takes:

- `start_after=YYYY-MM-DD` / `start_before=` — "the last 3 months";
- `modified_since=<ISO 8601 datetime>` — the "heads up": a consumer polls with
  the time of its last successful poll and gets every tournament that changed,
  however old. Filters AND together; with none, everything.

Single-tournament responses also send `Last-Modified` and an `ETag` (the max
event `seq`) via Django's `condition` decorator, so a conditional re-fetch is a
304.

### 6. Ratings: official when cocodb has rated it, projected until then

Baxter becomes the single place a consumer gets ratings from. The official
numbers arrive through `PLAN_RATINGS_INTERCHANGE.md`: an hourly sync mirrors
cocodb's per-tournament results into `OfficialResult`, keyed to the division by
the `Source` link.

- `pre_rating` = `Entrant.rating`, plus `rating_source` (`coco`/`wespa`/`none`).
  This is what the division was seeded on. It's a fact in either mode.
- Each division carries `"ratings": "official" | "projected"`:
  - **official**: `OfficialResult` exists for the division. `post_rating` and
    `performance_rating` are cocodb's numbers, and `official_pre_rating` is
    added, because the official run's starting point can differ from Baxter's
    seed (a pull that landed after the event started, a late addition rating
    ahead of it).
  - **projected**: `live_ratings.project_ratings`, non-binding. `was_unrated`
    is included either way (delta is 0 for a first tournament by construction;
    see `live_ratings.Projection`).
- `performance_rating` comes from `coco_ratings.core` in both modes (interchange
  plan §6), so projected and official cannot use different definitions. It's
  `null` until that lands.
- A revision of official ratings (cocodb re-rates after a late addition) bumps
  `official_ratings_at`, which feeds `last_modified` (§5).

### 7. The player list: Baxter's roster mirror, no location yet

`/api/v1/players/` serves Baxter's `Player` table, which the roster pull keeps
current with cocodb: `player_number`, `name`, `rating` (official CoCo, `null`
when unrated), `deviation`, `career_games`, `last_played`, `wespa_rating`,
`provisional`.

**City, state and country are omitted for now.** They exist only in cocodb's
`PlayerDetails`, which is private there. If some become public later, they join
`coco.roster/1` on cocodb's whitelist and pass straight through here. That's
one place to change and one to serve from.

Every non-bye player is included, since the point is a directory. Provisional
(`T-`) players are flagged and documented as unstable IDs: they are renumbered
when cocodb assigns a real number, which under the interchange plan happens
automatically at review, and a merge can make one disappear.

### 8. Games: one list per division, each game once

```json
{"round": 3, "kind": "played",
 "first":  {"player": "0233", "score": 412},
 "second": {"player": "0101", "score": 377}}
```

Each `ResultSlip` once, `first` being whoever started (`winner_started`). `kind`
is `played`, `bye` or `forfeit`; for the latter two the bye side is
`{"player": null, "score": 0}`. Playoff games carry
`"playoff": {"series": "final", "game": 2}`. A winner is not stated — it is the
higher score; a tie is equal scores.

This is simpler than the requester's "wins plus ties from the lower ID" dedupe,
avoids per-player duplication, and anyone wanting each player's games groups by
player in one line.

### 9. Player summaries match the standings page

Per division, entrants in standings order:

```json
{"rank": 1, "seed": 4, "player": "0233", "name": "…", "withdrawn": false,
 "wins": 9, "losses": 3, "ties": 0, "byes": 1, "forfeits": 0, "spread": 812,
 "pre_rating": 1702, "rating_source": "coco",
 "post_rating": 1731, "performance_rating": null, "was_unrated": false}
```

`wins`/`losses`/`spread` are **inclusive** of byes and forfeits, exactly as the
standings page counts them (a bye is a win by `bye_spread`); `byes` and
`forfeits` say how many of those were unplayed. Computed from
`standings_after_round(PairingData.for_division(d), d.max_round)` so the API
cannot disagree with the page.

### 10. No auth, CORS open, GET only

Everything served is already public on the site. Responses send
`Access-Control-Allow-Origin: *` (safe: GET-only, no cookies, no credentials) so
the CoCo site can fetch from a browser. No POST, so the event-completeness test
is unaffected; the views aren't admin-gated, so the admin-index test is too.
Rate limiting is left to nginx if it is ever needed.

## Response shapes

`GET /api/v1/tournaments/?start_after=2026-08-28`

```json
{"schema": "baxter.tournaments/1",
 "generated_at": "2026-11-28T17:00:00Z",
 "tournaments": [
   {"id": "t_8k2m9q4x", "name": "…", "start_date": "2026-10-03", "end_date": "2026-10-04",
    "location": "…", "last_modified": "2026-10-05T02:11:09Z",
    "status": "finished",
    "url": "https://…/api/v1/tournaments/t_8k2m9q4x/",
    "html_url": "https://…/tournaments/<slug>/"}]}
```

`status` is derived: `upcoming` (no published round), `in_progress`,
`finished` (every public division has results for its last scheduled round).

`GET /api/v1/tournaments/t_8k2m9q4x/`

```json
{"schema": "baxter.tournament/1", "id": "t_8k2m9q4x", "name": "…", "location": "…",
 "start_date": "…", "end_date": "…", "director": "…", "status": "…",
 "last_modified": "…", "entrant_count": 37, "division_count": 2,
 "divisions": [
   {"name": "A", "rounds_scheduled": 14, "rounds_completed": 14,
    "ratings": "projected",
    "players": [ … §9 … ],
    "games":   [ … §8 … ]}]}
```

`entrant_count` counts distinct players across public divisions.

`GET /api/v1/players/` — `{"schema": "baxter.players/1", "players": [ … §7 … ]}`

Unknown ID or a non-public tournament: 404, identical either way (don't confirm
that a hidden what-if exists).

## Phases

### Phase 1 — skeleton, list and detail (no ratings)

- `tournaments/public_api.py`: visibility helpers, `tournament_index`,
  `tournament_document` (games + W/L/T/byes/spread, `pre_rating`).
- `tournaments/api_urls.py` + views; mount at `/api/v1/`; CORS header; date and
  `modified_since` params (400 on a malformed value); conditional GET.
- Query count bounded per tournament (assert with `assertNumQueries` on a
  2-division fixture).
- Tests: visibility (fake, what-if, `is_test`, deleted all absent; 404 on detail),
  privacy (no private value anywhere in the body), exact key sets, standings
  parity with the standings view's context, `modified_since` picks up a result
  entered in an old tournament.

*Verify:* `curl` the three URLs against a `fake_tournament`-generated DB with the
fake flag cleared; compare one division to its standings page.

### Phase 2 — director and end date

- `Tournament.director`, `Tournament.end_date` + migration (check on Postgres,
  not just SQLite); form fields; payload keys with defaults in the
  create/update commands so old logs replay; fuzzer covers them.
- Wire into the document.

### Phase 3 — projected ratings

- `post_rating`/`was_unrated` from `project_ratings`, `"ratings": "projected"`
  everywhere. Needs nothing from cocodb.

### Phase 4 — players

- `players_document()` and `/api/v1/players/` from the roster mirror, as in §7.

### Phase 5 — official ratings

- Once `PLAN_RATINGS_INTERCHANGE.md` phase 1 lands, switch divisions with
  `OfficialResult` rows to `"official"`, add `official_pre_rating`, and fold
  `official_ratings_at` into `last_modified`. After interchange phase 2,
  `performance_rating` fills in for both modes.

### Phase 6 — documentation

- `docs/api.md`: endpoints, params, field meanings, the projected-ratings
  caveat, the `T-` caveat, the polling recipe for `modified_since`.

## Settled (2026-11-28)

- Player city/state/country: **omitted for now**, to be revisited.
- `Tournament.director` and `Tournament.end_date`: **add them** (§4).
- Official ratings and player details: **served from Baxter**, mirrored from
  cocodb by an automated interchange: `PLAN_RATINGS_INTERCHANGE.md`.

## Open questions

1. ~~**Performance rating definition**~~: **adopted** as the weighted mean of
   per-game performances (interchange plan §6), checked over the corpus in its
   phase 2.
2. **In-progress tournaments**: publish them live (current proposal), or only
   once finished?
3. **Fake tournaments**: excluded entirely (proposal), or flagged?
