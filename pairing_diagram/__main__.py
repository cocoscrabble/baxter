"""``python -m pairing_diagram spec.json [-o out.svg|out.html]``.

Reads the spec (``-`` for stdin) and writes SVG to stdout, or to ``-o``; an
``.html`` output, or ``--format html``, gets a standalone page instead.
"""

import argparse
import json
import sys

from .render import render_html, render_svg


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m pairing_diagram")
    parser.add_argument("spec", help="JSON spec file, or - for stdin")
    parser.add_argument("-o", "--output", help="output file (default stdout)")
    parser.add_argument("--format", choices=["svg", "html"])
    args = parser.parse_args(argv)

    with sys.stdin if args.spec == "-" else open(args.spec) as f:
        spec = json.load(f)
    fmt = args.format or (
        "html" if args.output and args.output.endswith((".html", ".htm")) else "svg"
    )
    try:
        text = render_html(spec) if fmt == "html" else render_svg(spec)
    except ValueError as e:
        parser.exit(2, f"pairing_diagram: {e}\n")
    if args.output:
        with open(args.output, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
