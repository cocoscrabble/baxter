"""Seeded tournament fuzzer for simulation testing.

Drives a tournament through random-but-valid operations against the real views
(so every accepted op is a logged event), checking invariants after each step —
including the meta-invariant that replaying the log so far into a fresh database
reproduces the state digest. A failing run's artifact is its event log.

Used by the fixed-seed tests (CI) and the ``fuzz_tournament`` command.
"""

import json
import random
from collections import Counter

from django.db import transaction
from django.test import Client

from tournaments.events import division_digest
from tournaments.models import (
    DivisionSettings,
    Entrant,
    Player,
    ResultSlip,
    RoundPairings,
    Tournament,
)
from tournaments.replay import events_from_tournament, replay
from users.models import User


class InvariantError(AssertionError):
    pass


class Fuzzer:
    def __init__(self, seed, *, n_players=None):
        self.rng = random.Random(seed)
        self.seed = seed
        self.client = Client()
        # Varied per seed unless pinned: odd fields, tiny fields and fields that
        # do not divide into quads are where byes and leftover groups go wrong.
        self.n_players = n_players or self.rng.randint(4, 12)
        self.tournament = None
        self.division = None
        self.players = []
        # The operations run so far, by name: a failure's context.
        self.trail = []
        # Played games seen so far, for "a played game never changes" (A3).
        self.played = set()
        self.kept_boards = {}

    # -- setup ------------------------------------------------------------

    def setup(self):
        self.owner = User.objects.create_user(
            username=f"fuzz_owner_{self.seed}", password="pw"
        )
        self.client.force_login(self.owner)
        # Deliberately colliding names: every third player answers to the same
        # one. Distinct names would let a name-keyed regression pass the
        # meta-invariant unnoticed, which is precisely the failure this fuzzer
        # is now meant to catch (plans/PLAN_PLAYER_IDENTITY.md).
        self.players = [
            Player.objects.create(
                name=(f"Twin_{self.seed}" if i % 3 == 0 else f"P{i:02d}_{self.seed}"),
                # A namespace that cannot collide with anything real. Registry
                # numbers are canonicalized to four digits, so the old
                # f"{seed}{i:03d}" scheme started colliding with live players
                # ("0001") the moment canonicalization landed — and this command
                # runs against a real database.
                player_number=f"FUZZ-{self.seed}-{i:03d}",
                rating=2000 - 10 * i,
            )
            for i in range(self.n_players)
        ]
        from django.urls import reverse

        self.client.post(
            reverse("tournament_create"),
            {
                "name": f"Fuzz {self.seed}",
                "location": "X",
                "start_date": "2026-03-15",
                "end_date": "2026-03-16",
                "director": f"Director {self.seed}",
                "editor_usernames": "",
            },
        )
        self.tournament = Tournament.objects.get(name=f"Fuzz {self.seed}")
        # A test division so simulate ops are available.
        self.client.post(
            reverse(
                "division_create", kwargs={"tournament_slug": self.tournament.slug}
            ),
            {"name": "Div", "is_test": "1"},
        )
        self.division = self.tournament.divisions.get(name="Div")

    # -- helpers ----------------------------------------------------------

    def _url(self, name, **extra):
        from django.urls import reverse

        return reverse(name, kwargs={**self.division.slug_kwargs(), **extra})

    def _post_json(self, name, body):
        return self.client.post(
            self._url(name), json.dumps(body), content_type="application/json"
        )

    # -- operations -------------------------------------------------------

    def op_set_entrants(self):
        k = self.rng.randint(2, self.n_players)
        chosen = self.rng.sample(self.players, k)
        rows = [
            {"number": i + 1, "player": p.pk, "dropped": False}
            for i, p in enumerate(chosen)
        ]
        self._post_json("division_entrants_edit", {"rows": rows})

    def op_edit_registration(self):
        """Flip registration flags, and sometimes hand-edit a pinned rating.

        Both are part of the state digest, so this is what makes the replay
        meta-invariant actually cover them — a hand-edited rating in particular,
        since it is the one that has to survive as ``manual`` rather than being
        re-derived from the player on the way back.
        """
        entrants = list(
            self.division.entrants.select_related("player").order_by("number")
        )
        if not entrants:
            return
        rows = []
        for e in entrants:
            row = {
                "number": e.number,
                "player": e.player_id,
                "dropped": e.dropped,
                "tentative": self.rng.random() < 0.3,
                "paid": self.rng.random() < 0.5,
                "playing_up": self.rng.random() < 0.2,
            }
            if self.rng.random() < 0.25:
                row["rating"] = self.rng.randint(500, 2200)
            rows.append(row)
        self._post_json("division_entrants_edit", {"rows": rows})

    # Weighted toward the strategies whose corner cases have bitten: blocks
    # that lay out several rounds at once, and Swiss variants paired off an
    # older round. An impossible schedule (an over-long round robin, say) is a
    # PairingError banner, which is an allowed outcome (invariant B1).
    STRATEGIES = [
        ("KotH", 3),
        ("Swiss", 2),
        ("SplitSwissNoRepeats", 2),
        ("SwissMinRepeats", 1),
        ("COP", 1),
        ("RoundRobin", 2),
        ("Quads_Clustered", 1),
        ("Quads_Distributed", 1),
        ("Quads_Equalized", 2),
        ("Sixes", 1),
        ("Charlottesville", 1),
    ]

    def op_save_settings(self):
        names = [name for name, w in self.STRATEGIES for _ in range(w)]
        blocks = []
        for _ in range(self.rng.choice([1, 1, 2, 2, 3])):
            strategy = self.rng.choice(names)
            if strategy in ("Quads_Clustered", "Quads_Distributed", "Quads_Equalized"):
                rounds = 3
            elif strategy == "Sixes":
                rounds = self.rng.choice([3, 5])
            else:
                rounds = self.rng.randint(1, 4)
            blocks.append(
                {
                    "pairing": strategy,
                    "rounds": rounds,
                    "pair_from": self.rng.choice([1, 1, 2]),
                }
            )
        self._post_json("division_round_pairings", {"blocks": blocks})

    def op_absence_settings(self):
        self.client.post(
            self._url("division_settings"),
            {
                "absence": "1",
                "withdrawal": self.rng.choice(
                    [DivisionSettings.OMIT, DivisionSettings.FORFEIT]
                ),
                "bye_spread": 50,
                "forfeit_spread": 100,
            },
        )

    def op_pair_rounds(self):
        # Lazily regenerates the draft pairings.
        self.client.get(self._url("division_pair_rounds"))

    def op_publish(self):
        self.op_pair_rounds()
        draft = (
            self.division.round_pairings_set.filter(status=RoundPairings.DRAFT)
            .order_by("round")
            .first()
        )
        if draft is not None:
            self.client.post(self._url("publish_round"), {"round": draft.round})

    def op_simulate_round(self):
        published = (
            self.division.round_pairings_set.filter(
                status__in=[RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
            )
            .order_by("round")
            .first()
        )
        if published is not None:
            self._post_json("simulate_round", {"round": published.round})

    # -- lifecycle operations -------------------------------------------
    # The states a director actually acts in: a round part-played, a player
    # leaving between games, a board printed and then taken back.

    def _open_rounds(self):
        return list(
            self.division.round_pairings_set.filter(
                status__in=[RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
            ).order_by("round")
        )

    def _unplayed_games(self, rp):
        return [
            p
            for p in rp.pairings.select_related("first__player", "second__player")
            if not hasattr(p, "result")
            and not p.first.player.is_bye
            and not p.second.player.is_bye
        ]

    def op_enter_result(self):
        """One game's result, leaving the rest of the round in progress."""
        rounds = self._open_rounds()
        if not rounds:
            return
        rp = self.rng.choice(rounds)
        games = self._unplayed_games(rp)
        if not games:
            return
        p = self.rng.choice(games)
        self._post_json(
            "simulate_match",
            {"round": rp.round, "first": p.first.key, "second": p.second.key},
        )

    def _active(self):
        return list(
            self.division.entrants.select_related("player")
            .filter(dropped=False)
            .order_by("number")
        )

    def op_withdraw(self):
        active = self._active()
        if len(active) < 3:
            return
        target = self.rng.choice(active)
        self.client.post(self._url("division_withdraw_entrant"), {"player": target.key})

    def op_rejoin(self):
        dropped = list(self.division.entrants.filter(dropped=True))
        if dropped:
            target = self.rng.choice(dropped)
            self.client.post(
                self._url("division_rejoin_entrant"), {"player": target.key}
            )

    def op_forfeit_game(self):
        rounds = self._open_rounds()
        if not rounds:
            return
        rp = self.rng.choice(rounds)
        games = self._unplayed_games(rp)
        if not games:
            return
        p = self.rng.choice(games)
        player = self.rng.choice([p.first, p.second])
        self.client.post(
            self._url("forfeit_game"), {"round": rp.round, "player": player.key}
        )

    def op_unpublish(self):
        rounds = self._open_rounds()
        if rounds:
            rp = self.rng.choice(rounds)
            self.client.post(self._url("unpublish_round"), {"round": rp.round})
            # Unpublish keeps a bye-only board as printed, by design, even when
            # a redraw would now differ (plans/PLAN_PAIRING_INVARIANTS.md):
            # C1 leaves a kept board alone while it stands.
            kept = self._draft_boards().get(rp.round)
            if kept:
                self.kept_boards[rp.round] = kept

    def op_reset_round(self):
        rounds = list(
            self.division.round_pairings_set.exclude(status=RoundPairings.DRAFT)
        )
        if rounds:
            rp = self.rng.choice(rounds)
            self.client.post(
                self._url("unpublish_round"), {"round": rp.round, "reset": "1"}
            )

    def op_redraw(self):
        self.client.post(self._url("redraw_drafts"))

    def op_fixed_pairing(self):
        """Pin a game (or, in an odd field, the bye) in an unpublished round."""
        from tournaments.fixed_pairings import FIXED_BYE_CHOICE

        configured = self.division.configured_round_numbers(default=[])
        printed = set(
            self.division.round_pairings_set.exclude(
                status=RoundPairings.DRAFT
            ).values_list("round", flat=True)
        )
        rounds = [r for r in configured if r not in printed]
        active = self._active()
        if not rounds or len(active) < 2:
            return
        a, b = self.rng.sample(active, 2)
        second = (
            FIXED_BYE_CHOICE if len(active) % 2 and self.rng.random() < 0.3 else b.pk
        )
        self.client.post(
            self._url("add_fixed_pairing"),
            {"round": self.rng.choice(rounds), "entrant1": a.pk, "entrant2": second},
        )

    def op_drop_entrant(self):
        entrants = list(
            self.division.entrants.select_related("player").order_by("number")
        )
        if len(entrants) < 3:
            return
        target = self.rng.choice(entrants)
        # Can't drop someone who already has results (guarded); skip if so.
        if target.wins.exists() or target.losses.exists():
            return
        rows = [
            {"number": e.number, "player": e.player_id, "dropped": e == target}
            for e in entrants
        ]
        self._post_json("division_entrants_edit", {"rows": rows})

    def op_create_playoff(self):
        """Attach a postscript playoff once the main schedule has been played.

        Deliberately small (a top-two championship): the point is to get playoff
        rounds into the log so the replay meta-invariant covers bracket state,
        pairings and placements, not to explore bracket shapes — the derivation
        itself is covered exhaustively by the unit tests.
        """
        from tournaments.playoff import CHAMPIONSHIP, playoff_for, qualification_seeds

        if playoff_for(self.division) is not None:
            return
        configured = self.division.configured_round_numbers(default=[])
        if not configured:
            return
        last = max(configured)
        # A postscript playoff starts where the main tournament ends, so every
        # configured round has to be finished first.
        finished = set(
            self.division.round_pairings_set.filter(
                status=RoundPairings.FINISHED
            ).values_list("round", flat=True)
        )
        if not set(configured) <= finished:
            return
        seeds = qualification_seeds(self.division, last, 2)
        if len(seeds) < 2:
            return
        self.client.post(
            self._url("division_playoff_setup"),
            {
                "action": "confirm",
                "qualification_round": last,
                "qualifier_count": 2,
                "timing": "postscript",
                f"games_{CHAMPIONSHIP}": self.rng.choice([1, 3]),
                # Keys, not names — the setup form's options are keyed on the
                # player number, and posting names silently produces a bracket
                # whose participants match no entrant.
                "seed": [s["key"] for s in seeds],
            },
        )

    OPS = [
        (op_set_entrants, 3),
        (op_save_settings, 3),
        (op_absence_settings, 1),
        (op_pair_rounds, 2),
        (op_publish, 4),
        (op_simulate_round, 2),
        (op_enter_result, 4),
        (op_drop_entrant, 1),
        (op_withdraw, 2),
        (op_rejoin, 1),
        (op_forfeit_game, 1),
        (op_unpublish, 1),
        (op_reset_round, 1),
        (op_redraw, 1),
        (op_fixed_pairing, 1),
        (op_edit_registration, 2),
        (op_create_playoff, 2),
    ]

    # Operations allowed to remove a played game (A3).
    DISCARDS_RESULTS = {"op_reset_round"}

    def step(self):
        ops = [op for op, w in self.OPS for _ in range(w)]
        op = self.rng.choice(ops)
        self.trail.append(op.__name__)
        op(self)
        self.division.refresh_from_db()

    # -- invariants -------------------------------------------------------

    def check_invariants(self):
        """Each names its rule in plans/PLAN_PAIRING_INVARIANTS.md."""
        self._inv_no_double_pairing()
        self._inv_round_status_consistent()
        self._inv_seeded_by_rating()
        self._inv_drafts_cover_the_field()
        self._inv_withdrawn_rows()
        self._inv_played_games_stand()
        self._inv_pairable_means_paired()
        self._inv_drafts_are_current()
        self._inv_no_repeat_in_block()

    def fail(self, message):
        raise InvariantError(
            f"seed {self.seed}, step {len(self.trail)} ({self.trail[-1] if self.trail else '-'}): "
            f"{message}\n  trail: {' '.join(t.removeprefix('op_') for t in self.trail)}"
        )

    # -- A. field coverage ------------------------------------------------

    def _rows(self, rp):
        return list(rp.pairings.select_related("first__player", "second__player"))

    def _inv_drafts_cover_the_field(self):
        """A1: every active entrant has exactly one row in each draft round.

        Drafts only: a published round was printed for the field as it was, and
        a late entrant is rightly absent from it. A division with a playoff is
        skipped, since its bracket reserves players out of ordinary rounds.
        """
        from tournaments.playoff import playoff_for

        if playoff_for(self.division) is not None:
            return
        active = {e.pk for e in self._active()}
        for rp in self.division.round_pairings_set.filter(status=RoundPairings.DRAFT):
            rows = list(self._rows(rp))
            # An empty draft is a round not paired (a reset or a schedule the
            # field cannot take): B1's question, not this one.
            if not rows:
                continue
            seen = Counter()
            for p in rows:
                for e in (p.first, p.second):
                    if not e.player.is_bye:
                        seen[e.pk] += 1
            missing = active - set(seen)
            if missing:
                names = sorted(
                    self.division.entrants.filter(pk__in=missing).values_list(
                        "player__name", flat=True
                    )
                )
                self.fail(f"draft round {rp.round} leaves out {names}")

    def _inv_withdrawn_rows(self):
        """A2: in a draft round a withdrawn entrant has no row (OMIT) or one
        forfeit row (FORFEIT); in any round not yet finished, never a winning
        bye or a game against a real opponent still to be played."""
        try:
            policy = self.division.settings.withdrawal
        except DivisionSettings.DoesNotExist:
            policy = DivisionSettings.OMIT
        dropped = {e.pk: e for e in self.division.entrants.filter(dropped=True)}
        if not dropped:
            return
        for rp in self.division.round_pairings_set.exclude(
            status=RoundPairings.FINISHED
        ):
            rows = Counter()
            for p in self._rows(rp):
                for e, other in ((p.first, p.second), (p.second, p.first)):
                    if e.pk not in dropped:
                        continue
                    rows[e.pk] += 1
                    if other.player.is_bye and not p.forfeit:
                        self.fail(
                            f"withdrawn {e.player.name} holds a winning bye in "
                            f"round {rp.round}"
                        )
                    if not other.player.is_bye and not hasattr(p, "result"):
                        self.fail(
                            f"withdrawn {e.player.name} is still to play "
                            f"{other.player.name} in round {rp.round}"
                        )
            # An empty draft is a round not paired: B1's question.
            if rp.status != RoundPairings.DRAFT or not rows:
                continue
            for pk, e in dropped.items():
                want = 1 if policy == DivisionSettings.FORFEIT else 0
                if rows[pk] != want:
                    self.fail(
                        f"withdrawn {e.player.name} has {rows[pk]} rows in draft "
                        f"round {rp.round} under {policy} (want {want})"
                    )

    def _inv_played_games_stand(self):
        """A3: a played game is never removed or changed, except by a reset."""
        now = {
            (s.round, s.winner_id, s.loser_id, s.winner_score, s.loser_score)
            for s in ResultSlip.objects.filter(division=self.division).played()
        }
        if self.trail and self.trail[-1] not in self.DISCARDS_RESULTS:
            lost = self.played - now
            if lost:
                self.fail(f"played games disappeared: {sorted(lost)}")
        self.played = now

    # -- B/C. progress and current drafts ---------------------------------

    def _draft_boards(self):
        # Games and who starts, not tables: a block drawn up front orders its
        # tables by the standings when drawn, which results then move. Noted in
        # plans/PLAN_PAIRING_INVARIANTS.md as cosmetic, not checked.
        return {
            rp.round: sorted(
                (p.first.key, p.second.key, p.forfeit) for p in self._rows(rp)
            )
            for rp in self.division.round_pairings_set.filter(
                status=RoundPairings.DRAFT
            )
        }

    def _in_savepoint(self, fn):
        """Run ``fn`` and throw its writes away: the checks below re-pair, and
        must not change the state the next operation sees."""

        class _Rollback(Exception):
            pass

        out = {}
        try:
            with transaction.atomic():
                out["value"] = fn()
                raise _Rollback
        except _Rollback:
            pass
        return out.get("value")

    def _inv_pairable_means_paired(self):
        """B1: after regeneration, no round the page calls pairable is left
        without boards — the engine pairs it or raises a PairingError."""
        from tournaments.generate_pairings import regenerate_pairings
        from tournaments.pairing.base import PairingError
        from tournaments.pairings_view import PairingsPresenter

        if len(self._active()) < 2:
            return

        def check():
            try:
                regenerate_pairings(self.division)
            except PairingError:
                return []
            presenter = PairingsPresenter(self.division)
            # A playoff round has a game only once it is certainly needed (a
            # decider waits on the games before it): empty is not stuck.
            playoff = set(presenter.playoff_round_labels)
            return [r for r in presenter.rounds_needing_generation if r not in playoff]

        stuck = self._in_savepoint(check)
        if stuck:
            self.fail(f"rounds {stuck} are pairable but nothing paired them")

    def _inv_drafts_are_current(self):
        """C1: the drafts on the page are what the current inputs pair.
        Redrawing them changes nothing, and cannot fail while they stand."""
        from tournaments.generate_pairings import (
            pair_unpaired_rounds,
            regenerate_pairings,
        )
        from tournaments.pairing.base import PairingError

        # What the page shows: Pair Rounds draws any pairable round with no
        # board when it renders, which re-pairs every draft. A board sitting
        # stale in the database behind that is never seen, so judge the drafts
        # after the render, against a full redraw.
        def redraw():
            try:
                pair_unpaired_rounds(self.division)
            except PairingError:
                return None  # the render shows a pairing error
            shown = {r: rows for r, rows in self._draft_boards().items() if rows}
            try:
                regenerate_pairings(self.division)
            except PairingError as e:
                return shown, str(e)
            return shown, self._draft_boards()

        out = self._in_savepoint(redraw)
        if out is None:
            return
        # Empty drafts are rounds not paired: B1's question.
        before, after = out
        if not before:
            return
        if isinstance(after, str):
            # The page shows the error. One failing round aborts regeneration
            # of all of them (see the plan), so the drafts that stand may be
            # for other rounds and still right: nothing to compare.
            return

        def games(board):
            return sorted((*sorted(g[:2]), g[2]) for g in board or [])

        # Who starts is compared only for a draft with no draft before it, in
        # either state: a block drawn ahead is re-oriented, rightly, as the
        # rounds in front of it are drawn and their starts join the ledger.
        def oriented(r):
            return min(before) == r and min(after, default=r) >= r

        changed = [
            r
            for r in before
            if self.kept_boards.get(r) != before[r]
            and (
                after.get(r) != before[r]
                if oriented(r)
                else games(after.get(r)) != games(before[r])
            )
        ]
        if changed:
            self.fail(f"drafts for rounds {changed} are stale; a redraw changes them")

    # -- E. history is counted --------------------------------------------

    def _inv_no_repeat_in_block(self):
        """E2: nobody meets twice inside one round-robin, quads, sixes or
        Charlottesville block (rounds sharing a strategy and start round), unless
        a fixed pairing in the block asked for it."""
        from tournaments.pairing.base import PairingData

        once = {
            "RoundRobin",
            "Charlottesville",
            "Quads_Clustered",
            "Quads_Distributed",
            "Quads_Equalized",
            "Sixes",
        }
        pd = PairingData.for_division(self.division)
        blocks = {}
        for rp in pd.round_pairings:
            if str(rp.pairing) in once:
                blocks.setdefault((str(rp.pairing), rp.start_round), []).append(
                    rp.round
                )
        fixed_rounds = set(
            self.division.fixed_pairings.values_list("round_number", flat=True)
        )
        n_active = len(self._active())
        printed_under = {
            r: (w, f)
            for r, w, f in self.division.round_pairings_set.exclude(
                status=RoundPairings.DRAFT
            ).values_list("round", "paired_with", "paired_from")
        }
        for (name, start), rounds in blocks.items():
            # More rounds than opponents: a repeat is forced, not a bug.
            # Charlottesville meets only across its two groups: half the field
            # (rounded up, with the phantom bye) is all the opponents there are.
            room = (n_active + 1) // 2 if name == "Charlottesville" else n_active - 1
            if fixed_rounds & set(rounds) or len(rounds) > room:
                continue
            # A round printed under another strategy before the schedule
            # changed: the block is not one block. Open question, see
            # plans/PLAN_PAIRING_INVARIANTS.md.
            if any(
                r in printed_under
                and printed_under[r][0]
                and printed_under[r] != (name, start)
                for r in rounds
            ):
                continue
            # Someone who joined (or rejoined) after the block's first board
            # was printed: the block was cut without them, and where they fit
            # is an open question (plans/PLAN_PAIRING_INVARIANTS.md).
            from tournaments.generate_pairings import _started_field

            printed = [r for r in rounds if r in printed_under]
            started = _started_field(self.division, {min(printed)}) if printed else None
            if printed and (
                started is None or not {e.key for e in self._active()} <= started
            ):
                continue
            met = Counter()
            for p in self.division.pairings.filter(round__in=rounds).select_related(
                "first__player", "second__player"
            ):
                if p.first.player.is_bye or p.second.player.is_bye:
                    continue
                met[frozenset({p.first.key, p.second.key})] += 1
            twice = [sorted(k) for k, n in met.items() if n > 1]
            if twice:
                self.fail(f"{name} block {sorted(rounds)} repeats {twice}")

    def _inv_no_double_pairing(self):
        """A1 (the "twice" half): no real entrant on two rows of one round. The
        bye entrant is the opponent on every bye and forfeit row, so it may."""
        for rp in self.division.round_pairings_set.all():
            seen = set()
            for p in self._rows(rp):
                for e in (p.first, p.second):
                    if e.player.is_bye:
                        continue
                    if e.pk in seen:
                        self.fail(
                            f"{e.player.name} ({e.key}) paired twice in round "
                            f"{rp.round}"
                        )
                    seen.add(e.pk)

    def _inv_seeded_by_rating(self):
        """A draft division is numbered by rating, whatever just happened to it.

        Entrant numbers are a seeding the server derives, but the deriving is a
        call every write path has to remember to make — the registration page's
        four handlers, the grid, the CSV import, the ratings refresh. Nothing
        makes that mechanical, so this is the guard: whichever of them the
        fuzzer just exercised, the field comes out seeded.

        Only while the division is in draft. After that the seeding is frozen
        and a late entrant is *supposed* to sit out of rating order.
        """
        if self.division.under_way():
            return
        expected = Entrant.seeding_for(self.division)
        actual = [
            [e.player.player_number, e.number]
            for e in self.division.entrants.select_related("player").order_by("number")
        ]
        if actual != expected:
            self.fail(f"division not seeded by rating: {actual} != {expected}")

    def _inv_round_status_consistent(self):
        for rp in self.division.round_pairings_set.all():
            total = rp.pairings.count()
            with_results = rp.pairings.filter(result__isnull=False).count()
            if rp.status == RoundPairings.FINISHED and total and with_results != total:
                self.fail(
                    f"round {rp.round} FINISHED but {with_results}/{total} results"
                )

    def check_replay_meta_invariant(self):
        events = events_from_tournament(self.tournament)
        digests_before = {
            d.name: division_digest(d) for d in self.tournament.divisions.all()
        }
        ctx = replay(events, verify=True)
        # The log was written by this same build, so a recorded publish that
        # this engine would pair differently is nondeterminism, not a fix.
        # Games and starts only: tables follow the standings when the round was
        # drawn, which results since have moved (cosmetic, see C1).
        drift = [
            d
            for d in ctx.drift
            if sorted(g for g, *_ in d["recorded"])
            != sorted(g for g, *_ in d["regenerated"])
        ]
        if drift:
            first = drift[0]
            self.fail(
                f"engine drift on replay: {first['division']} round {first['round']}"
            )
        for name, digest in digests_before.items():
            replayed = ctx.tournament.divisions.filter(name=name).first()
            if replayed is None or division_digest(replayed) != digest:
                raise InvariantError(f"replay digest mismatch for division {name}")

    def run(self, steps=25, check_replay_every=None):
        self.setup()
        for i in range(steps):
            self.step()
            self.check_invariants()
            if check_replay_every and (i + 1) % check_replay_every == 0:
                self.check_replay_meta_invariant()
        # Always verify a full replay at the end.
        self.check_replay_meta_invariant()
        return self.tournament
