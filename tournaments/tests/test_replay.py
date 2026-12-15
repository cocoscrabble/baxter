"""Phase 4 event-log tests: replaying a recorded tournament reproduces it."""

import json

from django.db import models
from django.test import TestCase, tag
from django.urls import reverse

from tournaments.events import division_digest
from tournaments.models import Player, Tournament
from tournaments.replay import events_from_tournament, replay
from users.models import User


class LoggedTournamentMixin:
    """Builds a small tournament through the real views, so every step logs."""

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="pw")
        self.players = [
            Player.objects.create(name=n, player_number=f"00{i}", rating=r)
            for i, (n, r) in enumerate(
                [("Alice", 1600), ("Bob", 1500), ("Cara", 1400), ("Dan", 1300)], 1
            )
        ]
        self.client.force_login(self.owner)

    def _post_json(self, name, division, body):
        return self.client.post(
            reverse(name, kwargs=division.slug_kwargs()),
            json.dumps(body),
            content_type="application/json",
        )

    def _build_logged_tournament(self, players=None):
        """Drive a small tournament through the real views so every step logs."""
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
        division = tournament.divisions.get()  # default "Division 1"

        self._post_json(
            "division_entrants_edit",
            division,
            {
                "rows": [
                    {"number": i + 1, "player": p.pk, "dropped": False}
                    for i, p in enumerate(players or self.players)
                ]
            },
        )
        self._post_json(
            "division_round_pairings",
            division,
            {"blocks": [{"pairing": "KotH", "rounds": 2, "pair_from": 1}]},
        )
        # A Pair Rounds render lazily regenerates the draft pairings, as in real use.
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        # publish reads form/datastar data (not a JSON body).
        self.client.post(
            reverse("publish_round", kwargs=division.slug_kwargs()), {"round": 1}
        )
        return tournament, division


@tag("slow")
class ReplayTests(LoggedTournamentMixin, TestCase):
    def test_replay_reproduces_digest_end_to_end(self):
        tournament, division = self._build_logged_tournament()
        recorded_digest = division_digest(division)
        events = events_from_tournament(tournament)
        self.assertTrue(events)

        # Replay into the same DB creates a fresh tournament; verify every event's
        # recorded digest matches the replayed state.
        ctx = replay(events, verify=True)

        self.assertNotEqual(ctx.tournament.pk, tournament.pk)
        replayed_division = ctx.tournament.divisions.get()
        self.assertEqual(division_digest(replayed_division), recorded_digest)
        # The published round came back with its pairings.
        self.assertEqual(
            replayed_division.round_pairings_set.get(round=1).status,
            division.round_pairings_set.get(round=1).status,
        )

    def test_replay_from_jsonl_export(self):
        from tournaments.events import export_jsonl
        from tournaments.replay import parse_jsonl

        tournament, division = self._build_logged_tournament()
        header, events = parse_jsonl(export_jsonl(tournament))
        self.assertEqual(header["kind"], "header")
        ctx = replay(events, verify=True)
        self.assertEqual(
            division_digest(ctx.tournament.divisions.get()), division_digest(division)
        )

    def test_snapshot_of_prelog_tournament_replays(self):
        from datetime import date

        from tournaments.events import snapshot_existing
        from tournaments.models import (
            Division,
            Entrant,
            Pairing,
            ResultSlip,
            RoundPairings,
            Tournament,
        )

        # A "pre-existing" tournament built directly — no event log.
        t = Tournament.objects.create(
            name="Legacy", location="X", start_date=date(2026, 3, 15), owner=self.owner
        )
        t.editors.add(self.owner)
        div = Division.objects.create(name="Open", tournament=t)
        e1 = Entrant.objects.create(division=div, player=self.players[0], number=1)
        e2 = Entrant.objects.create(division=div, player=self.players[1], number=2)
        rp = RoundPairings.objects.create(
            division=div, round=1, status=RoundPairings.FINISHED
        )
        pairing = Pairing.objects.create(
            division=div, round=1, round_pairings=rp, first=e1, second=e2, table=1
        )
        ResultSlip.objects.create(
            division=div,
            round=1,
            pairing=pairing,
            winner=e1,
            winner_score=450,
            loser=e2,
            loser_score=380,
            winner_started=True,
        )
        recorded = division_digest(div)

        event = snapshot_existing(t)
        self.assertEqual(event.event_type, "state_snapshot")
        self.assertIsNone(snapshot_existing(t))  # idempotent — already has a log

        ctx = replay(events_from_tournament(t))
        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)

    def test_upto_stops_after_prefix(self):
        tournament, division = self._build_logged_tournament()
        events = events_from_tournament(tournament)
        # Stop right after the tournament is created (its default division exists,
        # but no entrants have been added yet).
        created = next(e for e in events if e["event_type"] == "tournament_created")
        ctx = replay(events, upto=created["seq"])
        replayed = ctx.tournament.divisions.get()
        self.assertEqual(replayed.entrants.count(), 0)


