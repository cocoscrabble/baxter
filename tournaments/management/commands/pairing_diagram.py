"""Draw a pairing diagram (``pairing_diagram``) for documentation.

    manage.py pairing_diagram --strategy Quads_Equalized --players 10 -o quads.svg
    manage.py pairing_diagram --division d_abc123 --rounds 4-6 -o r4-6.html

    manage.py pairing_diagram --from-spec edited.json -o edited.svg

``--strategy`` pairs a synthetic field (Player 1 .. Player n, seeded in that
order) through the engine; ``--division`` draws that division's stored
pairings. Brackets are coloured by the groups the rounds form unless
``--no-groups``. ``--spec`` writes the renderer's JSON input instead, to edit
by hand (contenders, say) and draw with ``--from-spec``.
"""

import json
import sys

from django.core.management.base import BaseCommand, CommandError

from tournaments.models import Division
from tournaments.pairing_diagram import render_html, render_svg
from tournaments.pairing_diagram.driver import spec_from_division, spec_from_engine


def _round_range(text):
    try:
        if "-" in text:
            lo, hi = (int(x) for x in text.split("-", 1))
            return list(range(lo, hi + 1))
        return [int(x) for x in text.split(",")]
    except ValueError:
        raise CommandError(f"--rounds: expected N, N-M or N,M,...; got {text!r}")


class Command(BaseCommand):
    help = "Draw a pairing diagram (SVG or HTML) from the engine or a division."

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--strategy", help="a pairing strategy, e.g. Sixes")
        source.add_argument("--division", help="a division's public id (d_...)")
        source.add_argument("--from-spec", help="draw a spec JSON file (- for stdin)")
        parser.add_argument("--players", type=int, help="field size (--strategy)")
        parser.add_argument(
            "--rounds",
            help="--strategy: how many rounds (default: the block's length); "
            "--division: which rounds, as N, N-M or N,M,...",
        )
        parser.add_argument("--title")
        parser.add_argument("--no-groups", action="store_true")
        parser.add_argument("--spec", action="store_true", help="write the JSON spec")
        parser.add_argument(
            "-o", "--output", help="file (.svg or .html); default stdout"
        )

    def handle(self, *args, **opts):
        groups = not opts["no_groups"]
        try:
            if opts["from_spec"]:
                spec = self._read_spec(opts["from_spec"])
            elif opts["strategy"]:
                if not opts["players"]:
                    raise CommandError("--strategy needs --players")
                rounds = int(opts["rounds"]) if opts["rounds"] else None
                spec = spec_from_engine(
                    opts["strategy"],
                    opts["players"],
                    rounds,
                    title=opts["title"],
                    groups=groups,
                )
            else:
                division = Division.objects.filter(public_id=opts["division"]).first()
                if division is None:
                    raise CommandError(f"no division {opts['division']}")
                if not opts["rounds"]:
                    raise CommandError("--division needs --rounds")
                spec = spec_from_division(
                    division,
                    _round_range(opts["rounds"]),
                    title=opts["title"],
                    groups=groups,
                )
            out = opts["output"] or ""
            if opts["spec"]:
                text = json.dumps(spec, indent=2) + "\n"
            elif out.endswith((".html", ".htm")):
                text = render_html(spec)
            else:
                text = render_svg(spec)
        except ValueError as e:
            raise CommandError(str(e))
        if out:
            with open(out, "w") as f:
                f.write(text)
            self.stdout.write(f"Wrote {out}")
        else:
            self.stdout.write(text, ending="")

    def _read_spec(self, path):
        try:
            if path == "-":
                return json.load(sys.stdin)
            with open(path) as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise CommandError(f"--from-spec: {e}")
