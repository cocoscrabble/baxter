"""Mirroring the central database's official ratings (PLAN_RATINGS_INTERCHANGE §4).

The feed is the central database's account of what each rated tournament did
to its players. What matters here is that Baxter attaches it to the right
division and only the right one, rewrites a division's mirror only when the
feed's account of it actually changed (that is what the public API's
last-modified time will read), and that a sync nobody watched still leaves a
legible record when the feed misbehaves.
"""

import json
from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from tournaments.events import division_digest
from tournaments.models import (
    AdminAction,
    Division,
    Entrant,
    OfficialRatings,
    OfficialResult,
    Player,
    RosterSync,
    Tournament,
)
from tournaments.official_ratings import (
    SCHEMA,
    RatingsFeedError,
    apply_feed,
    link,
    parse_feed,
)
from tournaments.roster_sync import run_sync
from users.models import User

from .test_roster_import import entry, roster

START = date(2026, 11, 7)


def result(number, name, old=1700, new=1720, **kw):
    row = {
        "player_number": number,
        "name": name,
        "old_rating": old,
        "new_rating": new,
        "old_deviation": 80.0,
        "new_deviation": 78.5,
        "games": 14,
        "wins": 9.0,
        "losses": 5.0,
        "spread": 400,
        "performance": new + 30,
    }
    row.update(kw)
    return row


def feed_entry(
    division, filename="nacc2026-d1", day=START, results=None, sha="a" * 64, source=None
):
    return {
        "filename": filename,
        "name": "NACC",
        "division": "D1",
        "city": "Seattle",
        "date": day.isoformat(),
        "order": 0,
        "source": source if source is not None else f"baxter:{division.public_id}",
        "results_sha256": sha,
        "results": results
        if results is not None
        else [result("0233", "Alec"), result("0012", "Bea", 1500, 1488)],
    }


def feed(*entries):
    return json.dumps(
        {"schema": SCHEMA, "generated_at": "x", "tournaments": list(entries)}
    )


class FeedFixture(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="td-official", password="pw")
        self.tournament = Tournament.objects.create(
            name="NACC", location="Seattle", start_date=START, owner=self.owner
        )
        self.division = Division.objects.create(tournament=self.tournament, name="D1")

    def apply(self, *entries, now=None):
        return apply_feed(parse_feed(feed(*entries)), now=now)


class ParseFeedTests(TestCase):
    def test_a_feed_from_before_performance_still_parses(self):
        row = result("0233", "Alec")
        del row["performance"]
        entry = {"filename": "t", "date": "2026-11-07", "results": [row]}
        (parsed,) = parse_feed(json.dumps({"schema": SCHEMA, "tournaments": [entry]}))
        self.assertIsNone(parsed.results[0]["performance"])

    def test_not_json(self):
        with self.assertRaisesRegex(RatingsFeedError, "not JSON"):
            parse_feed(b"<html>")

    def test_the_wrong_schema(self):
        with self.assertRaisesRegex(RatingsFeedError, "coco.ratings/1"):
            parse_feed(json.dumps({"schema": "coco.roster/1", "players": []}))

    def test_a_result_missing_a_field_fails_the_whole_feed(self):
        """A short row must not quietly blank a division's ratings."""
        bad = {
            "filename": "t",
            "date": "2026-11-07",
            "results": [{"player_number": "1"}],
        }
        with self.assertRaisesRegex(RatingsFeedError, "'t' is malformed"):
            parse_feed(json.dumps({"schema": SCHEMA, "tournaments": [bad]}))


