"""Submitting a finished tournament for rating (PLAN_RATINGS_INTERCHANGE §1, §5).

The director presses Submit and is done; cocodb answers; the hourly sync polls
and, once staff approve, applies the guest id map. These pin what Baxter sends,
what it refuses to send, that nothing here becomes tournament state, and that
the id map renumbers (or merges) guests through logged commands.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from tournaments.fake_tournament import create_fake_tournament
from tournaments.models import (
    AdminAction,
    Player,
    RatingSubmission,
    ResultSlip,
    RosterSync,
)
from tournaments.rating_submission import (
    SubmissionTransportError,
    apply_id_map,
    build_document,
    changed_since_submitted,
    eligibility,
    sync_submissions,
)
from users.models import User

CONFIGURED = override_settings(
    SUBMISSION_API_URL="https://central.example/api/submissions/",
    SUBMISSION_API_TOKEN="w",
    ROSTER_API_TOKEN="r",
)


class SubmissionFixture(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="td-rate", password="pw")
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
        self.division = create_fake_tournament(self.owner, 8, 4, name="Rated Open")
        self.tournament = self.division.tournament
        self.tournament.is_fake = False
        self.tournament.save()
        # One entrant is a guest: a local T- number cocodb has never seen.
        entrant = self.division.entrants.select_related("player").first()
        self.guest = entrant.player
        self.guest.player_number = "T-9"
        self.guest.is_provisional = True
        self.guest.save()


class EligibilityTests(SubmissionFixture):
    def test_a_finished_tournament_may_be_submitted(self):
        ok, reasons, warnings = eligibility(self.tournament)
        self.assertTrue(ok, reasons)
        # The fake tool leaves the last scheduled round unpaired.
        self.assertTrue(any("of 4 scheduled rounds" in w for w in warnings))

    def test_a_sandbox_never_may(self):
        self.tournament.is_fake = True
        self.assertFalse(eligibility(self.tournament)[0])

    def test_not_while_a_round_is_unfinished(self):
        rp = self.division.round_pairings_set.order_by("-round").first()
        rp.status = rp.IN_PROGRESS
        rp.save()
        ok, reasons, _ = eligibility(self.tournament)
        self.assertFalse(ok)
        self.assertIn(f"round {rp.round} is not finished", reasons[0])


class DocumentTests(SubmissionFixture):
    def test_shape(self):
        doc, digests = build_document(self.tournament, self.owner)
        self.assertEqual(doc["schema"], "coco.submission/1")
        self.assertEqual(doc["source"]["tournament"], self.tournament.public_id)
        (division,) = doc["divisions"]
        self.assertEqual(division["division"], self.division.public_id)
        self.assertEqual(digests, {self.division.public_id: division["digest"]})
        numbers = {e["player_number"] for e in division["entrants"]}
        self.assertIn("T-9", numbers)
        self.assertEqual(len(division["games"]), self.division.result_slips.count())
        for g in division["games"]:
            self.assertTrue({g["winner"], g["loser"]} <= numbers | {"BYE"})

    def test_it_carries_no_database_keys(self):
        """Public ids and player numbers only: nothing outside holds a pk."""
        doc, _ = build_document(self.tournament, self.owner)

        # Walk the document's structure rather than searching its text: a
        # random public id can contain "pk" (t_c5zapkdg did, failing CI).
        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield key, value
                    yield from walk(value)
            elif isinstance(node, list):
                for item in node:
                    yield from walk(item)

        pairs = list(walk(doc))
        self.assertFalse({"pk", "id"} & {k for k, _ in pairs})
        ids = {self.tournament.pk, self.division.pk}
        # Ints are only scores, ratings and round numbers; none sits under a
        # key that names the tournament or a division.
        for key, value in pairs:
            if key in ("tournament", "division") and not isinstance(value, dict):
                self.assertIsInstance(value, str)  # a public id, never a pk
                self.assertNotIn(str(value), {str(i) for i in ids})

    def test_a_change_after_submitting_is_noticed(self):
        _, digests = build_document(self.tournament)
        submission = RatingSubmission(
            tournament=self.tournament, document={}, digests=digests
        )
        self.assertEqual(changed_since_submitted(submission), [])
        slip = ResultSlip.objects.filter(division=self.division).first()
        slip.winner_score += 10
        slip.save()
        self.assertEqual(changed_since_submitted(submission), [self.division.name])


ACCEPTED = {
    "id": 7,
    "status": "awaiting_signoff",
    "problems": [],
    "reject_reason": "",
    "id_map": {},
}


@CONFIGURED
class SubmitViewTests(SubmissionFixture):
    def url(self):
        return reverse("tournament_submit_rating", kwargs=self.tournament.slug_kwargs())

    def test_only_an_editor_may_submit(self):
        stranger = User.objects.create_user(username="stranger", password="pw")
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(self.url()).status_code, 403)
        self.assertFalse(RatingSubmission.objects.exists())

    def test_submitting_sends_it_and_records_the_answer(self):
        self.client.force_login(self.owner)
        events = self.tournament.events.count()
        with patch(
            "tournaments.rating_submission._request", return_value=ACCEPTED
        ) as req:
            response = self.client.post(self.url(), follow=True)
        self.assertContains(response, "Let the CoCo ratings staff know")
        sent = req.call_args.kwargs["body"]
        self.assertEqual(sent["source"]["tournament"], self.tournament.public_id)
        s = RatingSubmission.objects.get()
        self.assertEqual((s.remote_id, s.status), (7, "awaiting_signoff"))
        # Not tournament state: no event, so a replayed log submits nothing.
        self.assertEqual(self.tournament.events.count(), events)
        self.assertTrue(AdminAction.objects.get(kind=AdminAction.RATING_SUBMISSION).ok)

    def test_problems_with_the_games_come_back(self):
        self.client.force_login(self.owner)
        answer = {**ACCEPTED, "problems": ["round 2: Player 1 has 2 opponents"]}
        with patch("tournaments.rating_submission._request", return_value=answer):
            response = self.client.post(self.url(), follow=True)
        self.assertContains(response, "found problems with the games")
        self.assertContains(response, "Player 1 has 2 opponents")

    def test_unreachable_is_queued_not_lost(self):
        self.client.force_login(self.owner)
        with patch(
            "tournaments.rating_submission._request",
            side_effect=SubmissionTransportError("Could not reach it."),
        ):
            response = self.client.post(self.url(), follow=True)
        self.assertContains(response, "Saved, but not sent yet")
        s = RatingSubmission.objects.get()
        self.assertEqual((s.status, s.remote_id), ("queued", None))
        self.assertFalse(AdminAction.objects.get(kind=AdminAction.RATING_SUBMISSION).ok)

    def test_a_refusal_is_final_and_says_what_to_fix(self):
        # cocodb answers 400 when it cannot read the document: resending the
        # same one cannot help, so it is not queued for the hourly retry.
        import io
        import urllib.error

        why = "Division 1: Player 5: ZZ5 is not a CoCo player number"
        refusal = urllib.error.HTTPError(
            "https://central.example/api/submissions/",
            400,
            "Bad Request",
            {},
            io.BytesIO(f'{{"error": "{why}"}}'.encode()),
        )
        self.client.force_login(self.owner)
        with patch("urllib.request.urlopen", side_effect=refusal):
            response = self.client.post(self.url(), follow=True)
        self.assertContains(
            response, f"Not submitted: the CoCo ratings database refused it. {why}."
        )
        self.assertNotContains(response, "every hour")
        s = RatingSubmission.objects.get()
        self.assertEqual((s.status, s.remote_id), ("refused", None))

        # The sync leaves it alone...
        with patch("tournaments.rating_submission._request") as req:
            sync_submissions(RosterSync())
        req.assert_not_called()
        # ...and the director may submit again once they have fixed it, even
        # though a fix to a player's number leaves the results unchanged.
        with patch("tournaments.rating_submission._request", return_value=ACCEPTED):
            response = self.client.post(self.url(), follow=True)
        self.assertContains(response, "Submitted for rating")
        self.assertEqual(RatingSubmission.objects.count(), 2)

    def test_not_twice_unless_something_changed(self):
        self.client.force_login(self.owner)
        with patch("tournaments.rating_submission._request", return_value=ACCEPTED):
            self.client.post(self.url())
            response = self.client.post(self.url(), follow=True)
        self.assertContains(response, "nothing has changed since")
        self.assertEqual(RatingSubmission.objects.count(), 1)


@CONFIGURED
class SyncTests(SubmissionFixture):
    def submission(self, **kw):
        doc, digests = build_document(self.tournament, self.owner)
        return RatingSubmission.objects.create(
            tournament=self.tournament, document=doc, digests=digests, **kw
        )

    def test_a_queued_submission_is_sent(self):
        s = self.submission()
        record = RosterSync()
        with patch("tournaments.rating_submission._request", return_value=ACCEPTED):
            sync_submissions(record)
        s.refresh_from_db()
        self.assertEqual(s.remote_id, 7)
        self.assertIn("awaiting sign-off", record.submission_notes[0])

    def test_approval_renumbers_the_guest_through_the_log(self):
        s = self.submission(remote_id=7, status="awaiting_signoff")
        approved = {**ACCEPTED, "status": "approved", "id_map": {"T-9": "0266"}}
        record = RosterSync()
        with patch(
            "tournaments.rating_submission._request", return_value=approved
        ) as req:
            sync_submissions(record)
        self.assertTrue(req.call_args.args[0].endswith("/submissions/7/"))
        self.guest.refresh_from_db()
        self.assertEqual(self.guest.player_number, "0266")
        self.assertFalse(self.guest.is_provisional)
        self.assertTrue(
            self.tournament.events.filter(event_type="player_number_changed").exists()
        )
        s.refresh_from_db()
        self.assertTrue(s.id_map_applied)
        self.assertTrue(any("T-9 -> 0266" in n for n in record.submission_notes))

    def test_the_id_map_lands_before_the_roster_so_nothing_is_held_back(self):
        # The roster the deploy publishes already lists the guest under the
        # number staff gave them. Were the roster applied first, that row
        # would match the guest by name and wait for someone to confirm what
        # the id map does a moment later (found end to end, 2026-11-29).
        from tournaments.roster_sync import run_sync

        self.submission(remote_id=7, status="awaiting_signoff")
        approved = {**ACCEPTED, "status": "approved", "id_map": {"T-9": "0266"}}
        roster = {
            "schema": "coco.roster/1",
            "generated_at": "2026-11-29T00:00:00Z",
            "players": [
                {
                    "player_number": "0266",
                    "name": self.guest.name,
                    "rating": 1433,
                    "deviation": 117.0,
                    "career_games": 4,
                    "last_played": "2026-11-29",
                }
            ],
        }
        with (
            patch("tournaments.rating_submission._request", return_value=approved),
            patch("tournaments.roster_sync.fetch_roster", return_value=roster),
        ):
            record = run_sync(RosterSync.SCHEDULED)
        self.assertEqual(record.pending, [])
        self.guest.refresh_from_db()
        self.assertEqual((self.guest.player_number, self.guest.rating), ("0266", 1433))

    def test_a_guest_who_is_an_existing_player_is_merged(self):
        existing = Player.objects.create(
            name="Real Person", player_number="0500", rating=1600
        )
        s = self.submission(remote_id=7, status="approved", id_map={"T-9": "0500"})
        apply_id_map(s)
        self.assertFalse(Player.objects.filter(player_number="T-9").exists())
        self.assertTrue(self.division.entrants.filter(player=existing).exists())

    def test_applying_twice_is_harmless(self):
        s = self.submission(remote_id=7, status="approved", id_map={"T-9": "0266"})
        apply_id_map(s)
        self.assertEqual(apply_id_map(s), [])

    def test_final_submissions_are_left_alone(self):
        self.submission(remote_id=7, status="rated")
        with patch("tournaments.rating_submission._request") as req:
            sync_submissions(RosterSync())
        req.assert_not_called()


class PanelTests(SubmissionFixture):
    def test_editors_see_the_panel(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.tournament.get_absolute_url())
        self.assertContains(response, "Submit for rating")

    def test_visitors_do_not(self):
        response = self.client.get(self.tournament.get_absolute_url())
        self.assertNotContains(response, "Submit for rating")


@CONFIGURED
class ResubmissionNoteTests(SubmissionFixture):
    def test_the_directors_note_goes_with_a_resubmission(self):
        doc, _ = build_document(
            self.tournament, self.owner, note="  Round 2 corrected.  "
        )
        self.assertEqual(doc["note"], "Round 2 corrected.")
        doc, _ = build_document(self.tournament, self.owner)
        self.assertNotIn("note", doc)

    def test_the_form_sends_it(self):
        self.client.force_login(self.owner)
        RatingSubmission.objects.create(
            tournament=self.tournament,
            document={},
            digests={},
            remote_id=1,
            status="rated",
        )
        slip = ResultSlip.objects.filter(division=self.division).first()
        slip.winner_score += 10
        slip.save()
        url = reverse("tournament_submit_rating", kwargs=self.tournament.slug_kwargs())
        with patch(
            "tournaments.rating_submission._request", return_value=ACCEPTED
        ) as req:
            self.client.post(url, {"note": "Round 1 fixed"})
        self.assertEqual(req.call_args.kwargs["body"]["note"], "Round 1 fixed")