@tag("slow")
class PublishedStartCorrectionTests(LoggedTournamentMixin, TestCase):
    """The published board owns the start. A result grid row that says otherwise
    is rewritten to match, and the rewrite is itself a logged event."""

    def _enter_result(self, division, pairing, winner, winner_started):
        loser = pairing.second if winner == pairing.first else pairing.first
        return self._post_json(
            "division_edit_results",
            division,
            {
                "rows": [
                    {
                        "round": pairing.round,
                        "winner": winner.pk,
                        "winner_score": 450,
                        "loser": loser.pk,
                        "loser_score": 380,
                        "winner_started": winner_started,
                    }
                ]
            },
        )

    def _event_types(self, tournament):
        return [e.event_type for e in tournament.events.order_by("seq")]

    def test_start_entered_against_the_board_is_rewritten(self):
        tournament, division = self._build_logged_tournament()
        pairing = division.pairings.filter(round=1).order_by("table").first()
        # The board says `first` started; enter the result claiming they did not.
        response = self._enter_result(division, pairing, pairing.first, False)
        self.assertEqual(response.status_code, 200)

        slip = division.result_slips.get()
        self.assertTrue(slip.winner_started, "the published start should have won")

    def test_the_rewrite_is_logged_after_the_save_that_caused_it(self):
        tournament, division = self._build_logged_tournament()
        pairing = division.pairings.filter(round=1).order_by("table").first()
        self._enter_result(division, pairing, pairing.first, False)

        self.assertEqual(
            self._event_types(tournament)[-2:],
            ["results_saved", "result_starts_corrected"],
        )
        correction = tournament.events.order_by("seq").last()
        self.assertEqual(
            correction.payload["corrections"],
            [
                {
                    "round": 1,
                    "winner": pairing.first.player.name,
                    "loser": pairing.second.player.name,
                    "winner_started": True,
                }
            ],
        )
        # The save event keeps what was actually entered, so the log shows the
        # wrong start and then its correction rather than quietly rewriting
        # history. The payload is read back from storage, so this holds only
        # because the correction runs *after* the save is recorded.
        saved = tournament.events.filter(event_type="results_saved").last()
        self.assertEqual(saved.payload["added"][0]["winner_started"], False)

    def test_a_start_that_matches_the_board_logs_no_correction(self):
        tournament, division = self._build_logged_tournament()
        pairing = division.pairings.filter(round=1).order_by("table").first()
        self._enter_result(division, pairing, pairing.first, True)

        self.assertNotIn("result_starts_corrected", self._event_types(tournament))
        self.assertTrue(division.result_slips.get().winner_started)

    def test_the_corrected_log_replays_to_the_same_state(self):
        tournament, division = self._build_logged_tournament()
        pairing = division.pairings.filter(round=1).order_by("table").first()
        self._enter_result(division, pairing, pairing.first, False)
        recorded = division_digest(division)

        ctx = replay(events_from_tournament(tournament), verify=True)

        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)

    def test_a_bye_is_never_corrected(self):
        # A bye row is stored real-player-first for display, which contradicts
        # its slip by construction (the bye opponent is the notional starter).
        # Comparing the two would "correct" every bye into charging its player.
        from tournaments.starts import start_conflicts

        eve = Player.objects.create(name="Eve", player_number="005", rating=1200)
        tournament, division = self._build_logged_tournament(self.players + [eve])
        bye = division.pairings.get(round=1, second__player__is_bye=True)
        slip = division.result_slips.get(pairing=bye)
        self.assertEqual(slip.winner, bye.first)
        self.assertFalse(slip.winner_started)

        self.assertEqual(start_conflicts(division), [])

    def test_a_draft_round_is_not_authoritative(self):
        # Round 2 was never published, so its pairing is not a promise to anyone
        # and a result entered against it keeps the start it was given.
        from tournaments.starts import start_conflicts
        from tournaments.models import Pairing, ResultSlip, RoundPairings

        tournament, division = self._build_logged_tournament()
        rp = RoundPairings.objects.create(
            division=division, round=2, status=RoundPairings.DRAFT
        )
        entrants = list(division.entrants.order_by("number")[:2])
        pairing = Pairing.objects.create(
            division=division,
            round=2,
            round_pairings=rp,
            first=entrants[0],
            second=entrants[1],
            table=1,
        )
        ResultSlip.objects.create(
            division=division,
            round=2,
            pairing=pairing,
            winner=entrants[0],
            winner_score=450,
            loser=entrants[1],
            loser_score=380,
            winner_started=False,
        )

        self.assertEqual(start_conflicts(division), [])


