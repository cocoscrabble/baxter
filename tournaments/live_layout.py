"""Layout arithmetic for the live display pages (venue screens).

The live pages size their type in CSS to fit every row on the screen; these
functions choose the column count and report the counts the CSS divides by
(``_live_content.html``). Standard library only — no Django, no Baxter — so
the arithmetic can be read and tested on its own (a test enforces it).
"""

# The live pages size their type to fit every row on the screen, in CSS
# (``.live-page`` in style.css) from these numbers. Keep the two in step: a row
# is ``LIVE_ROW_EMS`` tall; the subtitle, header row and "Updated" line together
# take ``LIVE_OVERHEAD_EMS``; each further section (the pairings page shows two
# rounds) adds a subtitle and header row, ``LIVE_SECTION_EMS``.
LIVE_ROW_EMS = 2.1
LIVE_OVERHEAD_EMS = 6.5
LIVE_SECTION_EMS = 4.5
LIVE_MAX_COLUMNS = 4
# The gap between landscape columns, as a fraction of the screen's width.
LIVE_COLUMN_GAP = 0.02
# The shape assumed when choosing a landscape column count (the usable area of
# a 16:9 screen under the header). Only the *choice* rests on it; the type is
# then sized against the real screen, so a different shape still fits.
LIVE_ASSUMED_ASPECT = 2.0


def ceil_div(a, b):
    return -(-a // b)


def live_overhead(n_sections):
    """Ems of everything on a live page that is not a table row."""
    return LIVE_OVERHEAD_EMS + LIVE_SECTION_EMS * max(n_sections - 1, 0)


def live_shape(section_sizes, cols, tiles=False):
    """``(rows, overhead)`` of the tallest landscape column at ``cols``
    columns: table rows, and the ems of everything else.

    Normally each section is split across all the columns, so a column holds
    its share of every section. With ``tiles`` each section stays whole and the
    sections fill the columns a band at a time (the statistics page's
    categories), so a column is as tall as the tallest tile in each band.
    """
    if tiles:
        bands = [
            section_sizes[i : i + cols] for i in range(0, len(section_sizes), cols)
        ]
        return sum(max(band) for band in bands), live_overhead(len(bands))
    return (
        sum(ceil_div(n, cols) for n in section_sizes),
        live_overhead(len(section_sizes)),
    )


def live_columns(section_sizes, col_ems, tiles=False):
    """How many side-by-side columns a landscape screen should use: the count
    that lets the type be largest.

    ``section_sizes`` is the number of rows in each section, and ``col_ems`` how
    wide one column's table is, in ems. More columns means fewer rows per column
    (type limited by height) but narrower columns (type limited by width); the
    best count is where those two limits meet.
    """

    def font(cols):
        tallest, overhead = live_shape(section_sizes, cols, tiles)
        by_height = 1 / (tallest * LIVE_ROW_EMS + overhead)
        width = LIVE_ASSUMED_ASPECT * (1 - (cols - 1) * LIVE_COLUMN_GAP)
        by_width = width / (cols * col_ems)
        return min(by_height, by_width)

    most = LIVE_MAX_COLUMNS
    if tiles:
        most = min(most, max(len(section_sizes), 1))
    return max(range(1, most + 1), key=font)


def split_columns(rows, cols):
    """``rows`` in ``cols`` consecutive runs, reading down then across."""
    per_column = ceil_div(len(rows), cols) or 1
    return [rows[i : i + per_column] for i in range(0, len(rows), per_column)]


# The bracket page's layout model, in ems of #live-content's type, mirroring
# the .live-series rules in style.css (change them together). A series card is
# its header line and two player rows, plus a line of game chips for every
# LIVE_CHIPS_PER_LINE games; a column is a heading and its cards.
LIVE_BRACKET_COL_EMS = 18
LIVE_CARD_EMS = 6.2
LIVE_CHIP_LINE_EMS = 1.6
LIVE_CHIPS_PER_LINE = 4
LIVE_CARD_GAP_EMS = 0.5
LIVE_PLACE_ROW_EMS = 1.75
LIVE_COLUMN_HEADING_EMS = 2.1
LIVE_STACK_GAP_EMS = 0.6
LIVE_UPDATED_EMS = 1.4


def live_card_ems(max_games):
    """How tall one series card is, gap included."""
    lines = ceil_div(max_games, LIVE_CHIPS_PER_LINE)
    return LIVE_CARD_EMS + lines * LIVE_CHIP_LINE_EMS + LIVE_CARD_GAP_EMS


def live_bracket_layout(column_heights):
    """The layout counts (see ``_live_content.html``) for columns side by side
    on a landscape screen, stacked on a portrait one. Heights are in ems and
    include each column's heading; there are no table rows to count."""
    tallest = max(column_heights, default=0)
    stacked = sum(column_heights) + LIVE_STACK_GAP_EMS * max(len(column_heights) - 1, 0)
    return {
        "rows": 0,
        "cols": max(len(column_heights), 1),
        "col_rows": 0,
        "col_ems": LIVE_BRACKET_COL_EMS,
        "overhead": stacked + LIVE_UPDATED_EMS,
        "col_overhead": tallest + LIVE_UPDATED_EMS,
    }


def bracket_column_ems(card_games):
    """How tall a bracket column is: its heading and a card per series, where
    ``card_games`` is each card's longest series (in games)."""
    return LIVE_COLUMN_HEADING_EMS + sum(live_card_ems(g) for g in card_games)


def placements_column_ems(n_places):
    """How tall the final-placements column is: its heading and a row a place."""
    return LIVE_COLUMN_HEADING_EMS + n_places * LIVE_PLACE_ROW_EMS
