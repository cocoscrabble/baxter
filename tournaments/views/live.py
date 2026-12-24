"""The live display: chrome-free, self-refreshing pages for a screen at the venue.
The layout arithmetic is ``tournaments.live_layout``.
"""

from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.utils import timezone
from django.utils.text import slugify
from django.views.generic import DetailView

from ..datastar_utils import (
    fragment_response,
    is_datastar,
)
from ..live_layout import (
    bracket_column_ems,
    live_bracket_layout,
    live_columns,
    live_overhead,
    live_shape,
    placements_column_ems,
    split_columns,
)
from ..statistics import division_statistics
from ..models import (
    Division,
    RoundPairings,
)
from ..pairings_view import annotate_published_rounds
from ..playoff import (
    playoff_for,
    series_sides,
)
from .base import CanEditDivisionMixin
from ..division_view import division_standings, results_newest_first
from ..playoff_view import playoff_context


LIVE_REFRESH_SECONDS = 15


LIVE_RECENT_RESULTS = 25


class _LiveDisplayMixin(LoginRequiredMixin, CanEditDivisionMixin):
    """A page for an unattended screen at the venue: no site chrome, no controls,
    and the content re-fetched every ``LIVE_REFRESH_SECONDS`` by datastar.

    Only the tournament's directors open these pages: the display is the
    director's to put up at the venue, not something for the public to browse.

    The full page wraps ``live_content_template`` in ``live.html``; a datastar
    request (the poll) gets just that fragment, morphed in by id. The pages are
    read-only for everyone — ``can_edit`` is forced False so a signed-in
    director's browser on the display shows what the room should see.

    Every row is meant to be on screen at once. A subclass returns
    ``live_sections``, each a subtitle and its rows (most pages have one; the
    pairings page has the current round and the one before). Each section is
    split into the same number of columns for a landscape screen (a portrait one
    shows it as one table), and the counts go to the template, where CSS turns
    them into a type size.
    """

    model = Division
    context_object_name = "division"
    template_name = "tournaments/live.html"
    live_title = ""
    live_empty_message = "No results yet."
    # Renders one table of ``rows``: a whole section on a portrait screen, one
    # column's worth on a landscape one.
    live_content_template = ""
    # How wide one table is, in ems of its own type.
    live_col_ems = 30
    # Lay sections out whole, side by side, instead of splitting each one
    # across the columns (see ``live_shape``).
    live_tiles = False

    # The fragment each poll morphs in, and the full page wraps.
    live_fragment_template = "tournaments/_live_content.html"

    def get_live_sections(self, division):
        """``[(subtitle, rows), ...]``, top to bottom. Empty sections are dropped."""
        raise NotImplementedError

    def get_live_content(self, division):
        """The fragment's own context: what it shows, and the layout counts its
        type size is computed from. The default lays out tables of rows; a page
        with another shape (the playoff bracket) supplies its own."""
        sections = [
            (subtitle, rows)
            for subtitle, rows in self.get_live_sections(division)
            if rows
        ]
        sizes = [len(rows) for _, rows in sections]
        cols = live_columns(sizes, self.live_col_ems, self.live_tiles)
        col_rows, col_overhead = live_shape(sizes, cols, self.live_tiles)
        return {
            "live_sections": [
                {
                    "subtitle": subtitle,
                    "rows": rows,
                    "columns": split_columns(rows, cols),
                }
                for subtitle, rows in sections
            ],
            "live_tiles": self.live_tiles,
            "live_layout": {
                "rows": sum(sizes),
                "cols": cols,
                "col_rows": col_rows,
                "col_ems": self.live_col_ems,
                # Portrait stacks every section; landscape may band them.
                "overhead": live_overhead(len(sections)),
                "col_overhead": col_overhead,
            },
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_live_content(self.object))
        context["live_fragment_template"] = self.live_fragment_template
        context["can_edit"] = False
        context["live_title"] = self.live_title
        context["live_empty_message"] = self.live_empty_message
        context["live_content_template"] = self.live_content_template
        context["live_poll_url"] = self.request.path
        context["refresh_seconds"] = LIVE_REFRESH_SECONDS
        context["refreshed_at"] = timezone.now()
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        if is_datastar(request):
            return fragment_response(
                self.live_fragment_template, context, request=request
            )
        return self.render_to_response(context)


class LiveStandingsView(_LiveDisplayMixin, DetailView):
    """Standings counting every result entered so far, including those from a
    round still being played — so mid-round a player who has finished their
    game can be 10-6 above one at 9-6 who is still playing."""

    live_title = "Standings"
    live_content_template = "tournaments/_live_standings.html"
    live_col_ems = 26

    def get_live_sections(self, division):
        round = division.current_round()
        if round == 0:
            return []  # Before any result: nothing to rank, not a 0-0 seeding list.
        return [("", division_standings(division, round))]