@tag("slow")
@tag("slow")
class GridDeltaReplayTests(LoggedTournamentMixin, TestCase):
    """A grid save logged as a delta replays by expanding it back into the whole
    collection, against the state the events before it built."""

    def test_a_sequence_of_edits_replays_to_the_same_state(self):
        tournament, division = self._build_logged_tournament()
        # Three more saves over the same grid: an edit, a removal, and the same
        # rows again (which records nothing at all).
        rows = [
            {"number": i + 1, "player": p.pk, "dropped": False, "paid": i == 0}
            for i, p in enumerate(self.players)
        ]
        self._post_json("division_entrants_edit", division, {"rows": rows})
        self._post_json("division_entrants_edit", division, {"rows": rows[:-1]})
        before = tournament.events.count()
        self._post_json("division_entrants_edit", division, {"rows": rows[:-1]})
        self.assertEqual(tournament.events.count(), before, "a no-op save logged")
        recorded = division_digest(division)

        ctx = replay(events_from_tournament(tournament), verify=True)

        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)

    def test_a_whole_collection_payload_still_replays(self):
        """Every grid save recorded before deltas carries ``rows``, and has to go
        on replaying exactly as it did."""
        tournament, division = self._build_logged_tournament()
        recorded = division_digest(division)
        events = events_from_tournament(tournament)
        rewritten = []
        for event in events:
            payload = event["payload"]
            if event["event_type"] == "entrants_saved" and "added" in payload:
                payload = {
                    "division": payload["division"],
                    "rows": payload["added"],  # the whole grid, as it once was
                }
            rewritten.append({**event, "payload": payload})
        self.assertTrue(any("rows" in e["payload"] for e in rewritten))

        ctx = replay(rewritten, verify=True)

        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)

    def test_a_delta_that_does_not_fit_stops_the_replay(self):
        """Drift is reported at the event that disagrees, not as a digest
        mismatch at the end with nothing to point at."""
        from tournaments.replay import ReplayError

        tournament, division = self._build_logged_tournament()
        events = events_from_tournament(tournament)
        drifted = []
        for event in events:
            payload = event["payload"]
            if event["event_type"] == "entrants_saved":
                payload = {
                    **payload,
                    "removed": [{**payload["added"][0], "player": "999"}],
                }
            drifted.append({**event, "payload": payload})

        with self.assertRaisesMessage(ReplayError, "not there to remove"):
            replay(drifted)


class V1PayloadUpgradeTests(TestCase):
    """A log written before player numbers were the identity still replays.

    The fixture is written out by hand rather than downgraded from a fresh
    export: a downgrade helper would be the inverse of the upgraders under test,
    so a matching mistake in both would cancel out and the test would pass while
    proving nothing.
    """

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="pw")

    V1_EVENTS = [
        {
            "seq": 1,
            "actor": "owner",
            "division": None,
            "event_type": "tournament_created",
            "schema_version": 1,
            "payload": {
                "name": "Legacy Open",
                "location": "Reno",
                "start_date": "2026-03-15",
                "end_date": "2026-03-15",
                "editors": [],
                "default_division": {"name": "Division 1", "pairing_seed": 7},
            },
        },
        {
            "seq": 2,
            "actor": "owner",
            "division": "Division 1",
            "event_type": "entrants_saved",
            "schema_version": 1,
            # A v1 entrant row names the player and carries no number at all.
            "payload": {
                "division": "Division 1",
                "rows": [
                    {"number": 1, "player": "Alice", "rating": 1600, "dropped": False},
                    {"number": 2, "player": "Bob", "rating": 1500, "dropped": False},
                    {"number": 3, "player": "Cara", "rating": 1400, "dropped": False},
                    {"number": 4, "player": "Dan", "rating": 1300, "dropped": False},
                ],
            },
        },
        {
            "seq": 3,
            "actor": "owner",
            "division": "Division 1",
            "event_type": "division_settings_saved",
            "schema_version": 1,
            "payload": {
                "division": "Division 1",
                "blocks": [{"pairing": "KotH", "rounds": 2, "pair_from": 1}],
            },
        },
        {
            "seq": 4,
            "actor": "owner",
            "division": "Division 1",
            "event_type": "round_published",
            "schema_version": 1,
            "payload": {"division": "Division 1", "round": 1},
        },
        {
            "seq": 5,
            "actor": "owner",
            "division": "Division 1",
            "event_type": "result_added",
            "schema_version": 1,
            # v1 spelling: first_name / second_name / winner_name.
            "payload": {
                "division": "Division 1",
                "round": 1,
                "first_name": "Alice",
                "second_name": "Bob",
                "winner_name": "Alice",
                "winner_score": 450,
                "loser_score": 380,
            },
        },
        {
            "seq": 6,
            "actor": "owner",
            "division": "Division 1",
            "event_type": "fixed_pairing_added",
            "schema_version": 1,
            # v1 spelling: name1 / name2.
            "payload": {
                "division": "Division 1",
                "round": 2,
                "name1": "Alice",
                "name2": "Dan",
            },
        },
    ]

    def test_a_v1_log_replays_through_the_upgraders(self):
        ctx = replay([dict(e) for e in self.V1_EVENTS])
        division = ctx.tournament.divisions.get()

        # The roster came back, with locally-minted numbers (v1 logs carry none).
        self.assertEqual(division.entrants.count(), 4)
        names = set(division.entrants.values_list("player__name", flat=True))
        self.assertEqual(names, {"Alice", "Bob", "Cara", "Dan"})
        for entrant in division.entrants.select_related("player"):
            self.assertTrue(entrant.key.startswith("T-"), entrant.key)

        # The v1 result found its pairing by name and was written against the
        # right two people.
        slip = division.result_slips.get()
        self.assertEqual(slip.round, 1)
        self.assertEqual(slip.winner.player.name, "Alice")
        self.assertEqual(slip.loser.player.name, "Bob")
        self.assertEqual((slip.winner_score, slip.loser_score), (450, 380))

        # …and so did the v1 fixed pairing.
        fp = division.fixed_pairings.get()
        self.assertEqual(fp.round_number, 2)
        self.assertEqual(
            {fp.entrant1.player.name, fp.entrant2.player.name}, {"Alice", "Dan"}
        )

    def test_a_v1_result_is_not_applied_by_name(self):
        """The upgrade resolves to a number; the command never sees the name."""
        from tournaments.replay import SCHEMA_UPGRADES

        replay([dict(e) for e in self.V1_EVENTS[:4]])
        upgraded = SCHEMA_UPGRADES["result_added"](self.V1_EVENTS[4]["payload"], 1)
        self.assertNotIn("winner_name", upgraded)
        alice = Player.objects.get(name="Alice")
        self.assertEqual(upgraded["winner_player"], alice.player_number)
        self.assertEqual(upgraded["first_player"], alice.player_number)

    def test_a_v2_payload_passes_through_untouched(self):
        from tournaments.replay import SCHEMA_UPGRADES

        payload = {"division": "D", "round": 1, "first_player": "0001"}
        self.assertIs(SCHEMA_UPGRADES["result_added"](payload, 2), payload)

    def test_kept_fixed_pairings_are_resorted_after_the_rename(self):
        """Name order and number order are unrelated, and the consumer sorts."""
        from tournaments.replay import SCHEMA_UPGRADES

        # Zoe gets the lower number, so the pair sorts the other way once
        # rekeyed — the case a rename alone would get wrong.
        Player.objects.create(name="Zoe", player_number="0001", rating=1500)
        Player.objects.create(name="Abe", player_number="0002", rating=1400)
        upgraded = SCHEMA_UPGRADES["fixed_pairings_removed"](
            {"division": "D", "kept": [[3, "Abe", "Zoe"]]}, 1
        )
        self.assertEqual(upgraded["kept"], [[3, "0001", "0002"]])


