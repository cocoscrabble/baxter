"""The public read-only API, phase 1 (plans/PLAN_PUBLIC_API.md).

What matters: it shows exactly what a logged-out visitor sees and nothing more
(no test tournaments, no test divisions, no private entrant fields); its
standings agree with the standings page; it says when something changed, so a
consumer polling it never misses an update; and its documents keep the shape
they promise.
"""

import json
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tournaments.fake_tournament import create_fake_tournament
from tournaments.models import Division, Player, ResultSlip, TournamentEvent
from tournaments.views.division import division_standings
from users.models import User

INDEX_KEYS = {"schema", "generated_at", "tournaments"}
INDEX_ROW_KEYS = {
    "id",
    "name",
    "location",
    "start_date",
    "end_date",
    "status",
    "last_modified",
    "url",
    "html_url",
    "ratings",
}
DOC_KEYS = {
    "schema",
    "generated_at",
    "id",
    "name",
    "location",
    "start_date",
    "end_date",
    "director",
    "status",
    "last_modified",
    "entrant_count",
    "division_count",
    "divisions",
    "ratings",
}
DIVISION_KEYS = {
    "id",
    "name",
    "ratings",
    "rounds_scheduled",
    "rounds_completed",
    "players",
    "games",
}
PLAYER_KEYS = {
    "rank",
    "seed",
    "player",
    "name",
    "provisional",
    "withdrawn",
    "wins",
    "losses",
    "ties",
    "byes",
    "forfeits",
    "spread",
    "pre_rating",
    "rating_source",
    "post_rating",
    "performance_rating",
    "was_unrated",
}


class ApiFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="td-api", password="pw", email="td@example.com"
        )
        Player.objects.bulk_create(
            [
                Player(
                    name=f"Player {i}",
                    player_number=f"{100 + i:04d}",
                    rating=1900 - 20 * i,
                    is_provisional=False,
                )
                for i in range(12)
            ]
        )
        # A real tournament (the fake tool, with the flag cleared), seven
        # players so there are byes, its last scheduled round still unplayed.
        cls.division = create_fake_tournament(cls.owner, 7, 4, name="Open Champs")
        cls.tournament = cls.division.tournament
        cls.tournament.is_fake = False
        cls.tournament.save()
        # A test division inside it, and a whole test tournament: never shown.
        cls.hidden_division = Division.objects.create(
            tournament=cls.tournament, name="Practice", is_test=True
        )
        cls.fake = create_fake_tournament(
            cls.owner, 4, 2, name="Sandbox Cup"
        ).tournament

    def get(self, url, **headers):
        return self.client.get(url, headers=headers)

    def index(self, **params):
        response = self.client.get(reverse("api_v1:tournaments"), params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def document(self):
        response = self.get(
            reverse("api_v1:tournament", args=[self.tournament.public_id])
        )
        self.assertEqual(response.status_code, 200)
        return response.json()


class IndexTests(ApiFixture):
    def test_shape_and_visibility(self):
        doc = self.index()
        self.assertEqual(set(doc), INDEX_KEYS)
        self.assertEqual(doc["schema"], "baxter.tournaments/1")
        (row,) = doc["tournaments"]  # the test tournament is not there
        self.assertEqual(set(row), INDEX_ROW_KEYS)
        self.assertEqual(row["id"], self.tournament.public_id)
        self.assertEqual(row["status"], "in_progress")  # a round is still to play
        self.assertTrue(
            row["url"].endswith(f"/api/v1/tournaments/{self.tournament.public_id}/")
        )
        self.assertTrue(row["url"].startswith("http"))

    def test_date_filters(self):
        start = self.tournament.start_date
        self.assertEqual(
            len(self.index(start_after=start.isoformat())["tournaments"]), 1
        )
        later = (start + timedelta(days=1)).isoformat()
        self.assertEqual(self.index(start_after=later)["tournaments"], [])
        earlier = (start - timedelta(days=1)).isoformat()
        self.assertEqual(self.index(start_before=earlier)["tournaments"], [])

    def test_modified_since_catches_a_change_to_an_old_tournament(self):
        """The heads-up: a consumer polling with its last poll time sees an
        older tournament again once anything in it changes."""
        from tournaments.commands import rename_division

        cutoff = timezone.now()
        self.assertEqual(
            self.index(modified_since=cutoff.isoformat())["tournaments"], []
        )
        # Any logged change counts; a rename is one.
        rename_division(
            self.tournament,
            self.owner,
            {"old_name": self.division.name, "new_name": "Main Division"},
        )
        self.assertTrue(TournamentEvent.objects.filter(created_at__gt=cutoff).exists())
        (row,) = self.index(modified_since=cutoff.isoformat())["tournaments"]
        self.assertEqual(row["id"], self.tournament.public_id)

    def test_bad_parameters_are_a_400(self):
        for params in (
            {"start_after": "29/11/2026"},
            {"modified_since": "yesterday"},
            {"modified_since": "2026-11-29T00:00:00"},  # no zone
        ):
            with self.subTest(params):
                response = self.client.get(reverse("api_v1:tournaments"), params)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json())


