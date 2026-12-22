"""What-if Explore: the pure explore_pairing function (result truncation,
seedings, actual-result decoration, odd-field bye) and the view (bounds, auth)."""

from datetime import date

from django.test import TestCase
from django.urls import reverse

from tournaments.models import (
    Division,
    DivisionSettings,
    Entrant,
    Player,
    ResultSlip,
    Tournament,
)
from tournaments.whatif import decorate, explore_pairing
from users.models import User


class ExploreBase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="pw")
        self.tournament = Tournament.objects.create(
            name="T", location="x", start_date=date(2026, 1, 1), owner=self.owner
        )
        self.division = Division.objects.create(name="Open", tournament=self.tournament)
        self.ent = {}
        for i, (name, rating) in enumerate(
            [("Alice", 1600), ("Bob", 1500), ("Cara", 1400), ("Dan", 1300)], start=1
        ):
            p = Player.objects.create(name=name, player_number=str(i), rating=rating)
            self.ent[name] = Entrant.objects.create(
                division=self.division, player=p, number=i
            )
        DivisionSettings.objects.create(division=self.division, pairing_seed=0)

    def _slip(self, round_num, winner, loser, ws, ls):
        return ResultSlip.objects.create(
            division=self.division,
            round=round_num,
            winner=self.ent[winner],
            winner_score=ws,
            loser=self.ent[loser],
            loser_score=ls,
            winner_started=True,
        )

    def _pairs(self, target, based_on, strategy="KotH", seed=0):
        # The engine returns player keys; resolve them back to names so the
        # assertions below read as the pairings a director would see.
        names = {
            e.player.player_number: e.player.name
            for e in self.division.entrants.select_related("player")
        }
        return {
            frozenset(
                {
                    names.get(p.first.key, p.first.key),
                    names.get(p.second.key, p.second.key),
                }
            )
            for p in explore_pairing(self.division, target, strategy, based_on, seed)
        }


class ExplorePairingTests(ExploreBase):
    def setUp(self):
        super().setUp()
        # Round 1 played as seeded; round 2 played as some other pairing.
        self._slip(1, "Alice", "Bob", 500, 300)
        self._slip(1, "Cara", "Dan", 450, 400)
        self._slip(2, "Alice", "Dan", 480, 420)
        self._slip(2, "Cara", "Bob", 460, 300)

    def test_round2_whatif_off_round1_ignores_round2_results(self):
        # Exploring round 2 off round 1 must not be influenced by round 2's own
        # slips (they are truncated). Changing a round-2 result leaves it identical.
        before = self._pairs(target=2, based_on=1)
        slip = ResultSlip.objects.get(round=2, winner=self.ent["Alice"])
        slip.winner_score, slip.loser_score = 301, 300  # flip the margin
        slip.save()
        after = self._pairs(target=2, based_on=1)
        self.assertEqual(before, after)
        # And it is not merely reproducing what actually happened in round 2.
        actual_round2 = {frozenset({"Alice", "Dan"}), frozenset({"Cara", "Bob"})}
        self.assertNotEqual(before, actual_round2)

    def test_based_on_zero_pairs_off_seedings(self):
        # KotH off seedings pairs by rating: Alice-Bob, Cara-Dan.
        self.assertEqual(
            self._pairs(target=1, based_on=0),
            {frozenset({"Alice", "Bob"}), frozenset({"Cara", "Dan"})},
        )

    def test_rows_carry_record_and_spread(self):
        # Each row shows the players' record + spread as of the basis round.
        rows = decorate(
            self.division, 2, 1, explore_pairing(self.division, 2, "KotH", 1, 0)
        )
        record = {}
        for r in rows:
            record[r.first] = r.first_record
            record[r.second] = r.second_record
        # Round 1: Alice beat Bob 500-300, Cara beat Dan 450-400.
        self.assertEqual(record["Alice"], "1-0 (+200)")
        self.assertEqual(record["Bob"], "0-1 (-200)")
        self.assertEqual(record["Cara"], "1-0 (+50)")


class ExploreOddFieldTests(ExploreBase):
    def test_odd_field_gets_a_bye_row(self):
        p = Player.objects.create(name="Eve", player_number="5", rating=1200)
        Entrant.objects.create(division=self.division, player=p, number=5)
        rows = decorate(
            self.division, 1, 0, explore_pairing(self.division, 1, "KotH", 0, 0)
        )
        bye_rows = [r for r in rows if r.second == "Bye"]
        self.assertEqual(len(bye_rows), 1)
        self.assertIsNone(bye_rows[0].table)


