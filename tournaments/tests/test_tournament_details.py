"""A tournament's director and end date (plans/PLAN_PUBLIC_API.md §4).

Public fields that go through the event log like everything else, so a replay
recreates them, and a log written before they existed still replays.
"""

from datetime import date

from django.test import TestCase
from django.urls import reverse

from tournaments.commands import create_tournament, update_tournament
from tournaments.forms import TournamentForm
from tournaments.models import Tournament
from tournaments.replay import events_from_tournament, replay
from users.models import User


def payload(**extra):
    return {
        "name": "Champs",
        "location": "X",
        "start_date": "2026-04-01",
        "default_division": {"name": "Open"},
        **extra,
    }


class DetailsTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="td-details", password="pw", first_name="Ada", last_name="Lovelace"
        )

    def test_created_and_replayed(self):
        t = create_tournament(
            None, self.owner, payload(end_date="2026-04-03", director="Ada Lovelace")
        )
        self.assertEqual((t.end_date, t.director), (date(2026, 4, 3), "Ada Lovelace"))
        events = events_from_tournament(t)
        t.delete()
        again = replay(events, verify=True).tournament
        self.assertEqual(
            (again.end_date, again.director), (date(2026, 4, 3), "Ada Lovelace")
        )

    def test_a_log_from_before_them_still_replays(self):
        t = create_tournament(None, self.owner, payload())
        self.assertEqual((t.end_date, t.director), (None, ""))
        t.director = "Set by hand"
        t.save()
        # An update logged before the fields existed leaves them alone.
        update_tournament(
            t,
            self.owner,
            {"name": "Champs", "location": "Y", "start_date": "2026-04-01"},
        )
        t.refresh_from_db()
        self.assertEqual(t.director, "Set by hand")

    def test_an_update_sets_them(self):
        t = create_tournament(None, self.owner, payload())
        update_tournament(
            t,
            self.owner,
            {
                "name": "Champs",
                "location": "X",
                "start_date": "2026-04-01",
                "end_date": "2026-04-02",
                "director": "B. Director",
            },
        )
        t.refresh_from_db()
        self.assertEqual((t.end_date, t.director), (date(2026, 4, 2), "B. Director"))

    def test_the_end_cannot_come_before_the_start(self):
        form = TournamentForm(
            data={
                "name": "Champs",
                "location": "X",
                "start_date": "2026-04-02",
                "end_date": "2026-04-01",
                "director": "",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("end_date", form.errors)

    def test_the_create_form_suggests_the_creator(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("tournament_create"))
        self.assertEqual(response.context["form"].initial["director"], "Ada Lovelace")
        # The template lists fields one by one, so check they are on the page.
        self.assertContains(response, 'name="end_date"')
        self.assertContains(response, 'name="director"')
        self.assertContains(response, 'value="Ada Lovelace"')

    def test_created_through_the_form(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("tournament_create"),
            {
                "name": "Form Open",
                "location": "X",
                "start_date": "2026-05-01",
                "end_date": "2026-05-02",
                "director": "Ada Lovelace",
                "editor_usernames": "",
            },
        )
        t = Tournament.objects.get(name="Form Open")
        self.assertEqual((t.end_date, t.director), (date(2026, 5, 2), "Ada Lovelace"))
        created = t.events.get(event_type="tournament_created").payload
        self.assertEqual(
            (created["end_date"], created["director"]), ("2026-05-02", "Ada Lovelace")
        )

    def test_sent_to_the_ratings_database(self):
        from tournaments.rating_submission import build_document

        t = create_tournament(
            None, self.owner, payload(end_date="2026-04-03", director="Ada Lovelace")
        )
        doc, _ = build_document(t, self.owner)
        self.assertEqual(doc["tournament"]["director"], "Ada Lovelace")
        self.assertEqual(doc["tournament"]["end_date"], "2026-04-03")
