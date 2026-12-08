"""Tests for the standalone renderer. Plain ``unittest``: run with
``python -m unittest pairing_diagram.tests`` (Django's runner finds them too)."""

import json
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET

from pairing_diagram import render_html, render_svg, validate
from pairing_diagram.render import NEUTRAL, assign_lanes

SVG = "{http://www.w3.org/2000/svg}"


def spec(pairs, n=6, **extra):
    return {
        "players": [f"Player {i}" for i in range(1, n + 1)],
        "rounds": [{"label": "Round 1", "pairs": pairs}],
        **extra,
    }


def bracket_paths(svg):
    """The coloured (not halo) path of each bracket, as (d, stroke)."""
    root = ET.fromstring(svg)
    return [
        (p.get("d"), p.get("stroke"))
        for g in root.iter(f"{SVG}g")
        for p in g.iter(f"{SVG}path")
        if p.get("stroke") != "#ffffff"
    ]


class LaneTests(unittest.TestCase):
    def test_nested_brackets_sit_inside_their_container(self):
        # 0-5 contains 1-4 contains 2-3.
        self.assertEqual(assign_lanes([(0, 5), (1, 4), (2, 3)]), [2, 1, 0])

    def test_disjoint_brackets_share_the_innermost_lane(self):
        self.assertEqual(assign_lanes([(0, 1), (2, 3), (4, 5)]), [0, 0, 0])

    def test_crossing_brackets_take_separate_lanes(self):
        self.assertEqual(sorted(assign_lanes([(0, 2), (1, 3)])), [0, 1])

    def test_a_bye_inside_a_bracket_pushes_it_out(self):
        self.assertEqual(assign_lanes([(0, 2), (1, 1)]), [1, 0])


class ValidateTests(unittest.TestCase):
    def test_a_player_paired_twice_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Player 1 is paired twice"):
            validate(spec([[0, 1], [0, 2]]))

    def test_an_index_out_of_range_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no player 9"):
            validate(spec([[0, 9]]))

    def test_a_player_paired_with_themself_is_refused(self):
        with self.assertRaisesRegex(ValueError, "themself"):
            validate(spec([[2, 2]]))


class RenderTests(unittest.TestCase):
    def test_one_bracket_per_pair_and_a_circle_per_bye(self):
        svg = render_svg(spec([[0, 3], {"players": [1, 2]}, [4, None]], n=5))
        self.assertEqual(len(bracket_paths(svg)), 3)
        root = ET.fromstring(svg)
        byes = [c for c in root.iter(f"{SVG}circle") if c.get("fill") == "#ffffff"]
        # The bye in the diagram, and its legend entry.
        self.assertEqual(len(byes), 2)

    def test_groups_colour_their_brackets_and_appear_in_the_legend(self):
        s = spec(
            [
                {"players": [0, 1], "group": "top"},
                {"players": [2, 3], "group": "bottom"},
                [4, 5],
            ],
            groups={"top": {"label": "Contenders", "color": "#123456"}},
        )
        svg = render_svg(s)
        colors = [stroke for _, stroke in bracket_paths(svg)]
        self.assertIn("#123456", colors)
        self.assertIn(NEUTRAL, colors)  # the ungrouped pair
        self.assertEqual(len(set(colors)), 3)  # "bottom" took a palette colour
        self.assertIn("Contenders", svg)
        self.assertIn(">bottom<", svg)  # an undeclared group is labelled by key

    def test_names_are_escaped(self):
        svg = render_svg({**spec([[0, 1]], n=2), "players": ["A & B", "<C>"]})
        ET.fromstring(svg)  # still well-formed
        self.assertIn("A &amp; B", svg)

    def test_every_round_gets_a_column(self):
        s = spec([[0, 1]], n=2)
        s["rounds"].append({"label": "Round 2", "pairs": [[1, 0]]})
        svg = render_svg(s)
        self.assertIn("Round 2", svg)
        starts = {d.split()[0] for d, _ in bracket_paths(svg)}
        self.assertEqual(len(starts), 2)

    def test_html_wraps_the_svg(self):
        html = render_html(spec([[0, 1]], n=2, title="Demo"))
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("<svg", html)
        self.assertIn("<title>Demo</title>", html)

    def test_command_line(self):
        out = subprocess.run(
            [sys.executable, "-m", "pairing_diagram", "-"],
            input=json.dumps(spec([[0, 1]], n=2)),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertTrue(out.startswith("<svg"))


class StandaloneTests(unittest.TestCase):
    def test_imports_only_the_standard_library(self):
        """The package is meant to be lifted out of Baxter as it stands."""
        import ast
        from pathlib import Path

        for path in Path(__file__).parent.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    top = name.split(".")[0]
                    self.assertTrue(
                        top in sys.stdlib_module_names or top == "pairing_diagram",
                        f"{path.name} imports {name}",
                    )


if __name__ == "__main__":
    unittest.main()