class ExploreComparisonTests(ExploreBase):
    def setUp(self):
        super().setUp()
        self._slip(1, "Alice", "Bob", 500, 300)
        self._slip(1, "Cara", "Dan", 450, 400)

    def test_mark_common_is_order_insensitive_and_partial(self):
        from tournaments.whatif import ExploreRow, mark_common

        def row(table, a, b):
            # Same string for name and key: what matters here is that
            # mark_common pairs on the keys.
            return ExploreRow(table, a, "", b, "", (), a, b)

        whatif = [row(1, "A", "B"), row(2, "C", "D")]
        actual = [row(1, "B", "A"), row(2, "C", "E")]
        whatif, actual = mark_common(whatif, actual)
        self.assertEqual([r.common for r in whatif], [True, False])  # {A,B} shared
        self.assertEqual([r.common for r in actual], [True, False])

    def test_actual_side_only_for_played_round(self):
        from tournaments.whatif import actual_rows

        self.assertIsNotNone(actual_rows(self.division, 1))
        self.assertIsNone(actual_rows(self.division, 2))  # round 2 not played

    def test_a_player_who_withdrew_later_keeps_their_name(self):
        # Dan played round 1, then withdrew. The actual round 2 side shows the
        # round as it was, so he is named, with his record, not his number.
        from tournaments.whatif import actual_rows

        self._slip(2, "Alice", "Dan", 400, 350)
        self.ent["Dan"].dropped = True
        self.ent["Dan"].save()

        (row,) = [
            r for r in actual_rows(self.division, 2) if "Alice" in (r.first, r.second)
        ]
        self.assertEqual({row.first, row.second}, {"Alice", "Dan"})
        dan_record = row.first_record if row.first == "Dan" else row.second_record
        self.assertTrue(dan_record.startswith("0-1"))

    def test_configured_pairing_for_actual_side(self):
        from tournaments.whatif import configured_pairing

        self.division.settings.round_pairings = [
            {"round": 2, "start_round": 1, "pairing": "Swiss"}
        ]
        self.division.settings.save()
        rp = configured_pairing(self.division, 2)
        self.assertEqual((rp.pairing, rp.start_round), ("Swiss", 1))
        self.assertIsNone(configured_pairing(self.division, 9))

    def test_view_shows_comparison_with_common_marks(self):
        # KotH off seedings reproduces the real round 1, so every pairing is common.
        self.client.force_login(self.owner)
        url = reverse("division_explore", kwargs=self.division.slug_kwargs())
        response = self.client.get(url, {"round": 1, "strategy": "KotH", "based_on": 0})
        self.assertContains(response, "split--halves")
        self.assertContains(response, "Actual")
        self.assertTrue(all(r.common for r in response.context["explore_rows"]))
        self.assertTrue(all(r.common for r in response.context["actual_rows"]))


class ExploreViewTests(ExploreBase):
    def setUp(self):
        super().setUp()
        self._slip(1, "Alice", "Bob", 500, 300)
        self._slip(1, "Cara", "Dan", 450, 400)
        self.url = reverse("division_explore", kwargs=self.division.slug_kwargs())

    def test_editor_only(self):
        # Anonymous is redirected to login.
        self.assertEqual(self.client.get(self.url).status_code, 302)
        # A logged-in non-editor is forbidden.
        User.objects.create_user(username="stranger", password="pw")
        self.client.login(username="stranger", password="pw")
        self.assertIn(self.client.get(self.url).status_code, (302, 403))

    def test_defaults_and_bounds(self):
        self.client.force_login(self.owner)
        # max_round is 1, so target defaults to 1 and based_on to 0 (seedings).
        response = self.client.get(self.url)
        self.assertEqual(response.context["target_round"], 1)
        self.assertEqual(response.context["based_on"], 0)
        # Out-of-range params are clamped: round to max_round+1, based_on < target.
        response = self.client.get(self.url, {"round": 99, "based_on": 99})
        self.assertEqual(response.context["target_round"], 2)  # max_round(1) + 1
        self.assertEqual(response.context["based_on"], 1)

    def test_initial_load_does_not_pair(self):
        # A bare tab visit shows a placeholder and runs no engine pairing.
        self.client.force_login(self.owner)
        response = self.client.get(self.url)
        self.assertFalse(response.context["explored"])
        self.assertEqual(response.context["explore_rows"], [])
        self.assertContains(response, "hit Pair")

    def test_renders_whatif_table(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            self.url, {"round": 2, "strategy": "Swiss", "based_on": 1}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["explored"])
        self.assertContains(response, "What-if")
        self.assertContains(response, "Swiss off round 1 standings")
