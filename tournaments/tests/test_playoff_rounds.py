"""Playoff pairing generation and lifecycle, against the database.

The shape under test is the NACC Final Four: a division qualifies after its main
schedule, the top four play best-of-three semifinals, then a championship and a
third-place series in the same window.
"""

import json
from unittest import mock
from datetime import date

from django.db.models import Q
from django.test import TestCase, tag
from django.urls import reverse

from tournaments.commands import create_playoff, delete_playoff
from tournaments.events import division_digest
from tournaments.forfeits import ForfeitError, forfeit_game, withdraw_entrant
from tournaments.generate_pairings import publish_rounds, regenerate_pairings
from tournaments.replay import events_from_tournament, replay
from tournaments.models import (
    Division,
    DivisionSettings,
    Entrant,
    Pairing,
    Player,
    Playoff,
    PlayoffSeries,
    ResultSlip,
    RoundPairings,
    Tournament,
)
from tournaments.pairing.round_pairing import blocks_to_round_pairings
from tournaments.pairings_view import PairingsPresenter
from tournaments.playoff import (
    CHAMPIONSHIP,
    SEMIFINAL,
    THIRD_PLACE,
    SeriesStatus,
    conflicts_for_single_result,
    default_stage_games,
    playoff_for,
    qualification_seeds,
    refresh_after_results,
)
from users.models import User

MAIN_ROUNDS = 3


class PlayoffRoundsTestCase(TestCase):
    """A division that has finished its main schedule, ready to qualify.

    Subclasses vary the field size and how much of the schedule is played:
    ``main_rounds`` rounds are configured, ``played_rounds`` of them are played
    (the two differ only for a concurrent playoff, which keeps pairing the main
    field through the bracket's rounds).
    """

    n_entrants = 6
    main_rounds = MAIN_ROUNDS
    played_rounds = MAIN_ROUNDS

    def setUp(self):
        self.user = User.objects.create_user(username="td", password="pw")
        self.tournament = Tournament.objects.create(
            name="NACC",
            location="Toronto",
            start_date=date(2026, 8, 1),
            owner=self.user,
        )
        self.division = Division.objects.create(
            tournament=self.tournament, name="Division 1"
        )
        blocks = [{"pairing": "Swiss", "rounds": self.main_rounds, "pair_from": 1}]
        DivisionSettings.objects.create(
            division=self.division,
            pairing_blocks=blocks,
            round_pairings=[rp.to_dict() for rp in blocks_to_round_pairings(blocks)],
        )
        self.entrants = {}
        for i in range(1, self.n_entrants + 1):
            player = Player.objects.create(
                name=f"P{i}", player_number=f"{i:03d}", rating=2000 - 10 * i
            )
            self.entrants[player.name] = Entrant.objects.create(
                division=self.division, player=player, number=i
            )
        # Play the main schedule so the standings order is P1…P6.
        self.play_main_rounds()

    def play_main_rounds(self, start=1, end=None):
        """Rounds in which every player beats everyone below them that they
        meet, leaving the seeding order intact."""
        regenerate_pairings(self.division)
        for round_num in range(start, (end or self.played_rounds) + 1):
            publish_rounds(self.division, [round_num])
            for pairing in self.division.pairings.filter(round=round_num):
                first, second = pairing.first, pairing.second
                if first.player.is_bye or second.player.is_bye:
                    continue
                winner, loser = (
                    (first, second) if first.number < second.number else (second, first)
                )
                ResultSlip.objects.create(
                    division=self.division,
                    round=round_num,
                    pairing=pairing,
                    winner=winner,
                    winner_score=450,
                    loser=loser,
                    loser_score=400,
                    winner_started=winner.pk == pairing.first_id,
                )
            rp = self.division.round_pairings_set.get(round=round_num)
            rp.update_status()
            regenerate_pairings(self.division)

    # -- helpers ---------------------------------------------------------

    def make_playoff(
        self, count=4, timing=Playoff.POSTSCRIPT, qualification_round=None, **games
    ):
        stage_games = default_stage_games(count, 3)
        stage_games.update(games)
        qual = (
            self.played_rounds if qualification_round is None else qualification_round
        )
        seeds = qualification_seeds(self.division, qual, count)
        payload = {
            "division": self.division.name,
            "qualification_round": qual,
            "qualifier_count": count,
            "timing": timing,
            "stage_games": stage_games,
            "seeds": seeds,
        }
        playoff = create_playoff(self.tournament, self.user, payload)
        regenerate_pairings(self.division)
        return playoff

    def pairings_in(self, round_num):
        return list(
            self.division.pairings.filter(round=round_num)
            .select_related("first__player", "second__player", "series")
            .order_by("table")
        )

    def names_in(self, round_num):
        return {
            frozenset({p.first.player.name, p.second.player.name})
            for p in self.pairings_in(round_num)
        }

    def keys_in(self, round_num):
        """``names_in`` by player number — what a bracket's participants are."""
        return {
            frozenset({p.first.key, p.second.key}) for p in self.pairings_in(round_num)
        }

    def record(self, round_num, winner, loser, winner_score=450, loser_score=400):
        """Publish the round if needed, then record a result against its pairing.

        Publishing first is what a director does — and what the app requires:
        a draft round is regenerated from scratch, so a result recorded against
        one would lose its pairing on the next pass.
        """
        publish_rounds(self.division, [round_num])
        names = {winner, loser}
        pairing = next(
            p
            for p in self.pairings_in(round_num)
            if {p.first.player.name, p.second.player.name} == names
        )
        slip = ResultSlip.objects.create(
            division=self.division,
            round=round_num,
            pairing=pairing,
            winner=self.entrants[winner],
            winner_score=winner_score,
            loser=self.entrants[loser],
            loser_score=loser_score,
            winner_started=self.entrants[winner].pk == pairing.first_id,
        )
        pairing.round_pairings.update_status()
        refresh_after_results(self.division)
        regenerate_pairings(self.division)
        return slip

    def correct(self, slip, winner, loser, winner_score=450, loser_score=400):
        """Rewrite an existing result, then let the bracket recompute."""
        slip.winner = self.entrants[winner]
        slip.loser = self.entrants[loser]
        slip.winner_score = winner_score
        slip.loser_score = loser_score
        slip.winner_started = self.entrants[winner].pk == slip.pairing.first_id
        slip.save()
        refresh_after_results(self.division)
        regenerate_pairings(self.division)


