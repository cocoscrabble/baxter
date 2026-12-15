"""Results: the results grid, result submission, scorecards, and the results export."""

import json
from collections import defaultdict

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import models
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.views import View
from django.views.generic import DetailView

from ..datastar_utils import (
    fragment_response,
    is_datastar,
    redirect_response,
)
from ..display import division_labels, label_entrants
from datastar_py.django import read_signals
from ..forms import ResultSlipForm
from ..commands import (
    add_result,
    edit_result,
)
from ..grids import ResultsGrid
from ..models import (
    BYE_PLAYER_NAME,
    BYE_PLAYER_NUMBER,
    Division,
    Pairing,
    ResultSlip,
    RoundPairings,
)
from ..scorecards import ScorecardResult, ScorecardSpec, make_rounds, render_scorecards
from ..results_export import ResultRow, render_results_csv
from .base import (
    CanEditDivisionMixin,
    DivisionEditGridView,
    DivisionNavMixin,
    DivisionURLMixin,
    _ensure_visible_division,
)


DOCX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


class DivisionScorecardsView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, DetailView
):
    """Scorecards landing page with a generate-and-download action (editor-only)."""

    model = Division
    template_name = "tournaments/division_scorecards.html"
    context_object_name = "division"
    active_tab = "scorecards"


class DivisionScorecardsDownloadView(
    LoginRequiredMixin, CanEditDivisionMixin, DetailView
):
    """Download a .docx with a printable scorecard for every entrant (editor-only)."""

    model = Division
    context_object_name = "division"

    def render_to_response(self, context, **kwargs):
        division = self.object
        tournament = division.tournament
        rounds = make_rounds(division.configured_round_numbers())
        qr_url = self.request.build_absolute_uri(
            reverse("published_pairings", kwargs=division.slug_kwargs())
        )
        opponents, starts = self._prefills_by_entrant(division)
        # The director opts in to prefilling submitted results per download.
        include_results = bool(self.request.GET.get("include_results"))
        results = self._results_by_entrant(division) if include_results else {}
        # A scorecard names its player and their opponents, so a shared name
        # has to be disambiguated or two people get each other's card.
        card_entrants = list(
            division.entrants.filter(dropped=False).select_related("player")
        )
        label_entrants(division_labels(division), card_entrants)
        specs = [
            ScorecardSpec(
                tournament_name=tournament.name,
                tournament_date=tournament.start_date.strftime("%B %-d, %Y"),
                player_name=entrant.display_name,
                rounds=rounds,
                opponents=opponents.get(entrant.pk, {}),
                starts=starts.get(entrant.pk, {}),
                results=results.get(entrant.pk, {}),
                qr_url=qr_url,
            )
            # Withdrawn players don't play further rounds, so they get no card.
            for entrant in card_entrants
        ]

        response = HttpResponse(
            render_scorecards(specs), content_type=DOCX_CONTENT_TYPE
        )
        filename = slugify(f"{tournament.name}-{division.name}-scorecards") + ".docx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @staticmethod
    def _prefills_by_entrant(division):
        """Map each entrant id to its {round: opponent name} and
        {round: "1st"/"2nd"} prefills, drawn from the division's pairings."""
        pairings = list(
            division.pairings.select_related("first__player", "second__player")
        )
        label_entrants(
            division_labels(division),
            (p.first for p in pairings),
            (p.second for p in pairings),
        )
        opponents = defaultdict(dict)
        starts = defaultdict(dict)
        for p in pairings:
            # A bye: record "Bye" as the real player's opponent, with no start,
            # and nothing for the bye entrant itself (it has no scorecard).
            if p.first.player.is_bye:
                opponents[p.second_id][p.round] = p.first.display_name
                continue
            if p.second.player.is_bye:
                opponents[p.first_id][p.round] = p.second.display_name
                continue
            opponents[p.first_id][p.round] = p.second.display_name
            opponents[p.second_id][p.round] = p.first.display_name
            starts[p.first_id][p.round] = "1st"
            starts[p.second_id][p.round] = "2nd"
        return opponents, starts

    @staticmethod
    def _results_by_entrant(division):
        """Map each entrant id to its {round: ScorecardResult} for submitted
        results, from that entrant's point of view. Byes are skipped (they are
        materialized as results but aren't a played game the player records);
        the running record (wins/losses, a tie counting half to each) and the
        cumulative spread are accumulated in round order."""
        slips = division.result_slips.select_related(
            "winner__player", "loser__player"
        ).order_by("round")
        results = defaultdict(dict)
        wins = defaultdict(float)
        losses = defaultdict(float)
        spread = defaultdict(int)
        for slip in slips:
            if slip.winner.player.is_bye or slip.loser.player.is_bye:
                continue
            tie = slip.winner_score == slip.loser_score
            for entrant_id, pscore, oscore in (
                (slip.winner_id, slip.winner_score, slip.loser_score),
                (slip.loser_id, slip.loser_score, slip.winner_score),
            ):
                if tie:
                    wins[entrant_id] += 0.5
                    losses[entrant_id] += 0.5
                elif pscore > oscore:
                    wins[entrant_id] += 1
                else:
                    losses[entrant_id] += 1
                spread[entrant_id] += pscore - oscore
                results[entrant_id][slip.round] = ScorecardResult(
                    player_score=pscore,
                    opponent_score=oscore,
                    cumulative_wins=wins[entrant_id],
                    cumulative_losses=losses[entrant_id],
                    cumulative_spread=spread[entrant_id],
                )
        return results


