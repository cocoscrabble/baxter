"""Phase 1 event-log tests: the state digest and the recorder."""

from django.test import TestCase
from django.urls import reverse

from tournaments.events import division_digest, division_state, record_event
from tournaments.models import (
    Division,
    Entrant,
    Pairing,
    Player,
    ResultSlip,
    RoundPairings,
)
from tournaments.tests.test_models import setUpTournament


class DivisionDigestTests(TestCase):
    def setUp(self):
        setUpTournament(self)
        self.division.entrants.all().delete()
        self.filler = Player.objects.create(
            name="Filler", player_number="900", rating=1000
        )

    def _build_state(self, division):
        """A small finished round: two entrants, one pairing, one result."""
        e1 = Entrant.enter(division, self.player1, 1)
        e2 = Entrant.enter(division, self.player2, 2)
        rp = RoundPairings.objects.create(
            division=division, round=1, status=RoundPairings.FINISHED
        )
        pairing = Pairing.objects.create(
            division=division,
            round=1,
            round_pairings=rp,
            first=e1,
            second=e2,
            table=1,
        )
        ResultSlip.objects.create(
            division=division,
            round=1,
            pairing=pairing,
            winner=e1,
            winner_score=450,
            loser=e2,
            loser_score=380,
            winner_started=True,
        )

    def _churn_pks(self):
        # Create and delete rows so the auto-increment sequences advance, giving
        # the next-built division higher pks for the same logical state.
        for i in range(5):
            junk = Division.objects.create(name=f"junk{i}", tournament=self.tournament)
            Entrant.objects.create(division=junk, player=self.filler, number=1)
            junk.delete()

    def test_digest_is_stable_across_pk_renumbering(self):
        d1 = Division.objects.create(name="A", tournament=self.tournament)
        self._build_state(d1)
        digest1 = division_digest(d1)

        self._churn_pks()

        d2 = Division.objects.create(name="B", tournament=self.tournament)
        self._build_state(d2)
        digest2 = division_digest(d2)

        # Same logical state, different pks (and even different division name,
        # which the digest excludes) -> identical digest.
        self.assertEqual(digest1, digest2)
        self.assertNotEqual(d1.entrants.first().pk, d2.entrants.first().pk)

    def test_digest_changes_with_state(self):
        d1 = Division.objects.create(name="A", tournament=self.tournament)
        self._build_state(d1)
        before = division_digest(d1)
        # Withdraw an entrant -> state (and digest) changes.
        e = d1.entrants.get(player=self.player1)
        e.dropped = True
        e.save(update_fields=["dropped"])
        self.assertNotEqual(before, division_digest(d1))

    def test_state_is_pk_free_and_keyed_on_the_player_number(self):
        d1 = Division.objects.create(name="A", tournament=self.tournament)
        self._build_state(d1)
        state = division_state(d1)
        alice, bob = self.player1.player_number, self.player2.player_number
        # number (the seed), key, dropped, then registration state. No rating:
        # ratings only set the seeds (v3); v2 still carried it.
        self.assertEqual(
            state["entrants"],
            [
                [1, alice, False, False, False, False],
                [2, bob, False, False, False, False],
            ],
        )
        self.assertEqual(
            division_state(d1, version=2)["entrants"][0],
            [1, alice, False, self.player1.rating, "coco", False, False, False],
        )
        self.assertEqual(len(state["results"]), 1)
        self.assertEqual(state["results"][0][1], alice)  # winner by number

    def test_version_1_state_is_still_reproducible(self):
        """The backfill migration needs the old vocabulary to verify against."""
        d1 = Division.objects.create(name="A", tournament=self.tournament)
        self._build_state(d1)
        state = division_state(d1, version=1)
        # Exactly three elements — not the v2 tuple truncated. The backfill
        # verifies against digests recorded before the registration columns
        # existed, so anything extra here makes every one of them fail.
        self.assertEqual(state["entrants"], [[1, "Alice", False], [2, "Bob", False]])
        self.assertEqual(state["results"][0][1], "Alice")
        self.assertNotEqual(division_digest(d1), division_digest(d1, version=1))


