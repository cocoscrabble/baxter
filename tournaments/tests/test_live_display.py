"""The live display pages: chrome-free, self-refreshing standings, pairings and
recent results for a screen at the venue."""

import ast
import sys
from datetime import timedelta
from pathlib import Path

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from tournaments import live_layout
from tournaments.live_layout import (
    live_columns,
    live_overhead,
    live_shape,
    split_columns,
)
from tournaments.models import Entrant, Pairing, Player, ResultSlip, RoundPairings

from .test_views import setUpTournament


class LiveLayoutTests(SimpleTestCase):
    def test_small_field_stays_in_one_column(self):
        self.assertEqual(live_columns([8], 26), 1)

    def test_larger_field_spreads_across_columns(self):
        self.assertGreater(live_columns([80], 26), 1)
        self.assertLessEqual(live_columns([500], 26), 4)

    def test_wider_tables_get_fewer_columns(self):
        self.assertLessEqual(live_columns([80], 38), live_columns([80], 26))

    def test_a_second_section_counts_toward_the_height(self):
        # Two rounds of pairings stack, so they need more columns than one.
        self.assertGreaterEqual(live_columns([15, 15], 38), live_columns([15], 38))

    def test_tiles_band_whole_sections(self):
        # Eight ten-row tiles in four columns: two bands, each as tall as its
        # tallest tile, each costing a subtitle and header row.
        self.assertEqual(live_shape([10] * 8, 4, tiles=True), (20, live_overhead(2)))
        self.assertEqual(live_shape([10, 3, 5], 2, tiles=True), (15, live_overhead(2)))
        # Never more columns than tiles.
        self.assertEqual(live_columns([4, 4], 10, tiles=True), 2)

    def test_split_reads_down_then_across(self):
        self.assertEqual(split_columns(list(range(7)), 3), [[0, 1, 2], [3, 4, 5], [6]])
        self.assertEqual(split_columns([], 2), [])

    def test_the_layout_imports_only_the_standard_library(self):
        """No Django, no Baxter: the arithmetic stays readable on its own."""
        tree = ast.parse(Path(live_layout.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "no relative imports")
                names = [node.module]
            else:
                continue
            for name in names:
                self.assertIn(name.split(".")[0], sys.stdlib_module_names, name)


class LiveDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setUpTournament(cls)
        cls.player3 = Player.objects.create(
            name="Cara", player_number="003", rating=1400
        )
        cls.player4 = Player.objects.create(
            name="Dan", player_number="004", rating=1300
        )
        cls.entrant3 = Entrant.objects.create(
            division=cls.division, player=cls.player3, number=3
        )
        cls.entrant4 = Entrant.objects.create(
            division=cls.division, player=cls.player4, number=4
        )

    LIVE_PAGES = ("live_standings", "live_pairings", "live_results", "live_statistics")

    def setUp(self):
        # The live pages are for the tournament's directors.
        self.client.login(username="owner", password="testpass123")

    def _url(self, name):
        return reverse(name, kwargs=self.division.slug_kwargs())

    def _create_round(self, round_num, status, pairs):
        rp = RoundPairings.objects.create(
            division=self.division, round=round_num, status=status
        )
        for table, (first, second) in enumerate(pairs, start=1):
            Pairing.objects.create(
                division=self.division,
                round=round_num,
                round_pairings=rp,
                first=first,
                second=second,
                table=table,
            )

    def _slip(self, round_num, winner, loser, created_at):
        slip = ResultSlip.objects.create(
            division=self.division,
            round=round_num,
            winner=winner,
            loser=loser,
            winner_score=400,
            loser_score=300,
            winner_started=True,
        )
        # auto_now_add ignores a passed value, so set it afterwards.
        ResultSlip.objects.filter(pk=slip.pk).update(created_at=created_at)
        return slip

    def test_pages_have_no_site_nav(self):
        for name in self.LIVE_PAGES:
            response = self.client.get(self._url(name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'class="navbar"')
            self.assertContains(response, "data-on-interval__duration.15s")

    def test_poll_returns_only_the_content_fragment(self):
        response = self.client.get(
            self._url("live_standings"), headers={"Datastar-Request": "true"}
        )
        body = b"".join(response.streaming_content).decode()
        self.assertIn('id="live-content"', body)
        self.assertNotIn("data-on-interval", body)

    def _subtitles(self, response):
        return [s["subtitle"] for s in response.context["live_sections"]]

    def test_pairings_show_current_round_above_the_one_before(self):
        # Draft (not yet printed) rounds are never shown, and a finished round
        # stays up until the next is published.
        self._create_round(1, RoundPairings.FINISHED, [(self.entrant1, self.entrant2)])
        self._create_round(2, RoundPairings.FINISHED, [(self.entrant1, self.entrant3)])
        self._create_round(3, RoundPairings.DRAFT, [(self.entrant1, self.entrant4)])
        response = self.client.get(self._url("live_pairings"))
        self.assertEqual(self._subtitles(response), ["Round 2", "Round 1"])

        RoundPairings.objects.filter(division=self.division, round=3).update(
            status=RoundPairings.PUBLISHED
        )
        response = self.client.get(self._url("live_pairings"))
        self.assertEqual(self._subtitles(response), ["Round 3", "Round 2"])
        current = response.context["live_sections"][0]["rows"]
        self.assertEqual([e.pairing.second for e in current], [self.entrant4])

    def test_display_can_pin_early_rounds_and_preserve_them_on_poll(self):
        for r in range(1, 6):
            self._create_round(
                r, RoundPairings.PUBLISHED, [(self.entrant1, self.entrant2)]
            )
        url = self._url("live_pairings") + "?rounds=1&rounds=2"
        response = self.client.get(url)
        self.assertEqual(self._subtitles(response), ["Round 1", "Round 2"])
        self.assertEqual(response.context["live_poll_url"], url)
        self.assertContains(response, 'name="rounds" value="1" checked')
        body = b"".join(
            self.client.get(url, headers={"Datastar-Request": "true"}).streaming_content
        ).decode()
        self.assertIn("Round 1", body)
        self.assertIn("Round 2", body)
        self.assertNotIn("Round 5", body)

    def test_display_never_exposes_draft_or_unknown_rounds(self):
        self._create_round(1, RoundPairings.PUBLISHED, [(self.entrant1, self.entrant2)])
        self._create_round(2, RoundPairings.DRAFT, [(self.entrant1, self.entrant3)])
        response = self.client.get(
            self._url("live_pairings"), {"rounds": ["2", "999", "bad"]}
        )
        self.assertEqual(self._subtitles(response), ["Round 1"])
        self.assertEqual(
            [c["round"] for c in response.context["live_round_choices"]], [1]
        )

    def test_pairings_first_round_shows_alone(self):
        self._create_round(1, RoundPairings.PUBLISHED, [(self.entrant1, self.entrant2)])
        response = self.client.get(self._url("live_pairings"))
        self.assertEqual(self._subtitles(response), ["Round 1"])

    def test_pairings_board_offers_no_submit_link(self):
        # The live board shares the public pairings table, which links unplayed
        # games to the result form; the screen must not.
        self._create_round(1, RoundPairings.PUBLISHED, [(self.entrant1, self.entrant2)])
        submit = reverse("resultslip_create", kwargs=self.division.slug_kwargs())
        self.assertContains(self.client.get(self._url("published_pairings")), submit)
        self.assertNotContains(self.client.get(self._url("live_pairings")), submit)

    def test_results_newest_first_without_byes(self):
        now = timezone.now()
        self._create_round(1, RoundPairings.FINISHED, [])
        older = self._slip(1, self.entrant1, self.entrant2, now - timedelta(minutes=5))
        newer = self._slip(1, self.entrant3, self.entrant4, now)
        bye = self.division.bye_entrant()
        self._slip(1, self.entrant1, bye, now + timedelta(minutes=1))
        response = self.client.get(self._url("live_results"))
        self.assertEqual(
            list(response.context["live_sections"][0]["rows"]), [newer, older]
        )
        self.assertNotContains(response, ">Started</th>")

    def _partial_round_two(self):
        """Round 1 done; in round 2 only Alice-Bob has finished (Alice 2-0),
        while Dan (1-0) is still playing Cara."""
        now = timezone.now()
        self._create_round(
            1,
            RoundPairings.FINISHED,
            [
                (self.entrant1, self.entrant2),
                (self.entrant4, self.entrant3),
            ],
        )
        self._create_round(
            2,
            RoundPairings.IN_PROGRESS,
            [
                (self.entrant1, self.entrant2),
                (self.entrant3, self.entrant4),
            ],
        )
        self._slip(1, self.entrant1, self.entrant2, now)
        self._slip(1, self.entrant4, self.entrant3, now)
        self._slip(2, self.entrant1, self.entrant2, now)

    def test_standings_count_a_round_still_being_played(self):
        self._partial_round_two()
        response = self.client.get(self._url("live_standings"))
        (section,) = response.context["live_sections"]
        self.assertEqual(section["subtitle"], "")
        order = [(p.name, p.wins, p.losses) for p in section["rows"]]
        self.assertEqual(
            order,
            [
                ("Alice", 2, 0),
                ("Dan", 1, 0),
                ("Cara", 0, 1),
                ("Bob", 0, 2),
            ],
        )

    def test_standings_ranks_run_on_across_columns(self):
        self._partial_round_two()
        response = self.client.get(self._url("live_standings"))
        (section,) = response.context["live_sections"]
        ranks = [p.rank for column in section["columns"] for p in column]
        self.assertEqual(ranks, list(range(1, len(ranks) + 1)))
        self.assertContains(response, "--live-rows: 4;")

    def test_standings_before_any_result_are_empty(self):
        response = self.client.get(self._url("live_standings"))
        self.assertEqual(response.context["live_sections"], [])
        self.assertContains(response, "No results yet.")

    def test_editor_sees_no_editor_columns(self):
        response = self.client.get(self._url("live_standings"))
        self.assertFalse(response.context["can_edit"])

    def test_only_directors_open_the_pages(self):
        self.client.logout()
        for name in self.LIVE_PAGES:
            response = self.client.get(self._url(name))
            self.assertRedirects(response, f"{reverse('login')}?next={self._url(name)}")
        self.client.login(username="other", password="testpass123")
        for name in self.LIVE_PAGES:
            self.assertEqual(self.client.get(self._url(name)).status_code, 403)

    def test_live_menu_only_in_a_directors_nav(self):
        response = self.client.get(self._url("division_standings"))
        for name in self.LIVE_PAGES:
            self.assertContains(response, self._url(name))
        self.client.logout()
        response = self.client.get(self._url("division_standings"))
        for name in self.LIVE_PAGES:
            self.assertNotContains(response, self._url(name))

    def test_statistics_show_one_category_per_tab(self):
        self._create_round(1, RoundPairings.FINISHED, [])
        self._slip(1, self.entrant1, self.entrant2, timezone.now())
        response = self.client.get(self._url("live_statistics"))
        self.assertEqual(self._subtitles(response), ["Highest wins"])
        tabs = response.context["live_tabs"]
        self.assertEqual([t["active"] for t in tabs][:2], [True, False])
        # Ties has no game here, but keeps its tab.
        self.assertIn("Ties", [t["title"] for t in tabs])

    def test_an_empty_statistics_tab_says_so_and_keeps_polling_it(self):
        self._create_round(1, RoundPairings.FINISHED, [])
        self._slip(1, self.entrant1, self.entrant2, timezone.now())
        url = self._url("live_statistics") + "?table=ties"
        response = self.client.get(url)
        self.assertContains(response, "No games yet.")
        self.assertEqual(response.context["live_poll_url"], url)
