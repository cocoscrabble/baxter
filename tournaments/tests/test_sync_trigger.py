"""``POST /api/sync/``: the ratings database asking Baxter to sync now.

cocodb calls it after a deploy that changed its official ratings, so they show
in Baxter within seconds instead of at the next hourly run.
"""

import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from tournaments.models import RosterSync

from .test_roster_import import entry, roster


def served():
    return patch(
        "tournaments.roster_sync.fetch_roster",
        return_value=json.dumps(roster(entry("0233", "Alec"))).encode(),
    )


@override_settings(SYNC_TRIGGER_TOKEN="t")
class SyncTriggerTests(TestCase):
    def post(self, token="t"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.post(reverse("sync_trigger"), headers=headers)

    def test_it_runs_the_sync_and_says_what_happened(self):
        with served():
            response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertIn("Pulled 1 player", response.json()["summary"])
        self.assertEqual(RosterSync.latest().source, RosterSync.TRIGGERED)

    def test_the_token_is_required(self):
        with served() as fetch:
            self.assertEqual(self.post(token=None).status_code, 401)
            self.assertEqual(self.post(token="wrong").status_code, 401)
        fetch.assert_not_called()
        self.assertFalse(RosterSync.objects.exists())

    @override_settings(SYNC_TRIGGER_TOKEN="")
    def test_an_unset_token_disables_it(self):
        self.assertEqual(self.post(token="").status_code, 401)
        self.assertEqual(self.post(token="anything").status_code, 401)

    def test_post_only(self):
        self.assertEqual(self.client.get(reverse("sync_trigger")).status_code, 405)
