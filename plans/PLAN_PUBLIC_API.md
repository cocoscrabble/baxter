# Public read-only tournament API

A JSON API that serves the **public** facts about Baxter's tournaments: what a
logged-out visitor can already see on the site, in a shape a machine can read.
The first consumer is the CoCo website, which wants to list tournaments, pull
each one's results, standings and ratings, and keep its copy current without
re-fetching everything.

Revised 2026-11-29, now that `PLAN_RATINGS_INTERCHANGE.md` (phases 1–5) is in
production: official ratings, performance ratings and public ids are no longer
things this plan waits for, they are things it serves. Code references are
pinned to Baxter `410d02ee` and ratings `ab75452`.

## Requirements (as given)

1. A master list of tournaments, each with a permanent unique ID and a
   last-modified date. Filterable by date ("the last 3 months"), with some way
   to learn that an *older* tournament has changed.
2. One tournament by ID: name, location, date(s), number of entrants, number of
   divisions, director name; per division, every player with CoCo ID, wins,
   losses, ties, byes, spread, and pre / performance / post ratings; and every
   game with its round number and scores (each game once, or each player's games
   in turn; the requester is fine either way).
3. A list of all players: permanent unique ID, name, city, state, country,
   rating.

## What exists now, and what is still missing

| Need | Have | Gap |
|---|---|---|
| Permanent tournament ID | `Tournament.public_id` (`t_…`), minted at creation, kept across replays (CLAUDE.md, "Public ids") | none |
| Last-modified | every mutation is a `TournamentEvent`; the official-ratings mirror moves `OfficialRatings.updated_at` only when the official results change | derive it (§5) |
| Name, location, start date | `Tournament.name/location/start_date` | **no end date** |
| Director name | `Tournament.owner` is a login account | **no public director name** (§4) |
| Entrants, divisions | `division.entrants` (bye hidden), `Division.public_id` (`d_…`) | none |
| W/L/T/spread | `standings_after_round` / `Results` in `pairing/base.py` | byes and forfeits counted separately: easy, from `ResultSlip.not_played()` |
| CoCo ID | `Player.player_number` | a guest's `T-` number is temporary until cocodb's sign-off maps it (§7) |
| Pre rating | `Entrant.rating` + `rating_source` (the seed) | none |
| Post and performance rating | **official:** `OfficialRatings` / `OfficialResult` (mirror of cocodb's `coco.ratings/1`, with `performance`); **projected:** `live_ratings.project_ratings` (with `performance`, same engine method and precision) | none |
| Games | `ResultSlip` (round, winner/loser, scores, `winner_started`; byes and forfeits against the bye entrant; playoff games via `Pairing.series`) | none |
| Player city/state/country | only in cocodb's private `PlayerDetails` | **omitted for now** (settled) |

## Design decisions

### 1. Plain Django views, versioned URL, schema-tagged documents

`/api/v1/…`, plain `JsonResponse` views, no Django REST Framework: three
read-only GET endpoints don't justify a framework, and every machine endpoint
in both repos is already plain views (cocodb's `/api/roster/`, `/api/ratings/`,
`/api/submissions/`; Baxter's `/api/sync/`). A new `tournaments/api_urls.py`
mounted at `/api/v1/`.

Each document carries a `schema` key, like `coco.roster/1` and `coco.ratings/1`:
`baxter.tournaments/1`, `baxter.tournament/1`, `baxter.players/1`. Additive
changes keep the version; a breaking one bumps it and serves both for a while.

### 2. Builders separate from views, selecting fields explicitly

`tournaments/public_api.py` holds pure builder functions
(`tournament_index(...)`, `tournament_document(t)`, `players_document()`) that
return plain dicts; the views only parse parameters, call a builder and
serialize. This is how cocodb's `roster.py` and `feed.py` are built, and for the
same reason: **every field is named on purpose**, never `model_to_dict` or a
serializer over a model, so a private field added later (`payment_note`, `paid`,
`tentative`, an email) cannot leak by default.

### 3. Visibility is the logged-out site's, enforced in one place

One helper defines what the API may show, and it must match what an anonymous
visitor sees:

- **Tournaments:** exclude `is_fake` tournaments, which covers both the
  test-tool ones and what-if imports. The public list page shows test
  tournaments in their own table; the API leaves them out entirely, since a
  consumer building a results archive must never ingest fabricated players.
  (Settled 2026-11-29.)
- **Divisions:** exclude `is_test` and deleted (`Division.objects` already
  drops deleted).
- **Rounds:** results only exist for published rounds; draft pairings are
  director-only and never appear.
- **Entrant fields:** seed, player number, name, withdrawn, pre-rating and its
  source. Never `paid`, `payment_note`, `tentative`, `playing_up`.
- **Tournament fields:** never `owner` or `editors` usernames (a username is
  half a login), never submission state (that is between the director and
  cocodb staff).

A test asserts the exact key set of each document, so adding a field is a
deliberate test edit; another populates every private attribute and asserts
none of it appears anywhere in the JSON.

### 4. Director name and end date are new public fields

`Tournament.owner` is an account, often a helper's, and must not be published.
Add `Tournament.director` (free text, blank allowed; the form suggests the
owner's full name) and `Tournament.end_date` (nullable; null means a one-day
event and the API reports `end_date = start_date`).

Both go through the `tournament_created` / `tournament_updated` payloads with
defaults, so older logs replay unchanged; the fuzzer covers them. Both also
join the `coco.submission/1` document's `tournament` object, which `parse()` in
cocodb already accepts (`director`, `end_date`), so the ratings site gets them
too.

### 5. Last-modified, `modified_since`, and conditional GET

A tournament's `last_modified` is the latest of:

- its last `TournamentEvent` (every state change, including the id map's
  `player_number_changed`; see §7);
- its divisions' `OfficialRatings.updated_at` (official ratings arriving, being
  revised after a late addition, or being withdrawn: that row outlives its
  results for exactly this reason).

It **over-reports**, harmlessly: a draft regenerate or a test-division edit
moves it although the public document didn't change. A spurious refetch costs a
304 (below); a missed change would cost a stale archive.

One thing it does not catch is a **player rename** from a roster pull, which
changes names inside documents without a tournament event. The player number is
the join key and names are display, which the API documentation says; the ETag
(below) still changes, so a consumer re-fetching anyway gets the new name.

The list endpoint takes:

- `start_after=YYYY-MM-DD` and `start_before=…`: "the last 3 months";
- `modified_since=<ISO 8601 datetime>`: the "heads up". A consumer polls with
  the time of its last successful poll and gets every tournament that changed,
  however old.

Filters AND together; with none, everything. A malformed value is a 400.

Every response carries an **ETag** computed over the document without
`generated_at`, exactly as cocodb's feeds do (`ratings/documents.py`), plus
`Last-Modified` on a tournament. `If-None-Match` gets a bodiless 304. Hashing the
content, not the highest event number, is what makes official ratings and
roster renames count as changes.

The polling recipe the documentation gives:

1. `GET /api/v1/tournaments/?modified_since=<last successful poll>`;
2. for each listed tournament, `GET` its document with `If-None-Match`;
3. store the poll time.

### 6. Ratings: official once cocodb has rated it, projected until then

Each division states which it is:

```json
"ratings": {"status": "official", "source": "nacc2026-d1",
            "url": "https://playerdb.cocoscrabble.org/ratings/tournament/nacc2026-d1/"}
```

- **official:** the division's `OfficialRatings.is_rated`. `post_rating` and
  `performance_rating` are cocodb's numbers. `official_pre_rating` is added,
  because the official run's starting rating can differ from Baxter's seed (a
  rating that moved between seeding and rating). `source` is cocodb's filename,
  and `url` its public page.
- **projected:** `live_ratings.project_ratings`. `post_rating` and
  `performance_rating` are non-binding.

`pre_rating` (the seed) and `rating_source` are facts in both modes.
`was_unrated` is included in both (a first tournament's change is 0 by
construction). Performance has one definition in both modes, the engine's
`performance_rating` at the official precision; the corpus test pins projected
against official. A tournament-level `ratings` is `"official"` when every public
division is, `"partial"` when some are, else `"projected"`.

### 7. Player identity: CoCo numbers, and how a guest's becomes permanent

Every player is identified by `player_number`. A guest entered at the desk has a
temporary `T-` number. That becomes permanent when cocodb staff sign the
tournament off: the id map renumbers the guest in Baxter through
`player_number_changed`, which is a tournament event, so the tournament's
`last_modified` moves and a consumer re-fetching it sees the permanent number.
Documents flag such players `"provisional": true` until then.

### 8. Games: one list per division, each game once

```json
{"round": 3, "kind": "played",
 "first":  {"player": "0233", "score": 412},
 "second": {"player": "0101", "score": 377}}
```

Each `ResultSlip` once, `first` being whoever started (`winner_started`).
`kind` is `played`, `bye` or `forfeit`; for the latter two the bye side is
`{"player": null, "score": 0}`. Playoff games carry
`"playoff": {"series": "final", "game": 2}`. A winner is not stated: it is the
higher score, and a tie is equal scores.

This is simpler than the requester's "wins, plus ties from the lower ID"
dedupe, avoids per-player duplication, and anyone wanting each player's games
groups by player in one line.

### 9. Player rows match the standings page

Per division, entrants in standings order:

```json
{"rank": 1, "seed": 4, "player": "0233", "name": "…", "provisional": false,
 "withdrawn": false,
 "wins": 9, "losses": 3, "ties": 0, "byes": 1, "forfeits": 0, "spread": 812,
 "pre_rating": 1702, "rating_source": "coco", "official_pre_rating": 1702,
 "post_rating": 1731, "performance_rating": 1788, "was_unrated": false}
```

`wins`/`losses`/`spread` **include** byes and forfeits, exactly as the standings
page counts them (a bye is a win by `bye_spread`); `byes` and `forfeits` say how
many were unplayed. Computed from the same `standings_after_round` the page
uses, so the API cannot disagree with it. `official_pre_rating` is present only
when the division's ratings are official.

### 10. The player list: Baxter's roster mirror

`/api/v1/players/` serves the `Player` table, which the hourly sync keeps in
step with cocodb: `player_number`, `name`, `rating` (official CoCo, null when
unrated), `deviation`, `career_games`, `last_played`, `wespa_rating`,
`provisional`. City, state and country are omitted until cocodb decides which
`PlayerDetails` fields are public; they would join `coco.roster/1` there and
pass straight through.

Every non-bye player is included; provisional (`T-`) players are flagged, and
the documentation says their ids are temporary (§7).

### 11. No auth, CORS open, GET only

Everything served is already public on the site. Responses send
`Access-Control-Allow-Origin: *` (safe: GET only, no cookies, no credentials),
so the CoCo site can fetch from a browser. No POST, so the event-completeness
test is unaffected. Rate limiting is left to nginx if it is ever needed.

## Response shapes

`GET /api/v1/tournaments/?start_after=2026-08-28`

```json
{"schema": "baxter.tournaments/1",
 "generated_at": "2026-11-29T17:00:00Z",
 "tournaments": [
   {"id": "t_8k2m9q4x", "name": "…", "start_date": "2026-11-07",
    "end_date": "2026-11-09", "location": "…", "status": "finished",
    "ratings": "official", "last_modified": "2026-11-29T01:13:19Z",
    "url": "https://baxter.cocoscrabble.org/api/v1/tournaments/t_8k2m9q4x/",
    "html_url": "https://baxter.cocoscrabble.org/tournaments/<slug>/"}]}
```

`status`: `upcoming` (no published round); `finished` when every public
division has played all its scheduled rounds and every published round is
finished, or once the director has submitted it for rating; else
`in_progress`.

`GET /api/v1/tournaments/t_8k2m9q4x/`

```json
{"schema": "baxter.tournament/1", "id": "t_8k2m9q4x", "name": "…",
 "location": "…", "start_date": "…", "end_date": "…", "director": "…",
 "status": "finished", "ratings": "official", "last_modified": "…",
 "entrant_count": 37, "division_count": 2,
 "divisions": [
   {"id": "d_3hf7wa1c", "name": "D1", "rounds_scheduled": 14,
    "rounds_completed": 14, "ratings": { … §6 … },
    "players": [ … §9 … ],
    "games":   [ … §8 … ]}]}
```

`entrant_count` counts distinct players across public divisions.

`GET /api/v1/players/`: `{"schema": "baxter.players/1", "players": [ … §10 … ]}`

An unknown id and a non-public tournament are the same 404, so a hidden
what-if is never confirmed to exist.

## Phases

### Phase 1 — list and detail, results and standings — **BUILT 2026-11-29**

`tournaments/public_api.py` (builders), `api_views.py`, `api_urls.py` at
`/api/v1/`. One change from the design: `status` is *finished* only when every
division has played all its scheduled rounds (or the director has submitted it
for rating). "Every published round finished", which submission uses, is true
between rounds of a live event. Verified over HTTP on an isolated server: the
test tournament absent, rows equal to the standings page, a 304 on the ETag, a
readable 400.

- `tournaments/public_api.py`: the visibility helper, `tournament_index`,
  `tournament_document` (games, standings rows with W/L/T/byes/forfeits/spread,
  `pre_rating`, provisional flags, status).
- `tournaments/api_urls.py` + views at `/api/v1/`; date and `modified_since`
  parameters (400 on malformed); content ETag and conditional GET; CORS.
- Bounded query count per tournament (`assertNumQueries` on a two-division
  fixture).
- Tests: visibility (fake, what-if, test and deleted divisions absent; 404 on
  detail); privacy (no private value anywhere in a body); exact key sets;
  standings parity with the standings page; `modified_since` picking up a result
  entered in an old tournament; a 304 on an unchanged document.

*Verify:* fetch all three URLs on an isolated server with a realistic
tournament, and compare one division against its standings page.

### Phase 2 — ratings — **BUILT 2026-11-29**

Per-division `ratings` block (official with cocodb's filename and page, else
projected), player `post_rating` / `performance_rating` / `was_unrated` (and
`official_pre_rating` when official), and the tournament-level summary in both
the index and the document. The link uses the existing `PLAYERDB_URL`. The
production check against NACC 2026 D1 waits for the deploy.

- Per-division `ratings` block (§6): official from `OfficialRatings` /
  `OfficialResult`, projected from `project_ratings`; `post_rating`,
  `performance_rating`, `official_pre_rating`, `was_unrated`; the tournament
  level summary; `official_ratings_at` folded into `last_modified`.
- Tests: a division switching from projected to official when its mirror fills;
  back to projected (and `last_modified` moving) when withdrawn; official values
  equal to the mirror's.

*Verify:* against the production-like data the interchange already produced:
NACC 2026 D1 shows official numbers equal to cocodb's tournament page.

### Phase 3 — director and end date — **BUILT 2026-11-29**

Through the form (the director prefilled with the creator's full name; an end
before the start refused), the create/update payloads with defaults (an older
log replays unchanged), the snapshot and replay, the fuzzer, the tournament
page, the API documents, and the cocodb submission. The migration was checked
on Postgres with existing rows. The browser check caught the form template
listing its fields one by one, which a test now pins.

- `Tournament.director`, `Tournament.end_date` + migration (checked on Postgres,
  as the public-id migration was); form fields; payload keys with defaults in
  the create/update commands; fuzzer coverage.
- Into the API document and into `coco.submission/1`.

### Phase 4 — players — **BUILT 2026-11-29**

One rule added: guests appear only if they played in a public tournament, so
a guest made up for a test or what-if tournament never reaches a public
directory.

- `players_document()` and `/api/v1/players/` from the roster mirror (§10).

### Phase 5 — documentation — **BUILT 2026-11-29**

Served at the API's own root, `/api/v1/`, as a page in the site's style,
rather than as `docs/api.md` in the repo, where the CoCo site's developer
would never see it. Linked from the foot of the tournament list.

- `docs/api.md`: endpoints, parameters, field meanings, official versus
  projected ratings, provisional ids and how they become permanent, and the
  polling recipe (§5). Linked from the site footer.

## Settled

- Player city/state/country: **omitted for now**, to be revisited (2026-11-28).
- `Tournament.director` and `Tournament.end_date`: **add them** (2026-11-28).
- Official ratings and player details: **served from Baxter**, mirrored from
  cocodb by the interchange, which is now in production (2026-11-29).
- Performance rating: the engine's `performance_rating`, official and projected
  alike (2026-11-28). Spread-based, the same idea as WGPO's win-based one (the
  rating at which the event changes nothing), and floored at 300 like ratings
  (2026-11-29; `PLAN_RATINGS_INTERCHANGE.md` §6).

## Open questions

None. Settled 2026-11-29: **in-progress tournaments are published live** as
results are entered (their `status` says so, and their ratings are projected
until cocodb rates them), and **test tournaments are left out entirely**
(`is_fake`, which covers what-if imports too; plus `is_test` divisions).
