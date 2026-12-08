"""Removing an entrant before any game is played, even after a round has been
published: a registration fix, not a mid-tournament withdrawal."""

from django.test import TestCase
from django.urls import reverse

from tournaments.events import division_digest
from tournaments.models import ResultSlip, RoundPairings
from tournaments.replay import events_from_tournament, replay
from tournaments.tests.test_replay import LoggedTournamentMixin


class RemoveBeforePlayTests(LoggedTournamentMixin, TestCase):
    def _rows(self, division, without=()):
        return {
            "rows": [
                {"number": e.number, "player": e.player_id, "dropped": e.dropped}
                for e in division.entrants.order_by("number")
                if e.player_id not in without
            ]
        }

    def _remove(self, division, player):
        return self._post_json(
            "division_entrants_edit", division, self._rows(division, {player.pk})
        )

    def test_page_warns_that_published_rounds_will_be_unpublished(self):
        _, division = self._build_logged_tournament()
        page = self.client.get(
            reverse("division_entrants_edit", kwargs=division.slug_kwargs())
        )
        self.assertContains(page, "can still be removed here")
        self.assertContains(page, 'id="printed-rounds"')

    def test_removal_unpublishes_and_says_so(self):
        _, division = self._build_logged_tournament()
        self.assertTrue(division.under_way())

        response = self._remove(division, self.players[3])
        self.assertEqual(response.status_code, 200, response.content)

        self.assertFalse(division.entrants.filter(player=self.players[3]).exists())
        self.assertFalse(division.under_way())
        # No board still names the removed player, and the stale drafts went.
        self.assertFalse(division.round_pairings_set.exists())
        self.assertFalse(division.pairings.exists())
        notices = response.json()["notices"]
        self.assertIn("unpublished round(s) 1", notices[0]["text"])
        # Seeds unfroze, so the field is renumbered 1..3.
        self.assertEqual(
            sorted(division.entrants.values_list("number", flat=True)), [1, 2, 3]
        )

    def test_removal_replays(self):
        tournament, division = self._build_logged_tournament()
        self._remove(division, self.players[3])
        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(
            division_digest(ctx.tournament.divisions.get()),
            division_digest(division),
        )

    def test_refused_once_a_game_is_played(self):
        _, division = self._build_logged_tournament()
        game = division.pairings.filter(round=1).exclude(second__player__is_bye=True)[0]
        ResultSlip.objects.create(
            division=division,
            round=1,
            winner=game.first,
            winner_score=400,
            loser=game.second,
            loser_score=300,
            winner_started=True,
        )
        response = self._remove(division, game.first.player)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Withdraw", response.json()["errors"][0])
        self.assertTrue(division.entrants.filter(pk=game.first.pk).exists())
        self.assertEqual(
            division.round_pairings_set.get(round=1).status, RoundPairings.PUBLISHED
        )
        page = self.client.get(
            reverse("division_entrants_edit", kwargs=division.slug_kwargs())
        )
        self.assertNotContains(page, "can still be removed here")
