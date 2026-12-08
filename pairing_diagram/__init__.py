"""Pairing diagrams: a column of names with bracket lines joining each pair.

Standalone — standard library only, nothing from Baxter — so it can draw a
diagram for any document. The input is a plain dict (or the same as JSON):

    {
      "title": "Quads (Equalized), 10 players",        # optional
      "players": ["Player 1", "Player 2", ...],        # top to bottom
      "rounds": [                                      # one bracket column each
        {"label": "Round 1",
         "pairs": [{"players": [0, 3], "group": "q1"}, # indices into players
                   [1, 2],                             # a bare pair is fine
                   {"players": [4, null]}]},           # null = a bye
        ...
      ],
      "groups": {                                      # optional bracket colours
        "q1": {"label": "Quad 1", "color": "#2a6fdb"}  # color optional
      },
      "legend": true                                   # optional, default true
    }

A group is any larger grouping worth seeing at a glance — the quad or six a
pair belongs to, contenders and non-contenders. A pair with no group is drawn
in a neutral colour. Groups with no colour take one from a fixed palette in the
order they are first used.

``render_svg(spec)`` returns an SVG document; ``render_html(spec)`` wraps it
in a page. ``python -m pairing_diagram spec.json -o out.svg`` does either from
the command line (the output's extension picks the format).
"""

from .render import render_html, render_svg, validate

__all__ = ["render_html", "render_svg", "validate"]