@tag("slow")
class PlayerNumberChangeTests(LoggedTournamentMixin, TestCase):
    """A number rewritten mid-tournament still replays to one person.

    This is the mechanism behind registry number resolution: a guest enters as
    ``T-7``, an admin assigns them a real number centrally, and the log has to
    stay truthful across the rewrite — every event before it names the old
    number and every event after it names the new one.
    """

    def _rename(self, tournament, old, new):
        from tournaments.commands import change_player_number

        return change_player_number(tournament, self.owner, {"old": old, "new": new})

    def _record(self, division, pairing):
        """Enter one result through the command, as the single-result form does.

        Not the results grid: that posts the division's whole result set, so it
        would replace the first game rather than add the second.
        """
        from tournaments.commands import add_result

        return add_result(
            division.tournament,
            self.owner,
            {
                "division": division.name,
                "round": pairing.round,
                "first_player": pairing.first.key,
                "second_player": pairing.second.key,
                "winner_player": pairing.first.key,
                "winner_score": 450,
                "loser_score": 380,
            },
        )

    def test_results_either_side_of_a_rename_belong_to_one_player(self):
        from tournaments.models import Player

        guest = Player.objects.create(
            name="Guest Gwen",
            player_number="T-7",
            rating=1450,
            is_provisional=True,
        )
        tournament, division = self._build_logged_tournament(
            players=[*self.players[:3], guest]
        )

        # A result under the old number. Round 1 is played out, because round 2
        # only pairs once the round it pairs from is finished.
        first_round = list(division.pairings.filter(round=1).order_by("table"))
        self.assertTrue(
            any(
                guest.pk in (p.first.player_id, p.second.player_id) for p in first_round
            ),
            "the guest should have a round-1 game",
        )
        for pairing in first_round:
            self._record(division, pairing)

        # The registry assigns a real number.
        self._rename(tournament, "T-7", "0412")
        guest.refresh_from_db()
        self.assertEqual(guest.player_number, "0412")
        self.assertFalse(guest.is_provisional)

        # …and a result under the new one. Published through the view, so the
        # round-2 draft is regenerated off round 1's result exactly as it would
        # be in use, and the publish is logged.
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        self.client.post(
            reverse("publish_round", kwargs=division.slug_kwargs()), {"round": 2}
        )
        second_round = division.pairings.filter(round=2).order_by("table")
        self.assertTrue(second_round.exists(), "round 2 was not paired")
        pairing2 = next(
            p
            for p in second_round
            if guest.pk in (p.first.player_id, p.second.player_id)
        )
        self._record(division, pairing2)

        recorded = division_digest(division)
        games_played = division.result_slips.filter(
            models.Q(winner__player=guest) | models.Q(loser__player=guest)
        ).count()
        self.assertEqual(games_played, 2, "one game either side of the rename")

        from tournaments.events import export_jsonl
        from tournaments.replay import parse_jsonl

        exported = export_jsonl(tournament)
        self.assertIn("player_number_changed", exported)

        # Replay into a *fresh* database — the real use, and the only one that
        # can work: Player rows are global, so a database that still holds the
        # renamed player has no room for the replay to rebuild them.
        tournament.delete()
        Player.objects.all().delete()

        _header, events = parse_jsonl(exported)
        ctx = replay(events, verify=True)
        replayed = ctx.tournament.divisions.get()
        self.assertEqual(division_digest(replayed), recorded)

        # One player, both games, under the number they ended up with.
        gwen = replayed.entrants.get(player__name="Guest Gwen")
        self.assertEqual(gwen.key, "0412")
        self.assertEqual(gwen.wins.count() + gwen.losses.count(), 2)
        self.assertEqual(Player.objects.filter(name="Guest Gwen").count(), 1)

    def test_a_rename_will_not_replay_over_the_player_it_renamed(self):
        """Stated plainly, because the error is otherwise baffling.

        Players are global. Replaying a log into the database it came from
        rebuilds the *old* number as a new row, and then the rename has nowhere
        to go — the original already holds the new number, and they are two
        different people as far as the database is concerned.
        """
        from tournaments.models import Player

        guest = Player.objects.create(
            name="Guest Gwen",
            player_number="T-7",
            rating=1450,
            is_provisional=True,
        )
        tournament, _ = self._build_logged_tournament(
            players=[*self.players[:3], guest]
        )
        self._rename(tournament, "T-7", "0412")

        with self.assertRaisesRegex(ValueError, "already taken"):
            replay(events_from_tournament(tournament))

    def test_a_rename_to_the_same_number_records_nothing(self):
        from tournaments.models import Player

        Player.objects.create(name="Same", player_number="0500", rating=1400)
        tournament, _ = self._build_logged_tournament()
        before = tournament.events.count()
        # Canonicalization means "500" and "0500" are the same number.
        self._rename(tournament, "500", "0500")
        self.assertEqual(tournament.events.count(), before)

    def test_renaming_onto_a_taken_number_is_refused(self):
        from tournaments.models import Player

        Player.objects.create(name="A", player_number="0500", rating=1400)
        Player.objects.create(name="B", player_number="0600", rating=1300)
        tournament, _ = self._build_logged_tournament()
        with self.assertRaisesRegex(ValueError, "already taken"):
            self._rename(tournament, "0500", "0600")
        self.assertEqual(Player.objects.get(name="A").player_number, "0500")

    def test_renaming_an_unknown_number_is_refused(self):
        tournament, _ = self._build_logged_tournament()
        with self.assertRaisesRegex(ValueError, "No player with number"):
            self._rename(tournament, "9999", "0001")