class LinkTests(FeedFixture):
    def linked(self, **kw):
        return link(parse_feed(feed(feed_entry(self.division, **kw))))

    def test_a_good_source_links(self):
        linked, unlinked = self.linked()
        self.assertEqual(list(linked), [self.division])
        self.assertEqual(unlinked, [])

    def test_a_tournament_with_no_source_is_not_ours_and_not_mentioned(self):
        self.assertEqual(self.linked(source=""), ({}, []))

    def test_another_databases_division_finds_nothing_here(self):
        """A laptop reading production's feed: the ids are not its own."""
        _, unlinked = self.linked(source="baxter:d_00000000")
        self.assertIn("names no division here", unlinked[0])

    def test_a_pk_is_not_a_source(self):
        """Sources name public ids, which survive replay; pks do not."""
        _, unlinked = self.linked(
            source=f"baxter:{self.tournament.pk}:{self.division.pk}"
        )
        self.assertIn("unrecognised source", unlinked[0])

    def test_the_date_does_not_matter(self):
        """No date heuristic: the public id alone identifies the division."""
        linked, _ = self.linked(day=START + timedelta(days=60))
        self.assertEqual(list(linked), [self.division])

    def test_a_test_division_or_sandbox_is_never_linked(self):
        self.division.is_test = True
        self.division.save()
        _, unlinked = self.linked()
        self.assertIn("test division", unlinked[0])

        self.division.is_test = False
        self.division.save()
        self.tournament.is_fake = True
        self.tournament.save()
        _, unlinked = self.linked()
        self.assertIn("test division", unlinked[0])

    def test_an_unrecognised_source(self):
        _, unlinked = self.linked(source="tsh:12")
        self.assertIn("unrecognised source", unlinked[0])

    def test_two_entries_for_one_division(self):
        entries = parse_feed(
            feed(
                feed_entry(self.division),
                feed_entry(self.division, filename="nacc2026-d1-again"),
            )
        )
        linked, unlinked = link(entries)
        self.assertEqual(linked[self.division].filename, "nacc2026-d1")
        self.assertIn("is already nacc2026-d1", unlinked[0])


class ApplyFeedTests(FeedFixture):
    def test_a_new_rating_is_mirrored(self):
        outcome = self.apply(feed_entry(self.division))
        self.assertEqual(outcome.changed, ["NACC / D1"])
        official = self.division.official_ratings
        self.assertEqual(official.filename, "nacc2026-d1")
        self.assertEqual(
            {r.player_number: r.new_rating for r in official.results.all()},
            {"0233": 1720, "0012": 1488},
        )
        self.assertEqual(official.results.get(player_number="0233").performance, 1750)

    def test_an_unchanged_feed_touches_nothing(self):
        """``updated_at`` is the public API's last-modified: it must not move
        just because a sync ran."""
        first = timezone.now() - timedelta(days=3)
        self.apply(feed_entry(self.division), now=first)
        outcome = self.apply(feed_entry(self.division))
        self.assertEqual(outcome.changed, [])
        self.assertEqual(self.division.official_ratings.updated_at, first)

    def test_result_order_in_the_feed_is_not_a_change(self):
        self.apply(feed_entry(self.division))
        reordered = feed_entry(self.division)
        reordered["results"].reverse()
        self.assertEqual(self.apply(reordered).changed, [])

    def test_a_rerating_is_a_change(self):
        """A late addition ahead of this tournament re-rates it."""
        first = timezone.now() - timedelta(days=3)
        self.apply(feed_entry(self.division), now=first)
        revised = feed_entry(
            self.division,
            results=[result("0233", "Alec", new=1725), result("0012", "Bea")],
        )
        self.assertEqual(self.apply(revised).changed, ["NACC / D1"])
        official = OfficialRatings.objects.get(division=self.division)
        self.assertGreater(official.updated_at, first)
        self.assertEqual(official.results.get(player_number="0233").new_rating, 1725)
        self.assertEqual(official.results.count(), 2)

    def test_a_new_performance_is_a_change(self):
        """The first sync after the feed gained performance rewrites the mirror."""
        self.apply(feed_entry(self.division))
        revised = feed_entry(self.division)
        revised["results"][0]["performance"] += 5
        self.assertEqual(self.apply(revised).changed, ["NACC / D1"])

    def test_a_new_results_file_is_a_change(self):
        self.apply(feed_entry(self.division))
        self.assertEqual(
            self.apply(feed_entry(self.division, sha="b" * 64)).changed, ["NACC / D1"]
        )

    def test_leaving_the_feed_keeps_the_row_and_its_time(self):
        """A withdrawn tournament: results gone, but *when* they went is kept."""
        self.apply(feed_entry(self.division), now=timezone.now() - timedelta(days=3))
        outcome = self.apply()
        self.assertEqual(outcome.changed, ["NACC / D1"])
        official = OfficialRatings.objects.get(division=self.division)
        self.assertFalse(official.is_rated)
        self.assertEqual(OfficialResult.objects.count(), 0)
        self.assertEqual(self.apply().changed, [])

    def test_the_mirror_is_not_tournament_state(self):
        """Not in the digest, so replay can never disagree about it."""
        before = division_digest(self.division)
        self.apply(feed_entry(self.division))
        self.assertEqual(division_digest(self.division), before)