class DivisionResultsExportView(LoginRequiredMixin, CanEditDivisionMixin, DetailView):
    """Download a division's results as CSV in the coco-ratings format (editor-only)."""

    model = Division
    context_object_name = "division"

    def render_to_response(self, context, **kwargs):
        division = self.object
        tournament = division.tournament
        slips = division.result_slips.select_related(
            "winner__player", "loser__player"
        ).order_by("round", "created_at")

        def side(entrant):
            # The plain name, not the disambiguated label: this column is a
            # join key for coco-ratings, and the number columns beside it are
            # what resolve a shared name. The bye is written with its reserved
            # name and number, which is how the ratings reader knows the row
            # is unplayed.
            if entrant.player.is_bye:
                return BYE_PLAYER_NAME, BYE_PLAYER_NUMBER
            return entrant.name, entrant.key

        rows = []
        # Every slip, byes and forfeits included: they are part of each
        # player's record (a bye is a win, a forfeit a loss), and the ratings
        # side keeps them out of the formula itself
        # (plans/PLAN_UNPLAYED_GAMES.md decision 5).
        for slip in slips:
            winner, winner_number = side(slip.winner)
            opponent, opponent_number = side(slip.loser)
            rows.append(
                ResultRow(
                    round=slip.round,
                    winner=winner,
                    winner_number=winner_number,
                    winner_score=slip.winner_score,
                    opponent=opponent,
                    opponent_number=opponent_number,
                    opponent_score=slip.loser_score,
                    submitted_on=slip.created_at,
                )
            )

        response = HttpResponse(render_results_csv(rows), content_type="text/csv")
        filename = slugify(f"{tournament.name}-{division.name}-results") + ".csv"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


def _pairing_tuple(p):
    return (p.pk, p.first_id, p.first.player.name, p.second_id, p.second.player.name)