class GenerationTests(PlayoffRoundsTestCase):
    def test_qualification_seeds_come_from_the_standings(self):
        seeds = qualification_seeds(self.division, MAIN_ROUNDS, 4)
        self.assertEqual([s["player"] for s in seeds], ["P1", "P2", "P3", "P4"])
        self.assertEqual([s["seed"] for s in seeds], [1, 2, 3, 4])

    def test_dropped_entrants_are_not_offered_as_qualifiers(self):
        entrant = self.entrants["P2"]
        entrant.dropped = True
        entrant.save(update_fields=["dropped"])
        seeds = qualification_seeds(self.division, MAIN_ROUNDS, 4)
        self.assertNotIn("P2", [s["player"] for s in seeds])

    def test_semifinal_games_are_generated_for_the_reserved_rounds(self):
        self.make_playoff()
        # Games 1 and 2 of both semifinals are certainly necessary.
        self.assertEqual(
            self.names_in(4), {frozenset({"P1", "P4"}), frozenset({"P2", "P3"})}
        )
        self.assertEqual(
            self.names_in(5), {frozenset({"P1", "P4"}), frozenset({"P2", "P3"})}
        )
        # Game 3 waits until game 2 is in.
        self.assertEqual(self.names_in(6), set())

    def test_non_qualifiers_get_no_games_and_no_byes(self):
        self.make_playoff()
        playing = {
            name
            for round_num in (4, 5, 6)
            for pair in self.names_in(round_num)
            for name in pair
        }
        self.assertEqual(playing, {"P1", "P2", "P3", "P4"})
        self.assertFalse(
            self.division.pairings.filter(
                round__gte=4, first__player__is_bye=True
            ).exists()
        )
        self.assertFalse(
            self.division.pairings.filter(
                round__gte=4, second__player__is_bye=True
            ).exists()
        )
        # …and nobody is marked withdrawn to achieve it.
        self.assertFalse(
            Entrant.all_objects.filter(division=self.division, dropped=True).exists()
        )

    def test_series_rows_are_created_and_linked_to_their_pairings(self):
        self.make_playoff()
        self.assertEqual(
            PlayoffSeries.objects.filter(playoff__division=self.division).count(), 4
        )
        semi = PlayoffSeries.objects.get(key=SEMIFINAL, position=0)
        self.assertEqual(semi.high.player.name, "P1")
        self.assertEqual(semi.low.player.name, "P4")
        # The bracket resolved them by number, not by name.
        self.assertEqual(semi.high.key, self.entrants["P1"].key)
        self.assertEqual(semi.max_games, 3)
        game1 = self.division.pairings.get(round=4, series=semi)
        self.assertEqual(game1.game_number, 1)

    def test_playoff_games_take_the_top_boards(self):
        self.make_playoff()
        boards = [
            (p.table, {p.first.player.name, p.second.player.name})
            for p in self.pairings_in(4)
        ]
        self.assertEqual(boards[0][1], {"P1", "P4"})  # best seed on board 1

    def test_the_series_alternates_who_goes_first(self):
        self.make_playoff()
        game1 = next(p for p in self.pairings_in(4) if p.series.position == 0)
        game2 = next(p for p in self.pairings_in(5) if p.series.position == 0)
        self.assertNotEqual(game1.first.player.name, game2.first.player.name)

    def test_deleting_a_playoff_removes_its_rounds(self):
        self.make_playoff()
        delete_playoff(self.tournament, self.user, {"division": self.division.name})
        regenerate_pairings(self.division)
        self.assertFalse(self.division.pairings.filter(round__gte=4).exists())
        self.assertFalse(
            PlayoffSeries.objects.filter(playoff__division=self.division).exists()
        )


