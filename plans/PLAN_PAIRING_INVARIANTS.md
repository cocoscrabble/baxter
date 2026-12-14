# Pairing pipeline invariants

Goal: harden the pairing pipeline (schedule → draft → publish → results →
withdrawals/repairs → replay) by stating its rules as invariants and checking
them against the real code with the seeded fuzzer (`tournaments/fuzz.py`),
rather than finding each corner case when a director hits it.

Status: **step 1 done** — the invariants below, mined from the bug fixes in the
history (`jj log`, through `29fe5376`). Steps 2–4 not started.

## Why invariants and the fuzzer, not a formal model

The fixes below are almost never "the algorithm is wrong". They are two layers
disagreeing about the same state (Python's round status vs the engine's), a
lifecycle state nobody wrote a path for (withdrawing mid-round, a round that is
in progress, a draft left over from an old schedule), or history not being
counted (a draft paired earlier in the same run). A formal model of the whole
pipeline would be hand-maintained beside three layers (Django, the PyO3
boundary, Rust) and would drift; the bugs live in that gap. Stating the rules
and checking them on the real code catches exactly this class. A small
TLA+/Alloy model of the lifecycle state machine is a possible later step, to
enumerate unspecified transitions; Lean is not a fit.

## The invariants

Each cites the fixes it would have caught. "Active" = entered, not withdrawn,
not reserved by a playoff for that round. **Checked** = already in
`fuzz.py`; everything else is new.

### A. Field coverage — who is in a round

- **A1. Exactly one row per active entrant per paired round** (a game, a bye or
  a forfeit); nobody twice, nobody missing. *Checked only for "twice"*
  (`_inv_no_double_pairing`). Caught: `95623850` (a playoff game laid on a
  printed round put a player in two games); the dissolution paths
  (`2d2b9f59`, `85c3322c`).
- **A2. A withdrawn entrant has zero rows (OMIT) or exactly one forfeit row
  (FORFEIT)** in every round after they left, and **never the winning side of
  a bye**. Caught: `6d346be5`, `85c3322c` (two absentees due to meet in a
  quad: one was handed a bye).
- **A3. A withdrawal never changes a game already played.** Caught:
  `43dbbcbb`.
- **A4. Fixed pairings hold.** Every draft round contains each of its fixtures
  (games and pinned byes), including a fully fixed round and COP rounds; a
  published round missing a fixture is reported, not silent. Caught:
  `4621482d` (COP outbid a pin), `cff85230` (fully fixed COP round published
  empty), `d4e608d1`, `306b5575`, `41d5f7af`.
- **A5. (Proposed, not yet decided)** No two active players both sit out on
  byes in a draft round when they could play each other — arises in committed
  round-robin/quad rounds after withdrawals. Published rounds are exempt.

### B. Progress — the tournament never silently stops

- **B1. Pairable means paired.** If the UI shows a round as pairable,
  `regenerate_pairings` produces boards for it or raises a `PairingError`
  with a message; never no boards and no error. Caught: `d78f6f0a` (round 4
  of the California Open), `60d0d70d` (dropping anyone stopped all pairing),
  `4e46fae2` (multi-bye rounds stuck Partial), `cd4a9250`, `52d9d24a`
  (KeyError), `81763dc2` (Swiss infinite loop on tiny fields).
- **B2. Python and the engine agree on every round's status**
  (`RoundPairings.status`/the presenter vs `round_status` in `pair.rs`, which
  sees the field after `commit_withdrawn_to_field` and `inactive_players`).
  Caught: `d78f6f0a`, `60d0d70d`, `4e46fae2`, `9cc53050`.
- **B3. Status follows results.** FINISHED iff every expected real player has a
  result, and never with none (`0dd6869f`); a bye-only round stays PUBLISHED
  (`3f8475dd`); an empty playoff round finishes on publish (`e6277ecd`);
  clearing a result reopens the round (`c4ad0740`). *Partly checked*
  (`_inv_round_status_consistent`, FINISHED direction only).
- **B4. Every director action either applies or is refused with a message —
  never a 500 or an exception — in every lifecycle state.** Caught:
  `728f635b` and `43dbbcbb` (withdrawal refused when holding a bye / after
  playing), `11448d4e` (a forfeit locked a round-robin block),
  `3cf5841e` (results grid TypeError with a playoff), `640a19d8` (pinned
  table beyond the board map → 500).