def _pairings_by_round(division, include_pairing=None):
    """Build pairings data grouped by round for the ResultSlipForm.

    Returns {round_num: [(pairing_pk, first_pk, first_name, second_pk, second_name), ...]}
    Only includes rounds with published/in_progress status and pairings without
    results. ``include_pairing`` forces a specific pairing into the result even if
    it already has one — used when editing that pairing's existing result.
    """
    rp_objs = (
        division.round_pairings_set.filter(
            status__in=[RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
        )
        .prefetch_related(
            models.Prefetch(
                "pairings",
                queryset=Pairing.objects.select_related(
                    "first__player", "second__player"
                ).order_by("table"),
            )
        )
        .order_by("round")
    )
    result = {}
    for rp in rp_objs:
        pairing_list = []
        for p in rp.pairings.all():
            if hasattr(p, "result"):
                continue
            pairing_list.append(_pairing_tuple(p))
        if pairing_list:
            result[rp.round] = pairing_list
    if include_pairing is not None:
        bucket = result.setdefault(include_pairing.round, [])
        if all(entry[0] != include_pairing.pk for entry in bucket):
            bucket.append(_pairing_tuple(include_pairing))
    return result


_BLANK_RESULT_SIGNALS = {
    "round": "",
    "pairing": "",
    "winner": "",
    "winner_score": "",
    "loser_score": "",
    "verified_by_opponent": False,
}


def _result_initial(result):
    return {
        "round": result.round,
        "pairing": result.pairing_id,
        "winner": result.winner_id,
        "winner_score": result.winner_score,
        "loser_score": result.loser_score,
    }


def _result_signals(result):
    return {
        "round": str(result.round),
        "pairing": str(result.pairing_id),
        "winner": str(result.winner_id),
        "winner_score": result.winner_score,
        "loser_score": result.loser_score,
        # Always require re-confirmation, even when editing an existing result.
        "verified_by_opponent": False,
    }


def _result_card_context(result):
    """Context for ``_result_card.html``."""
    return {"result": result, "spread": result.winner_score - result.loser_score}


class ResultSlipAccessMixin(DivisionURLMixin):
    """Finding a division's result slip and deciding who may edit it, shared
    by the submission form and its confirmation page."""

    def get_division(self):
        _ensure_visible_division(self.division, self.request.user)
        return self.division

    # Session key holding the pks of result slips this browser created, so an
    # anonymous submitter can edit their own submissions without being able to
    # edit anyone else's by guessing pks.
    SESSION_KEY = "created_result_pks"

    def get_result(self, division):
        """Return the ResultSlip being edited, or None when adding a new one."""
        result_pk = self.kwargs.get("result_pk")
        if result_pk is None:
            return None
        return get_object_or_404(
            ResultSlip.objects.select_related(
                "pairing__first__player",
                "pairing__second__player",
                "pairing__round_pairings",
                "winner__player",
                "loser__player",
            ),
            pk=result_pk,
            division=division,
        )

    def _can_edit_result(self, request, division, result):
        """Whether the caller may edit an existing slip.

        Tournament editors may always edit. An anonymous submitter may edit only
        a slip their own session created, and only while the round is still open
        — once the round is FINISHED, corrections go through a director.
        """
        if division.tournament.can_edit(request.user):
            return True
        if result.pk not in request.session.get(self.SESSION_KEY, []):
            return False
        rp = division.round_pairings_set.filter(round=result.round).first()
        return rp is None or rp.status != RoundPairings.FINISHED


class ResultSlipCreateView(ResultSlipAccessMixin, View):
    template_name = "tournaments/resultslip_form.html"

    def _remember_created_result(self, request, rs):
        # Re-assign (rather than mutate in place) so the session is reliably
        # marked dirty and persisted.
        pks = request.session.get(self.SESSION_KEY, [])
        if rs.pk not in pks:
            request.session[self.SESSION_KEY] = pks + [rs.pk]

    def _guard_edit(self, request, division, result):
        """Raise PermissionDenied if ``result`` is being edited without rights."""
        if result is not None and not self._can_edit_result(request, division, result):
            raise PermissionDenied

    def _form_context(self, division, form, *, editing=False, result=None):
        pbr = form._pairings_by_round
        # Build JSON-safe pairings data for datastar client-side filtering.
        pairings_json = {}
        for r, pairing_list in pbr.items():
            pairings_json[str(r)] = [
                {
                    "pk": p_pk,
                    "first_pk": f_pk,
                    "first_name": f_name,
                    "second_pk": s_pk,
                    "second_name": s_name,
                }
                for p_pk, f_pk, f_name, s_pk, s_name in pairing_list
            ]
        slug_kwargs = division.slug_kwargs()
        if editing and result is not None:
            form_action = reverse(
                "resultslip_edit", kwargs={**slug_kwargs, "result_pk": result.pk}
            )
        else:
            form_action = reverse("resultslip_create", kwargs=slug_kwargs)
        context = {
            "form": form,
            "division": division,
            "pairings_json": json.dumps(pairings_json),
            "active_tab": "add_result",
            "can_edit": division.tournament.can_edit(self.request.user),
            "editing": editing,
            "form_action": form_action,
            "result_pk": result.pk if result is not None else None,
        }
        return context

    def _render(self, request, context, signals=None):
        if is_datastar(request):
            return fragment_response(
                "tournaments/_resultslip_form.html",
                context,
                request=request,
                signals=signals,
            )
        return render(request, self.template_name, context)

    def _render_played(self, request, division, result):
        """Show an already-submitted game's result instead of a fresh form."""
        slug_kwargs = division.slug_kwargs()
        context = {
            **_result_card_context(result),
            "division": division,
            "active_tab": "add_result",
            "can_edit": division.tournament.can_edit(request.user),
            "pairings_url": reverse("division_pairings", kwargs=slug_kwargs),
            "edit_url": reverse(
                "resultslip_edit", kwargs={**slug_kwargs, "result_pk": result.pk}
            ),
        }
        return render(request, "tournaments/resultslip_played.html", context)

    def _prefill_pairing(self, division, pairing_pk):
        """The pairing named by a ``?pairing=`` param, if it belongs to this
        division. Lets the published pairings page deep-link a match into the
        form with its round and pairing pre-selected."""
        if not pairing_pk:
            return None
        return (
            Pairing.objects.select_related(
                "first__player", "second__player", "round_pairings"
            )
            .filter(division=division, pk=pairing_pk)
            .first()
        )

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        result = self.get_result(division)
        self._guard_edit(request, division, result)
        if result is not None:
            pbr = _pairings_by_round(division, include_pairing=result.pairing)
            form = ResultSlipForm(
                division=division,
                pairings_by_round=pbr,
                instance=result,
                initial=_result_initial(result),
            )
            context = self._form_context(division, form, editing=True, result=result)
            return self._render(request, context, signals=_result_signals(result))
        prefill = self._prefill_pairing(division, request.GET.get("pairing"))
        # A stale pairings page can point "Submit results" at a game that has
        # since been played; show its result instead of a blank submission form.
        existing = (
            prefill.result
            if prefill is not None and hasattr(prefill, "result")
            else None
        )
        if existing is not None:
            return self._render_played(request, division, existing)
        pbr = _pairings_by_round(division, include_pairing=prefill)
        signals = _BLANK_RESULT_SIGNALS
        # Pre-select the match's round and pairing. ``initial`` drives the
        # rendered <select>s for a full-page load (the published-pairings link);
        # ``signals`` patches the same values for a datastar fragment load.
        initial = None
        if prefill is not None:
            initial = {"round": prefill.round, "pairing": prefill.pk}
            signals = {
                **signals,
                "round": str(prefill.round),
                "pairing": str(prefill.pk),
            }
        form = ResultSlipForm(division=division, pairings_by_round=pbr, initial=initial)
        context = self._form_context(division, form)
        return self._render(request, context, signals=signals)

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        result = self.get_result(division)
        self._guard_edit(request, division, result)
        creating = result is None
        include = result.pairing if result is not None and result.pairing_id else None
        pbr = _pairings_by_round(division, include_pairing=include)
        if is_datastar(request):
            data = read_signals(request) or {}
        else:
            data = request.POST
        form = ResultSlipForm(
            data,
            division=division,
            pairings_by_round=pbr,
            instance=result,
        )
        if form.is_valid():
            pairing = form.cleaned_data["pairing"]
            winner = form.cleaned_data["winner"]
            payload = {
                "division": division.name,
                "round": pairing.round,
                "first_player": pairing.first.key,
                "second_player": pairing.second.key,
                "winner_player": winner.key,
                "winner_score": form.cleaned_data["winner_score"],
                "loser_score": form.cleaned_data["loser_score"],
            }
            actor = request.user if request.user.is_authenticated else None
            # Attribute anonymous submissions to a browser (hashed), not a user.
            from tournaments.events import hashed_session

            actor_session = "" if actor else hashed_session(request)
            command = add_result if creating else edit_result
            rs = command(
                division.tournament, actor, payload, actor_session=actor_session
            )
            if creating:
                # Let this browser edit its own submission later without opening
                # up pk-guessing edits of everyone else's slips.
                self._remember_created_result(request, rs)
            # Post/redirect/get to a confirmation page showing what was saved,
            # so a reload cannot resubmit and the submitter sees the result.
            url = reverse(
                "resultslip_submitted",
                kwargs={**division.slug_kwargs(), "result_pk": rs.pk},
            )
            if is_datastar(request):
                return redirect_response(url)
            return redirect(url)
        context = self._form_context(
            division,
            form,
            editing=result is not None,
            result=result,
        )
        return self._render(request, context)


class ResultSlipSubmittedView(ResultSlipAccessMixin, View):
    """Confirmation shown after a result is submitted: the saved result as a
    card, with links on to the pairings, the next submission, and (for whoever
    may still change it) an edit."""

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        result = self.get_result(division)
        slug_kwargs = division.slug_kwargs()
        context = {
            **_result_card_context(result),
            "division": division,
            "active_tab": "add_result",
            "can_edit": division.tournament.can_edit(request.user),
            "can_edit_result": self._can_edit_result(request, division, result),
            "pairings_url": reverse("division_pairings", kwargs=slug_kwargs),
            "another_url": reverse("resultslip_create", kwargs=slug_kwargs),
            "edit_url": reverse(
                "resultslip_edit", kwargs={**slug_kwargs, "result_pk": result.pk}
            ),
        }
        return render(request, "tournaments/resultslip_submitted.html", context)


class DivisionEditResultsView(DivisionEditGridView):
    grid = ResultsGrid()
    active_tab = "edit_results"

    def on_saved(self, division, rows, before):
        # The grid takes the start from a column the director types, so it is the
        # one path that can contradict a published board. Correct it *after* the
        # save event, so the log holds what was entered and then what it was
        # rewritten to, in that order — which is also the order a replay applies
        # them in.
        from tournaments.starts import correct_result_starts

        super().on_saved(division, rows, before)
        actor = self.request.user if self.request.user.is_authenticated else None
        correct_result_starts(division.tournament, actor, {"division": division.name})