class SeedingReplayTests(TestCase):
    """Renumbering by rating has to survive a replay — it is in the digest.

    Which is exactly why the numbers are *recorded* rather than re-derived, and
    why the renumber is its own event instead of being folded into the add: a
    log written before entrant numbers were derived carries no such event, and
    so replays to the numbers a director typed, unchanged.
    """

    def setUp(self):
        from tournaments.commands import (
            add_entrant,
            create_tournament,
            reseed_entrants,
        )

        self.owner = User.objects.create_user(username="owner", password="pw")
        self.players = [
            Player.objects.create(name=n, player_number=f"00{i}", rating=r)
            for i, (n, r) in enumerate(
                [("Low", 1200), ("High", 1800), ("Mid", 1500)], 1
            )
        ]
        self.tournament = create_tournament(
            None,
            self.owner,
            {
                "name": "Champs",
                "location": "X",
                "start_date": "2026-04-01",
                "end_date": "2026-04-01",
                "default_division": {"name": "Open"},
            },
        )
        self.division = self.tournament.divisions.get(name="Open")
        # Entered worst-first, so entry order and rating order disagree.
        for player in self.players:
            add_entrant(
                self.tournament,
                self.owner,
                {"division": "Open", "player": player.player_number},
            )
            reseed_entrants(self.tournament, self.owner, {"division": "Open"})

    def test_the_numbering_survives_a_replay(self):
        before = division_digest(self.division)
        numbers = {
            e.player.name: e.number
            for e in self.division.entrants.select_related("player")
        }
        self.assertEqual(numbers, {"High": 1, "Mid": 2, "Low": 3})

        events = list(events_from_tournament(self.tournament))
        self.tournament.delete()
        ctx = replay(events, verify=True)

        division = ctx.tournament.divisions.get(name="Open")
        self.assertEqual(division_digest(division), before)
        self.assertEqual(
            {
                e.player.name: e.number
                for e in division.entrants.select_related("player")
            },
            numbers,
        )

    def test_a_log_with_no_reseed_event_keeps_its_typed_numbers(self):
        """A tournament numbered by hand before any of this replays unchanged."""
        events = [
            e
            for e in events_from_tournament(self.tournament)
            if e["event_type"] != "entrants_reseeded"
        ]
        # Numbers as add_entrant assigned them: entry order, worst first.
        for event in events:
            if event["event_type"] == "entrant_added":
                self.assertIn("number", event["payload"])
        self.tournament.delete()
        ctx = replay(events)

        division = ctx.tournament.divisions.get(name="Open")
        self.assertEqual(
            {
                e.player.name: e.number
                for e in division.entrants.select_related("player")
            },
            {"Low": 1, "High": 2, "Mid": 3},
        )