class DocumentTests(ApiFixture):
    def test_shape(self):
        doc = self.document()
        self.assertEqual(set(doc), DOC_KEYS)
        self.assertEqual(doc["schema"], "baxter.tournament/1")
        (division,) = doc["divisions"]  # the test division is not there
        self.assertEqual(set(division), DIVISION_KEYS)
        self.assertEqual(division["id"], self.division.public_id)
        for p in division["players"]:
            self.assertEqual(set(p), PLAYER_KEYS)
        self.assertEqual(doc["division_count"], 1)
        self.assertEqual(doc["entrant_count"], 7)

    def test_standings_match_the_standings_page(self):
        through = self.division.current_round()
        page = division_standings(self.division, through)
        (division,) = self.document()["divisions"]
        self.assertEqual(
            [
                (p["rank"], p["player"], p["wins"], p["losses"], p["ties"], p["spread"])
                for p in division["players"]
            ],
            [(p.rank, p.key, p.wins, p.losses, p.ties, p.spread) for p in page],
        )

    def test_games_once_each_byes_with_no_opponent(self):
        (division,) = self.document()["divisions"]
        through = self.division.current_round()
        slips = ResultSlip.objects.filter(division=self.division, round__lte=through)
        self.assertEqual(len(division["games"]), slips.count())
        byes = [g for g in division["games"] if g["kind"] == "bye"]
        self.assertTrue(byes)  # seven players: one sits out every round
        for g in byes:
            self.assertIsNotNone(g["first"]["player"])
            self.assertEqual(g["second"], {"player": None, "score": 0})
        by_player = {p["player"]: p for p in division["players"]}
        self.assertEqual(sum(p["byes"] for p in by_player.values()), len(byes))

    def test_no_future_byes(self):
        """A bye printed for a round not yet played is not a result yet."""
        (division,) = self.document()["divisions"]
        through = self.division.current_round()
        self.assertTrue(all(g["round"] <= through for g in division["games"]))

    def test_nothing_private_leaks(self):
        entrant = self.division.entrants.first()
        entrant.paid = True
        entrant.payment_note = "PAID-IN-CASH-SECRET"
        entrant.tentative = True
        entrant.save()
        body = self.get(
            reverse("api_v1:tournament", args=[self.tournament.public_id])
        ).content.decode()
        for secret in (
            "PAID-IN-CASH-SECRET",
            "td@example.com",
            "td-api",
            "paid",
            "tentative",
            f'"id": {self.tournament.pk}',
        ):
            self.assertNotIn(secret, body)

    def test_hidden_and_unknown_are_the_same_404(self):
        for public_id in (self.fake.public_id, "t_00000000", "nonsense"):
            with self.subTest(public_id):
                response = self.get(reverse("api_v1:tournament", args=[public_id]))
                self.assertEqual(response.status_code, 404)

    def test_between_rounds_is_not_finished(self):
        """Every published round finished, the last not yet paired: a live
        event between rounds, not a finished one."""
        self.assertEqual(self.document()["status"], "in_progress")

    def test_finished_once_every_scheduled_round_is(self):
        from tournaments.models import RoundPairings

        settings = self.division.settings
        played = set(
            RoundPairings.objects.filter(division=self.division).values_list(
                "round", flat=True
            )
        )
        settings.round_pairings = [
            r for r in settings.round_pairings if r["round"] in played
        ]
        settings.save()
        self.assertEqual(self.document()["status"], "finished")

    def test_finished_once_submitted_even_if_cut_short(self):
        from tournaments.models import RatingSubmission

        RatingSubmission.objects.create(tournament=self.tournament, document={})
        self.assertEqual(self.document()["status"], "finished")