def roster_served():
    return patch(
        "tournaments.roster_sync.fetch_roster",
        return_value=json.dumps(roster(entry("0233", "Alec"))).encode(),
    )


@override_settings(
    RATINGS_API_URL="https://central.example/api/ratings/", ROSTER_API_TOKEN="t"
)
class SyncTests(FeedFixture):
    """The feed rides on the roster sync's record and admin-log entry."""

    def test_a_scheduled_run_mirrors_the_feed(self):
        body = feed(feed_entry(self.division)).encode()
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed", return_value=(body, '"v1"')
            ) as fetch,
        ):
            record = run_sync(RosterSync.SCHEDULED)
        fetch.assert_called_once_with(etag="")
        self.assertTrue(record.feed_checked)
        self.assertEqual(record.feed_changed, ["NACC / D1"])
        self.assertEqual(record.feed_etag, '"v1"')
        self.assertIn("Official ratings: 1 division changed", record.summary())
        self.assertTrue(self.division.official_ratings.is_rated)

    def test_the_next_run_sends_the_etag_and_a_304_changes_nothing(self):
        body = feed(feed_entry(self.division)).encode()
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed", return_value=(body, '"v1"')
            ),
        ):
            run_sync(RosterSync.SCHEDULED)
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed", return_value=(None, '"v1"')
            ) as fetch,
        ):
            record = run_sync(RosterSync.SCHEDULED)
        fetch.assert_called_once_with(etag='"v1"')
        self.assertTrue(record.feed_unchanged)
        self.assertIn("Official ratings: unchanged", record.summary())

    def test_a_failed_feed_is_recorded_and_flagged(self):
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed",
                side_effect=RatingsFeedError(
                    "The central database rejected the token."
                ),
            ),
        ):
            record = run_sync(RosterSync.SCHEDULED)
        self.assertTrue(record.ok)  # the roster half still worked
        self.assertIn("rejected the token", record.feed_error)
        action = AdminAction.objects.get(kind=AdminAction.ROSTER_PULL)
        self.assertFalse(action.ok)
        self.assertIn("rejected the token", action.error)

    def test_a_failed_feed_does_not_lose_the_etag_we_hold(self):
        body = feed(feed_entry(self.division)).encode()
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed", return_value=(body, '"v1"')
            ),
        ):
            run_sync(RosterSync.SCHEDULED)
        with (
            roster_served(),
            patch(
                "tournaments.official_ratings.fetch_feed",
                side_effect=RatingsFeedError("down"),
            ),
        ):
            run_sync(RosterSync.SCHEDULED)
        self.assertEqual(RosterSync.last_feed_etag(), '"v1"')

    def test_an_uploaded_snapshot_fetches_no_feed(self):
        """Upload is the offline path: it must not reach for the network."""
        raw = json.dumps(roster(entry("0233", "Alec"))).encode()
        with patch("tournaments.official_ratings.fetch_feed") as fetch:
            record = run_sync(RosterSync.UPLOAD, raw)
        fetch.assert_not_called()
        self.assertFalse(record.feed_checked)


class RatingsPageTests(FeedFixture):
    def setUp(self):
        super().setUp()
        for number, name in (("0233", "Alec"), ("0012", "Bea")):
            player = Player.objects.create(name=name, player_number=number, rating=1700)
            Entrant.enter(self.division, player, Entrant.objects.count() + 1)

    def url(self):
        return reverse("division_live_ratings", kwargs=self.division.slug_kwargs())

    def test_official_ratings_lead_once_they_exist(self):
        self.apply(feed_entry(self.division))
        response = self.client.get(self.url())
        self.assertContains(response, "<strong>Official.</strong>", html=False)
        self.assertContains(response, "1720")
        self.assertEqual(
            [r["result"].player_number for r in response.context["official"]["rows"]],
            ["0233", "0012"],
        )

    def test_without_them_the_page_is_the_projection(self):
        response = self.client.get(self.url())
        self.assertIsNone(response.context["official"])
        self.assertContains(response, "Projected ratings: D1")