class CopSeedReplayTests(TestCase):
    """The COP config a schedule seeds has to survive a replay — it is in the
    digest. So the seed is recorded in the event rather than re-derived, and a
    log from before it was recorded replays with the defaults of its day."""

    COP_SCHEDULE = [
        {"pairing": "Swiss", "rounds": 1, "pair_from": 1},
        {"pairing": "COP", "rounds": 3, "pair_from": 1},
    ]

    def setUp(self):
        from tournaments.commands import create_tournament

        self.owner = User.objects.create_user(username="owner", password="pw")
        self.tournament = create_tournament(
            None,
            self.owner,
            {
                "name": "Champs",
                "location": "X",
                "start_date": "2026-04-01",
                "end_date": "2026-04-01",
                "default_division": {"name": "Open"},
            },
        )
        self.division = self.tournament.divisions.get(name="Open")

    def _save_schedule(self):
        from tournaments.commands import save_settings

        save_settings(
            self.tournament,
            self.owner,
            {"division": "Open", "blocks": self.COP_SCHEDULE},
        )

    def _replayed_config(self, ctx):
        return ctx.tournament.divisions.get(name="Open").settings.cop_config

    def test_a_seeded_config_survives_a_change_of_defaults(self):
        from unittest.mock import patch

        from tournaments.models import DEFAULT_COP_CONFIG

        self._save_schedule()
        seeded = self.division.settings.cop_config
        self.assertEqual(seeded, DEFAULT_COP_CONFIG)
        (event,) = [
            e
            for e in events_from_tournament(self.tournament)
            if e["event_type"] == "division_settings_saved"
        ]
        self.assertEqual(event["payload"]["seeded_cop_config"], seeded)

        events = list(events_from_tournament(self.tournament))
        self.tournament.delete()
        # The defaults move on after the event was written.
        with patch.dict(DEFAULT_COP_CONFIG, {"hopefulness": 0.5, "simulations": 7}):
            ctx = replay(events, verify=True)

        self.assertEqual(self._replayed_config(ctx), seeded)

    def test_a_log_from_before_v3_replays_with_the_legacy_defaults(self):
        from unittest.mock import patch

        from tournaments.models import DEFAULT_COP_CONFIG

        # Record the log the way a v2 app did: seeding the defaults it had then,
        # and leaving the seed out of the payload.
        legacy = {
            "place_prizes": 3,
            "gibson_spread": 500,
            "hopefulness": 0.05,
            "control_loss_threshold": 0.25,
            "control_loss_activation_round": 0,
            "simulations": 1000,
            "always_wins_simulations": 1000,
            "disallow_repeat_byes": True,
        }
        with patch.dict(DEFAULT_COP_CONFIG, legacy, clear=True):
            self._save_schedule()
        events = []
        for e in events_from_tournament(self.tournament):
            payload = dict(e["payload"])
            payload.pop("seeded_cop_config", None)
            events.append({**e, "payload": payload, "schema_version": 2})
        self.tournament.delete()

        ctx = replay(events, verify=True)

        self.assertEqual(self._replayed_config(ctx), legacy)


class RecordedPublishTests(LoggedTournamentMixin, TestCase):
    """A publish records the board it printed, and replay puts that board back.

    The point is engine changes: a bug fix or an improvement to pairing must not
    rewrite a tournament that has already been played when its log is replayed.
    Replay still regenerates and compares, so the change shows up as drift.
    """

    def _publish_event(self, tournament):
        return tournament.events.get(event_type="round_published")

    def test_a_publish_records_its_board(self):
        tournament, division = self._build_logged_tournament()
        rows = self._publish_event(tournament).payload["pairings"]["1"]
        self.assertEqual(
            sorted(tuple(sorted((r["first"], r["second"]))) for r in rows),
            sorted(
                tuple(
                    sorted(
                        (p.first.player.player_number, p.second.player.player_number)
                    )
                )
                for p in division.pairings.filter(round=1)
            ),
        )
        self.assertTrue(all(r["table"] >= 1 for r in rows))

    def test_an_engine_change_does_not_rewrite_a_published_round(self):
        from unittest.mock import patch

        from tournaments import generate_pairings
        from tournaments.models import Pairing, RoundPairings

        tournament, division = self._build_logged_tournament()
        published = {
            frozenset((p.first.player.player_number, p.second.player.player_number))
            for p in division.pairings.filter(round=1)
        }
        real = generate_pairings.regenerate_pairings

        def a_different_engine(div):
            # Pair round 1 the other way round: swap two players between games.
            real(div)
            drafts = list(
                Pairing.objects.filter(
                    division=div, round=1, round_pairings__status=RoundPairings.DRAFT
                ).order_by("table")
            )
            if len(drafts) == 2:
                a, b = drafts
                Pairing.objects.filter(pk=a.pk).update(second=b.first)
                Pairing.objects.filter(pk=b.pk).update(first=a.second)

        with patch.object(generate_pairings, "regenerate_pairings", a_different_engine):
            ctx = replay(events_from_tournament(tournament), verify=True)

        replayed = ctx.tournament.divisions.get()
        self.assertEqual(
            {
                frozenset((p.first.player.player_number, p.second.player.player_number))
                for p in replayed.pairings.filter(round=1)
            },
            published,
        )
        self.assertEqual(
            [(d["division"], d["round"]) for d in ctx.drift], [(division.name, 1)]
        )

    def test_the_same_engine_reports_no_drift(self):
        tournament, _ = self._build_logged_tournament()
        self.assertEqual(
            replay(events_from_tournament(tournament), verify=True).drift, []
        )

    def test_a_publish_logged_before_boards_were_recorded_still_replays(self):
        tournament, division = self._build_logged_tournament()
        events = events_from_tournament(tournament)
        for event in events:
            event["payload"] = {
                k: v for k, v in event["payload"].items() if k != "pairings"
            }
        ctx = replay(events, verify=True)
        self.assertEqual(
            division_digest(ctx.tournament.divisions.get()), division_digest(division)
        )

    def test_the_replayed_log_records_the_same_board(self):
        tournament, _ = self._build_logged_tournament()
        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(
            self._publish_event(ctx.tournament).payload["pairings"],
            self._publish_event(tournament).payload["pairings"],
        )

    def test_the_activity_log_shows_the_board(self):
        from tournaments.event_display import event_detail

        tournament, division = self._build_logged_tournament()
        detail = event_detail(self._publish_event(tournament))
        texts = [text for _, _, text in detail["lines"]]
        self.assertEqual(len(texts), division.pairings.filter(round=1).count())
        self.assertTrue(all(text.startswith("R1  T") for text in texts), texts)
        self.assertTrue(any("Alice" in text for text in texts), texts)


