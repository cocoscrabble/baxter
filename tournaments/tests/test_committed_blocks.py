"""A withdrawal from a block that lays out several rounds at once.

A round robin is a rotation over a fixed field and a quad block is a grouping
into fours: both are decided when the block begins and belong to the players who
began it. Losing one of them does not re-cut the template — the engine is handed
the field that started the block and Baxter dissolves the withdrawn player's
remaining fixtures on the way back (plans/PLAN_FORFEITS.md §7).
"""

from datetime import date

from django.test import TestCase

from tournaments.forfeits import withdraw_entrant
from tournaments.generate_pairings import publish_rounds, regenerate_pairings
from tournaments.models import (
    Division,
    DivisionSettings,
    Entrant,
    Player,
    ResultSlip,
    RoundPairings,
    Tournament,
)
from tournaments.pairing.round_pairing import blocks_to_round_pairings
from users.models import User


class CommittedBlockBase(TestCase):
    def build(self, blocks, policy, tag, n=6):
        user = User.objects.create_user(username=f"u{tag}", password="p")
        tournament = Tournament.objects.create(
            name="T", location="x", start_date=date.today(), owner=user
        )
        tournament.editors.add(user)
        division = Division.objects.create(tournament=tournament, name="D")
        for i in range(1, n + 1):
            Entrant.objects.create(
                division=division,
                number=i,
                rating=1600 - i,
                player=Player.objects.create(
                    name=f"P{i}", player_number=f"{tag}{i:02d}", rating=1600 - i
                ),
            )
        DivisionSettings.objects.create(
            division=division,
            pairing_blocks=blocks,
            withdrawal=policy,
            round_pairings=[rp.to_dict() for rp in blocks_to_round_pairings(blocks)],
        )
        return division, user

    def play(self, division, round_num):
        regenerate_pairings(division)
        publish_rounds(division, [round_num])
        for p in division.pairings.filter(round=round_num, result__isnull=True):
            ResultSlip.objects.create(
                division=division,
                round=round_num,
                pairing=p,
                winner=p.first,
                winner_score=420,
                loser=p.second,
                loser_score=380,
                winner_started=True,
            )
        division.round_pairings_set.get(round=round_num).update_status()

    def withdraw(self, division, user, name):
        withdraw_entrant(
            division.tournament,
            user,
            {
                "division": division.name,
                "player": division.entrants.get(player__name=name).key,
            },
        )

    def rows(self, division, round_num):
        return sorted(
            (p.first.player.name, p.second.player.name, p.forfeit)
            for p in division.pairings.filter(round=round_num)
        )

    def real_meetings(self, division):
        met = {}
        for p in division.pairings.all():
            if p.first.player.is_bye or p.second.player.is_bye:
                continue
            key = frozenset({p.first.player.name, p.second.player.name})
            met[key] = met.get(key, 0) + 1
        return met


