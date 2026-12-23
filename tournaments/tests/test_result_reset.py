"""Clearing completed-round results must reopen the published board."""

import json

from django.db import models
from django.test import TestCase
from django.urls import reverse

from tournaments.forfeits import forfeit_game
from tournaments.generate_pairings import publish_rounds, regenerate_pairings
from tournaments.models import ResultSlip, RoundPairings
from tournaments.pairings_view import PairingsPresenter, PublishedPairingsPresenter
from tournaments.tests.test_byes import make_division
from tournaments.tests.test_replay import LoggedTournamentMixin
from users.models import User


class CompletedRoundResetTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="director", password="pw")
        self.division = make_division(self.owner, 6, 2)
        self.division.entrants.update(rating=1500, rating_source="manual")
        self.client.force_login(self.owner)
        regenerate_pairings(self.division)
        publish_rounds(self.division, [1])
        self.rp = self.division.round_pairings_set.get(round=1)

    def save_results(self, rows, version=0):
        response = self.client.post(
            reverse("division_edit_results", kwargs=self.division.slug_kwargs()),
            json.dumps({"rows": rows, "_version": version}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.rp.refresh_from_db()

    def test_clearing_every_forfeit_restores_unpublish_and_republish(self):
        # Jen's sequence: three published games, forfeit each one, then clear
        # the six absence results from the results grid.
        for pairing in list(self.division.pairings.filter(round=1)):
            forfeit_game(
                self.division.tournament,
                self.owner,
                {
                    "division": self.division.name,
                    "round": 1,
                    "player": pairing.first.key,
                },
            )
        self.rp.refresh_from_db()
        self.assertEqual(self.rp.status, RoundPairings.FINISHED)
        self.assertEqual(self.division.result_slips.count(), 6)
        self.save_results([])
        self.assertEqual(self.rp.status, RoundPairings.PUBLISHED)
        self.assertEqual(self.division.result_slips.count(), 0)
        self.assertIn(
            "pairings", PublishedPairingsPresenter(self.division).as_context()
        )
        self.assertTrue(
            PairingsPresenter(self.division)
            .select(1)
            .as_context()["can_unpublish_selected"]
        )

        for route in ("unpublish_round", "publish_round"):
            response = self.client.post(
                reverse(route, kwargs=self.division.slug_kwargs()),
                {"round": 1},
                follow=True,
            )
            self.assertEqual(response.status_code, 200, response.content)
        self.rp = self.division.round_pairings_set.get(round=1)
        self.assertEqual(self.rp.status, RoundPairings.PUBLISHED)
        self.assertEqual(self.division.pairings.filter(round=1).count(), 3)
        self.assertFalse(self.division.pairings.filter(round=1, forfeit=True).exists())
        self.assertEqual(self.division.result_slips.count(), 0)

    def test_forfeit_buttons_only_on_a_printed_unfinished_round(self):
        def page(round_num):
            url = reverse(
                "round_pairings_tab",
                kwargs={**self.division.slug_kwargs(), "round": round_num},
            )
            return self.client.get(url).content.decode()

        forfeit_url = reverse("forfeit_game", kwargs=self.division.slug_kwargs())
        self.assertIn(forfeit_url, page(1))  # published
        self.assertNotIn(forfeit_url, page(2))  # still a draft

    def test_partial_deletion_reopens_finished_round_with_played_results(self):
        slips = []
        for pairing in self.division.pairings.filter(round=1):
            slips.append(
                ResultSlip.objects.create(
                    division=self.division,
                    round=1,
                    pairing=pairing,
                    winner=pairing.first,
                    loser=pairing.second,
                    winner_score=400,
                    loser_score=350,
                    winner_started=True,
                )
            )
        self.rp.update_status()
        self.assertEqual(self.rp.status, RoundPairings.FINISHED)
        kept = slips[0]
        self.save_results(
            [
                {
                    "round": 1,
                    "winner": kept.winner_id,
                    "loser": kept.loser_id,
                    "winner_score": 400,
                    "loser_score": 350,
                    "winner_started": True,
                }
            ]
        )
        self.assertEqual(self.rp.status, RoundPairings.IN_PROGRESS)
        self.assertFalse(
            PairingsPresenter(self.division)
            .select(1)
            .as_context()["can_unpublish_selected"]
        )
        self.assertIn(
            "pairings", PublishedPairingsPresenter(self.division).as_context()
        )
        self.save_results([], version=1)
        self.assertEqual(self.rp.status, RoundPairings.PUBLISHED)

    def test_reset_discards_played_results_and_pairs_new_entrants(self):
        from tournaments.models import Entrant, Player

        pairing = self.division.pairings.filter(round=1).first()
        ResultSlip.objects.create(
            division=self.division,
            round=1,
            pairing=pairing,
            winner=pairing.first,
            loser=pairing.second,
            winner_score=400,
            loser_score=350,
            winner_started=True,
        )
        self.rp.update_status()
        url = reverse("unpublish_round", kwargs=self.division.slug_kwargs())
        self.client.post(url, {"round": 1})
        self.assertEqual(self.division.result_slips.count(), 1)
        for n in (7, 8):
            p = Player.objects.create(
                name=f"New {n}", player_number=str(n), rating=1500
            )
            Entrant.objects.create(
                division=self.division,
                player=p,
                number=n,
                rating=1500,
                rating_source="manual",
            )
        response = self.client.post(url, {"round": 1, "reset": "1"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.rp = self.division.round_pairings_set.get(round=1)
        self.assertEqual(self.rp.status, RoundPairings.DRAFT)
        self.assertEqual(self.division.result_slips.count(), 0)
        self.assertEqual(self.division.pairings.filter(round=1).count(), 4)
        event = self.division.tournament.events.get(event_type="round_reset")
        self.assertEqual(event.payload, {"division": self.division.name, "round": 1})

    def test_finished_round_reset_generates_in_the_live_fragment(self):
        for pairing in self.division.pairings.filter(round=1):
            ResultSlip.objects.create(
                division=self.division,
                round=1,
                pairing=pairing,
                winner=pairing.first,
                loser=pairing.second,
                winner_score=400,
                loser_score=350,
                winner_started=True,
            )
        self.rp.update_status()
        self.assertEqual(
            self.division.round_pairings_set.get(round=1).status, RoundPairings.FINISHED
        )
        response = self.client.post(
            reverse("unpublish_round", kwargs=self.division.slug_kwargs()),
            json.dumps({"round": 1, "reset": True}),
            content_type="application/json",
            headers={"datastar-request": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.division.result_slips.count(), 0)
        self.assertEqual(
            self.division.round_pairings_set.get(round=1).status, RoundPairings.DRAFT
        )
        self.assertEqual(self.division.pairings.filter(round=1).count(), 3)
        body = b"".join(response.streaming_content).decode()
        self.assertIn("Publish round 1", body)

    def test_reset_refuses_to_invalidate_later_published_rounds(self):
        from tournaments.commands import reset_round
        from tournaments.events import division_digest

        for pairing in self.division.pairings.filter(round=1):
            ResultSlip.objects.create(
                division=self.division,
                round=1,
                pairing=pairing,
                winner=pairing.first,
                loser=pairing.second,
                winner_score=400,
                loser_score=350,
                winner_started=True,
            )
        self.rp.update_status()
        regenerate_pairings(self.division)
        publish_rounds(self.division, [2])
        before = division_digest(self.division)
        with self.assertRaisesMessage(ValueError, "later rounds first"):
            reset_round(
                self.division.tournament,
                self.owner,
                {"division": self.division.name, "round": 1},
            )
        self.assertEqual(division_digest(self.division), before)

    def test_reset_warns_only_when_it_unstarts_the_division(self):
        for pairing in self.division.pairings.filter(round=1):
            ResultSlip.objects.create(
                division=self.division,
                round=1,
                pairing=pairing,
                winner=pairing.first,
                loser=pairing.second,
                winner_score=400,
                loser_score=350,
                winner_started=True,
            )
        self.rp.update_status()
        regenerate_pairings(self.division)
        publish_rounds(self.division, [2])

        def flag(r):
            presenter = PairingsPresenter(self.division).select(r)
            return presenter.as_context()["reset_restarts_division"]

        self.assertTrue(flag(1))
        self.assertFalse(flag(2))

    def test_resetting_round_one_reseeds_late_entrants(self):
        from tournaments.commands import reseed_entrants
        from tournaments.models import Entrant, Player

        p = Player.objects.create(name="Late", player_number="900", rating=2100)
        late = Entrant.objects.create(
            division=self.division,
            player=p,
            number=7,
            rating=2100,
            rating_source="manual",
        )
        reseed_entrants(
            self.division.tournament, self.owner, {"division": self.division.name}
        )
        late.refresh_from_db()
        self.assertEqual(late.number, 7)  # under way: appended

        url = reverse("unpublish_round", kwargs=self.division.slug_kwargs())
        self.client.post(url, {"round": 1, "reset": "1"}, follow=True)
        late.refresh_from_db()
        self.assertEqual(late.number, 1)
        self.assertTrue(
            self.division.tournament.events.filter(
                event_type="entrants_reseeded"
            ).exists()
        )

        # The drafts were drawn off the new seeding, so publish goes straight through.
        self.client.post(
            reverse("publish_round", kwargs=self.division.slug_kwargs()),
            {"round": 1},
            follow=True,
        )
        self.assertEqual(
            self.division.round_pairings_set.get(round=1).status,
            RoundPairings.PUBLISHED,
        )
        self.assertTrue(
            self.division.pairings.filter(round=1)
            .filter(models.Q(first=late) | models.Q(second=late))
            .exists()
        )

    def test_resetting_a_draft_round_says_there_is_nothing_to_reset(self):
        response = self.client.post(
            reverse("unpublish_round", kwargs=self.division.slug_kwargs()),
            {"round": 2, "reset": "1"},
            follow=True,
        )
        self.assertContains(response, "nothing to reset")
        self.assertFalse(
            self.division.tournament.events.filter(event_type="round_reset").exists()
        )

    def test_status_refresh_does_not_publish_a_draft(self):
        draft = self.division.round_pairings_set.filter(
            status=RoundPairings.DRAFT
        ).first()
        if draft is None:
            draft = RoundPairings.objects.create(division=self.division, round=2)
        draft.update_status()
        draft.refresh_from_db()
        self.assertEqual(draft.status, RoundPairings.DRAFT)


class CompletedRoundResetReplayTests(LoggedTournamentMixin, TestCase):
    def test_forfeit_clear_and_republish_replays_with_matching_digests(self):
        from tournaments.events import division_digest
        from tournaments.replay import events_from_tournament, replay

        tournament, division = self._build_logged_tournament()
        for pairing in list(division.pairings.filter(round=1)):
            forfeit_game(
                tournament,
                self.owner,
                {
                    "division": division.name,
                    "round": 1,
                    "player": pairing.first.key,
                },
            )
        response = self._post_json("division_edit_results", division, {"rows": []})
        self.assertEqual(response.status_code, 200)
        self.client.post(
            reverse("unpublish_round", kwargs=division.slug_kwargs()), {"round": 1}
        )
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        self.client.post(
            reverse("publish_round", kwargs=division.slug_kwargs()), {"round": 1}
        )
        recorded = division_digest(division)
        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)
        self.assertEqual(ctx.drift, [])

    def test_reset_with_played_results_replays_exactly(self):
        from tournaments.commands import reset_round, publish_round
        from tournaments.events import division_digest
        from tournaments.replay import events_from_tournament, replay

        tournament, division = self._build_logged_tournament()
        pairing = division.pairings.filter(round=1).first()
        response = self._post_json(
            "division_edit_results",
            division,
            {
                "rows": [
                    {
                        "round": 1,
                        "winner": pairing.first_id,
                        "loser": pairing.second_id,
                        "winner_score": 400,
                        "loser_score": 350,
                        "winner_started": True,
                    }
                ]
            },
        )
        self.assertEqual(response.status_code, 200)
        reset_round(tournament, self.owner, {"division": division.name, "round": 1})
        regenerate_pairings(division)
        publish_round(tournament, self.owner, {"division": division.name, "round": 1})
        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(
            division_digest(ctx.tournament.divisions.get()), division_digest(division)
        )
        self.assertEqual(ctx.drift, [])
