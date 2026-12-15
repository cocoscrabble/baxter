"""Presenters for a division's public tabs: the standings, entrant and results
rows the division pages, the embeds and the live display render.

Reads only; the views decide which of these a page shows.
"""

from django.db import models

from .display import division_labels, label_entrants, label_standings
from .models import Entrant
from .pairing.base import PairingData, standings_after_round


def results_newest_first(division, slips, limit=None):
    """``slips`` (a queryset of the division's result slips) newest first, with
    the display names ``_results_table.html`` shows. Slips from before entry
    times were recorded have none, and go last."""
    slips = slips.select_related("winner__player", "loser__player").order_by(
        models.F("created_at").desc(nulls_last=True), "-pk"
    )
    slips = list(slips[:limit] if limit else slips)
    label_entrants(
        division_labels(division), (s.winner for s in slips), (s.loser for s in slips)
    )
    return slips


def entrants_for_display(division):
    """The division's entrants in seed order, with their display names and the
    flags the legend keys off.

    Seed order is the entrant *number*, because that is what a number now is:
    a seeding derived from the pinned rating (``commands.reseed_entrants``).

    This used to sort by ``-rating`` with the number as a tiebreak, from when a
    number was whatever a director typed and rating order was the better guess.
    That became wrong in the one case the two can differ — a division whose
    seeding is frozen, where a late entrant is appended rather than slotted in
    by rating. The table prints the number, so sorting by anything else made the
    ``#`` column count 2, 1.

    The legend only lists markers that are actually on the page: a table with no
    tentative entrants should not explain what an asterisk would have meant.
    """
    entrants = list(division.entrants.select_related("player").order_by("number"))
    label_entrants(division_labels(division), entrants)
    flags = {
        "has_tentative": any(e.tentative for e in entrants),
        "has_playing_up": any(e.playing_up for e in entrants),
        "has_wespa": any(e.rating_source == Entrant.WESPA for e in entrants),
    }
    return entrants, {**flags, "has_markers": any(flags.values())}


def division_standings(division, current_round):
    """Return the standings list after ``current_round``, annotated with each
    entrant's rank, seed number and dropped flag (as ``_standings_table.html``
    expects). The rank is on the row rather than taken from the template's loop
    counter so a table can show a slice — the live display splits the field
    into columns.

    Display standings keep withdrawn players visible (marked ``dropped`` below);
    their games are always counted in everyone's record.
    """
    pd = PairingData.for_division(division)
    standings = standings_after_round(pd, current_round, include_dropped=True)
    entrants = list(division.entrants.select_related("player"))
    seed_by_key = {e.key: e.number for e in entrants}
    dropped_keys = {e.key for e in entrants if e.dropped}
    for p in standings:
        p.seed = seed_by_key.get(p.key)
        p.dropped = p.key in dropped_keys
    label_standings(division, standings)
    for rank, p in enumerate(standings, start=1):
        p.rank = rank
    return standings