class RoundRobinWithdrawalTests(CommittedBlockBase):
    def test_the_survivors_still_meet_each_other_exactly_once(self):
        # The property that makes it a round robin at all, and the one the old
        # behaviour could not keep: re-cutting the template for five players
        # would have rewritten everyone's remaining fixtures.
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "a",
        )
        for r in (1, 2):
            self.play(division, r)
        self.withdraw(division, user, "P1")
        for r in (3, 4, 5):
            self.play(division, r)

        met = self.real_meetings(division)
        survivors = [f"P{i}" for i in range(2, 7)]
        for i, a in enumerate(survivors):
            for b in survivors[i + 1 :]:
                self.assertEqual(met.get(frozenset({a, b})), 1, f"{a} vs {b}")

    def test_the_withdrawn_players_fixtures_become_forfeits(self):
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "b",
        )
        for r in (1, 2):
            self.play(division, r)
        self.withdraw(division, user, "P1")
        for r in (3, 4, 5):
            self.play(division, r)

        for r in (3, 4, 5):
            forfeit = division.pairings.get(round=r, forfeit=True)
            self.assertEqual(forfeit.first.player.name, "P1")
            self.assertTrue(forfeit.second.player.is_bye)
            self.assertEqual(forfeit.result.loser_id, forfeit.first_id)
            # ...and the player who would have faced them takes a bye instead.
            byes = division.pairings.filter(
                round=r, forfeit=False, second__player__is_bye=True
            )
            self.assertEqual(byes.count(), 1)

    def test_an_odd_field_still_gives_everyone_exactly_one_row_a_round(self):
        """An odd field byes somebody every round, so a round can legitimately
        carry *two* byes once a withdrawal lands: the rotation's own, and the one
        the absence creates. What must not happen either way is a player
        appearing twice, or not at all — including the round where the rotation
        hands the bye to the withdrawn player, which is theirs to forfeit rather
        than a bye anybody else gains."""
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "c",
            n=5,
        )
        self.play(division, 1)
        self.withdraw(division, user, "P3")
        for r in (2, 3, 4, 5):
            self.play(division, r)

        everyone = {e.player.name for e in division.entrants.all()}
        for r in (2, 3, 4, 5):
            appearances = []
            for p in division.pairings.filter(round=r):
                appearances += [
                    e.player.name for e in (p.first, p.second) if not e.player.is_bye
                ]
            self.assertEqual(sorted(appearances), sorted(everyone), f"round {r}")
            self.assertEqual(
                division.pairings.filter(round=r, forfeit=True).count(),
                1,
                f"round {r}",
            )

    def test_a_block_that_has_not_started_is_solved_for_who_is_left(self):
        # Nothing is committed yet, so the better tournament is a complete round
        # robin over the remaining field rather than one with a phantom in it.
        division, user = self.build(
            [
                {"pairing": "KotH", "rounds": 2, "pair_from": 1},
                {"pairing": "RoundRobin", "rounds": 5, "pair_from": 1},
            ],
            DivisionSettings.FORFEIT,
            "d",
        )
        for r in (1, 2):
            self.play(division, r)
        self.withdraw(division, user, "P1")
        for r in (3, 4, 5, 6, 7):
            self.play(division, r)
        met = self.real_meetings(division)
        survivors = [f"P{i}" for i in range(2, 7)]
        for i, a in enumerate(survivors):
            for b in survivors[i + 1 :]:
                self.assertGreaterEqual(met.get(frozenset({a, b}), 0), 1)

    def test_a_player_who_left_before_the_block_began_is_not_part_of_it(self):
        # P1 withdraws before round 1 is printed: the block starts with five.
        # Publishing round 1 commits that five, not the six on the roster, so
        # the remaining drafts stand (an even field: four games, one bye) rather
        # than being re-cut around P1 with byes for P1's would-be opponents.
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "e",
        )
        self.withdraw(division, user, "P1")
        regenerate_pairings(division)
        before = {r: self.rows(division, r) for r in range(2, 6)}
        publish_rounds(division, [1])
        regenerate_pairings(division)
        after = {r: self.rows(division, r) for r in range(2, 6)}
        self.assertEqual(after, before)
        for r in range(2, 6):
            games = [row for row in after[r] if not row[2]]  # absence rows aside
            self.assertNotIn("P1", [n for row in games for n in row[:2]])
            self.assertEqual(sum(1 for row in games if "Bye" in row[:2]), 1)

    def test_omit_leaves_the_absentee_out_and_still_finishes(self):
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.OMIT,
            "e",
        )
        for r in (1, 2):
            self.play(division, r)
        self.withdraw(division, user, "P1")
        for r in (3, 4, 5):
            self.play(division, r)
        for r in (3, 4, 5):
            self.assertFalse(division.pairings.filter(round=r, forfeit=True).exists())
            self.assertEqual(
                division.round_pairings_set.get(round=r).status,
                RoundPairings.FINISHED,
                f"round {r}",
            )


