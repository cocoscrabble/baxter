"""Layout and SVG/HTML output for pairing diagrams.

Standard library only (``test_pairing_diagram_render`` holds it to that). The
input is a plain dict (or the same as JSON):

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

``render_svg(spec)`` returns an SVG document; ``render_html(spec)`` wraps it in
a page. Both raise ``ValueError`` for a malformed spec (``validate``).
"""

from html import escape as _html_escape
from xml.sax.saxutils import escape, quoteattr

# Geometry, in px. Text width is estimated rather than measured (there is no
# font engine here), so names get a little more room than they need.
FONT_SIZE = 14
CHAR_W = 0.62 * FONT_SIZE
ROW_H = 26
PAD = 16
NAME_GAP = 12  # names -> first bracket column
TICK = 12  # a column's left edge -> its innermost lane
LANE_W = 12  # between nested brackets
COL_GAP = 28  # between round columns
LABEL_H = 22  # round labels above the columns
TITLE_H = 30
LEGEND_ROW_H = 22
BYE_R = 4

NEUTRAL = "#4a4a4a"
# Okabe-Ito and Tol colours: distinguishable with common colour-vision
# deficiencies, and dark enough for a 2px line on white.
PALETTE = [
    "#0072B2",
    "#D55E00",
    "#009E73",
    "#CC79A7",
    "#E69F00",
    "#56B4E9",
    "#882255",
    "#117733",
    "#332288",
    "#999933",
]
BAND = "#f3f4f6"


def _num(x):
    return f"{x:.1f}".rstrip("0").rstrip(".")


def _text_w(s):
    return len(s) * CHAR_W


def _pairs(round_spec):
    """Normalise a round's pairs to ``(a, b_or_None, group_or_None)``."""
    out = []
    for p in round_spec.get("pairs", []):
        if isinstance(p, dict):
            players, group = p.get("players"), p.get("group")
        else:
            players, group = p, None
        if not isinstance(players, (list, tuple)) or len(players) != 2:
            raise ValueError(f"a pair must name two players (or one and null): {p!r}")
        a, b = players
        if a is None:
            a, b = b, a
        out.append((a, b, group))
    return out


def validate(spec):
    """Raise ``ValueError`` describing the first problem with ``spec``."""
    players = spec.get("players")
    if not isinstance(players, list) or not all(isinstance(n, str) for n in players):
        raise ValueError("players must be a list of names")
    rounds = spec.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        raise ValueError("rounds must be a non-empty list")
    groups = spec.get("groups", {})
    if not isinstance(groups, dict):
        raise ValueError("groups must be a mapping of group key -> {label, color}")
    n = len(players)
    for i, rnd in enumerate(rounds, 1):
        seen = set()
        for a, b, _ in _pairs(rnd):
            if a is None:
                raise ValueError(f"round {i}: a pair with no players")
            if a == b:
                raise ValueError(f"round {i}: player {a} is paired with themself")
            for idx in (a, b):
                if idx is None:
                    continue
                if not isinstance(idx, int) or not 0 <= idx < n:
                    raise ValueError(f"round {i}: no player {idx!r} (0..{n - 1})")
                if idx in seen:
                    raise ValueError(f"round {i}: {players[idx]} is paired twice")
                seen.add(idx)


def assign_lanes(spans):
    """Lane (0 = nearest the names) for each ``(top, bottom)`` row span.

    Shortest spans first, each in the lowest lane where it overlaps nothing
    already placed. A bracket nested inside another therefore always sits
    inside it: whatever pushed the inner one out also overlaps the outer.
    """
    order = sorted(
        range(len(spans)), key=lambda i: (spans[i][1] - spans[i][0], spans[i][0])
    )
    lanes = [0] * len(spans)
    taken = []  # per lane: list of spans
    for i in order:
        top, bottom = spans[i]
        lane = 0
        while lane < len(taken) and any(
            top <= b and t <= bottom for t, b in taken[lane]
        ):
            lane += 1
        if lane == len(taken):
            taken.append([])
        taken[lane].append((top, bottom))
        lanes[i] = lane
    return lanes


