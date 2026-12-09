"""The Baxter driver for pairing diagrams: specs built from the engine and from
a division's stored pairings."""

import io
import json
import tempfile

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from tournaments.generate_pairings import regenerate_pairings
from tournaments.pairing_diagram.driver import spec_from_division, spec_from_engine
from tournaments.tests.test_byes import make_division
from users.models import User


def legend(spec):
    return sorted(g["label"] for g in spec.get("groups", {}).values())


class FromEngineTests(SimpleTestCase):
    def test_quads_with_a_leftover_six(self):
        spec = spec_from_engine("Quads_Equalized", 10)
        self.assertEqual(len(spec["rounds"]), 3)  # the block's default length
        self.assertEqual(spec["players"][0], "Player 1")
        self.assertEqual(legend(spec), ["Quad: 1, 2, 3, 4", "Six: 5, 6, 7, 8, 9, 10"])

    def test_a_group_with_the_bye_counts_it(self):
        spec = spec_from_engine("Sixes", 15)
        self.assertEqual(len(spec["rounds"]), 5)
        self.assertIn("Group of 10: 7, 8, 9, 10, 11, 12, 13, 14, 15, bye", legend(spec))
        byes = [
            p for r in spec["rounds"] for p in r["pairs"] if p["players"][1] is None
        ]
        self.assertEqual(len(byes), 5)

    def test_pairs_that_form_no_larger_group_are_left_uncoloured(self):
        spec = spec_from_engine("KotH", 12)
        self.assertNotIn("groups", spec)
        self.assertTrue(all("group" not in p for p in spec["rounds"][0]["pairs"]))

    def test_an_unpairable_field_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "field too small for quads"):
            spec_from_engine("Quads_Clustered", 2)


class FromDivisionTests(TestCase):
    def test_stored_pairings_by_seed(self):
        owner = User.objects.create_user(username="o", password="pw")
        division = make_division(
            owner, 7, 3, pairing="Quads_Clustered", first_number=700
        )
        regenerate_pairings(division)
        spec = spec_from_division(division, [1, 2, 3])
        self.assertEqual(spec["players"][0], "P700")
        self.assertEqual(legend(spec), ["Quad: 1, 2, 3, 4", "Quad: 5, 6, 7, bye"])
        self.assertEqual([len(r["pairs"]) for r in spec["rounds"]], [4, 4, 4])

    def test_command_writes_svg(self):
        out = io.StringIO()
        call_command(
            "pairing_diagram", "--strategy", "Sixes", "--players", "8", stdout=out
        )
        self.assertTrue(out.getvalue().startswith("<svg"))


class CommandTests(SimpleTestCase):
    def test_a_written_spec_draws_back(self):
        spec = io.StringIO()
        call_command(
            "pairing_diagram",
            "--strategy",
            "Sixes",
            "--players",
            "14",
            "--spec",
            stdout=spec,
        )
        edited = json.loads(spec.getvalue())
        edited["groups"]["g1"]["label"] = "Contenders"
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(edited, f)
            f.flush()
            out = io.StringIO()
            call_command("pairing_diagram", "--from-spec", f.name, stdout=out)
        self.assertIn("Contenders", out.getvalue())


class PublicPageTests(TestCase):
    """The page is public: every request here is logged out."""

    def get(self, **params):
        return self.client.get(reverse("pairing_diagram"), params)

    def test_unsubmitted_shows_the_form_and_no_diagram(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="strategy"')
        self.assertNotContains(response, "<svg")

    def test_draws_a_block_with_its_groups(self):
        response = self.get(strategy="Sixes", players=16, groups="on")
        self.assertContains(response, "<svg")
        self.assertContains(response, "Round 5")  # sixes default to 5 rounds
        self.assertContains(
            response, "Group of 10: 7, 8, 9, 10, 11, 12, 13, 14, 15, 16"
        )
        self.assertContains(response, "format=svg")

    def test_a_results_driven_strategy_draws_round_one_only(self):
        response = self.get(strategy="KotH", players=8, rounds=5)
        self.assertContains(response, "Round 1")
        self.assertNotContains(response, "Round 2")
        self.assertContains(response, "only round 1")

    def test_downloads(self):
        svg = self.get(strategy="Quads_Clustered", players=8, format="svg")
        self.assertEqual(svg["Content-Type"], "image/svg+xml; charset=utf-8")
        self.assertIn("attachment", svg["Content-Disposition"])
        self.assertTrue(svg.content.startswith(b"<svg"))
        html = self.get(strategy="Quads_Clustered", players=8, format="html")
        self.assertTrue(html.content.startswith(b"<!DOCTYPE html>"))

    def test_bounds_are_enforced(self):
        response = self.get(strategy="RoundRobin", players=500)
        self.assertNotContains(response, "<svg")
        self.assertContains(response, "less than or equal to 64")
        response = self.get(strategy="COP", players=8)
        self.assertNotContains(response, "<svg")

    def test_an_unpairable_field_is_reported(self):
        response = self.get(strategy="Quads_Clustered", players=2)
        self.assertContains(response, "field too small for quads")
