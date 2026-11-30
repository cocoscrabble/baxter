"""The director's Player tab (tournaments/player_history.py)."""

from django.test import TestCase
from django.urls import reverse

from tournaments.models import Entrant, Player, ResultSlip
from tournaments.player_history import player_history

from .test_views import setUpTournament


class PlayerHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setUpTournament(cls)
        cls.entrant3 = Entrant.objects.create(
            division=cls.division,
            player=Player.objects.create(name="Cara", player_number="003", rating=1400),
            number=3,
        )
        cls.entrant4 = Entrant.objects.create(
            division=cls.division,
            player=Player.objects.create(name="Dan", player_number="004", rating=1300),
            number=4,
        )
        cls.url = reverse("division_player", kwargs=cls.division.slug_kwargs())

    def _game(self, round, winner, loser, winner_score, loser_score, started=True):
        return ResultSlip.objects.create(
            division=self.division,
            round=round,
            winner=winner,
            loser=loser,
            winner_score=winner_score,
            loser_score=loser_score,
            winner_started=started,
        )

    def test_rounds_carry_the_running_record_from_the_players_side(self):
        a, b, c = self.entrant1, self.entrant2, self.entrant3
        bye = self.division.bye_entrant()
        self._game(1, a, b, 400, 350)
        self._game(2, c, a, 420, 300)  # c started, so a went second
        self._game(3, a, bye, 50, 0)
        self._game(4, bye, a, 100, 0)  # a forfeit: the bye wins it
        rounds, _ = player_history(self.division, a)
        self.assertEqual(
            [(r.round, r.kind, r.result, r.spread, r.record) for r in rounds],
            [
                (1, "game", "W", 50, "1-0"),
                (2, "game", "L", -120, "1-1"),
                (3, "bye", "W", 50, "2-1"),
                (4, "forfeit", "L", -100, "2-2"),
            ],
        )
        self.assertEqual(rounds[1].opponent, c)
        self.assertEqual([r.started for r in rounds[:2]], [True, False])
        self.assertEqual(rounds[-1].total_spread, -120)

    def test_opponents_most_played_first_then_most_recent_then_the_unmet(self):
        a, b, c, d = self.entrant1, self.entrant2, self.entrant3, self.entrant4
        self._game(1, a, d, 400, 350)
        self._game(2, c, a, 420, 300)
        self._game(3, a, d, 410, 400)
        self._game(4, a, c, 410, 400)
        self._game(5, a, d, 410, 400)
        rounds_only = [o.rounds for o in player_history(self.division, a)[1]]
        self.assertEqual(rounds_only, [[1, 3, 5], [2, 4], []])
        self._game(6, a, c, 410, 400)
        self._game(7, b, a, 410, 400)
        _, opponents = player_history(self.division, a)
        # c and d have met a three times each; c more recently. b once.
        self.assertEqual(
            [(o.entrant, o.games) for o in opponents], [(c, 3), (d, 3), (b, 1)]
        )
        self.assertEqual(opponents[0].record, "2-1")

    def test_page_is_editor_only(self):
        self.client.login(username="other", password="testpass123")
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_page_shows_the_chosen_player(self):
        self._game(1, self.entrant1, self.entrant2, 400, 350)
        self.client.login(username="owner", password="testpass123")
        response = self.client.get(self.url, {"player": self.player2.player_number})
        self.assertEqual(response.context["entrant"], self.entrant2)
        self.assertContains(response, "opponent-unplayed")
        self.assertEqual(self.client.get(self.url, {"player": "9999"}).status_code, 404)

    def test_entrants_and_standings_link_to_it_for_editors_only(self):
        self._game(1, self.entrant1, self.entrant2, 400, 350)
        link = f"{self.url}?player={self.player1.player_number}"
        kwargs = self.division.slug_kwargs()
        for name in ("division_entrants", "division_standings"):
            page = reverse(name, kwargs=kwargs)
            self.client.logout()
            self.assertNotContains(self.client.get(page), link)
            self.client.login(username="owner", password="testpass123")
            self.assertContains(self.client.get(page), link)