class QuadBlockWithdrawalTests(CommittedBlockBase):
    def test_a_withdrawal_from_a_printed_unplayed_round_keeps_the_block(self):
        # Round 1 is printed, not played, when P1 withdraws: their game is
        # dissolved, so no printed row shows they were there. They still
        # started the block, and the rest of it stays theirs: no re-cut, so
        # nobody meets twice.
        division, user = self.build(
            [{"pairing": "Quads_Clustered", "rounds": 3, "pair_from": 1}],
            DivisionSettings.OMIT,
            "w",
            n=8,
        )
        regenerate_pairings(division)
        publish_rounds(division, [1])
        self.withdraw(division, user, "P1")
        for r in range(1, 4):
            self.play(division, r)
        self.assertTrue(all(n == 1 for n in self.real_meetings(division).values()))

    def test_the_quads_keep_their_grouping(self):
        division, user = self.build(
            [{"pairing": "Quads_Clustered", "rounds": 3, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "q",
            n=8,
        )
        self.play(division, 1)
        self.withdraw(division, user, "P1")
        for r in (2, 3):
            self.play(division, r)

        # The lower quad never met the withdrawal at all: its three rounds are
        # the same games they would have been.
        lower = {"P5", "P6", "P7", "P8"}
        met = self.real_meetings(division)
        for a in sorted(lower):
            for b in sorted(lower):
                if a < b:
                    self.assertEqual(met.get(frozenset({a, b})), 1, f"{a} vs {b}")
        # And the upper quad's survivors never leave it.
        upper = {"P2", "P3", "P4"}
        for p in division.pairings.all():
            names = {p.first.player.name, p.second.player.name}
            if names & upper and not (names & {"Bye"}):
                self.assertFalse(names & lower, f"quads crossed: {names}")

    def test_a_later_block_pairs_from_a_round_the_absentee_missed(self):
        # The quads are committed to the field that started them, so the
        # withdrawn player is put back for the block. That must not make a
        # round they sat out under OMIT look unfinished: round 4 pairs from
        # round 2 while round 3 is still being played.
        division, user = self.build(
            [
                {"pairing": "Quads_Clustered", "rounds": 3, "pair_from": 1},
                {"pairing": "KotH", "rounds": 1, "pair_from": 2},
            ],
            DivisionSettings.OMIT,
            "w",
            n=8,
        )
        regenerate_pairings(division)
        publish_rounds(division, [1, 2, 3])
        self.withdraw(division, user, "P1")
        for r in (1, 2):
            for p in division.pairings.filter(round=r, result__isnull=True):
                if p.first.player.is_bye or p.second.player.is_bye:
                    continue
                ResultSlip.objects.create(
                    division=division,
                    round=r,
                    pairing=p,
                    winner=p.first,
                    winner_score=420,
                    loser=p.second,
                    loser_score=380,
                    winner_started=True,
                )
            division.round_pairings_set.get(round=r).update_status()

        regenerate_pairings(division)
        round4 = division.pairings.filter(round=4)
        self.assertEqual(round4.count(), 4)  # seven survivors: three games, a bye
        self.assertFalse(
            round4.filter(first__player__name="P1").exists()
            or round4.filter(second__player__name="P1").exists()
        )


class LaterBlockAfterADissolutionTests(CommittedBlockBase):
    def test_the_next_blocks_drafts_survive_publishing_the_dissolved_round(self):
        # Round 5 is the round robin's last, a draft with P1's game dissolved
        # (P1's opponent gets a bye). The quads block after it pairs off round 4
        # ("pair from 2"), so it is drawn in the same run. It used to be drawn
        # from the undissolved board — a game that will not happen, a bye not
        # counted — and changed once round 5 was published.
        division, user = self.build(
            [
                {"pairing": "RoundRobin", "rounds": 5, "pair_from": 1},
                {"pairing": "Quads_Equalized", "rounds": 3, "pair_from": 2},
            ],
            DivisionSettings.FORFEIT,
            "l",
        )
        for r in (1, 2, 3):
            self.play(division, r)
        self.withdraw(division, user, "P1")
        self.play(division, 4)
        regenerate_pairings(division)
        before = {r: self.rows(division, r) for r in (6, 7, 8)}
        self.assertTrue(all(before.values()), before)
        publish_rounds(division, [5])
        regenerate_pairings(division)
        after = {r: self.rows(division, r) for r in (6, 7, 8)}
        self.assertEqual(after, before)


class TwoWithdrawalsTests(CommittedBlockBase):
    def test_two_absentees_who_were_due_to_meet_both_forfeit(self):
        # The template pairs the two withdrawn players with each other in some
        # remaining round. Neither is there, so neither may gain a bye from it.
        division, user = self.build(
            [{"pairing": "RoundRobin", "rounds": 5, "pair_from": 1}],
            DivisionSettings.FORFEIT,
            "t",
        )
        self.play(division, 1)
        met_in_round_1 = {
            frozenset({p.first.player.name, p.second.player.name})
            for p in division.pairings.filter(round=1)
        }
        names = [f"P{i}" for i in range(1, 7)]
        a, b = next(
            (x, y)
            for i, x in enumerate(names)
            for y in names[i + 1 :]
            if frozenset({x, y}) not in met_in_round_1
        )
        self.withdraw(division, user, a)
        self.withdraw(division, user, b)
        for r in (2, 3, 4, 5):
            self.play(division, r)

        for r in (2, 3, 4, 5):
            for name in (a, b):
                rows = division.pairings.filter(round=r, first__player__name=name)
                self.assertEqual(
                    [p.forfeit for p in rows], [True], f"{name}, round {r}"
                )
                self.assertFalse(
                    division.pairings.filter(
                        round=r, second__player__name=name
                    ).exists()
                )