def _group_colors(spec):
    """``{group key: (label, colour)}`` for every group a pair uses, in first-use
    order, plus any declared but unused (they are left out of the legend)."""
    declared = spec.get("groups", {})
    used = []
    for rnd in spec["rounds"]:
        for _, _, g in _pairs(rnd):
            if g is not None and g not in used:
                used.append(g)
    colors = {}
    auto = iter(PALETTE * (1 + len(used) // len(PALETTE)))
    for g in used:
        info = declared.get(g, {})
        colors[g] = (str(info.get("label", g)), info.get("color") or next(auto))
    return colors, used


def _layout(spec):
    players = spec["players"]
    rounds = spec["rounds"]
    columns = []
    for rnd in rounds:
        pairs = _pairs(rnd)
        spans = [
            (min(a, b), max(a, b)) if b is not None else (a, a) for a, b, _ in pairs
        ]
        lanes = assign_lanes(spans)
        width = TICK + (max(lanes, default=0)) * LANE_W + BYE_R + 2
        label = str(rnd.get("label", ""))
        width = max(width, _text_w(label))
        columns.append(
            {"pairs": pairs, "spans": spans, "lanes": lanes, "label": label, "w": width}
        )
    name_w = max((_text_w(n) for n in players), default=0)
    return name_w, columns


def render_svg(spec):
    """The diagram for ``spec`` as a standalone SVG document (a string)."""
    validate(spec)
    players = spec["players"]
    title = spec.get("title")
    name_w, columns = _layout(spec)
    colors, used = _group_colors(spec)
    has_bye = any(b is None for c in columns for _, b, _ in c["pairs"])

    top = PAD + (TITLE_H if title else 0)
    if any(c["label"] for c in columns):
        top += LABEL_H
    x = PAD + name_w + NAME_GAP
    for c in columns:
        c["x"] = x
        x += c["w"] + COL_GAP
    width = x - COL_GAP + PAD
    rows_bottom = top + len(players) * ROW_H

    # Legend: wrapped items under the rows.
    legend = []
    if spec.get("legend", True):
        legend = [(colors[g][0], colors[g][1], "line") for g in used]
        if has_bye:
            legend.append(("bye", NEUTRAL, "bye"))
    if title:
        width = max(width, 2 * PAD + _text_w(title) * (FONT_SIZE + 2) / FONT_SIZE)
    # Legend items in aligned columns, as many across as fit.
    legend_items, ly = [], rows_bottom + 16
    if legend:
        item_w = 28 + max(_text_w(label) for label, _, _ in legend) + 20
        width = max(width, 2 * PAD + item_w)
        per_row = max(1, int((width - 2 * PAD) // item_w))
        for k, (label, color, kind) in enumerate(legend):
            row, col = divmod(k, per_row)
            legend_items.append(
                (PAD + col * item_w, ly + row * LEGEND_ROW_H, label, color, kind)
            )
        ly += (len(legend) - 1) // per_row * LEGEND_ROW_H
    height = (ly + LEGEND_ROW_H if legend_items else rows_bottom) + PAD

    def y(r):
        return top + r * ROW_H + ROW_H / 2

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_num(width)}" '
        f'height="{_num(height)}" viewBox="0 0 {_num(width)} {_num(height)}" '
        f'font-family="system-ui, -apple-system, Segoe UI, sans-serif" '
        f'font-size="{FONT_SIZE}">',
        f"<title>{escape(title or 'Pairing diagram')}</title>",
        f'<rect width="{_num(width)}" height="{_num(height)}" fill="#ffffff"/>',
    ]
    if title:
        out.append(
            f'<text x="{PAD}" y="{_num(PAD + TITLE_H / 2 + 4)}" font-size="{FONT_SIZE + 2}" '
            f'font-weight="600" fill="#1f2328">{escape(title)}</text>'
        )
    # Banding on alternate rows, across the whole width, so a bracket end in a
    # later column can be followed back to its name.
    for r in range(1, len(players), 2):
        out.append(
            f'<rect x="{PAD / 2}" y="{_num(top + r * ROW_H)}" width="{_num(width - PAD)}" '
            f'height="{ROW_H}" fill="{BAND}"/>'
        )
    for c in columns:
        if c["label"]:
            out.append(
                f'<text x="{_num(c["x"])}" y="{_num(top - 8)}" fill="#57606a" '
                f'font-size="{FONT_SIZE - 2}">{escape(c["label"])}</text>'
            )
    for r, name in enumerate(players):
        out.append(
            f'<text x="{PAD}" y="{_num(y(r) + FONT_SIZE * 0.35)}" fill="#1f2328">'
            f"{escape(name)}</text>"
        )

    for c in columns:
        x0 = c["x"]
        # Outer lanes first: an inner bracket drawn later, with its white halo,
        # breaks an outer bracket's end where it crosses, so the crossing reads
        # as one line passing under another rather than as a junction.
        order = sorted(range(len(c["pairs"])), key=lambda i: -c["lanes"][i])
        for i in order:
            a, b, g = c["pairs"][i]
            color = colors[g][1] if g is not None else NEUTRAL
            lane_x = x0 + TICK + c["lanes"][i] * LANE_W
            label = (
                f"{players[a]} – {players[b]}"
                if b is not None
                else f"{players[a]}: bye"
            )
            out.append(f"<g><title>{escape(label)}</title>")
            if b is None:
                ya = y(a)
                d = f"M{_num(x0)} {_num(ya)} H{_num(lane_x - BYE_R)}"
                out.append(_stroke(d, color))
                out.append(
                    f'<circle cx="{_num(lane_x)}" cy="{_num(ya)}" r="{BYE_R}" '
                    f'fill="#ffffff" stroke="{color}" stroke-width="2"/>'
                )
                out.append(_dot(x0, ya, color))
            else:
                ya, yb = y(min(a, b)), y(max(a, b))
                d = f"M{_num(x0)} {_num(ya)} H{_num(lane_x)} V{_num(yb)} H{_num(x0)}"
                out.append(_stroke(d, color))
                out.append(_dot(x0, ya, color))
                out.append(_dot(x0, yb, color))
            out.append("</g>")

    for lx, ly, label, color, kind in legend_items:
        cy = ly + LEGEND_ROW_H / 2
        if kind == "bye":
            out.append(_stroke(f"M{_num(lx)} {_num(cy)} H{_num(lx + 16)}", color))
            out.append(
                f'<circle cx="{_num(lx + 16 + BYE_R)}" cy="{_num(cy)}" r="{BYE_R}" '
                f'fill="#ffffff" stroke="{color}" stroke-width="2"/>'
            )
        else:
            out.append(
                _stroke(f"M{_num(lx)} {_num(cy)} H{_num(lx + 20)}", color, width=3)
            )
        out.append(
            f'<text x="{_num(lx + 28)}" y="{_num(cy + FONT_SIZE * 0.35)}" '
            f'fill="#1f2328" font-size="{FONT_SIZE - 1}">{escape(label)}</text>'
        )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _stroke(d, color, width=2):
    return (
        f'<path d="{d}" fill="none" stroke="#ffffff" stroke-width="{width + 4}" '
        f'stroke-linejoin="round"/>'
        f'<path d="{d}" fill="none" stroke={quoteattr(color)} stroke-width="{width}" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
    )


def _dot(x, y, color):
    return f'<circle cx="{_num(x)}" cy="{_num(y)}" r="2.5" fill={quoteattr(color)}/>'


def render_html(spec):
    """The diagram wrapped in a minimal standalone HTML page."""
    title = spec.get("title") or "Pairing diagram"
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>{_html_escape(title)}</title></head>\n"
        '<body style="margin:24px;background:#fff">\n'
        f"{render_svg(spec)}"
        "</body></html>\n"
    )