class RecordEventTests(TestCase):
    def setUp(self):
        setUpTournament(self)

    def test_seq_increments_per_tournament(self):
        e1 = record_event(self.tournament, "division_created", {"name": "X"})
        e2 = record_event(self.tournament, "division_created", {"name": "Y"})
        self.assertEqual([e1.seq, e2.seq], [1, 2])
        self.assertEqual(self.tournament.events.count(), 2)

    def test_unknown_event_type_rejected(self):
        with self.assertRaises(ValueError):
            record_event(self.tournament, "not_a_real_type", {})
        self.assertEqual(self.tournament.events.count(), 0)

    def test_metadata_stored(self):
        e = record_event(
            self.tournament,
            "result_added",
            {"round": 1},
            actor=self.owner,
            actor_session="hashed",
            division=self.division,
            digest="deadbeef",
        )
        self.assertEqual(e.actor, self.owner)
        self.assertEqual(e.actor_session, "hashed")
        self.assertEqual(e.division, self.division)
        self.assertEqual(e.digest, "deadbeef")


class CrudCommandTests(TestCase):
    """Phase 2 (CRUD cluster): the tournament/division lifecycle commands log."""

    def setUp(self):
        setUpTournament(self)

    def test_create_tournament_logs_with_default_division_seed(self):
        from tournaments.commands import create_tournament

        t = create_tournament(
            None,
            self.owner,
            {
                "name": "Nationals",
                "location": "Reno",
                "start_date": "2026-08-01",
                "editors": [],
            },
        )
        event = t.events.get()
        self.assertEqual(event.event_type, "tournament_created")
        self.assertEqual(event.payload["name"], "Nationals")
        self.assertEqual(event.actor, self.owner)
        # The default division and its seed are recorded so replay reproduces
        # the same random-strategy pairings.
        self.assertEqual(t.divisions.count(), 1)
        self.assertIn("pairing_seed", event.payload["default_division"])
        div = t.divisions.get()
        self.assertEqual(
            div.settings.pairing_seed, event.payload["default_division"]["pairing_seed"]
        )

    def test_create_division_records_seed(self):
        from tournaments.commands import create_division

        div = create_division(self.tournament, self.owner, {"name": "Novice"})
        event = self.tournament.events.get()
        self.assertEqual(event.event_type, "division_created")
        self.assertEqual(event.division, div)
        self.assertEqual(event.payload["pairing_seed"], div.settings.pairing_seed)

    def test_rename_and_delete_log_events(self):
        from tournaments.commands import delete_division, rename_division

        rename_division(
            self.tournament,
            self.owner,
            {"old_name": "Open", "new_name": "Championship"},
        )
        delete_division(self.tournament, self.owner, {"name": "Championship"})
        types = list(
            self.tournament.events.order_by("seq").values_list("event_type", flat=True)
        )
        self.assertEqual(types, ["division_renamed", "division_deleted"])

    def test_noop_publish_records_no_event(self):
        # A command that validates to a no-op (nothing to publish) records
        # nothing, via EventResult(record=False).
        from tournaments.commands import publish_all_rounds

        publish_all_rounds(self.tournament, self.owner, {"division": "Open"})
        self.assertEqual(self.tournament.events.count(), 0)


class WriteGuardTests(TestCase):
    """The opt-in strict write guard catches mutations that skip a command."""

    def setUp(self):
        setUpTournament(self)

    def test_bare_write_raises_under_strict_guard(self):
        from tournaments.events import strict_write_guard

        with self.assertRaises(RuntimeError):
            with strict_write_guard():
                Division.objects.create(name="Loose", tournament=self.tournament)

    def test_command_write_allowed_under_strict_guard(self):
        from tournaments.commands import create_division
        from tournaments.events import strict_write_guard

        with strict_write_guard():
            create_division(self.tournament, self.owner, {"name": "Novice"})
        self.assertTrue(self.tournament.divisions.filter(name="Novice").exists())

    def test_derived_write_allowed_under_strict_guard(self):
        from tournaments.events import derived_writes, strict_write_guard

        newcomer = Player.objects.create(name="Zed", player_number="777", rating=1200)
        with strict_write_guard(), derived_writes():
            Entrant.objects.create(division=self.division, player=newcomer, number=99)
        self.assertTrue(self.division.entrants.filter(number=99).exists())


