"""Pairing diagrams: a column of names with bracket lines joining each pair.

Two halves:

* ``render`` draws a diagram from a plain spec. It imports nothing beyond the
  standard library (a test holds it to that), so it stays easy to reason about
  and to lift out. The spec format is in its docstring.
* ``driver`` builds that spec in Baxter terms: from the engine for a strategy
  over a synthetic field, or from a division's stored pairings.

Frontends: ``manage.py pairing_diagram`` and the public page at
``/pairing-diagram/`` (``views.PairingDiagramView``).
"""

from .render import render_html, render_svg, validate

__all__ = ["render_html", "render_svg", "validate"]