class LivePairingsView(_LiveDisplayMixin, DetailView):
    """Latest two published rounds, or specific rounds chosen for this display."""

    live_title = "Pairings"
    live_content_template = "tournaments/_live_pairings.html"
    live_empty_message = "No pairings published yet."
    # Table number and two names, no result column: the pairings get the
    # width, and so the type. A name longer than its share ends in an ellipsis
    # (style.css) rather than spilling into the next column.
    live_col_ems = 38

    def published_rounds(self, division):
        return list(
            division.round_pairings_set.exclude(status=RoundPairings.DRAFT)
            .order_by("round")
            .values_list("round", flat=True)
        )

    def selected_rounds(self, division):
        published = self.published_rounds(division)
        requested = set(self.request.GET.getlist("rounds"))
        selected = [r for r in published if str(r) in requested]
        # No selection (or a stale link) retains the automatic latest-two mode.
        return selected or list(reversed(published[-2:]))

    def get_live_sections(self, division):
        rounds = self.selected_rounds(division)
        annotated = dict(annotate_published_rounds(division, rounds))
        return [(f"Round {r}", annotated.get(r, [])) for r in rounds]

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode

        context = super().get_context_data(**kwargs)
        selected = self.selected_rounds(self.object)
        context["live_round_choices"] = [
            {"round": r, "selected": r in selected}
            for r in self.published_rounds(self.object)
        ]
        if self.request.GET.getlist("rounds"):
            context["live_poll_url"] += "?" + urlencode(
                [("rounds", r) for r in selected]
            )
        return context


def _live_series_card(bracket, series, row, names):
    """One series for the live bracket: both sides (a name, or where the player
    will come from), the series score, and a chip per game."""
    sides = []
    for (key, source), score, won in zip(
        series_sides(bracket, series),
        (row["high_score"], row["low_score"]),
        (row["high_won"], row["low_won"]),
    ):
        seed = bracket.config.seed_of(key) if key else None
        sides.append(
            {
                "name": names.get(key, key) if key else None,
                "source": source,
                "seed": seed,
                "score": score if key and series.games else None,
                "won": won,
            }
        )
    if series.games:
        games = row["games"]
    else:
        # Not under way yet: one placeholder per game the series could need.
        games = [
            {"number": n, "round": series.start_round + n - 1, "status": "pending"}
            for n in range(1, series.max_games + 1)
        ]
    return {**row, "sides": sides, "games": games}


class LivePlayoffView(_LiveDisplayMixin, DetailView):
    """The bracket on a venue screen: a column per stage, a card per series with
    its score and games, and the places the bracket has settled so far."""

    live_title = "Playoff"
    live_fragment_template = "tournaments/_live_playoff.html"
    live_empty_message = (
        "This division has no playoff, or the playoff has not yet begun."
    )

    def get_live_content(self, division):
        playoff = playoff_for(division)
        if playoff is None:
            return {"live_columns": [], "live_layout": live_bracket_layout([])}
        ctx = playoff_context(division, playoff)
        bracket, names = ctx["bracket"], ctx["names"]
        series_by_window = {}
        for series in bracket.series:
            series_by_window.setdefault(series.window, []).append(series)
        columns = []
        for window in ctx["windows"]:
            cards = [
                _live_series_card(bracket, series, row, names)
                for series, row in zip(
                    series_by_window.get(window["index"], []), window["series"]
                )
            ]
            columns.append(
                {
                    "title": f"Rounds {window['rounds'][0]}–{window['rounds'][-1]}",
                    "cards": cards,
                    "height": bracket_column_ems(c["max_games"] for c in cards),
                }
            )
        # Only once the bracket has placed someone: a column of "not yet
        # decided" would be most of the screen saying nothing.
        places = ctx["bracket_placements"]
        if any(p.source == "series" for p in places):
            columns.append(
                {
                    "title": "Final placements",
                    "places": places,
                    "height": placements_column_ems(len(places)),
                }
            )
        return {
            "live_columns": columns,
            "live_layout": live_bracket_layout([c["height"] for c in columns]),
        }


class LiveResultsView(_LiveDisplayMixin, DetailView):
    """The most recently entered results, newest first. Byes and forfeits are
    left out: nobody submitted them, they were written at publish."""

    live_title = "Recent results"
    live_content_template = "tournaments/_live_results.html"
    live_col_ems = 32

    def get_live_sections(self, division):
        return [
            (
                "",
                results_newest_first(
                    division, division.result_slips.played(), limit=LIVE_RECENT_RESULTS
                ),
            )
        ]


class LiveStatisticsView(_LiveDisplayMixin, DetailView):
    """The record games so far (``statistics.division_statistics``), each
    category a tile of its own."""

    live_title = "Statistics"
    live_empty_message = "No games yet."
    live_content_template = "tournaments/_live_statistics.html"
    # Two names plus five figures; measured at 38 with long real names.
    live_col_ems = 38
    live_tiles = True

    def get_live_sections(self, division):
        # One category at a time, picked by tab: all of them at once left the
        # type too small to read across a room. Every category has a tab, even
        # before it has a game (the page then says so), so the set of tabs on
        # a screen never shifts mid-event.
        categories = division_statistics(division, keep_empty=True)
        wanted = self.request.GET.get("table")
        chosen = next(
            (c for c in categories if slugify(c.title) == wanted),
            categories[0] if categories else None,
        )
        self.live_tabs = [
            {
                "title": c.title,
                "url": f"{self.request.path}?{urlencode({'table': slugify(c.title)})}",
                "active": c is chosen,
            }
            for c in categories
        ]
        return [(chosen.title, chosen.rows)] if chosen else []

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["live_tabs"] = self.live_tabs
        # Keep polling the table on show.
        active = next((t for t in self.live_tabs if t["active"]), None)
        if active:
            context["live_poll_url"] = active["url"]
        return context