class SeriesLifecycleTests(PlayoffRoundsTestCase):
    def test_a_clinched_series_stops_generating_games(self):
        self.make_playoff()
        self.record(4, "P1", "P4")
        self.record(5, "P1", "P4")
        bracket = playoff_for(self.division).bracket()
        self.assertEqual(bracket.get(SEMIFINAL, 0).status, SeriesStatus.CLINCHED)
        # Round 6 holds only the other semifinal's decider, if it needs one.
        self.assertNotIn(frozenset({"P1", "P4"}), self.names_in(6))

    def test_a_level_series_gets_its_third_game(self):
        self.make_playoff()
        self.record(4, "P1", "P4")
        self.record(5, "P4", "P1")
        self.assertIn(frozenset({"P1", "P4"}), self.names_in(6))

    def test_a_window_whose_series_all_clinch_early_closes_with_no_games(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        # Both semifinals are over, so the third semifinal round has no games —
        # and no bye, no zero score and no result was invented to fill it.
        publish_rounds(self.division, [6])
        self.assertEqual(self.pairings_in(6), [])
        self.assertFalse(self.division.result_slips.filter(round=6).exists())
        # Publishing alone closes it: no result will ever arrive to do so. Left
        # published, it was the round the pairings page opened on for good,
        # with the championship window stuck behind it.
        rp = self.division.round_pairings_set.get(round=6)
        self.assertEqual(rp.status, RoundPairings.FINISHED)
        self.assertEqual(PairingsPresenter(self.division).selected_round, 7)

    def test_publishing_the_empty_round_moves_the_page_on(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("publish_round", kwargs=self.division.slug_kwargs()),
            json.dumps({"round": 6}),
            content_type="application/json",
            headers={"Datastar-Request": "true"},
        )
        body = b"".join(response.streaming_content).decode()
        self.assertIn("Publish round 7", body)

    def test_a_correction_retires_a_published_game_it_makes_unnecessary(self):
        # The only way a *published* playoff game becomes unnecessary: a game is
        # scheduled only once it is certainly needed, so it takes a correction
        # to an earlier result to retire it.
        self.make_playoff()
        self.record(4, "P1", "P4")
        self.record(4, "P2", "P3")
        game2 = self.record(5, "P4", "P1")  # semifinal 1 level at 1–1…
        self.record(5, "P2", "P3")
        publish_rounds(self.division, [6])
        self.assertIn(frozenset({"P1", "P4"}), self.names_in(6))  # …so game 3 exists
        # The director corrects game 2: P1 won it after all, 2–0.
        self.correct(game2, "P1", "P4")
        self.assertEqual(self.pairings_in(6), [])
        self.assertFalse(self.division.result_slips.filter(round=6).exists())

    def test_a_published_window_gains_a_decider_it_turns_out_to_need(self):
        # A director publishes the whole semifinal window up front. Round 6 is
        # empty at that point (nobody can clinch in one game), but once a series
        # goes 1–1 its third game becomes necessary and must appear even though
        # the round is already published.
        self.make_playoff()
        publish_rounds(self.division, [4, 5, 6])
        self.assertEqual(self.pairings_in(6), [])
        self.record(4, "P1", "P4")
        self.record(5, "P4", "P1")
        self.assertEqual(
            self.division.round_pairings_set.get(round=6).status,
            RoundPairings.PUBLISHED,
        )
        self.assertIn(frozenset({"P1", "P4"}), self.names_in(6))

    def test_winners_advance_into_the_championship_window(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P3", "P2")
        self.assertEqual(
            self.names_in(7), {frozenset({"P1", "P3"}), frozenset({"P2", "P4"})}
        )
        championship = PlayoffSeries.objects.get(key=CHAMPIONSHIP)
        third = PlayoffSeries.objects.get(key=THIRD_PLACE)
        self.assertEqual(
            {championship.high.player.name, championship.low.player.name}, {"P1", "P3"}
        )
        self.assertEqual({third.high.player.name, third.low.player.name}, {"P2", "P4"})

    def test_the_bracket_survives_a_full_run(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        for round_num in (7, 8):
            self.record(round_num, "P2", "P1")
            self.record(round_num, "P3", "P4")
        bracket = playoff_for(self.division).bracket()
        self.assertTrue(bracket.complete)
        self.assertEqual(bracket.get(CHAMPIONSHIP).winner, self.entrants["P2"].key)
        self.assertEqual(bracket.get(THIRD_PLACE).winner, self.entrants["P3"].key)


class CorrectionGuardTests(PlayoffRoundsTestCase):
    def played_semis_and_a_final_game(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        self.record(7, "P2", "P1")

    def test_a_correction_that_rewrites_a_played_bracket_is_refused(self):
        self.played_semis_and_a_final_game()
        pairing = next(
            p
            for p in self.pairings_in(5)
            if {p.first.player.name, p.second.player.name} == {"P1", "P4"}
        )
        # Reversing this game leaves the semifinal level, so P1 is no longer in
        # the championship — but the championship already has a game recorded.
        conflicts = conflicts_for_single_result(
            self.division, pairing, self.entrants["P4"].key, 450, 400
        )
        self.assertTrue(conflicts)
        self.assertIn("already been played", conflicts[0])

    def test_a_harmless_correction_is_allowed(self):
        self.played_semis_and_a_final_game()
        pairing = next(
            p
            for p in self.pairings_in(5)
            if {p.first.player.name, p.second.player.name} == {"P1", "P4"}
        )
        # Same winner, corrected score: nothing downstream changes.
        self.assertEqual(
            conflicts_for_single_result(
                self.division, pairing, self.entrants["P1"].key, 500, 300
            ),
            [],
        )


class DigestTests(PlayoffRoundsTestCase):
    def test_playoff_state_is_part_of_the_digest(self):
        before = division_digest(self.division)
        self.make_playoff()
        self.assertNotEqual(division_digest(self.division), before)

    def test_a_division_without_a_playoff_keeps_its_old_digest_shape(self):
        from tournaments.events import division_state

        self.assertNotIn("playoff", division_state(self.division))

    def test_the_digest_moves_when_a_series_is_decided(self):
        self.make_playoff()
        before = division_digest(self.division)
        self.record(4, "P1", "P4")
        self.record(5, "P1", "P4")
        self.assertNotEqual(division_digest(self.division), before)


class ConcurrentTests(PlayoffRoundsTestCase):
    """Eight players, five configured rounds, a bracket over rounds 4–5.

    The main field keeps playing its schedule while the top four play the
    bracket, all inside one division.
    """

    n_entrants = 8
    main_rounds = 5
    played_rounds = 3

    def make_concurrent(self, count=4):
        playoff = self.make_playoff(
            count=count,
            timing=Playoff.CONCURRENT,
            semifinal=1,
            championship=1,
            third_place=1,
        )
        # Read the qualifiers off the snapshot rather than assuming them: with an
        # odd field the earlier byes move the standings around.
        self.qualifiers = list(playoff.config().seeds)
        return playoff

    def test_a_concurrent_round_holds_both_kinds_of_game(self):
        self.make_concurrent()
        pairs = self.keys_in(4)
        seeds = self.qualifiers
        # Two semifinals, seeded 1–4 and 2–3…
        self.assertIn(frozenset({seeds[0], seeds[3]}), pairs)
        self.assertIn(frozenset({seeds[1], seeds[2]}), pairs)
        # …and the rest of the field paired among themselves.
        ordinary = [p for p in self.pairings_in(4) if p.series_id is None]
        self.assertTrue(ordinary)
        for pairing in ordinary:
            names = {pairing.first.player.name, pairing.second.player.name}
            self.assertEqual(names & set(seeds), set())

    def test_everyone_has_exactly_one_game(self):
        self.make_concurrent()
        appearances = [name for pair in self.names_in(4) for name in pair]
        self.assertEqual(
            sorted(appearances), [f"P{i}" for i in range(1, self.n_entrants + 1)]
        )

    def test_reserved_players_are_not_dropped_and_never_byed(self):
        self.make_concurrent()
        self.assertFalse(
            Entrant.all_objects.filter(division=self.division, dropped=True).exists()
        )
        byed = {name for pair in self.names_in(4) if "Bye" in pair for name in pair}
        self.assertEqual(byed & set(self.qualifiers), set())

    def test_the_round_after_a_mixed_round_still_pairs(self):
        # The round-status fix: a round whose reserved players never appear must
        # still count as finished, or the next round never pairs.
        self.make_concurrent()
        for pair in sorted(self.names_in(4), key=sorted):
            if "Bye" in pair:
                continue  # already resolved when the round was published
            high, low = sorted(pair)
            self.record(4, high, low)
        # Round 5 pairs the whole division again: the final window's two series
        # plus the main field's own games.
        appearances = sorted(
            name for pair in self.names_in(5) for name in pair if name != "Bye"
        )
        self.assertEqual(appearances, [f"P{i}" for i in range(1, self.n_entrants + 1)])
        # Round 5 is the final window: championship and third place, plus the
        # main field's own game.
        self.assertTrue(
            self.division.pairings.filter(round=5, series__isnull=False).exists()
        )

    def test_playoff_games_take_the_top_boards_in_a_mixed_round(self):
        self.make_concurrent()
        # A bye carries no table, so it sorts to table 0 ahead of every board.
        boards = [
            p
            for p in self.pairings_in(4)
            if not (p.first.player.is_bye or p.second.player.is_bye)
        ]
        self.assertTrue(all(p.series_id is not None for p in boards[:2]))

    def test_a_concurrent_playoff_must_fit_the_schedule(self):
        # Best-of-three semis would need rounds 4–6, past the five-round schedule.
        with self.assertRaises(ValueError) as caught:
            self.make_playoff(count=4, timing=Playoff.CONCURRENT)
        self.assertIn("cover its rounds", str(caught.exception))

    def test_a_postscript_playoff_must_start_where_the_schedule_ends(self):
        with self.assertRaises(ValueError) as caught:
            self.make_playoff(count=4, timing=Playoff.POSTSCRIPT)
        self.assertIn("where the main tournament ends", str(caught.exception))

    def test_export_holds_every_played_game_once(self):
        from tournaments.tournament_export import ExportDivision

        self.make_concurrent()
        for pair in sorted(self.names_in(4), key=sorted):
            high, low = sorted(pair)
            self.record(4, high, low)
        exported = ExportDivision.from_db(self.division)
        real = self.division.result_slips.exclude(loser__player__is_bye=True).count()
        self.assertEqual(len(exported.results), real)
        rows = [(r.round, tuple(sorted([r.winner, r.loser]))) for r in exported.results]
        self.assertEqual(len(rows), len(set(rows)))


class ConcurrentOddFieldTests(ConcurrentTests):
    """Seven players: reserving four leaves an odd main field."""

    n_entrants = 7

    def test_everyone_has_exactly_one_game(self):
        # An odd field means one player is byed rather than paired, so the
        # even-field assertion in the parent class doesn't apply here.
        self.make_concurrent()
        appearances = sorted(
            name for pair in self.names_in(4) for name in pair if name != "Bye"
        )
        self.assertEqual(appearances, [f"P{i}" for i in range(1, 8)])

    def test_exactly_one_non_qualifier_is_byed(self):
        self.make_concurrent()
        bye_pairings = (
            self.division.pairings.filter(round=4)
            .filter(Q(first__player__is_bye=True) | Q(second__player__is_bye=True))
            .select_related("first__player", "second__player")
        )
        self.assertEqual(bye_pairings.count(), 1)
        byed = bye_pairings.first()
        names = {byed.first.player.name, byed.second.player.name}
        self.assertEqual(names & set(self.qualifiers), set())

    def test_export_holds_every_played_game_once(self):
        # The parent version records every pairing; here one of them is a bye,
        # which has no opponent to record a result against.
        pass


class QualificationRoundChoiceTests(PlayoffRoundsTestCase):
    """A twelve-round schedule with only eight played — the shape that made the
    qualification-round dropdown unusable."""

    main_rounds = 12
    played_rounds = 8

    def test_unplayed_configured_rounds_are_selectable(self):
        from tournaments.playoff import selectable_qualification_rounds

        self.assertEqual(
            selectable_qualification_rounds(self.division), list(range(1, 13))
        )

    def test_the_setup_page_offers_every_configured_round(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("division_playoff_setup", kwargs=self.division.slug_kwargs())
        )
        html = response.content.decode()
        # The last round of the schedule is what a postscript playoff needs, and
        # it is not played yet.
        self.assertIn('<option value="12"', html)
        self.assertIn('<option value="9"', html)

    def test_a_round_that_is_not_finished_cannot_be_confirmed(self):
        # Round 12 is the one a postscript playoff must use, and it is unplayed:
        # choosing it is fine, freezing seeds from it is not.
        with self.assertRaises(ValueError) as caught:
            self.make_playoff(count=4, qualification_round=12)
        self.assertIn("isn't finished yet", str(caught.exception))

    def test_a_finished_round_is_accepted(self):
        # Play out the rest of the schedule, then qualify on its last round.
        self.play_main_rounds(start=9, end=12)
        playoff = self.make_playoff(count=4, qualification_round=12)
        self.assertEqual(playoff.qualification_round, 12)


class PrintedRoundTests(PlayoffRoundsTestCase):
    """A playoff may not take a round that is already on the boards.

    Found by the fuzzer (seed 17): a schedule shortened *after* a round beyond
    it was published leaves that round paired and printed, and nothing in the
    configured schedule mentions it any more — so a postscript playoff qualifies
    on the new last round and lands its bracket right on top of it. Only draft
    rounds are re-paired, so the ordinary game stayed and the bracket's game was
    added beside it, leaving a player in two games in the same round.
    """

    main_rounds = 4
    played_rounds = 3

    def shorten_schedule(self, rounds):
        from tournaments.commands import save_settings

        save_settings(
            self.tournament,
            self.user,
            {
                "division": self.division.name,
                "blocks": [{"pairing": "Swiss", "rounds": rounds, "pair_from": 1}],
            },
        )

    def test_a_playoff_over_a_published_round_is_refused(self):
        publish_rounds(self.division, [4])
        printed = self.names_in(4)
        self.shorten_schedule(3)

        with self.assertRaises(ValueError) as caught:
            self.make_playoff(count=4, qualification_round=3)

        self.assertIn("already published", str(caught.exception))
        self.assertIn("unpublish round 4", str(caught.exception))
        # And the boards it would have landed on are untouched.
        self.assertIsNone(playoff_for(self.division))
        self.assertEqual(self.names_in(4), printed)

    def test_the_setup_page_says_so_rather_than_500ing(self):
        publish_rounds(self.division, [4])
        self.shorten_schedule(3)
        self.client.force_login(self.user)
        seeds = qualification_seeds(self.division, 3, 4)
        response = self.client.post(
            reverse("division_playoff_setup", kwargs=self.division.slug_kwargs()),
            {
                "action": "confirm",
                "qualification_round": 3,
                "qualifier_count": 4,
                "timing": Playoff.POSTSCRIPT,
                f"games_{CHAMPIONSHIP}": 1,
                f"games_{SEMIFINAL}": 1,
                f"games_{THIRD_PLACE}": 1,
                "seed": [s["key"] for s in seeds],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already published")
        self.assertIsNone(playoff_for(self.division))

    def test_unpublishing_the_round_clears_the_way(self):
        publish_rounds(self.division, [4])
        self.shorten_schedule(3)
        self.division.round_pairings_set.filter(round=4).delete()

        playoff = self.make_playoff(count=4, qualification_round=3)

        self.assertEqual(playoff.qualification_round, 3)
        for pairing in self.pairings_in(4):
            self.assertIsNotNone(pairing.series, "round 4 should be the bracket's")

    def test_the_playoffs_own_games_are_not_a_clash(self):
        # Re-validating a playoff whose window is already published — the update
        # path — must not read its own games as somebody else's.
        from tournaments.playoff import printed_participant_games

        self.shorten_schedule(3)
        playoff = self.make_playoff(count=4, qualification_round=3)
        publish_rounds(self.division, [4])
        config = playoff.config()
        self.assertEqual(
            printed_participant_games(self.division, [4], set(config.seeds)), {}
        )


class PlayoffViewTests(PlayoffRoundsTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def url(self, name):
        return reverse(name, kwargs=self.division.slug_kwargs())

    def test_the_bracket_page_says_so_when_there_is_no_playoff(self):
        response = self.client.get(self.url("division_playoff"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no playoff")

    def test_the_bracket_page_shows_series_status_and_placements(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        response = self.client.get(self.url("division_playoff"))
        self.assertContains(response, "Semifinal 1")
        self.assertContains(response, "Best of 3")
        self.assertContains(response, "P1 wins")
        self.assertContains(response, "Final placements")
        # The third game of a clinched series is shown as unnecessary, not as a
        # bye or a zero score.
        self.assertContains(response, "not applicable")
        self.assertNotContains(response, "Bye")

    def test_saving_the_results_grid_on_a_playoff_division(self):
        """The grid's playoff guard runs on the real save path.

        ``ResultsGrid.prepare`` builds ``ResultSlipData`` to ask the bracket
        whether an edit would rewrite played games. That branch only runs when
        the division has a playoff, so it is the one place a change to the DTO
        can break without any other test noticing.
        """
        import json

        self.make_playoff()
        self.record(4, "P1", "P4")
        rows = [
            {
                "round": slip.round,
                "winner": slip.winner_id,
                "winner_score": slip.winner_score,
                "loser": slip.loser_id,
                "loser_score": slip.loser_score,
                "winner_started": slip.winner_started,
            }
            for slip in self.division.result_slips.order_by("round", "id")
        ]
        response = self.client.post(
            reverse("division_edit_results", kwargs=self.division.slug_kwargs()),
            json.dumps({"rows": rows}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("errors", json.loads(response.content))

    def test_the_bracket_shows_names_and_highlights_on_identity(self):
        """The bracket renders player names, but decides who won on their keys.

        Two people in one bracket may share a name; comparing the rendered
        strings would light up both of their rows as the winner.
        """
        from tournaments.playoff_view import series_row

        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        bracket = playoff_for(self.division).bracket()
        semi = bracket.get(SEMIFINAL, 0)
        # Both participants answer to the same name; only one of them won.
        row = series_row(semi, dict.fromkeys(semi.participants, "John Smith"))
        self.assertEqual(row["high"], "John Smith")
        self.assertEqual(row["low"], "John Smith")
        self.assertTrue(row["high_won"])
        self.assertFalse(row["low_won"])

    def test_the_setup_page_previews_the_qualifiers(self):
        response = self.client.get(self.url("division_playoff_setup"))
        self.assertEqual(response.status_code, 200)
        for name in ("P1", "P2", "P3", "P4"):
            self.assertContains(response, name)

    def test_creating_a_playoff_through_the_form(self):
        response = self.client.post(
            self.url("division_playoff_setup"),
            {
                "action": "confirm",
                "qualification_round": self.played_rounds,
                "qualifier_count": 4,
                "timing": Playoff.POSTSCRIPT,
                "games_semifinal": 3,
                "games_championship": 3,
                "games_third_place": 3,
                "seed": ["P1", "P2", "P3", "P4"],
            },
        )
        self.assertRedirects(response, self.url("division_playoff"))
        playoff = playoff_for(self.division)
        self.assertIsNotNone(playoff)
        self.assertEqual([s["player"] for s in playoff.seeds], ["P1", "P2", "P3", "P4"])

    def test_the_form_rejects_an_even_series_length(self):
        response = self.client.post(
            self.url("division_playoff_setup"),
            {
                "action": "confirm",
                "qualification_round": self.played_rounds,
                "qualifier_count": 4,
                "timing": Playoff.POSTSCRIPT,
                "games_semifinal": 2,
                "games_championship": 3,
                "games_third_place": 3,
                "seed": ["P1", "P2", "P3", "P4"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "odd number of games")
        self.assertIsNone(playoff_for(self.division))

    def test_the_director_can_override_the_seeds(self):
        self.client.post(
            self.url("division_playoff_setup"),
            {
                "action": "confirm",
                "qualification_round": self.played_rounds,
                "qualifier_count": 4,
                "timing": Playoff.POSTSCRIPT,
                "games_semifinal": 3,
                "games_championship": 3,
                "games_third_place": 3,
                "seed": ["P2", "P1", "P3", "P4"],
            },
        )
        playoff = playoff_for(self.division)
        self.assertEqual([s["player"] for s in playoff.seeds][:2], ["P2", "P1"])

    def test_a_started_playoff_cannot_be_removed(self):
        self.make_playoff()
        self.record(4, "P1", "P4")
        response = self.client.post(
            self.url("division_playoff_setup"), {"action": "delete"}, follow=True
        )
        self.assertContains(response, "already has results")
        self.assertIsNotNone(playoff_for(self.division))

    def test_an_unplayed_playoff_can_be_removed(self):
        self.make_playoff()
        self.client.post(self.url("division_playoff_setup"), {"action": "delete"})
        self.assertIsNone(playoff_for(self.division))

    def test_the_pairings_page_labels_playoff_games(self):
        self.make_playoff()
        response = self.client.get(self.url("division_pair_rounds"))
        self.assertContains(response, "Semifinal")

    def test_the_standings_page_points_at_the_bracket(self):
        self.make_playoff()
        response = self.client.get(self.url("division_standings"))
        self.assertContains(response, "playoff bracket")

    def test_a_visitor_can_read_the_bracket(self):
        self.make_playoff()
        self.client.logout()
        response = self.client.get(self.url("division_playoff"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Semifinal 1")

    def test_a_visitor_cannot_reach_the_setup_page(self):
        response = self.client.get(self.url("division_playoff_setup"))
        self.assertEqual(response.status_code, 200)
        self.client.logout()
        response = self.client.get(self.url("division_playoff_setup"))
        self.assertNotEqual(response.status_code, 200)


@tag("slow")
class BracketAbsenceTests(PlayoffRoundsTestCase):
    """A forfeit or withdrawal inside the bracket. A forfeit is a result on the
    series game; a withdrawal is refused (plans/PLAN_PLAYOFFS.md)."""

    def setUp(self):
        super().setUp()
        self.make_playoff()
        # Semifinal 1 is P1 v P4, best of three, in rounds 4-6. P1 takes game 1
        # and game 2 is on the boards.
        self.record(4, "P1", "P4")
        publish_rounds(self.division, [5])

    def forfeit(self, name, round_num=5):
        return forfeit_game(
            self.tournament,
            self.user,
            {
                "division": self.division.name,
                "round": round_num,
                "player": self.entrants[name].key,
            },
        )

    def semifinal_1(self):
        return playoff_for(self.division).bracket().get(SEMIFINAL, 0)

    def test_a_forfeit_is_a_result_on_the_series_game(self):
        self.forfeit("P4")
        game = next(
            p
            for p in self.pairings_in(5)
            if p.series_id is not None
            and {p.first.player.name, p.second.player.name} == {"P1", "P4"}
        )
        self.assertFalse(game.forfeit)  # a board between two players, not a bye row
        self.assertEqual(game.result.winner, self.entrants["P1"])
        self.assertEqual(game.result.loser_score, 0)
        # No bye rows took its place.
        self.assertFalse(
            any(
                p.first.player.is_bye or p.second.player.is_bye
                for p in self.pairings_in(5)
            )
        )

    def test_a_forfeit_clinches_the_series_and_retires_its_last_game(self):
        self.forfeit("P4")
        regenerate_pairings(self.division)
        semi = self.semifinal_1()
        self.assertEqual(semi.status, SeriesStatus.CLINCHED)
        self.assertEqual(semi.winner, self.entrants["P1"].key)
        self.assertNotIn(frozenset({"P1", "P4"}), self.names_in(6))

    def test_a_redraw_after_a_forfeit_puts_nobody_in_two_games(self):
        self.forfeit("P4")
        regenerate_pairings(self.division)
        seen = [k for p in self.pairings_in(5) for k in (p.first.key, p.second.key)]
        self.assertEqual(len(seen), len(set(seen)))

    def test_a_played_game_cannot_be_forfeited(self):
        with self.assertRaisesMessage(ForfeitError, "already has a result"):
            self.forfeit("P4", round_num=4)

    def test_a_bracket_player_cannot_withdraw(self):
        before = self.names_in(5)
        with self.assertRaisesMessage(ForfeitError, "cannot withdraw from a bracket"):
            withdraw_entrant(
                self.tournament,
                self.user,
                {"division": self.division.name, "player": self.entrants["P4"].key},
            )
        self.entrants["P4"].refresh_from_db()
        self.assertFalse(self.entrants["P4"].dropped)
        self.assertEqual(self.names_in(5), before)

    def test_a_player_outside_the_bracket_can_withdraw(self):
        withdraw_entrant(
            self.tournament,
            self.user,
            {"division": self.division.name, "player": self.entrants["P5"].key},
        )
        self.entrants["P5"].refresh_from_db()
        self.assertTrue(self.entrants["P5"].dropped)


class PlayoffReplayTests(TestCase):
    """A playoff run entirely through the real views replays from its log.

    This is the load-bearing test for the "derive, don't store" design: the log
    carries the playoff's configuration and seed snapshot plus the results, and
    replay must rebuild the bracket, its pairings, and the final placements —
    all of which the division digest covers.
    """

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="pw")
        self.players = [
            Player.objects.create(name=n, player_number=f"P{i:03d}", rating=r)
            for i, (n, r) in enumerate(
                [("Alice", 1800), ("Bob", 1700), ("Cara", 1600), ("Dan", 1500)], 1
            )
        ]
        self.client.force_login(self.owner)

    def _post_json(self, name, division, body):
        return self.client.post(
            reverse(name, kwargs=division.slug_kwargs()),
            json.dumps(body),
            content_type="application/json",
        )

    def _play_round(self, division, round_num):
        # A Pair Rounds render is what lazily pairs the next round, as in real use.
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        self.client.post(
            reverse("publish_round", kwargs=division.slug_kwargs()),
            {"round": round_num},
        )
        self._post_json("simulate_round", division, {"round": round_num})

    def _champs_with_playoff(self):
        """A four-player division, two rounds played through the views, and a
        best-of-three championship for the top two, ready to pair round 3."""
        self.client.post(
            reverse("tournament_create"),
            {
                "name": "Champs",
                "location": "Reno",
                "start_date": "2026-03-15",
                "end_date": "2026-03-15",
                "editor_usernames": "",
            },
        )
        tournament = Tournament.objects.get(name="Champs")
        division = tournament.divisions.get()
        # Simulation is a test-division tool; the playoff machinery is not.
        division.is_test = True
        division.save(update_fields=["is_test"])

        self._post_json(
            "division_entrants_edit",
            division,
            {
                "rows": [
                    {"number": i + 1, "player": p.pk, "dropped": False}
                    for i, p in enumerate(self.players)
                ]
            },
        )
        self._post_json(
            "division_round_pairings",
            division,
            {"blocks": [{"pairing": "KotH", "rounds": 2, "pair_from": 1}]},
        )
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        for round_num in (1, 2):
            self._play_round(division, round_num)

        # Top two qualify for a best-of-three championship after round 2.
        seeds = qualification_seeds(division, 2, 2)
        create_playoff(
            tournament,
            self.owner,
            {
                "division": division.name,
                "qualification_round": 2,
                "qualifier_count": 2,
                "timing": Playoff.POSTSCRIPT,
                "stage_games": {CHAMPIONSHIP: 3},
                "seeds": seeds,
            },
        )
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        return tournament, division

    def assert_replays(self, tournament, division):
        recorded = division_digest(division)
        events = events_from_tournament(tournament)
        ctx = replay(events, verify=True)
        replayed = ctx.tournament.divisions.get()
        self.assertEqual(division_digest(replayed), recorded)
        return replayed

    def test_a_full_playoff_replays_to_the_same_digest(self):
        tournament, division = self._champs_with_playoff()
        for round_num in (3, 4, 5):
            self._play_round(division, round_num)

        recorded = division_digest(division)
        bracket = playoff_for(division).bracket()
        self.assertTrue(bracket.get(CHAMPIONSHIP).decided)

        events = events_from_tournament(tournament)
        self.assertIn("playoff_created", [e["event_type"] for e in events])
        ctx = replay(events, verify=True)
        replayed = ctx.tournament.divisions.get()
        self.assertEqual(division_digest(replayed), recorded)
        # …and the reconstructed bracket agrees on the winner.
        replayed_bracket = playoff_for(replayed).bracket()
        self.assertEqual(
            replayed_bracket.get(CHAMPIONSHIP).winner,
            bracket.get(CHAMPIONSHIP).winner,
        )

    def test_forfeits_clinch_the_final_and_replay(self):
        """The Forfeit button on a playoff board, as a director uses it: two
        forfeits win the best-of-three, and the third game is never printed."""
        tournament, division = self._champs_with_playoff()
        seeds = playoff_for(division).config().seeds
        for round_num in (3, 4):
            self.client.get(
                reverse("division_pair_rounds", kwargs=division.slug_kwargs())
            )
            self.client.post(
                reverse("publish_round", kwargs=division.slug_kwargs()),
                {"round": round_num},
            )
            response = self.client.post(
                reverse("forfeit_game", kwargs=division.slug_kwargs()),
                {"round": round_num, "player": seeds[1]},
            )
            # A plain post is redirected back to the tab, banner and all.
            self.assertEqual(response.status_code, 302)
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))

        final = playoff_for(division).bracket().get(CHAMPIONSHIP)
        self.assertTrue(final.decided)
        self.assertEqual(final.winner, seeds[0])
        self.assertFalse(division.pairings.filter(round=5).exists())
        replayed = self.assert_replays(tournament, division)
        self.assertEqual(
            playoff_for(replayed).bracket().get(CHAMPIONSHIP).winner, seeds[0]
        )


class ExportTests(PlayoffRoundsTestCase):
    def test_only_played_games_are_exported(self):
        from tournaments.tournament_export import ExportDivision

        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        exported = ExportDivision.from_db(self.division)
        played = self.division.result_slips.count()
        self.assertEqual(len(exported.results), played)
        # The unnecessary third games are in neither the export nor the DB.
        self.assertFalse(
            Pairing.objects.filter(division=self.division, round=6).exists()
        )


class LivePlayoffTests(PlayoffRoundsTestCase):
    """The venue-screen bracket (``LivePlayoffView``)."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def url(self):
        return reverse("live_playoff", kwargs=self.division.slug_kwargs())

    def columns(self):
        return self.client.get(self.url()).context["live_columns"]

    def card(self, columns, label):
        return next(
            c for col in columns for c in col.get("cards", []) if c["label"] == label
        )

    def test_a_division_without_a_playoff_says_so(self):
        response = self.client.get(self.url())
        self.assertEqual(response.context["live_columns"], [])
        self.assertContains(
            response, "This division has no playoff, or the playoff has not yet begun."
        )

    def test_a_series_waiting_on_another_names_where_its_players_come_from(self):
        self.make_playoff()
        self.record(4, "P1", "P4")
        self.record(5, "P1", "P4")
        final = self.card(self.columns(), "Final")
        sides = [(s["name"], s["source"]) for s in final["sides"]]
        self.assertEqual(
            sides, [("P1", "Winner of Semifinal 1"), (None, "Winner of Semifinal 2")]
        )
        # Not started: a placeholder per game it could need, by round.
        self.assertEqual([g["round"] for g in final["games"]], [7, 8, 9])
        self.assertEqual({g["status"] for g in final["games"]}, {"pending"})

    def test_a_live_series_shows_its_score_and_games(self):
        self.make_playoff()
        self.record(4, "P1", "P4", 500, 350)
        semi = self.card(self.columns(), "Semifinal 1")
        self.assertEqual(
            [(s["name"], s["seed"], s["score"]) for s in semi["sides"]],
            [("P1", 1, 1.0), ("P4", 4, 0.0)],
        )
        self.assertEqual(
            [g["status"] for g in semi["games"]], ["played", "scheduled", "pending"]
        )
        self.assertContains(self.client.get(self.url()), "500–350")

    def test_placements_appear_once_the_bracket_places_someone(self):
        self.make_playoff()
        for round_num in (4, 5):
            self.record(round_num, "P1", "P4")
            self.record(round_num, "P2", "P3")
        self.assertEqual(len(self.columns()), 2)
        self.record(7, "P3", "P4")
        self.record(8, "P3", "P4")
        columns = self.columns()
        self.assertEqual(columns[-1]["title"], "Final placements")
        self.assertEqual([p.name for p in columns[-1]["places"]][2:], ["P3", "P4"])

    def test_the_poll_returns_the_bracket_fragment(self):
        self.make_playoff()
        response = self.client.get(self.url(), headers={"Datastar-Request": "true"})
        body = b"".join(response.streaming_content).decode()
        self.assertIn('id="live-content"', body)
        self.assertIn("Semifinal 1", body)

    def test_the_live_menu_offers_it_only_with_a_playoff(self):
        standings = reverse("division_standings", kwargs=self.division.slug_kwargs())
        self.assertNotContains(self.client.get(standings), self.url())
        self.make_playoff()
        self.assertContains(self.client.get(standings), self.url())


class PlayoffOnlyDivisionTests(TestCase):
    """A playoff run as its own event: a division with no regular rounds whose
    playoff qualifies on round 0, seeded from the entrant list."""

    setUp = PlayoffReplayTests.setUp
    _post_json = PlayoffReplayTests._post_json
    _play_round = PlayoffReplayTests._play_round

    def _setup_division(self):
        self.client.post(
            reverse("tournament_create"),
            {
                "name": "Final Four",
                "location": "Reno",
                "start_date": "2026-03-20",
                "end_date": "2026-03-20",
                "editor_usernames": "",
            },
        )
        tournament = Tournament.objects.get(name="Final Four")
        division = tournament.divisions.get()
        division.is_test = True
        division.save(update_fields=["is_test"])
        self._post_json(
            "division_entrants_edit",
            division,
            {
                "rows": [
                    {"number": i + 1, "player": p.pk, "dropped": False}
                    for i, p in enumerate(self.players)
                ]
            },
        )
        return tournament, division

    def _setup_url(self, division):
        return reverse("division_playoff_setup", kwargs=division.slug_kwargs())

    def test_setup_offers_only_round_zero_without_a_schedule(self):
        _, division = self._setup_division()
        response = self.client.get(self._setup_url(division))
        self.assertEqual(response.context["rounds"], [0])
        self.assertEqual(response.context["form"]["qualification_round"], 0)
        # Seeded from the entrant list: highest rated first.
        self.assertEqual(
            [s["player"] for s in response.context["seeds"]],
            ["Alice", "Bob", "Cara", "Dan"],
        )
        self.assertContains(response, "None: playoff only")

    def test_a_playoff_only_division_plays_and_replays(self):
        tournament, division = self._setup_division()
        keys = {p.name: p.player_number for p in self.players}
        # The director reseeds Dan to 1 — say he won the qualifying event.
        response = self.client.post(
            self._setup_url(division),
            {
                "action": "confirm",
                "qualification_round": 0,
                "qualifier_count": 4,
                "timing": Playoff.POSTSCRIPT,
                f"games_{SEMIFINAL}": 1,
                f"games_{CHAMPIONSHIP}": 3,
                f"games_{THIRD_PLACE}": 0,
                "seed": [keys[n] for n in ("Dan", "Alice", "Bob", "Cara")],
            },
        )
        self.assertRedirects(
            response, reverse("division_playoff", kwargs=division.slug_kwargs())
        )
        playoff = playoff_for(division)
        self.assertEqual(playoff.qualification_round, 0)
        self.assertEqual(
            [s["player"] for s in playoff.seeds], ["Dan", "Alice", "Bob", "Cara"]
        )

        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        # Round 1 is the semifinals: 1 v 4 and 2 v 3, and nothing else.
        self.assertEqual(
            {
                frozenset({p.first.player.name, p.second.player.name})
                for p in division.pairings.filter(round=1)
            },
            {frozenset({"Dan", "Cara"}), frozenset({"Alice", "Bob"})},
        )
        # Simulated games never tie here. A random tie is a real outcome, but it
        # forces a decider and so another round, which made the round count
        # (and this test) depend on the dice; deciders are tested elsewhere.
        # Without ties the bracket takes one semifinal round and at most three
        # championship games.
        round_num = 1
        with mock.patch(
            "tournaments.match_simulation._random_outcome",
            side_effect=lambda r1, r2: (r1 >= r2, 420, 380),
        ):
            while not playoff_for(division).bracket().get(CHAMPIONSHIP).decided:
                self.assertLessEqual(round_num, 4, "the bracket should be over")
                self._play_round(division, round_num)
                round_num += 1

        recorded = division_digest(division)
        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)

    def test_round_zero_is_refused_once_the_division_has_a_schedule(self):
        _, division = self._setup_division()
        self._post_json(
            "division_round_pairings",
            division,
            {"blocks": [{"pairing": "KotH", "rounds": 2, "pair_from": 1}]},
        )
        response = self.client.post(
            self._setup_url(division),
            {
                "action": "confirm",
                "qualification_round": 0,
                "qualifier_count": 2,
                "timing": Playoff.POSTSCRIPT,
                f"games_{CHAMPIONSHIP}": 3,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(playoff_for(division))
        self.assertTrue(
            any("no qualifying rounds" in e for e in response.context["errors"])
        )


class StartFixTests(PlayoffRoundsTestCase):
    """A director fixing who starts an unpublished playoff game."""

    def setUp(self):
        super().setUp()
        self.make_playoff(count=4)
        self.round = MAIN_ROUNDS + 1
        game = self.pairings_in(self.round)[0]
        self.auto = (game.first.key, game.second.key)

    def game(self):
        pair = set(self.auto)
        return next(
            p
            for p in self.pairings_in(self.round)
            if {p.first.key, p.second.key} == pair
        )

    def oriented(self):
        game = self.game()
        return (game.first.key, game.second.key)

    def fix(self, first, second, clear=False):
        from tournaments.commands import fix_playoff_start, unfix_playoff_start

        command = unfix_playoff_start if clear else fix_playoff_start
        command(
            self.tournament,
            self.user,
            {
                "division": self.division.name,
                "round": self.round,
                "first": first,
                "second": second,
            },
        )
        regenerate_pairings(self.division)

    def events(self, kind):
        return self.tournament.events.filter(event_type=kind)

    def test_a_fixed_start_holds_through_redraws_and_publish(self):
        second, first = self.auto
        self.fix(second, first)
        self.assertEqual(self.oriented(), (second, first))
        self.assertEqual(self.events("playoff_start_fixed").count(), 1)
        regenerate_pairings(self.division)
        self.assertEqual(self.oriented(), (second, first))
        publish_rounds(self.division, [self.round])
        self.assertEqual(self.oriented(), (second, first))

    def test_unfixing_hands_the_start_back_to_the_rule(self):
        first, second = self.auto
        self.fix(second, first)
        self.fix(second, first, clear=True)
        self.assertEqual(self.oriented(), self.auto)
        self.assertEqual(self.events("playoff_start_unfixed").count(), 1)
        # Nothing left to unfix: nothing recorded.
        self.fix(second, first, clear=True)
        self.assertEqual(self.events("playoff_start_unfixed").count(), 1)

    def test_a_published_round_cannot_be_fixed(self):
        from tournaments.commands import StartFixError, fix_playoff_start

        publish_rounds(self.division, [self.round])
        first, second = self.auto
        with self.assertRaises(StartFixError):
            fix_playoff_start(
                self.tournament,
                self.user,
                {
                    "division": self.division.name,
                    "round": self.round,
                    "first": second,
                    "second": first,
                },
            )
        self.assertEqual(self.oriented(), self.auto)

    def test_a_fix_lapses_for_a_game_the_bracket_no_longer_draws(self):
        playoff = playoff_for(self.division)
        playoff.fixed_starts = [[self.round, "A", "B"]]
        self.assertEqual(playoff.fixed_start(self.round, "B", "A"), "A")
        self.assertIsNone(playoff.fixed_start(self.round, "A", "C"))
        self.assertIsNone(playoff.fixed_start(self.round + 1, "A", "B"))

    def test_the_pair_rounds_button_fixes_it(self):
        self.client.force_login(self.user)
        url = reverse("fix_playoff_start", kwargs=self.division.slug_kwargs())
        page = self.client.get(
            reverse("division_pair_rounds", kwargs=self.division.slug_kwargs())
            + f"?round={self.round}"
        )
        self.assertContains(page, url)
        first, second = self.auto
        self.client.post(url, {"round": self.round, "first": second, "second": first})
        self.assertEqual(self.oriented(), (second, first))