class GridEventTests(TestCase):
    """A grid save records an event with a pk-free (name-based) payload."""

    def setUp(self):
        setUpTournament(self)
        self.division.entrants.all().delete()

    def test_entrants_grid_save_logs_portable_rows(self):
        import json

        self.client.login(username="owner", password="testpass123")
        url = reverse("division_entrants_edit", kwargs=self.division.slug_kwargs())
        payload = {
            "rows": [
                {"number": 1, "player": self.player1.pk, "dropped": False},
                {"number": 2, "player": self.player2.pk, "dropped": False},
            ]
        }
        response = self.client.post(
            url, json.dumps(payload), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        event = self.tournament.events.get()
        self.assertEqual(event.event_type, "entrants_saved")
        self.assertEqual(event.division, self.division)
        self.assertEqual(event.actor, self.owner)
        # Two entrants into an empty division: the save is logged as what it
        # changed, so both are additions.
        added = event.payload["added"]
        self.assertEqual(
            (len(added), event.payload["changed"], event.payload["removed"]),
            (2, [], []),
        )
        # Players are recorded by number, not pk — and the name rides along so
        # a replay into a fresh database can create them.
        self.assertEqual(
            {row["player"] for row in added},
            {self.player1.player_number, self.player2.player_number},
        )
        self.assertEqual({row["name"] for row in added}, {"Alice", "Bob"})


class GridDeltaEventTests(TestCase):
    """A grid save is logged as what it changed, not as the whole grid.

    The log is an audit trail before it is a replay input: "Cheryl's score went
    from 420 to 402" is the line a director needs, and it was buried in a
    payload that repeated every result in the division on every save.
    """

    def setUp(self):
        setUpTournament(self)
        # Start empty, so the first save is the two additions and every save
        # after it is a real edit.
        self.division.entrants.all().delete()
        self.url = reverse("division_entrants_edit", kwargs=self.division.slug_kwargs())
        self.client.login(username="owner", password="testpass123")

    def rows(self, edits=None):
        """The grid's two rows, with ``edits`` ({player pk: {field: value}})
        applied — one director's edit to one row."""
        edits = edits or {}
        rows = [
            {
                "number": 1,
                "player": self.player1.pk,
                "dropped": False,
                "rating": 1600,
                "tentative": False,
                "paid": False,
                "playing_up": False,
            },
            {
                "number": 2,
                "player": self.player2.pk,
                "dropped": False,
                "rating": 1500,
                "tentative": False,
                "paid": False,
                "playing_up": False,
            },
        ]
        return [{**r, **edits.get(r["player"], {})} for r in rows]

    def save(self, rows):
        import json

        response = self.client.post(
            self.url, json.dumps({"rows": rows}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200, response.content)

    def saves(self):
        return self.tournament.events.filter(event_type="entrants_saved")

    def test_a_save_that_changes_nothing_records_nothing(self):
        self.save(self.rows())
        before = self.saves().count()
        self.save(self.rows())
        self.assertEqual(self.saves().count(), before)

    def test_only_the_changed_row_is_recorded(self):
        self.save(self.rows())
        self.save(self.rows({self.player2.pk: {"paid": True}}))
        payload = self.saves().last().payload
        self.assertEqual((payload["added"], payload["removed"]), ([], []))
        change = payload["changed"][0]
        self.assertEqual(len(payload["changed"]), 1)
        self.assertEqual(change["from"]["player"], self.player2.player_number)
        self.assertEqual((change["from"]["paid"], change["to"]["paid"]), (False, True))

    def test_a_removed_row_is_recorded_whole(self):
        self.save(self.rows())
        self.save([r for r in self.rows() if r["player"] != self.player2.pk])
        payload = self.saves().last().payload
        self.assertEqual(
            [r["player"] for r in payload["removed"]], [self.player2.player_number]
        )
        self.assertEqual((payload["added"], payload["changed"]), ([], []))

    def test_the_activity_line_says_what_changed(self):
        from tournaments.event_display import describe_event

        self.save(self.rows())
        self.save(self.rows({self.player1.pk: {"paid": True}}))
        self.assertIn("1 changed", describe_event(self.saves().last()))
        self.assertIn("2 added", describe_event(self.saves().first()))


class ActivityDescriptionTests(TestCase):
    """The activity feed reads in names, whichever vocabulary the payload uses."""

    def setUp(self):
        setUpTournament(self)

    def _describe(self, payload):
        from tournaments.event_display import describe_event

        event = record_event(self.tournament, "fixed_pairing_added", payload)
        return describe_event(event)

    def test_a_v2_payload_resolves_numbers_to_names(self):
        text = self._describe(
            {
                "division": "D",
                "round": 3,
                "player1": self.player1.player_number,
                "player2": self.player2.player_number,
            }
        )
        self.assertIn(self.player1.name, text)
        self.assertIn(self.player2.name, text)
        self.assertNotIn(self.player1.player_number, text)

    def test_a_v1_payload_still_reads_correctly(self):
        text = self._describe(
            {"division": "D", "round": 3, "name1": "Alice", "name2": "Bob"}
        )
        self.assertIn("Alice", text)
        self.assertIn("Bob", text)