@tag("slow")
class PortableExportTests(LoggedTournamentMixin, TestCase):
    """An export replays somewhere other than the database it came from — the
    way a production log is investigated on a laptop."""

    def _late_entrant(self, tournament, division):
        from tournaments.commands import add_entrant

        late = Player.objects.create(name="Eve", player_number="0005", rating=1200)
        add_entrant(
            tournament, self.owner, {"division": division.name, "player": "0005"}
        )
        return late

    def _export(self, tournament):
        from tournaments.events import export_jsonl
        from tournaments.replay import parse_jsonl

        return parse_jsonl(export_jsonl(tournament))

    def test_an_export_replays_into_a_database_without_its_players(self):
        tournament, division = self._build_logged_tournament()
        self._late_entrant(tournament, division)
        recorded = division_digest(division)
        header, events = self._export(tournament)

        tournament.delete()
        Player.objects.exclude(is_bye=True).delete()

        ctx = replay(events, verify=True, players=header["players"])
        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)
        self.assertEqual(Player.objects.get(player_number="0005").name, "Eve")

    def _bulk_import(self, tournament, division, csv):
        from tournaments.commands import bulk_import_entrants

        bulk_import_entrants(
            tournament, self.owner, {"division": division.name, "csv": csv}
        )

    def _replay_elsewhere(self, tournament):
        """Export, empty the player table, and replay with the header."""
        header, events = self._export(tournament)
        tournament.delete()
        Player.objects.exclude(is_bye=True).delete()
        return replay(events, verify=True, players=header["players"])

    def test_a_bulk_import_replays_into_a_database_without_its_players(self):
        # One row by number, one by name alone: both are found in the header.
        tournament, division = self._build_logged_tournament()
        Player.objects.create(name="Eve", player_number="0005", rating=1200)
        Player.objects.create(name="Fay", player_number="0006", rating=1100)
        self._bulk_import(tournament, division, "0005,Eve,1200\nFay\n")
        recorded = division_digest(division)
        ctx = self._replay_elsewhere(tournament)
        self.assertEqual(division_digest(ctx.tournament.divisions.get()), recorded)
        self.assertEqual(Player.objects.get(player_number="0006").name, "Fay")

    def test_a_guest_renumbered_later_replays_under_the_header_number(self):
        # The header has the player as they are now (0777); the log enters them
        # as the guest they were, then renumbers. The rename is already done.
        from tournaments.commands import change_player_number

        tournament, division = self._build_logged_tournament()
        self._bulk_import(tournament, division, "Zed,1000\n")
        guest = Player.objects.get(name="Zed")
        change_player_number(
            tournament, self.owner, {"old": guest.player_number, "new": "0777"}
        )
        ctx = self._replay_elsewhere(tournament)
        names = {
            e.player.player_number: e.player.name
            for e in ctx.tournament.divisions.get().entrants.all()
        }
        self.assertEqual(names["0777"], "Zed")

    def test_a_renumber_finds_a_guest_minted_under_another_temp_number(self):
        # The source database already had a guest, so Zed was minted as the
        # second one; replayed elsewhere he is the first. The rename still lands.
        from tournaments.commands import change_player_number
        from tournaments.models import next_temp_player_number

        tournament, division = self._build_logged_tournament()
        Player.objects.create(
            name="Old guest",
            player_number=next_temp_player_number(),
            rating=0,
            is_provisional=True,
        )
        self._bulk_import(tournament, division, "Zed,1000\n")
        guest = Player.objects.get(name="Zed")
        change_player_number(
            tournament, self.owner, {"old": guest.player_number, "new": "0777"}
        )
        header, events = self._export(tournament)
        tournament.delete()
        Player.objects.exclude(is_bye=True).delete()
        ctx = replay(events, players=header["players"])
        entrant = ctx.tournament.divisions.get().entrants.get(player__name="Zed")
        self.assertEqual(entrant.player.player_number, "0777")

    def test_an_entrant_keeps_the_rating_it_was_entered_with(self):
        # Entered at 1200; the player table has moved on by the time of replay.
        tournament, division = self._build_logged_tournament()
        late = self._late_entrant(tournament, division)
        late.rating = 1900
        late.save()
        ctx = replay(events_from_tournament(tournament), verify=True)
        entrant = ctx.tournament.divisions.get().entrants.get(player=late)
        self.assertEqual(entrant.rating, 1200)

    def _old_style_export(self, moved_rating=None):
        """An export shaped like one written before entrant_added recorded its
        rating: no rating in those payloads, and v2 digests. ``moved_rating``
        is the late entrant's rating in the header — the player table at export
        time, which may have moved since they were entered."""
        from tournaments.digest_backfill import replayed_digests

        tournament, division = self._build_logged_tournament()
        late = self._late_entrant(tournament, division)
        number = division.entrants.get(player=late).number
        header, events = self._export(tournament)
        v2 = replayed_digests(events)
        for event in events:
            if event["seq"] in v2:
                event["digest"], event["digest_version"] = v2[event["seq"]][1], 2
            if event["event_type"] == "entrant_added":
                event["payload"].pop("rating", None)
                event["payload"].pop("rating_source", None)
        if moved_rating is not None:
            for p in header["players"]:
                if p["player_number"] == late.player_number:
                    p["rating"] = moved_rating
        tournament.delete()
        Player.objects.exclude(is_bye=True).delete()
        return header, events, number

    def test_an_old_log_whose_ratings_moved_still_replays(self):
        # Charlottesville Autumn One-Day 2026: entered in September, exported in
        # October after a roster pull had moved ratings. The seeds are what the
        # log records and what replay reproduces; the v2 digests that include
        # the unrecorded rating are reported, not failed.
        header, events, number = self._old_style_export(moved_rating=1900)
        ctx = replay(events, verify=True, players=header["players"])
        entrant = ctx.tournament.divisions.get().entrants.get(
            player__player_number="0005"
        )
        self.assertEqual(entrant.number, number)
        self.assertTrue(ctx.unverified)

    def test_an_old_log_still_verifies_every_digest_it_can(self):
        # Same log, ratings unmoved: every v2 digest reproduces, so nothing is
        # waved through as unverifiable.
        header, events, _ = self._old_style_export()
        ctx = replay(events, verify=True, players=header["players"])
        self.assertEqual(ctx.unverified, [])

    def test_each_event_names_the_revision_that_wrote_it(self):
        # The deploy's GIT_REV wins over asking git (production has no .git).
        from unittest import mock

        from tournaments.events import code_revision

        code_revision.cache_clear()
        self.addCleanup(code_revision.cache_clear)
        with mock.patch.dict("os.environ", {"GIT_REV": "abc123"}):
            tournament, _ = self._build_logged_tournament()
            header, events = self._export(tournament)
        self.assertEqual(header["git_rev"], "abc123")
        self.assertEqual({e["code_rev"] for e in events}, {"abc123"})