class HttpTests(ApiFixture):
    def test_an_unchanged_document_is_a_304(self):
        url = reverse("api_v1:tournament", args=[self.tournament.public_id])
        first = self.get(url)
        self.assertIn("Last-Modified", first)
        again = self.get(url, **{"If-None-Match": first["ETag"]})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b"")

    def test_a_change_changes_the_etag(self):
        url = reverse("api_v1:tournament", args=[self.tournament.public_id])
        tag = self.get(url)["ETag"]
        slip = ResultSlip.objects.filter(division=self.division).first()
        slip.winner_score += 10
        slip.save()
        self.assertEqual(self.get(url, **{"If-None-Match": tag}).status_code, 200)

    def test_cors_and_json(self):
        response = self.get(reverse("api_v1:tournaments"))
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertEqual(response["Content-Type"], "application/json")
        json.loads(response.content)

    def test_get_only(self):
        self.assertEqual(
            self.client.post(reverse("api_v1:tournaments")).status_code, 405
        )

    def test_queries_do_not_grow_with_the_field(self):
        url = reverse("api_v1:tournament", args=[self.tournament.public_id])
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as small:
            self.get(url)
        bigger = create_fake_tournament(self.owner, 11, 4, name="Bigger Open")
        bigger.tournament.is_fake = False
        bigger.tournament.save()
        with CaptureQueriesContext(connection) as large:
            self.get(reverse("api_v1:tournament", args=[bigger.tournament.public_id]))
        self.assertLessEqual(
            len(large.captured_queries), len(small.captured_queries) + 5
        )


class RatingsTests(ApiFixture):
    """Official once cocodb has rated a division, projected until then."""

    def official(self, **result):
        from tournaments.models import OfficialRatings, OfficialResult

        ratings = OfficialRatings.objects.create(
            division=self.division,
            filename="open-champs-d1",
            results_sha256="a" * 64,
            updated_at=timezone.now() + timedelta(minutes=5),
        )
        for e in self.division.entrants.select_related("player"):
            OfficialResult.objects.create(
                official=ratings,
                player_number=e.key,
                name=e.player.name,
                old_rating=e.rating + 1,
                new_rating=e.rating + 20,
                old_deviation=80,
                new_deviation=78,
                games=3,
                wins=2,
                losses=1,
                spread=100,
                performance=e.rating + 60,
            )
        return ratings

    def test_projected_until_rated(self):
        from tournaments.live_ratings import project_ratings

        doc = self.document()
        self.assertEqual(doc["ratings"], "projected")
        (division,) = doc["divisions"]
        self.assertEqual(division["ratings"], {"status": "projected"})
        projections = project_ratings(self.division)
        for p in division["players"]:
            self.assertEqual(set(p), PLAYER_KEYS)
            projection = projections[p["player"]]
            self.assertEqual(p["post_rating"], projection.new_rating)
            self.assertEqual(p["performance_rating"], projection.performance)

    def test_official_once_rated(self):
        self.official()
        doc = self.document()
        self.assertEqual(doc["ratings"], "official")
        (division,) = doc["divisions"]
        self.assertEqual(division["ratings"]["status"], "official")
        self.assertEqual(division["ratings"]["source"], "open-champs-d1")
        self.assertTrue(
            division["ratings"]["url"].endswith("/ratings/tournament/open-champs-d1/")
        )
        for p in division["players"]:
            self.assertEqual(set(p), PLAYER_KEYS | {"official_pre_rating"})
            self.assertEqual(p["official_pre_rating"], p["pre_rating"] + 1)
            self.assertEqual(p["post_rating"], p["pre_rating"] + 20)
            self.assertEqual(p["performance_rating"], p["pre_rating"] + 60)

    def test_official_ratings_arriving_count_as_a_change(self):
        cutoff = timezone.now()
        self.assertEqual(
            self.index(modified_since=cutoff.isoformat())["tournaments"], []
        )
        self.official()
        (row,) = self.index(modified_since=cutoff.isoformat())["tournaments"]
        self.assertEqual(row["ratings"], "official")

    def test_withdrawn_goes_back_to_projected(self):
        ratings = self.official()
        ratings.results.all().delete()
        ratings.filename = ""
        ratings.save()
        self.assertEqual(
            self.document()["divisions"][0]["ratings"]["status"], "projected"
        )

    def test_partial(self):
        self.official()
        second = Division.objects.create(tournament=self.tournament, name="Second")
        # A second public division with no official ratings yet.
        from tournaments.models import Entrant

        Entrant.enter(second, Player.objects.first(), 1)
        self.assertEqual(self.document()["ratings"], "partial")


