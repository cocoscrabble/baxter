"""Division pages: create, rename, delete and restore, and the public tabs (standings, entrants, results, statistics, a player's games, projected ratings) with their embeds."""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.conf import settings
from django.db import models
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils.text import slugify
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.generic import DetailView

from ..datastar_utils import (
    fragment_response,
    is_datastar,
    request_data,
)
from ..display import division_labels, label_entrants, label_standings
from ..entrant_sync import rating_drift
from ..live_ratings import project_ratings
from ..statistics import division_statistics
from ..player_history import player_history
from ..commands import (
    create_division,
    delete_division,
    rename_division,
    restore_division,
)
from ..models import (
    Division,
    Entrant,
    RoundPairings,
    Tournament,
)
from ..pairing.base import PairingData, standings_after_round
from .base import (
    CanEditDivisionMixin,
    DivisionNavMixin,
    PubliclyVisibleDivisionMixin,
    VisibleDivisionMixin,
)


class DivisionCreateView(LoginRequiredMixin, View):
    def post(self, request, tournament_slug):
        tournament = get_object_or_404(Tournament, slug=tournament_slug)
        if not tournament.can_edit(request.user):
            raise PermissionDenied
        name = request.POST.get("name", "").strip()
        is_test = request.POST.get("is_test") == "1"
        if name:
            # unique_together (tournament, name) spans soft-deleted rows, so a
            # get_or_create via the active-only manager would 500 with an
            # IntegrityError when the name belongs to a soft-deleted division.
            existing = Division.all_objects.filter(
                tournament=tournament, name=name
            ).first()
            if existing is not None and existing.is_deleted:
                messages.error(
                    request,
                    f"“{name}” belongs to a deleted division — restore or "
                    "rename it before reusing the name.",
                )
            elif existing is None:
                create_division(
                    tournament, request.user, {"name": name, "is_test": is_test}
                )
            # An existing active division with this name is a silent no-op, as
            # before.
        return redirect("tournament_detail", **tournament.slug_kwargs())


class DivisionDeleteView(LoginRequiredMixin, CanEditDivisionMixin, View):
    template_name = "tournaments/division_confirm_delete.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"division": self.division})

    def post(self, request, *args, **kwargs):
        division = self.division
        delete_division(division.tournament, request.user, {"name": division.name})
        return redirect("tournament_detail", tournament_slug=division.tournament.slug)


class DivisionRestoreView(LoginRequiredMixin, CanEditDivisionMixin, View):
    division_manager = Division.all_objects

    def post(self, request, *args, **kwargs):
        division = self.division
        restore_division(division.tournament, request.user, {"name": division.name})
        return redirect("tournament_detail", tournament_slug=division.tournament.slug)


