# Plan: Forfeits and dropouts

**Status: implemented** (all five phases, plus phase 6 below). Design drafted
2026-09-07 for
[issue #57](https://github.com/cocoscrabble/baxter/issues/57); code references
pinned at commit `e3ad086`.

## Goal

Make a withdrawal produce the results it implies. Today `Entrant.dropped` does
only the pairing-side half: the engine drops the entrant from the pairable field
(`scrabble-pairing/src/standings.rs:198`) and keeps their played games, and
nothing else happens. The rounds they no longer play leave no trace, so the
standings show a player who simply stopped accruing games.

Four things follow from issue #57:

1. A withdrawn entrant keeps getting **forfeit result slips** for the rounds
   they are absent for.
2. Withdraw-then-rejoin leaves forfeits on the rounds actually missed, and
   nothing on the rounds either side of them.
3. A director can forfeit **a single game** without withdrawing anybody.
4. Byes and forfeits can be entered in the edit-results grid, which today cannot
   express either.

A forfeit is scored like a bye with the sign flipped: the absentee loses by the
division's `bye_spread` (50 by default, 100 for a WESPA event) instead of
winning by it, and the game is **not rated**. Where a game was already paired,
the pairing is split so that both players end up with a bye-shaped row — the
absentee's a forfeit, the opponent's a bye — which is what makes a withdrawal
before pairing and one after it the same thing (§4).

## Decisions

### 1. A forfeit is a bye with the sign flipped

Reuse the existing bye machinery rather than build a parallel one. A bye slip is
`winner=real, loser=bye_entrant, 50–0`; a forfeit slip is
`winner=bye_entrant, loser=absentee, 50–0`. Everything downstream already copes:
the Rust standings accumulate the slip and then strip the bye from the field
(`standings.rs:229`), `live_ratings._add_games` skips a slip with the bye on
*either* side (`tournaments/live_ratings.py:163`), and so does the results
export (`tournaments/views.py:1488`).

The bye entrant is the notional starter in both directions, so neither player is
charged a start — the rule `PairingData.for_division` already implements
(`tournaments/pairing/base.py:189`).

### 2. Forfeits are derived at publish, exactly like byes

`materialize_byes` (`tournaments/generate_pairings.py:45`) writes a bye's result
when its round is published, under `derived_writes()` — derived state, not a
command, re-derived on replay. Forfeits ride the same path and become
`materialize_absences`: for each pairing in the round with the bye on one side,
award the division's `bye_spread` to the real entrant if they are playing, and
charge it to them if they are withdrawn.

**This is what answers "when did they drop", with no new time field.** The rounds
an entrant forfeits are exactly the rounds that were published while they were
withdrawn. `Entrant.dropped` can stay the bare boolean CLAUDE.md describes,
because the log already orders the withdrawal against the publishes around it.

Scenario 3 (rejoin) then costs nothing. Withdraw before round 5; rounds 5 and 6
are published and record forfeits. Rejoin before round 7; round 7 pairs them
normally, and rounds 5–6 keep the slips written when *they* were published.
Nothing is backfilled, because nothing was ever missing.

### 3. The withdrawal policy is a division setting, not a per-entrant flag

`Entrant.dropped` keeps its current meaning — withdrawn, leaving no trace in
later rounds — and stays a bare boolean. That is what every existing log
recorded and what `division_digest` hashes (`tournaments/events.py:293`); if
publish started generating forfeits for every dropped entrant, replaying an old
log would produce slips its recorded digest does not have, and every
pre-existing tournament with a withdrawal would fail `--verify`.

What decides whether a withdrawal is *recorded* lives on the division:

```
DivisionSettings.bye_spread      int, default 50    # the jurisdictional magnitudes
DivisionSettings.forfeit_spread  int, default 100   # (separate since 2026-11, see below)
DivisionSettings.withdrawal   omit (default) | forfeit
```

**Why the division and not the entrant.** "Is this player out" is a fact about
an entrant; "how does this tournament record an absence" is a rule, answered
once from the rulebook. An earlier draft put it on the entrant as
`Entrant.forfeits` and produced three valid states across two booleans with one
meaningless combination (`forfeits` without `dropped`) — the usual sign of a
rule wearing a fact's clothes. It also belongs beside `bye_spread`, which is
needed anyway: 50 under NSA, 75 ABSP, **100 WESPA and Thailand**, 300 Poland,
and Baxter enters WESPA-only visitors while hardcoding 50.

`OMIT` is the default because it is what Baxter did before the setting existed,
so replay of an old log is unaffected — the same backward-compatibility the
per-entrant flag had. `DivisionSettings` is outside `division_digest` entirely
(it is rebuilt from `division_settings_saved`), so nothing else changes.

**`withdrawal` is a choice, not a boolean**, because TSH shows the space has four
points rather than two: it also scores an absence as a bye every round
(`off 50`) and as an unscored non-event that is neither win nor loss (`off 0`).
Those are not built; the field takes them without changing shape.

**Per-entrant is deferred, not rejected.** TSH is per-player
(`Deactivate($spread)`) and the reason is real — a round-1 no-show, a player
leaving after round 5, and a lenient exit are different calls in one event. An
override on top of this default can be added when someone asks; starting
per-entrant and adding a default later leaves both to maintain.

### 3a. A committed block keeps the field that started it

A round robin is a rotation over a fixed field; a quad block is a grouping into
fours. Both lay out several rounds at once, so the schedule is decided when the
block begins and belongs to the players who began it. Losing one of them partway
through must not re-cut the template — everyone else's remaining fixtures are
already promised.

**Handled in Baxter, not the engine.** The engine is handed the field that
*started* the block and pairs it exactly as it always would; `regenerate_pairings`
dissolves the withdrawn player's fixtures when the pairings come back, into the
same bye-and-forfeit pair every other absence produces. Two edits to the engine
input, both Baxter's rules rather than the pairer's
(`committed_field_rounds` / `commit_withdrawn_to_field`):

- the withdrawal is lifted for those rounds, so the template is cut whole;
- the entrant is listed in `inactive_players` for every round *outside* those
  blocks — the engine's existing "no game, no bye, not withdrawn", which is what
  a withdrawal already means to an ordinary round, and what playoffs use to pair
  around reserved players.

A block that has **not** started is not committed to anybody and is simply
solved for whoever is left, which is the better tournament.

The strategies this covers are exactly the ones calling
`guard_no_dropped_in_block` in the engine — round robin, double round robin,
Charlottesville, the three quad variants and sixes. That guard is the list to
check `_FIXED_FIELD_STRATEGIES` against, and it is now effectively unreachable
from Baxter: a block with results in it is by definition committed, so the
engine is never asked to re-pair around a withdrawal. It stays as the engine's
own safety net.

Two consequences worth knowing:

- **An odd field can carry two byes in a round** — the rotation's own, plus the
  one the absence creates. That is correct; what must not happen is a player
  appearing twice or not at all.
- **When the rotation hands the bye to the withdrawn player**, it is theirs to
  forfeit. Nobody else gains one, or the round would be a game short.

### 4. The corner case — the pairing is split, and the split is recorded

The case the issue raises: X is paired against Y in round 5, round 5 is
published, and then X withdraws. The round cannot be re-paired.

**The pairing is split, as TSH does it.** The X–Y pairing is dissolved and each
player is paired with the bye: X takes the forfeit (0–50), Y takes the bye
(50–0). `doc/trouble.html` is unambiguous that this is the operation — "you
should manually repair him and his opponent to assign them both byes" — and
`floss` performs exactly that (`$dp->Pair($opp->ID(), 0, $r0, 'repair')` for the
opponent, then the same for the forfeiter).

**Recorded as an explicit unpair, then the two results.** That is what keeps a
split replayable: the log carries the dissolution as its own step rather than
leaving it implicit in a forfeit command, so a replay reproduces the same
surgery, and the primitive is available on its own — TSH has `UnPairPlayer` and
`UnPairRound` for the same reason.

**This is what makes the two kinds of forfeit one kind.** A player dropped
*before* the round was paired never gets a real pairing: §2 gives them
`Pairing(X, bye)` at pair time. A player dropped *after* it was paired gets the
same `Pairing(X, bye)` via the unpair. Both then take the identical slip through
the identical publish path. There is no second shape to carry, no second code
path, and nothing downstream has to ask which kind of forfeit it is looking at.

**It also fixes bye distribution, which the alternative could not.** `CountByes`
in TSH counts every opponent-0 round regardless of sign, and that count is what
bye assignment minimises. Splitting gives Y a real bye pairing, so
`disallow_repeat_byes` sees it without any special pleading. Recording the
forfeit on the intact X–Y pairing (the design this replaces) left Y looking
bye-less, and they could then be handed a real bye while others had none — the
second of the two failures `doc/trouble.html` warns about.

**What it costs, and where to be careful.**

- **The printed board loses a row.** This is a real cost — it is why the
  previous design avoided it — and it is accepted: TSH's directors have run on
  these semantics for two decades, and the board is a record of what was
  *intended*, which a withdrawal has changed. The pairings page should say so
  rather than silently dropping the game; TSH's scoreboard renders an `F`.
- **Round robins are the sharp edge.** `published_pairings` pins an in-progress
  round-robin round so the solver neither recomputes nor duplicates it
  (`tournaments/pairing/base.py:180`). Removing X–Y from it means the solver no
  longer knows that fixture was scheduled, and a round robin's whole invariant is
  that every pair meets exactly once. A forfeited round-robin fixture must still
  count as *met* for schedule completion even though it counts as *not met* for
  Swiss repeat avoidance. Phase 3 has to separate those two uses of the same
  ledger; today they are one.
- **Starts.** X–Y's orientation disappears with the pairing, and the two bye
  rows charge nobody a start under Baxter's current `bye_firsts = 'ignore'`
  behaviour. See §6's note on the NSA `'alternate'` rule, which is a separate
  policy call.

### 3b. One row's spread can differ from the division's

`bye_spread` is the division's rule; the score cells in the edit-results grid
are the exception to it for a single row. TSH splits the same way — `bye_spread`
is realm config and `floss` takes a per-call spread — and a director needs it
for the game somebody conceded rather than missed.

It falls out of the defaulting rather than being a separate feature: only a
*blank* cell is filled, so a typed number is simply kept
(`grids._fill_absence_scores`). Two things had to be made not to undo it:

- **Re-deriving must not rewrite it.** `materialize_absences` only fills a row
  with no result and regeneration leaves published rounds alone, so this already
  held — but both run on nearly every page load, so it is pinned by a test.
- **Retiring a bye must turn the row round, not rewrite it** (§4a). A withdrawal
  changes an absence's *direction*, not its magnitude; rebuilding the slip from
  `bye_spread` quietly reset an overridden 75 back to 50.

While fixing that, the grid learned to keep `ResultSlip.forfeit` in step with
the row's direction as well as `Pairing.forfeit`. The pairing's flag drives the
display and the slip's drives `played()`, so a row where they disagree is a
board contradicting its own result.

### 4a. A withdrawn player never keeps a winning bye

The rule, and it settles the awkward case: A and B are paired, A withdraws (so B
takes a bye), and then B goes too.

**Withdrawing retires the bye.** An entrant who already holds a bye-shaped row
has no game to dissolve and nobody to hand a bye to, but the row may still be a
*winning* one, and a withdrawn player never keeps that. Under `FORFEIT` it
becomes a forfeit (the slip is dropped and rewritten by `materialize_absences`,
so the direction and the start still come from the one writer); under `OMIT` the
row goes entirely, the same nothing that policy leaves for a dissolved game.

Not having to tell the two kinds of bye apart is what makes the rule usable. A
bye from the round's own rotation and one handed over by an opponent's
withdrawal are indistinguishable in the data, so a policy that treated them
differently could not be implemented; this one does not need to.

So **withdrawing both players gives both a forfeit**, with no second step and no
"forfeit both" button. Whether B is withdrawn at all stays the director's call —
B was there until A was not.

**When B is absent for one round only** and is not leaving, withdrawing them
would be wrong. That case is `game_forfeited`, twice: the first turns the
printed game into a forfeit and a bye, the second turns that bye into a forfeit
as well. The Pair-rounds tab offers the same named button on a bye row for
exactly this, and offers nothing on a row that is already a forfeit.

**The grid is the way back.** Swapping an absence row's Winner and Opponent
converts it either direction, and `Pairing.forfeit` follows the score, so the
board never contradicts the result.

**Two bugs came out of this corner, neither of them rare.** A bye's result is
written at publish, so asking "does this game have a result" *before* asking "is
this a bye" turned every such withdrawal into the already-played refusal — and
refused it whole, `dropped` flag included, since the command is atomic. An odd
field byes a different player every round. And the forfeit buttons lived only on
the pairable/published table, so the moment a round took its first result and
went in-progress there was no way left to forfeit the rest of it; the action
cell is one shared partial now.

### 5. `ResultSlip.forfeit` — added, then removed

It was introduced in phase 1 for the design decision 4 later reversed: a forfeit
recorded on an intact pairing between two *real* entrants, where nothing else
could distinguish "X forfeited to Y" from "Y beat X 50–0". Splitting means no
such slip exists — every forfeit carries the bye entrant, as the winner — so
`ResultSlipQuerySet.played()` recognises one from the bye alone.

It was kept a while longer for the unscored game, and that expired too: a 0–0
absence row already scores as a tie (§3b), and the only thing left unexpressed
is a true nonevent, which needs the engine taught to read a marker rather than
the marker itself. Removed in `0048_drop_resultslip_forfeit`.

**`Pairing.forfeit` stays**, and is a different thing: the setting says what to
do, the pairing row records what *was* done, and it has to survive a later
change of policy. It is also what the display reads — a bye and a forfeit are
the same shape, so nothing can tell them apart without it.

The lesson worth keeping: the flag was speculative from the start, justified
twice on cases that never arrived, and both times the honest test was "what
breaks without it".

### 6. Fix the `loser__player__is_bye` asymmetry while we are here

Most bye filters in the codebase are written as `loser__player__is_bye=True` —
they assume the bye can only ever *win*. A forfeit slip inverts that, so each of
these mis-handles one today, before any of this plan lands:

| Site | What a bye-as-winner slip does |
|---|---|
| `models.py:914` (`RoundPairings.update_status`) | counts as a real result, so a freshly published round reads IN_PROGRESS |
| `generate_pairings.py:132` (`unpublish_rounds`) | blocks unpublishing an untouched round |
| `generate_pairings.py:140,328` | forfeit slips are not cleaned up when a round is re-paired |
| `pairings_view.py:154` (`rounds_with_real_results`) | same, for the editor's tab state |
| `tournament_export.py:103` | the forfeit leaks into the registry push as a real game |

All five become `.played()` (or its negation). This is a prerequisite for
everything else, not a tidy-up.

## What TSH does, and what we neglected

Read out of `~/github/tsh` (John Chew's Tournament Scrabble Helper, the
reference implementation most CoCo directors have used). Its forfeit handling is
`TSH::Command::ForfeitLOSS` (`floss`), `TSH::Player::Deactivate` /
`SpliceInactive`, and the "Players Who Miss Games" section of `doc/trouble.html`.

**What it confirms.** TSH represents a forfeit in the same slot as a bye —
opponent 0, distinguished by the *sign* of the spread. A bye is `+spread`, a
forfeit loss is `-spread`, and neither is ever rated (`$ratedwins += $result if
$oppid`). Withdrawal pre-fills the absent player's rounds at pairing time and
only where nothing is recorded yet — `SpliceInactive` is documented as "assigns
them byes for the next N rounds beginning with round R **unless they already
have pairings/scores for those rounds**", which is decision 2 exactly, and
`Activate()` pops the auto-filled rows back to the last real paired round, which
is the rejoin case. So the shape of this plan matches the reference.

**Six things it does that this plan does not.**

1. ~~**The spread is configurable, and jurisdictional.**~~ **Closed** —
   `DivisionSettings.bye_spread` (§3). 50 under NSA, 75 ABSP, 100 WESPA and
   Thailand, 300 Poland. Still outstanding: `floss` takes a *per-call* spread,
   so a one-off forfeit can be scored differently from the tournament default.

2. **A zero-spread absence.** ~~Mostly closed~~ — a director can already score
   an absence row `0–0` in the edit-results grid, and it behaves sensibly: the
   engine derives the outcome from the spread (`standings.rs:138`), so zero is a
   **tie** — half a point, no spread, unrated, outside `played()`. That is TSH's
   `zero_byes_tie = 1`.

   What is still not expressible is TSH's *default* for `off 0` / `bye_spread =
   0`: a **nonevent**, neither win nor loss nor tie, with the round simply not
   existing for that player. It cannot be, by construction — the outcome comes
   from the spread, and a spread of zero is a tie by definition, so telling "they
   drew" from "nothing happened" would need a marker on the slip *and* a change
   at the engine boundary to honour it. Worth doing only if somebody wants the
   half point gone. `off 50` (withdrawn but credited a bye every round) is
   likewise unbuilt.

3. **A bye is not necessarily a win.** `all_byes_tie` (Poland) scores *every*
   bye as half a win — still unbuilt, though scoring one row `0–0` gets there by
   hand (item 2).

4. **Withdrawal carries a spread, not a boolean.** `Deactivate($spread)` stores
   an integer, and the modes above are just its sign. Partly closed: the
   magnitude is now `bye_spread` and the mode is `withdrawal`, a choice field
   with room for the other two points (§3). Still outstanding: the modes
   themselves, and that TSH sets them per player rather than per division.

5. **A forfeit counts toward bye distribution — and decision 4 breaks that.**
   `CountByes` counts every round with opponent 0 *regardless of sign*, and that
   count is what bye assignment minimises. So in TSH a forfeit win **and** a
   forfeit loss both count as byes already had. `doc/trouble.html` gives this as
   one of the two reasons to repair a missed game into two byes: "the unplayed
   game will count for ratings, and **some players may end up getting multiple
   byes before others get any**."

   This is what settled decision 4. An earlier draft of this plan kept the real
   pairing and flagged its result, which answered the ratings half without
   unprinting a board — but left Y looking bye-less, so they could be handed a
   real bye while others had none. Splitting gives Y an actual bye pairing and
   the count comes out right with no special pleading, which is the argument
   that carried.

6. **`bye_firsts`, and the NSA rule we are on the wrong side of.** The default is
   `'alternate'`: "use the rule the NSA adopted on 2008-07-24 to assign
   alternating firsts and seconds to players who have forfeit losses". `'ignore'`
   (ABSP, Germany, Pakistan, Singapore) ignores byes and forfeits when comparing
   firsts. **Baxter is `'ignore'`** — the bye is the notional starter and the
   absent player is charged nothing — and the derived Started column hardened
   that. CoCo is an NSA-rules body, so the default is arguably wrong for its home
   jurisdiction. This is a policy call, not a bug.

**One defensive check worth copying.** `floss` verifies that the opponent's own
record names the forfeiting player before assigning the forfeit win, and warns
(`enfwop`, "your .t file is corrupt") rather than proceeding. Phase 3's repair of
an already-published round should make the same check.

**Not adopted.** `show_inactive` — TSH hides withdrawn players from reports by
default and needs a config to show them; Baxter shows them always
(`include_dropped=True`), which is the better default and already decided.

## Phases

### Phase 1 — the predicate — **done**

`ResultSlip.forfeit` and `Entrant.forfeits` (migration `0045_forfeit_flags`,
both default `False`; both were later removed — `Entrant.forfeits` moved to
`DivisionSettings.withdrawal` in `0047` (§3), `ResultSlip.forfeit` dropped in
`0048` (§5)), `ResultSlipQuerySet.played()` / `.not_played()` with
`ResultSlip.is_played` beside them, and the six call sites in §6 moved onto
them. Nothing sets either flag yet.

Two notes for the phases that follow:

- The two sites that already tested both sides (the results CSV and the live
  rating calculator) were moved onto `is_played` as well, so the definition
  lives once.
- The digest backfill migration had to be renumbered to stay last, as its own
  comment requires. **Any further schema migration in this plan must do the
  same** — that is now `0046_backfill_event_digests`, and it is a no-op on a
  database that already ran it.

*Verified:* suite green (1071); the new tests in `NotPlayedPredicateTests` fail
against the old filters at four of the six sites.

### Phase 2 — derive forfeits at pair and publish — **done**

`regenerate_pairings` synthesizes a forfeit pairing (`entrant`, `bye_entrant`)
for each dropped entrant in each draft round, when the division's `withdrawal`
setting says `forfeit`, alongside the bye pairings it
already sets aside (`generate_pairings.py:479`). Parity is unaffected: the
engine never saw the withdrawn entrant, so the odd-field bye is computed on the
remaining field and the forfeit rows are added on top.

`materialize_byes` becomes `materialize_absences` and picks the direction from
**`Pairing.forfeit`** — a new column, deviating from this plan's first draft,
which read the entrant's `dropped` state at publish time. That state moves: an
entrant who forfeits round 5 and rejoins for round 7 would make the round-5 row
read as an ordinary bye afterwards. The row records what was decided when the
round was paired, so it carries the decision. Encoding it in *which side* the
bye sits on was the other option and was rejected for the reason in §5 —
implicit orientation is what produced the asymmetry §6 had to clean up.

**A pre-existing engine bug had to be fixed to get here.** `round_status` in
`scrabble-pairing/src/pair.rs` counted withdrawn players among those a round is
waiting on, so every round after a withdrawal read `Partial` forever and
`can_pair` refused the next one: **dropping anybody stopped the tournament
dead**, with or without forfeits. Withdrawn players are now excluded exactly as
`inactive_players` already were. Only lowering `expected` is safe because the
test is `real >= expected`, so a round the player did appear in still finishes.
Forfeits masked the bug — a forfeiting entrant keeps appearing in every round's
slips — which is why it surfaced only from the *without*-forfeits test.

*Verified* (`tournaments/tests/test_forfeits.py`): rounds published while an
entrant is withdrawn each gain one 0–50 slip; the standings show the losses and
the −50s; the ratings projection counts only games actually played and both
exports omit the forfeits; a rejoin keeps the earlier forfeits and pairs the
later rounds normally; withdrawing *without* forfeits still records nothing; a
bye and a forfeit coexist in one round without disturbing parity; and
regenerating repeatedly neither duplicates the row nor moves the digest.

**Replay is not fully exercisable until phase 3.** Re-deriving is
digest-stable (tested above) and replay regenerates before every publish
(`replay.NEEDS_REGEN`), so the derivation itself replays. But nothing writes
`DivisionSettings.withdrawal` through a command yet, so there is no event for a
replay to read it from — a division set by hand today replays as `omit`.
Nothing existing is affected, since the default *is* `omit`. Phase 3 adds the
command and owns the end-to-end `replay --verify`.

### Phase 3 — splitting a paired game, and single-game forfeits — **done**

`tournaments/forfeits.py`. Three commands, over one shared plain function:

- `entrant_withdrawn` — sets `dropped`, repairs every PUBLISHED/IN_PROGRESS
  round the entrant is no longer going to play, and drops the draft rounds so
  they re-pair around the smaller field.
- `entrant_rejoined` — clears `dropped` and drops the drafts. Undoes nothing:
  the rounds missed keep the rows written while the entrant was out.
- `game_forfeited` — issue #57 scenario 1. Independent of the division's
  `withdrawal` setting, which governs what a *withdrawal* records; this is a
  director saying outright that this player forfeited this game.

**The unpair is recorded in the payload, not as its own event.** Nesting two
`@records_event` commands would double-apply on replay: replay re-invokes the
outer command, which would perform the inner one again *and* re-record it, on
top of the inner event the log already carries. So `entrant_withdrawn` adds a
`resolved` list — the rounds it repaired and against whom — exactly as
`result_starts_corrected` records the corrections it made. Replay recomputes it
from the same state rather than reading it back, so the log stays a record of
what happened rather than an instruction that could apply twice.

**`OMIT` still resolves the opponent's game.** A withdrawal from a printed round
dissolves the pairing under either policy — otherwise the round waits forever on
a game nobody will play — and the opponent takes their bye. The policy decides
only whether the *absentee* gets a row: under `FORFEIT` a forfeit, under `OMIT`
nothing at all, which is the honest reading of "leave the rounds blank".

`floss`'s defensive check has an analogue: Baxter keeps both players on one
`Pairing`, so they cannot disagree the way TSH's two-sided record can, but
`game_in_round` refuses to guess when a player appears in two games in one
round, and a game that already has a result is refused outright — for a
single-game forfeit. A withdrawal leaves it standing instead: it takes effect
from here on, and mid-tournament the player has usually just finished their
game in a round that is still open (refusing it made withdrawal unusable
exactly when it is needed).

`save_settings` grew optional `withdrawal` and `bye_spread` keys, so the policy
reaches the log and a replay rebuilds it. Absent keys leave the fields alone,
so every payload written before they existed replays unchanged.

**The round-robin hazard §4 feared never materialised**, and the real problem
turned out to be a different one. `published_pairings`' two uses never collide,
because a round robin that loses a player mid-block did not re-solve wrongly —
it refused to solve at all, leaving the division unpairable until the director
rewrote the schedule. Two fixes, neither of them a separation of those uses:
`guard_no_dropped_in_block` no longer counts bye-shaped slips as games played in
the block, and §3a keeps the field whole so the guard is not reached in the
first place.

*Verified* (`tournaments/tests/test_forfeit_commands.py`): the printed game is
split into a bye and a forfeit with the right scores and starts; the opponent
now reads as having had a bye in `published_pairings`, which is what bye
avoidance consumes; **a withdrawal before pairing and one after produce an
identical row and slip**; the round still reaches FINISHED; a played game and a
double-booked player are refused; rejoining leaves the printed rounds untouched;
`OMIT` gives the opponent their bye and the absentee nothing; and a log carrying
a withdrawal replays under `verify=True` to the same digest, settings included.

### Phase 4 — the surfaces — **done**

- **Withdraw / Rejoin per row on the entrants page.** A plain per-row form
  rather than a datastar post: the page reloads on save anyway and a withdrawal
  should not depend on JS at a registration desk. Editor-only —
  `_entrants_table.html` is shared with the public embed, so the control is
  *absent* from that response rather than hidden, like the payment and drift
  columns. The flash message names the division's policy, so a director who
  expected forfeits and has `OMIT` set finds out immediately.
- **A named forfeit button per side of a printed game**, on a published round's
  unplayed real games. "Alice forfeits", not "1st forfeits": a director looking
  at a board knows who did not turn up, not which side of the slip they were on.
  A refusal (game already played, player double-booked) comes back as a banner
  on the pairings body, the way a `PairingError` does.
- **Bye and forfeit rows say which they are**, on the editor's pairings tab and
  the public pairings page, via `AnnotatedPairing.absence`. They are the same
  shape — one real entrant against the bye — so every surface has to ask there
  rather than look at the opponent. The public page offers no result-slip link
  for either, since both are already recorded.
- **A "Byes and withdrawals" section on the settings page**, with its own
  command (`division_absence_settings_saved`) rather than a corner of
  `division_settings_saved`: changing how a withdrawal is scored should not
  require sending a whole block list, and a block list is not something a
  settings form should be able to get wrong. Saving it drops the draft rounds,
  since they were laid out under the old rule.

*Verified* by driving the real app on an isolated DB (`/verify`), and by
`ForfeitSurfaceTests`. Withdrawing a paired entrant split their printed game
live into `Barbara Liskov — BYE 50-0` and `Ken Thompson — FORFEIT 0-50`;
the forfeit button did the same for a player who was *not* withdrawn; the
standings came out +50/1-0 for the two byes and −50/0-1 for the two forfeits;
`project_ratings` returned nothing at all, since no completed game was a real
one; the bye spread saved as 100 with the schedule untouched; and the log held
`entrant_withdrawn`, `game_forfeited`, `division_absence_settings_saved` in
order. No console errors.

### Phase 5 — entering a bye or forfeit by hand in the edit-results grid — **done**

**Editing an existing one already worked** (done ahead of this plan, commits
`Let the results grid see the bye entrant` and `Derive the Started column on a
bye or forfeit row`). What phase 5 added is entering a *new* one:

- **The scores default.** A bye and a forfeit have one score between them — the
  division's `bye_spread`, to the winning side — so making a director type both
  was the "all fields are required" wall issue #57 names. A row naming the bye
  gets its blanks filled before parsing (`_fill_absence_scores`), leaving the
  DTO strict. A *typed* score still wins, the way `floss` takes a per-call
  spread.
- **The pairing is synthesized**, because a hand-entered absence has no game to
  stand in for — the row *is* the pairing. Built in `persist`, not `prepare`:
  `prepare` runs before the save transaction, so a pairing created there would
  outlive an error further down the list. There is a test for exactly that.
- **One game per round is enforced.** A hand-entered absence is refused when the
  player already has a game that round, which is what keeps "move the bye from
  Barbara to Alice" out of the results table: it would leave Barbara's own row
  resultless and the round unable to finish. Who gets a bye is settled when the
  round is paired.
- `absence_row` is now the single builder of a bye-shaped `Pairing`, shared by
  pair time, the withdrawal repair and this, so the three cannot disagree about
  its shape.

*Verified* (`HandEnteredAbsenceTests`, `HandEnteredAbsenceReplayTests`): a bye
and a forfeit each enter with both score cells blank and come out 50–0 the right
way round with the start derived; the round reaches FINISHED; a typed spread is
kept; the division's `bye_spread` is used rather than a constant; an unpaired
round and a double-booked player are refused with messages that say what to do
instead; nothing is written when a later row fails; and a grid save carrying a
hand-entered forfeit replays under `verify=True` to the same digest, synthesized
pairing included.

**A note on that replay test.** It first failed, and the failure was the test's
own setup: it deleted a pairing directly to leave a player unpaired, which is a
state no log can reach. Driving it the way the app does — a withdrawal under
`OMIT`, which dissolves the printed game and records nothing for the absentee —
both replays and is the case a director would actually hit.

### Phase 6 — entering a game nobody paired — **done**

Phase 5 let a director record an absence the pairer never scheduled. The mirror
of it is the one a director asked for next: **reversing** a forfeit. Two players
are marked absent, then it turns out they sat down and played each other. There
is no pairing between them — the withdrawal dissolved both their games — so the
row had nowhere to hang, and the grid answered "no pairing for that match in
round N".

So the results grid no longer requires a row to name a generated pairing. Any
row may name any two entrants, and the condition is the one a round actually
imposes:

- **No player is in two games in the same round.** Checked across the whole
  payload before anything is written (`_double_booking_errors`), naming the
  player and both rows. The bye is exempt: it is every absent player's opponent,
  so it appears once per absence in the round.
- **A row with no pairing brings one with it**, built in `persist` for the same
  reason phase 5 builds an absence there — `prepare` runs before the save
  transaction, so a pairing created there would outlive an error further down.
  It is oriented by the row's Started column, because a board owns the start
  (`tournaments/starts.py`) and one keyed the other way would have
  `correct_result_starts` rewrite the result to match it.
- **What it collides with is dissolved.** A player named in such a row may
  already have a board that round — the forfeit being reversed, or the game they
  were scheduled for and did not play. By then it can carry no result (the check
  above would have rejected the payload), so it is a board nobody played, and
  keeping it would put the player in two games at once. Their opponent is left
  with no game for the round, which is the honest state: the director says what
  *they* did by entering their row too.
- **Two things are still refused**, both because the row would not stick: a
  round with no `RoundPairings` at all (there is no round to record the game
  in — pair it first), and a player whose game that round is a **playoff** game,
  which is derived from the bracket and would simply be rebuilt.

The grid also stopped keying its reconcile on the pairing. A hand-entered row
has no pairing until `persist` builds one, so every such row would have keyed on
`None` and collided with the others. The key is now the match — the round and
the two entrants, order-free — which is what the director is editing in any
case; `pairing_id` became an updatable field instead of the identity.

*Verified* (`HandEnteredGameTests`, `HandEnteredGameReplayTests`): two forfeits
come out and the game the players actually played goes in, with its own pairing
in the round's container and both bye-shaped boards dissolved; the pairing is
oriented by the Started column in both directions and leaves `start_conflicts`
empty; the standings show the game rather than the forfeits; a player in two
games in one round is refused by name; an unpaired round is refused; nothing is
written when a later row fails; and the save replays under `verify=True` to the
same digest, synthesized pairing, table number and orientation included.

## Addendum: separate forfeit spread (2026-11)

A forfeit is no longer charged the bye spread. `DivisionSettings.forfeit_spread`
(default 100) sits beside `bye_spread` (default 50) on the absence settings
form, since rulebooks commonly charge a no-show more than they award a bye.
`absence_spread(division, forfeit=...)` picks between them for publish-time
materialization and the results grid's default scores.

- The migration copies each existing division's `bye_spread` into
  `forfeit_spread`, so live divisions score exactly as before.
- A `division_absence_settings_saved` payload logged before the field existed
  has no `forfeit_spread` and replays with the bye spread, as it was scored.
  A log that forfeited games without ever saving absence settings replays onto
  the new default of 100 rather than 50 — accepted, like engine drift.
- Retiring a printed bye into a forfeit (a withdrawal after publish) still turns
  the slip round, but a slip still at the division's bye spread takes the
  forfeit spread; a hand-set score survives.