class DirectorAndDatesTests(ApiFixture):
    def test_a_one_day_event_ends_on_its_start_date(self):
        doc = self.document()
        self.assertEqual(doc["end_date"], doc["start_date"])
        self.assertEqual(doc["director"], "")

    def test_director_and_end_date_are_published(self):
        self.tournament.director = "Ada Director"
        self.tournament.end_date = self.tournament.start_date + timedelta(days=2)
        self.tournament.save()
        doc = self.document()
        self.assertEqual(doc["director"], "Ada Director")
        self.assertEqual(doc["end_date"], self.tournament.end_date.isoformat())
        (row,) = self.index()["tournaments"]
        self.assertEqual(row["end_date"], self.tournament.end_date.isoformat())


PLAYERS_ROW_KEYS = {
    "player_number",
    "name",
    "provisional",
    "rating",
    "deviation",
    "career_games",
    "last_played",
    "wespa_rating",
}


class PlayersTests(ApiFixture):
    def players(self):
        response = self.get(reverse("api_v1:players"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        return response.json()

    def test_shape(self):
        doc = self.players()
        self.assertEqual(set(doc), {"schema", "generated_at", "players"})
        self.assertEqual(doc["schema"], "baxter.players/1")
        for row in doc["players"]:
            self.assertEqual(set(row), PLAYERS_ROW_KEYS)
        numbers = [r["player_number"] for r in doc["players"]]
        self.assertEqual(numbers, sorted(numbers))

    def test_the_bye_is_never_a_player(self):
        from tournaments.models import BYE_PLAYER_NUMBER

        Player.get_bye()
        numbers = {r["player_number"] for r in self.players()["players"]}
        self.assertNotIn(BYE_PLAYER_NUMBER, numbers)

    def test_guests_only_if_they_played_somewhere_public(self):
        from tournaments.models import Entrant

        public_guest = Player.objects.create(
            name="Desk Guest", player_number="T-1", rating=0, is_provisional=True
        )
        Entrant.enter(self.division, public_guest, 99)
        test_guest = Player.objects.create(
            name="Made Up", player_number="T-2", rating=0, is_provisional=True
        )
        Entrant.enter(self.hidden_division, test_guest, 1)
        sandbox_guest = Player.objects.create(
            name="Sandbox Guest", player_number="T-3", rating=0, is_provisional=True
        )
        Entrant.enter(self.fake.divisions.first(), sandbox_guest, 99)
        rows = {r["player_number"]: r for r in self.players()["players"]}
        self.assertTrue(rows["T-1"]["provisional"])
        self.assertNotIn("T-2", rows)
        self.assertNotIn("T-3", rows)

    def test_no_coco_rating_is_null(self):
        Player.objects.create(name="Unrated", player_number="0999", rating=0)
        rows = {r["player_number"]: r for r in self.players()["players"]}
        self.assertIsNone(rows["0999"]["rating"])
        self.assertEqual(rows["0100"]["rating"], 1900)

    def test_an_unchanged_list_is_a_304(self):
        url = reverse("api_v1:players")
        tag = self.get(url)["ETag"]
        self.assertEqual(self.get(url, **{"If-None-Match": tag}).status_code, 304)


class DocsTests(ApiFixture):
    def test_the_api_documents_itself(self):
        response = self.get(reverse("api_v1:docs"))
        self.assertContains(response, "Baxter public API")
        self.assertContains(response, reverse("api_v1:tournaments"))
        self.assertContains(response, "modified_since")

    def test_linked_from_the_tournament_list(self):
        response = self.get(reverse("tournament_list"))
        self.assertContains(response, reverse("api_v1:docs"))