class DivisionRenameView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Rename a division inline from the tournament detail page (datastar)."""

    def post(self, request, *args, **kwargs):
        division = self.division
        tournament = division.tournament
        data = request_data(request)
        name = (data.get("name") or "").strip()
        error = None
        if not name:
            error = "Division name cannot be empty."
        elif (
            Division.all_objects.filter(tournament=tournament, name=name)
            .exclude(pk=division.pk)
            .exists()
        ):
            error = f"A division named “{name}” already exists."
        else:
            rename_division(
                tournament,
                request.user,
                {"old_name": division.name, "new_name": name},
            )

        if is_datastar(request):
            context = {
                "tournament": tournament,
                "can_edit": True,
                "rename_error": error,
            }
            context.update(tournament.division_buckets())
            # Reset the inline-edit signals so the swapped-in table shows the
            # display state regardless of how the morph re-applies data-signals.
            return fragment_response(
                "tournaments/_division_management.html",
                context,
                request=request,
                signals={"renamingPk": 0, "renameName": ""},
            )
        if error:
            messages.error(request, error)
        return redirect("tournament_detail", **tournament.slug_kwargs())


class DivisionRootRedirectView(VisibleDivisionMixin, View):
    """The bare division URL — what the division name used to link to, before
    its overview page (the latest round's results) was retired in favour of the
    Results tab. Kept so old links land on Standings; a missing or hidden
    division still 404s here rather than redirecting first."""

    def get(self, request, *args, **kwargs):
        self.get_object()
        return redirect("division_standings", **self.division.slug_kwargs())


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


class DivisionAllResultsView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    model = Division
    template_name = "tournaments/division_all_results.html"
    context_object_name = "division"
    active_tab = "results"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["result_slips"] = results_newest_first(
            self.object, self.object.result_slips.all()
        )
        # Results are submitted from the pairings, so point there while a round
        # is open for them.
        context["has_open_rounds"] = self.object.round_pairings_set.filter(
            status__in=[RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
        ).exists()
        return context


class DivisionStatisticsView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    model = Division
    template_name = "tournaments/division_statistics.html"
    context_object_name = "division"
    active_tab = "statistics"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Every category gets a tab, an empty one saying so, as on the live
        # page; with no games at all the page says that instead.
        categories = division_statistics(self.object, keep_empty=True)
        context["categories"] = categories if any(c.rows for c in categories) else []
        return context


class DivisionPlayerView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, DetailView
):
    """The director's per-player dashboard: one entrant's rounds so far and who
    they have (and have not) played. ``?player=<number>`` picks the entrant;
    with none given it shows the top seed."""

    model = Division
    template_name = "tournaments/division_player.html"
    context_object_name = "division"
    active_tab = "player"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        division = self.object
        entrants = list(division.entrants.select_related("player").order_by("number"))
        label_entrants(division_labels(division), entrants)
        context["entrants"] = entrants
        if not entrants:
            return context
        wanted = self.request.GET.get("player")
        if wanted:
            entrant = next((e for e in entrants if e.key == wanted), None)
            if entrant is None:
                raise Http404
        else:
            entrant = entrants[0]
        rounds, opponents = player_history(division, entrant)
        standing = next(
            (
                p
                for p in division_standings(division, division.current_round())
                if p.key == entrant.key
            ),
            None,
        )
        context.update(
            entrant=entrant,
            standing=standing,
            rounds=rounds,
            played=[o for o in opponents if o.games],
            unplayed=[o for o in opponents if not o.games],
        )
        return context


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


class DivisionEntrantsView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    model = Division
    template_name = "tournaments/division_entrants.html"
    context_object_name = "division"
    active_tab = "entrants"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entrants, flags = entrants_for_display(self.object)
        context["entrants"] = entrants
        context.update(flags)
        # Editors only: the drift between each pinned seed and the player table,
        # keyed by player number so the shared table can look one up per row.
        # The public embed renders the same partial with can_edit False and gets
        # none of this — a stale seed is internal bookkeeping, not a result.
        if context.get("can_edit"):
            # Names link to the director's Player tab; the embed never does.
            context["player_links"] = True
            drifted = rating_drift(self.object)
            # Hung on the entrant rather than passed as a lookup table, the way
            # display_name already is: the shared partial then needs no filter,
            # and an entrant with no drift simply has no attribute to render.
            by_key = {d.key: d for d in drifted}
            for entrant in entrants:
                entrant.drift = by_key.get(entrant.player.player_number)
            context["drift"] = drifted
            context["show_drift"] = bool(drifted)
            context["division_under_way"] = self.object.under_way()
        return context


@method_decorator(xframe_options_exempt, name="dispatch")
class DivisionEntrantsEmbedView(PubliclyVisibleDivisionMixin, DetailView):
    """The entrant list as a chrome-free fragment, for the CoCo site to iframe.

    **This view contains strictly what a signed-out visitor would get.** An
    iframe is loaded by the visitor's browser with the visitor's cookies, so a
    director browsing the CoCo site while signed into Baxter must be served the
    same bytes as everyone else. Two things enforce that, and both are needed:

    - ``PubliclyVisibleDivisionMixin`` resolves the division as anonymous, so a
      test division is a 404 even for the organizer who owns it.
    - ``can_edit`` is forced False, so the payment column is not rendered for a
      signed-in editor either.

    ``xframe_options_exempt`` is not optional either: Django's
    XFrameOptionsMiddleware defaults to SAMEORIGIN, so without it the embedding
    page renders a blank box with a console error and no other clue what went
    wrong.
    """

    model = Division
    template_name = "tournaments/division_entrants_embed.html"
    context_object_name = "division"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entrants, flags = entrants_for_display(self.object)
        context["entrants"] = entrants
        context.update(flags)
        context["can_edit"] = False
        return context


def playerdb_url(player):
    """The player's public page on the CoCo player database, or "" if they
    have none (a guest on a T- number has never been seen there).

    Built the way cocodb builds it (``Player.get_absolute_url``): the bare
    number, since its URLs predate zero-padding, and a slug of the name. The
    slug is decorative there and a stale one redirects, so a rename is harmless.
    """
    number = player.player_number or ""
    if not number.isdigit():
        return ""
    return (
        f"{settings.PLAYERDB_URL.rstrip('/')}/player/{int(number)}/"
        f"{slugify(player.name)}/"
    )


@method_decorator(xframe_options_exempt, name="dispatch")
class DivisionStandingsEmbedView(PubliclyVisibleDivisionMixin, DetailView):
    """The standings as a bare fragment, in the format the CoCo site already
    uses for results: rank, player (linked to their CoCo page), record, spread,
    the rating they came in on and the projected new one.

    Built like ``DivisionEntrantsEmbedView``, and for the same reasons: it is
    loaded by the visitor's browser with the visitor's cookies, so it resolves
    the division as anonymous and shows nothing editor-only; and it must be
    frameable. Withdrawn players stay in, unmarked, as the format has no place
    to mark them.

    The new rating is the live projection (``project_ratings``): non-binding
    until the official run, like the Ratings tab it comes from. A player with
    nothing to project shows their entry rating in both columns.
    """

    model = Division
    template_name = "tournaments/division_standings_embed.html"
    context_object_name = "division"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        division = self.object
        standings = division_standings(division, division.current_round())
        entrants = {e.key: e for e in division.entrants.select_related("player")}
        projections = project_ratings(division)
        rows = []
        for p in standings:
            entrant = entrants.get(p.key)
            projection = projections.get(p.key)
            if projection is not None:
                old, new = projection.old_rating, projection.new_rating
            else:
                old = new = entrant.rating if entrant else ""
            rows.append(
                {
                    "rank": p.rank,
                    "name": p.name,
                    "url": playerdb_url(entrant.player) if entrant else "",
                    "record": p.record,
                    "spread": p.spread,
                    "old_rating": old,
                    "new_rating": new,
                }
            )
        context["rows"] = rows
        return context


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


class DivisionLiveRatingsView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    """Projected ratings from the games played so far.

    **Non-binding**, and the page says so: ratings are official only when the
    whole history is replayed in chronological order, so this is stale the
    moment another tournament rates ahead of this one. It is a preview of what
    this tournament will do to a player's rating.

    Recomputed on every render. A few hundred players is nothing, and caching a
    derived number that is *already* labelled provisional would only add a way
    for it to be wrong.
    """

    model = Division
    template_name = "tournaments/division_live_ratings.html"
    context_object_name = "division"
    active_tab = "ratings"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        division = self.object
        projections = project_ratings(division)
        labels = {e.key: e for e in division.entrants.select_related("player")}
        label_entrants(division_labels(division), labels.values())
        rows = sorted(
            (
                {"projection": p, "entrant": labels.get(key)}
                for key, p in projections.items()
            ),
            key=lambda r: -r["projection"].new_rating,
        )
        context["rows"] = rows
        context["has_unrated"] = any(r["projection"].was_unrated for r in rows)
        context["official"] = self._official_rows(division, projections, labels)
        return context

    @staticmethod
    def _official_rows(division, projections, labels):
        """The central database's ratings for this division, or None.

        Once the division has been rated there (official_ratings.py), those
        numbers lead and the projection stays beside them as a check on it.
        Ordered like the projection, by the new rating.
        """
        official = getattr(division, "official_ratings", None)
        if official is None or not official.is_rated:
            return None
        rows = [
            {
                "result": result,
                "entrant": labels.get(result.player_number),
                "projection": projections.get(result.player_number),
            }
            for result in official.results.all()
        ]
        rows.sort(key=lambda r: -r["result"].new_rating)
        return {"ratings": official, "rows": rows}


class DivisionStandingsView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    model = Division
    template_name = "tournaments/division_standings.html"
    context_object_name = "division"
    active_tab = "standings"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        division = self.object
        # Not max_round: byes printed for future rounds are already recorded.
        latest = division.current_round()
        current_round = self.kwargs.get("round", latest)
        context["standings"] = division_standings(division, current_round)
        context["round"] = current_round
        context["rounds"] = range(1, latest + 1)
        # Names link to the director's Player tab (editors only, like Firsts).
        context["player_links"] = context["can_edit"]
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        if is_datastar(request):
            return fragment_response(
                "tournaments/_standings_content.html", context, request=request
            )
        return self.render_to_response(context)


class DivisionStandingsTableView(VisibleDivisionMixin, DetailView):
    """Return the current standings as a bare ``<table>`` HTML fragment, intended
    to be embedded in other pages (no navbar, tabs, or page chrome). Defaults to
    the latest round; an optional ``round`` kwarg pins an earlier round."""

    model = Division

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        division = self.object
        current_round = self.kwargs.get("round", division.current_round())
        html = render_to_string(
            "tournaments/_standings_table.html",
            {
                "standings": division_standings(division, current_round),
                # Firsts is an organiser-only column; keep the public embed lean.
                "can_edit": False,
            },
            request=request,
        )
        return HttpResponse(html)