@tag("slow")
class ReplayCommandTests(LoggedTournamentMixin, TestCase):
    def _write(self, tournament, drop_players=False):
        import tempfile

        from tournaments.events import export_jsonl

        text = export_jsonl(tournament)
        if drop_players:
            lines = text.splitlines()
            header = json.loads(lines[0])
            header["players"] = []
            text = "\n".join([json.dumps(header), *lines[1:]]) + "\n"
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(lambda: __import__("os").unlink(f.name))
        return f.name

    def test_upto_reports_the_events_it_replayed(self):
        from io import StringIO

        from django.core.management import call_command

        tournament, _ = self._build_logged_tournament()
        out = StringIO()
        call_command(
            "replay_tournament", self._write(tournament), "--upto", "2", stdout=out
        )
        self.assertIn("Replayed 2 event(s)", out.getvalue())

    def test_a_failed_replay_leaves_nothing_behind_and_says_where(self):
        from django.core.management import CommandError, call_command

        from tournaments.commands import add_entrant

        tournament, division = self._build_logged_tournament()
        Player.objects.create(name="Eve", player_number="0005", rating=1200)
        add_entrant(
            tournament, self.owner, {"division": division.name, "player": "0005"}
        )
        path = self._write(tournament, drop_players=True)
        tournament.delete()
        Player.objects.exclude(is_bye=True).delete()
        before = Tournament.objects.count()

        with self.assertRaisesRegex(
            CommandError, r"No player with number .* at seq \d+"
        ):
            call_command("replay_tournament", path)
        self.assertEqual(Tournament.objects.count(), before)


class FixedByeReplayTests(LoggedTournamentMixin, TestCase):
    def test_a_fixed_bye_replays(self):
        # Three players, so round 1 has a bye; fix it on the top seed, through
        # the inline picker and then the grid, and publish.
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
        self._post_json(
            "division_entrants_edit",
            division,
            {
                "rows": [
                    {"number": i + 1, "player": p.pk, "dropped": False}
                    for i, p in enumerate(self.players[:3])
                ]
            },
        )
        self._post_json(
            "division_round_pairings",
            division,
            {"blocks": [{"pairing": "KotH", "rounds": 2, "pair_from": 1}]},
        )
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        alice = division.entrants.get(player__name="Alice")
        self.client.post(
            reverse("add_fixed_pairing", kwargs=division.slug_kwargs()),
            {"round": 1, "entrant1": alice.pk, "entrant2": "bye"},
        )
        bye = division.bye_entrant()
        bob = division.entrants.get(player__name="Bob")
        self._post_json(
            "division_fixed_pairings",
            division,
            {
                "rows": [
                    {"round_number": 1, "entrant1": alice.pk, "entrant2": bye.pk},
                    {"round_number": 2, "entrant1": bye.pk, "entrant2": bob.pk},
                ]
            },
        )
        self.assertEqual(division.fixed_pairings.count(), 2)
        # The grid save dropped the draft; viewing the round re-pairs it.
        self.client.get(reverse("division_pair_rounds", kwargs=division.slug_kwargs()))
        self.client.post(
            reverse("publish_round", kwargs=division.slug_kwargs()), {"round": 1}
        )
        slip = division.result_slips.get(round=1, loser=bye)
        self.assertEqual(slip.winner, alice)

        ctx = replay(events_from_tournament(tournament), verify=True)
        self.assertEqual(
            division_digest(ctx.tournament.divisions.get()), division_digest(division)
        )