### C. Drafts belong to their inputs

- **C1. A draft reflects the current inputs.** Changing the schedule, the
  fixtures, the entrants, the COP config or (on Redraw) the engine drops or
  re-pairs affected drafts; equivalently, after any operation, redrawing the
  drafts changes nothing. Caught: `b26b6c84` (old drafts published under a new
  schedule), `306b5575`, `17865e06` (unpublish restored a board paired under a
  changed strategy), `88926fa2`, `760edb91`.
- **C2. Publish never prints an unseen or empty round.** Caught: `306b5575`.

### D. History is fixed

- **D1. A published board changes only through a named repair** — withdrawal
  dissolution, forfeit, playoff decider added/retired, unpublish, reset.
  Caught: `f40e4d11`, `cf938735`, `95623850`.
- **D2. The published board owns the start**; the starts ledger matches what
  was printed. Caught: `cf938735`.
- **D3. Replay reproduces the digest with no engine drift.** *Checked*
  (`check_replay_meta_invariant`). Caught: `f40e4d11`, `e863b658`,
  `6a5b4e37`. Open: the California Open log fails `--verify` at seq 117, two
  results saved in the same second — concurrent writes are not modelled by
  the single-client fuzzer.

### E. History is counted

- **E1. Rounds drafted earlier in the same engine run count as history** for
  repeats, byes and COP. Caught: `5849fbfa` (same bye twice), `97178999` (COP
  repeated a draft's game), `cf938735` (partial rounds skipped in the ledger).
- **E2. No repeat inside a block** that promises none: a quads/sixes/RR block,
  and the no-repeat strategies when a no-repeat pairing exists. Caught:
  `f0042ac2`, `9db769a8`, `a8667db6`, `c9fb9185`, `97178999`.
- **E3. Byes are fair:** never back-to-back, nobody more than needed. Caught:
  `5849fbfa`, `b4abe425`.
- **E4. Firsts are balanced** within a whole-block strategy (everyone within
  one). Caught: `bea7f741`.

### F. Committed blocks

- **F1. A block under way keeps the field that started it:** a withdrawal
  leaves every survivor's fixtures unchanged. Caught: `0aa387c6`,
  `d78f6f0a`, `85c3322c`, `11448d4e`.
- **F2. Round robins pair from seeding, up front, and wait on nothing.**
  Caught: `68fa4299`, `cd4a9250`, `52d9d24a`.

### G. Seeding and standings

- **G1. A draft division is seeded by rating; the bye is never seeded.**
  *Checked* (`_inv_seeded_by_rating`). Caught: `f91ed139`, `4a2349cc`,
  `760edb91`.
- **G2. Standings count only rounds up to the latest played game.** Caught:
  `af0745ab`.

## What the fuzzer cannot reach today

`Fuzzer.OPS`: set entrants, save settings, pair, publish, simulate a whole
round, drop an entrant, edit registration, create a playoff. Missing, and
needed for the invariants above:

- entering results one game at a time (rounds **in progress** — where
  `43dbbcbb` and `d78f6f0a` lived);
- withdraw/rejoin at every lifecycle point, single-game forfeits;
- unpublish, reset, Redraw;
- fixed pairings (including pinned byes) and fixed tables / board-map changes;
- COP config changes; schedules mixing quads/sixes/RR blocks with Swiss/COP
  paired from an earlier round; odd fields and tiny fields.

## Next steps

2. **Extend the fuzzer**: the missing operations above, then the invariants as
   checks, cheapest first (A1–A3, B1–B3, C1, E1–E3, F1 are all derivable from
   the database after each step).
3. **Prove it has teeth**: run it at the parent of each fix cited here (at
   least `d78f6f0a`, `85c3322c`, `43dbbcbb`, `60d0d70d`, `5849fbfa`,
   `97178999`) and confirm it rediscovers the bug. An invariant or operation
   that cannot is missing something.
4. **Freeze failures**: a failing seed becomes a fixed-seed CI test, as the
   existing fuzzer tests and `tests/corpus/cases.json` do.
