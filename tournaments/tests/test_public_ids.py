"""Public ids: the permanent, database-independent names of tournaments and
divisions (``t_…`` / ``d_…``).

What matters is that one survives everything a pk does not: a replay of the
event log into a database that no longer holds the original gets the *same*
ids back, which is what lets the central ratings database keep naming a
division by it. A replay beside the original is a copy, and must not take its
ids.
"""

from datetime import date

from django.test import TestCase

from tournaments.commands import create_division, create_tournament
from tournaments.events import division_digest, snapshot_existing
from tournaments.models import (
    PUBLIC_ID_ALPHABET,
    Division,
    Tournament,
    claim_public_id,
)
from tournaments.replay import events_from_tournament, replay
from users.models import User


def created(owner, **extra):
    return create_tournament(
        None,
        owner,
        {
            "name": "Champs",
            "location": "X",
            "start_date": "2026-04-01",
            "default_division": {"name": "Open"},
            **extra,
        },
    )


class PublicIdTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner-ids", password="pw")

    def test_shape(self):
        t = created(self.owner)
        division = t.divisions.get()
        for value, prefix in ((t.public_id, "t_"), (division.public_id, "d_")):
            self.assertTrue(value.startswith(prefix))
            body = value[len(prefix) :]
            self.assertEqual(len(body), 8)
            self.assertTrue(set(body) <= set(PUBLIC_ID_ALPHABET))

    def test_the_creating_events_record_them(self):
        t = created(self.owner)
        create_division(t, self.owner, {"name": "B"})
        payloads = [e.payload for e in t.events.order_by("seq")]
        self.assertEqual(payloads[0]["public_id"], t.public_id)
        self.assertEqual(
            payloads[0]["default_division"]["public_id"],
            t.divisions.get(name="Open").public_id,
        )
        self.assertEqual(payloads[1]["public_id"], t.divisions.get(name="B").public_id)

    def test_a_replay_where_the_original_is_gone_restores_the_same_ids(self):
        """The fresh-database case: the ids the outside world holds still work."""
        t = created(self.owner)
        create_division(t, self.owner, {"name": "B"})
        ids = {d.name: d.public_id for d in t.divisions.all()}
        tournament_id = t.public_id
        events = events_from_tournament(t)
        t.delete()

        ctx = replay(events, verify=True)
        self.assertEqual(ctx.tournament.public_id, tournament_id)
        self.assertEqual(
            {d.name: d.public_id for d in ctx.tournament.divisions.all()}, ids
        )

    def test_a_replay_beside_the_original_is_a_copy_with_its_own_ids(self):
        """The fuzzer and ``replay_tournament --from-slug`` do this."""
        t = created(self.owner)
        division = t.divisions.get()
        ctx = replay(events_from_tournament(t), verify=True)
        copy = ctx.tournament.divisions.get()
        self.assertNotEqual(ctx.tournament.public_id, t.public_id)
        self.assertNotEqual(copy.public_id, division.public_id)
        # Outside the digest, so verification is unaffected.
        self.assertEqual(division_digest(copy), division_digest(division))

    def test_a_snapshot_carries_them_too(self):
        t = Tournament.objects.create(
            name="Legacy", location="X", start_date=date(2026, 3, 15), owner=self.owner
        )
        division = Division.objects.create(name="Open", tournament=t)
        ids = (t.public_id, division.public_id)
        snapshot_existing(t)
        events = events_from_tournament(t)
        t.delete()

        ctx = replay(events)
        self.assertEqual(
            (ctx.tournament.public_id, ctx.tournament.divisions.get().public_id), ids
        )

    def test_a_log_from_before_ids_mints_them_on_replay(self):
        t = created(self.owner)
        events = events_from_tournament(t)
        for event in events:
            event["payload"].pop("public_id", None)
            event["payload"].get("default_division", {}).pop("public_id", None)
        t.delete()
        ctx = replay(events, verify=True)
        self.assertTrue(ctx.tournament.public_id.startswith("t_"))
        self.assertTrue(ctx.tournament.divisions.get().public_id.startswith("d_"))

    def test_claim_never_hands_out_a_taken_id(self):
        t = created(self.owner)
        again = claim_public_id(Tournament, "t_", t.public_id)
        self.assertNotEqual(again, t.public_id)
        self.assertEqual(claim_public_id(Tournament, "t_", "t_free0000"), "t_free0000")

    def test_soft_deleted_divisions_keep_their_ids_out_of_reach(self):
        """``all_objects``: a deleted division still owns its id."""
        t = created(self.owner)
        division = t.divisions.get()
        division.soft_delete()
        self.assertNotEqual(
            claim_public_id(Division, "d_", division.public_id), division.public_id
        )
