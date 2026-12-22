"""The Pair Rounds tab and its actions (publish, unpublish, redraw, fixed
pairings, playoff starts, forfeits, simulation), and the published pairings
players see.
"""

import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import redirect
from django.views import View
from django.views.generic import DetailView

from ..datastar_utils import (
    fragment_response,
    is_datastar,
    request_data,
)
from ..display import division_labels, label_entrants
from ..entrant_sync import refresh_before_start
from datastar_py.django import read_signals
from ..fixed_pairings import (
    FIXED_BYE_CHOICE,
    bye_is_offered,
)
from ..commands import (
    StartFixError,
    fix_playoff_start,
    unfix_playoff_start,
    add_fixed_pairing_cmd,
    publish_all_rounds,
    publish_round,
    remove_fixed_pairing_cmd,
    remove_fixed_pairings_cmd,
    simulate_match_cmd,
    simulate_round_cmd,
    reset_round,
    unpublish_round,
)
from ..forfeits import (
    ForfeitError,
    forfeit_game,
)
from ..models import (
    BYE_PLAYER_NUMBER,
    Division,
    Entrant,
    RoundPairings,
)
from ..generate_pairings import (
    pair_unpaired_rounds,
    regenerate_pairings,
    rounds_needing_pairings,
)
from ..pairing.base import PairingError
from ..pairings_view import (
    PairingsPresenter,
    PublishedPairingsPresenter,
)
from .base import (
    CanEditDivisionMixin,
    DivisionNavMixin,
    VisibleDivisionMixin,
    _read_int,
)


class FixPlayoffStartView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """The director fixes who starts an unpublished playoff game, or hands it
    back to the starts rule (``clear``)."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        round_num, bad_round = _read_int(data, "round")
        if bad_round:
            return bad_round
        command = (
            unfix_playoff_start
            if data.get("clear") in (True, "1", "true")
            else fix_playoff_start
        )
        error = None
        try:
            command(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "round": round_num,
                    "first": data.get("first", ""),
                    "second": data.get("second", ""),
                },
            )
        except (StartFixError, Entrant.DoesNotExist) as exc:
            error = str(exc) or "That entrant is not in this division."
        # Fixing drops the drafts; draw them again before showing the round.
        error = error or _autogenerate_pairable_rounds(division)
        return _pairings_body_response(
            request, division, select_round=round_num, error=error
        )


class ForfeitGameView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """One player forfeits one printed game. Their opponent takes a bye, so
    neither game is rated and the round can still finish."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        round_num, bad_round = _read_int(data, "round")
        if bad_round:
            return bad_round
        error = None
        try:
            forfeit_game(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "round": round_num,
                    "player": data.get("player", ""),
                },
            )
        except (ForfeitError, Entrant.DoesNotExist) as exc:
            # Surfaced as a banner on the pairings body, like a PairingError:
            # a forfeit that cannot be applied (the game is played, the player
            # is double-booked) is the director's to resolve, not a 500.
            error = str(exc) or "That entrant is not in this division."
        # The forfeit dropped the drafts; draw them again before showing the round.
        error = error or _autogenerate_pairable_rounds(division)
        return _pairings_body_response(
            request, division, select_round=round_num, error=error
        )


def _pairings_body_response(
    request, division, *, select_round=None, error=None, notice=None, info=None
):
    """Datastar: re-render the pairings body, optionally focused on ``select_round``.

    Falls back to a flash + redirect for non-Datastar (no-JS) submissions, which
    keeps the existing full-page behaviour and its tests intact.
    """
    if is_datastar(request):
        presenter = PairingsPresenter(division)
        if select_round is not None:
            presenter.select(select_round)
        context = {
            "division": division,
            "can_edit": True,
            "active_tab": "pair_rounds",
        }
        context.update(presenter.as_context())
        context.update(_editor_pairings_context(division, presenter))
        if error:
            context["fixed_error"] = error
        if notice:
            context["pairing_error"] = notice
        if info:
            context["pairing_info"] = info
        return fragment_response(
            "tournaments/_pairings_body.html", context, request=request
        )
    if error:
        messages.error(request, error)
    if notice:
        messages.warning(request, notice)
    if info:
        messages.info(request, info)
    return redirect("division_pair_rounds", **division.slug_kwargs())


def _repaired_before_start(request, division, select_round=None):
    """Catch a not-yet-started division's seeds up before its first publish.

    Ratings stay live until the first round is published (entrant_sync), and
    publishing is the moment they freeze — so a rating that moved since the
    drafts were drawn is taken now. If anything did move, the drafts the
    director was looking at are gone; publishing their replacements unseen
    would print a round nobody checked, so this re-pairs and hands back the new
    drafts instead. Returns that response, or None to go ahead and publish.
    """
    if not refresh_before_start(division, request.user):
        return None
    notice = _autogenerate_pairable_rounds(division) or (
        "Ratings in the player table changed since these pairings were drawn, "
        "so the round has been re-paired on the current ratings. Check it and "
        "publish again."
    )
    return _pairings_body_response(
        request, division, select_round=select_round, notice=notice
    )


def _unseen_drafts(request, division, round_numbers=None, select_round=None):
    """Pair any round about to be published that has no boards yet.

    Its draft is gone — a fixed-pairings save or a reset drops it — so
    publishing now would print a round nobody has seen, or an empty one if it
    cannot be paired. Either way the director gets the round back: the new
    drafts to check, or the pairing error. Returns that response, or None to go
    ahead and publish. A round that still has no boards once paired (a playoff
    window every series clinched early) is publishable as it stands.
    """
    needing = rounds_needing_pairings(division)
    if round_numbers is not None:
        needing = [r for r in needing if r in round_numbers]
    if not needing:
        return None
    try:
        regenerate_pairings(division)
    except PairingError as e:
        return _pairings_body_response(
            request, division, select_round=select_round, error=str(e)
        )
    paired = set(
        division.pairings.filter(round__in=needing).values_list("round", flat=True)
    )
    if not paired:
        return None
    return _pairings_body_response(
        request,
        division,
        select_round=select_round,
        notice="This round had to be re-paired since it was last shown. Check it and publish again.",
    )


class PublishPairingsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Publish every draft round at once."""

    def post(self, request, *args, **kwargs):
        division = self.division
        repaired = _repaired_before_start(request, division)
        if repaired is not None:
            return repaired
        unseen = _unseen_drafts(request, division)
        if unseen is not None:
            return unseen
        publish_all_rounds(
            division.tournament, request.user, {"division": division.name}
        )
        return _pairings_body_response(request, division)


def _draft_boards(division):
    """Each draft round's board, comparable before and after a redraw."""
    boards = {}
    for p in division.pairings.filter(
        round_pairings__status=RoundPairings.DRAFT
    ).select_related("first__player", "second__player"):
        boards.setdefault(p.round, set()).add((p.table, p.first.key, p.second.key))
    return boards


class RedrawDraftsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Throw away every unpublished round's pairings and draw them again.

    Drafts are otherwise drawn once and kept, so a director needs this after
    anything that changes what the engine would produce without touching the
    division (an engine update, most of all). All drafts are redrawn together,
    as ``regenerate_pairings`` always does: a block's rounds are drawn as one.
    A published round must be unpublished first. Drafts are derived state, so
    there is no event (see ``test_event_completeness``).
    """

    def post(self, request, *args, **kwargs):
        division = self.division
        before = _draft_boards(division)
        try:
            regenerate_pairings(division)
        except PairingError as e:
            return _pairings_body_response(request, division, error=str(e))
        after = _draft_boards(division)
        rounds = sorted(set(before) | set(after))
        if not rounds:
            return _pairings_body_response(
                request, division, info="There are no unpublished rounds to redraw."
            )
        changed = [r for r in rounds if before.get(r) != after.get(r)]
        if not changed:
            info = f"Redrew {_rounds_phrase(rounds)}: the pairings came out the same."
        elif changed == rounds:
            info = f"Redrew {_rounds_phrase(rounds)}: new pairings. Check them and publish."
        else:
            same = [r for r in rounds if r not in changed]
            info = (
                f"Redrew {_rounds_phrase(rounds)}: {_rounds_phrase(changed)} changed, "
                f"{_rounds_phrase(same)} came out the same. Check them and publish."
            )
        return _pairings_body_response(
            request,
            division,
            select_round=changed[0] if changed else None,
            info=info,
        )


def _rounds_phrase(rounds):
    """'round 3' / 'rounds 3, 4 and 5'."""
    if len(rounds) == 1:
        return f"round {rounds[0]}"
    return "rounds " + ", ".join(map(str, rounds[:-1])) + f" and {rounds[-1]}"


class PublishRoundView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Publish a single draft round and live-swap the pairings body."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        round_number, error = _read_int(data, "round")
        if error:
            return error
        repaired = _repaired_before_start(request, division, round_number)
        if repaired is not None:
            return repaired
        unseen = _unseen_drafts(request, division, [round_number], round_number)
        if unseen is not None:
            return unseen
        publish_round(
            division.tournament,
            request.user,
            {"division": division.name, "round": round_number},
        )
        # A playoff round with no games left finishes as it is published; show
        # the round that comes next rather than one with nothing to do.
        finished = division.round_pairings_set.filter(
            round=round_number, status=RoundPairings.FINISHED
        ).exists()
        return _pairings_body_response(
            request, division, select_round=None if finished else round_number
        )


class UnpublishRoundView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Unpublish safely, or explicitly reset results after client confirmation."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        round_number, error = _read_int(data, "round")
        if error:
            return error
        payload = {"division": division.name, "round": round_number}
        notice = None
        try:
            if data.get("reset") in (True, "1", "true"):
                reset = reset_round(division.tournament, request.user, payload)
                if reset:
                    # Resetting the first started round un-starts the division:
                    # catch its seeds up now, so late entrants take their place
                    # in the seeding and the new drafts are drawn off it.
                    refresh_before_start(division, request.user)
                notice = _autogenerate_pairable_rounds(division) if reset else None
                error = (
                    None
                    if reset
                    else (
                        f"Round {round_number} has not been published, so there is nothing to reset."
                    )
                )
            else:
                unpublished = unpublish_round(
                    division.tournament, request.user, payload
                )
                error = (
                    None
                    if unpublished
                    else (
                        f"Round {round_number} can't be unpublished. Use Reset round to discard its results."
                    )
                )
                # Unpublishing the only started round un-starts the division,
                # as a reset does: its seeds come off the freeze, so catch them
                # up. If they moved, the board kept from the publish was drawn
                # off the old seeding and has been dropped (reseeding drops
                # drafts): draw it again for the director to check.
                reseeded = bool(unpublished) and refresh_before_start(
                    division, request.user
                )
                if reseeded:
                    error = _autogenerate_pairable_rounds(division)
                    if not error:
                        notice = (
                            f"Round {round_number} was unpublished, and the seeds "
                            "have moved since it was paired, so it has been paired "
                            "again. Check it and publish again."
                        )
                elif unpublished and data.get("repair") in (True, "1", "true"):
                    # From the fixed-pairings grid: the board predates its
                    # fixtures, so draw the round again rather than keep it.
                    try:
                        regenerate_pairings(division)
                        notice = (
                            f"Round {round_number} was unpublished and re-paired "
                            "with its fixed pairings. Check it and publish again."
                        )
                    except PairingError as exc:
                        error = str(exc)
                elif (
                    unpublished
                    and not division.pairings.filter(round=round_number).exists()
                ):
                    # Unpublishing dropped the board: the round's schedule entry
                    # changed while it was published. Draw it now, so the
                    # director sees the new board rather than an empty round.
                    error = _autogenerate_pairable_rounds(division)
                    if not error:
                        notice = (
                            f"Round {round_number}'s pairing was changed while it was "
                            "published, so it has been paired again. Check it and publish again."
                        )
        except ValueError as exc:
            error = str(exc)
        return _pairings_body_response(
            request, division, select_round=round_number, error=error, notice=notice
        )


class AddFixedPairingView(LoginRequiredMixin, CanEditDivisionMixin, View):
    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        round_number, error = _read_int(data, "round")
        if error:
            return error
        entrant1_id, error = _read_int(data, "entrant1")
        if error:
            return error
        e1 = division.entrants.filter(pk=entrant1_id).select_related("player").first()
        # The second picker may offer the bye, as a sentinel rather than a pk:
        # the bye entrant need not exist yet, and rendering must not create it.
        if data.get("entrant2") == FIXED_BYE_CHOICE:
            key2 = BYE_PLAYER_NUMBER
        else:
            entrant2_id, error = _read_int(data, "entrant2")
            if error:
                return error
            e2 = (
                division.entrants.filter(pk=entrant2_id)
                .select_related("player")
                .first()
            )
            key2 = e2.key if e2 is not None and e2 != e1 else None
        error = None
        if e1 is not None and key2 is not None:
            _, error = add_fixed_pairing_cmd(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "round": round_number,
                    "player1": e1.key,
                    "player2": key2,
                },
            )
        return _pairings_body_response(
            request, division, select_round=round_number, error=error
        )


class RemoveFixedPairingView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Delete a single fixed pairing inline and live-regenerate its round."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request_data(request)
        fp_id, error = _read_int(data, "fp_id")
        if error:
            return error
        round_number, error = _read_int(data, "round")
        if error:
            return error
        fp = (
            division.fixed_pairings.select_related(
                "entrant1__player", "entrant2__player"
            )
            .filter(pk=fp_id)
            .first()
        )
        error = None
        if fp is not None:
            _, error = remove_fixed_pairing_cmd(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "round": fp.round_number,
                    "player1": fp.entrant1.key,
                    "player2": fp.entrant2.key,
                },
            )
        return _pairings_body_response(
            request, division, select_round=round_number, error=error
        )


class RemoveFixedPairingsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    def post(self, request, *args, **kwargs):
        division = self.get_division()
        keep_ids = set(request.POST.getlist("keep"))
        kept = []
        for fp in division.fixed_pairings.select_related(
            "entrant1__player", "entrant2__player"
        ):
            if str(fp.pk) in keep_ids:
                k1, k2 = sorted([fp.entrant1.key, fp.entrant2.key])
                kept.append([fp.round_number, k1, k2])
        error = remove_fixed_pairings_cmd(
            division.tournament,
            request.user,
            {"division": division.name, "kept": kept},
        )
        if error:
            messages.error(request, error)
        return redirect("division_pair_rounds", **division.slug_kwargs())


def _entrants_for_editing(division):
    entrants = list(division.entrants.select_related("player").order_by("player__name"))
    # The fixed-pairing pickers list these by name, so same-named entrants must
    # be told apart before the director picks one of them.
    label_entrants(division_labels(division), entrants)
    return entrants


def _editor_pairings_context(division, presenter):
    """Controls/edit context shared by the full page and every fragment endpoint.

    Keeps the publish control and the inline fixed-pairing editor consistent
    whichever endpoint rendered the ``_pairings_body`` swap unit.
    """
    context = {
        "entrants": _entrants_for_editing(division),
        "offer_fixed_bye": bye_is_offered(division),
        "fixed_bye_choice": FIXED_BYE_CHOICE,
        # The fixed-pairings panel beside a pairable draft.
        "fixed_pairings_panel": (presenter.selected_tab or {}).get("status")
        == "pairable",
    }
    msg = presenter.waiting_message
    if msg:
        context["waiting_message"] = msg
    return context


def _autogenerate_pairable_rounds(division):
    """``pair_unpaired_rounds``, with a ``PairingError`` (a stored set of fixed
    pairings the field no longer satisfies, say) returned as the banner message
    rather than raised as a 500. None when nothing went wrong.

    Run lazily on render: it touches only drafts and is a no-op once every
    pairable round has boards.
    """
    try:
        pair_unpaired_rounds(division)
    except PairingError as e:
        return str(e)
    return None


class DivisionPairingsView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, DetailView
):
    """The "Pair rounds" tab — generating/publishing pairings is an organiser
    tool, so it is editor-only. Players see published pairings on the public
    "Pairings" tab (:class:`DivisionPublishedPairingsView`)."""

    model = Division
    template_name = "tournaments/division_pairings.html"
    context_object_name = "division"
    active_tab = "pair_rounds"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pairing_error = None
        if context["can_edit"]:
            pairing_error = _autogenerate_pairable_rounds(self.object)
        presenter = PairingsPresenter(self.object)
        context.update(presenter.as_context())
        if context["can_edit"]:
            context.update(_editor_pairings_context(self.object, presenter))
        if pairing_error:
            context["pairing_error"] = pairing_error
        return context


class RoundPairingsTabView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, DetailView
):
    """Datastar fragment endpoint for switching between round tabs (editor-only)."""

    model = Division
    template_name = "tournaments/division_pairings.html"
    context_object_name = "division"
    active_tab = "pair_rounds"

    def get(self, request, round, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        pairing_error = None
        if context.get("can_edit"):
            pairing_error = _autogenerate_pairable_rounds(self.object)
        presenter = PairingsPresenter(self.object).select(round)
        context.update(presenter.as_context())
        if context.get("can_edit"):
            context.update(_editor_pairings_context(self.object, presenter))
        if pairing_error:
            context["pairing_error"] = pairing_error
        if is_datastar(request):
            return fragment_response(
                "tournaments/_pairings_body.html", context, request=request
            )
        return self.render_to_response(context)


class _PublishedPairingsMixin(VisibleDivisionMixin):
    """Shared published-pairings context (the rounds + their pairings) for both the
    in-nav tab and the standalone page. The two differ only in base template."""

    model = Division
    context_object_name = "division"

    def include_finished(self):
        return False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            PublishedPairingsPresenter(
                self.object,
                include_finished=self.include_finished(),
            ).as_context()
        )
        return context


class PublishedPairingsView(_PublishedPairingsMixin, DetailView):
    """Standalone (embeddable) published-pairings page — no division nav. Linked
    from the editor tab and the scorecard QR code."""

    template_name = "tournaments/published_pairings.html"


class DivisionPublishedPairingsView(
    DivisionNavMixin, _PublishedPairingsMixin, DetailView
):
    """Public "Pairings" tab: the same published pairings shown inside the
    division nav, visible to everyone (no editing controls)."""

    template_name = "tournaments/division_published_pairings.html"
    active_tab = "pairings"

    def include_finished(self):
        # Logged-out visitors are players looking for their next game, so
        # they see only the rounds still in play.
        return self.request.user.is_authenticated


def _read_request_data(request):
    """Parse request body as JSON (or datastar signals). Returns (data, error_response)."""
    if is_datastar(request):
        return read_signals(request) or {}, None
    try:
        return json.loads(request.body), None
    except json.JSONDecodeError:
        return None, JsonResponse({"error": "Invalid JSON."}, status=400)


def _simulation_response(request, division):
    """The whole pairings body, as after a publish: finishing a round makes the
    next one pairable, so it is drafted here, and the editor controls (Publish,
    the fixed-pairing editor) come with it. Rendering just the round's content
    left the next round showing "not yet generated" with no Publish button
    until the page was reloaded."""
    if is_datastar(request):
        notice = _autogenerate_pairable_rounds(division)
        return _pairings_body_response(request, division, notice=notice)
    return JsonResponse({"ok": True})


def _require_published_round(division, round_num):
    """Return an error JsonResponse if the round's pairings aren't committed.

    Simulation records results against pairings, so it's only safe once a round
    is published: a draft (pairable) round can still be regenerated, and a round
    with no RoundPairings at all has nothing to attach results to — either way
    we'd be left with results referencing pairings that may not exist. Returns
    None when the round is published/in-progress/finished.
    """
    rp = division.round_pairings_set.filter(round=round_num).first()
    if rp is None or rp.status == RoundPairings.DRAFT:
        return JsonResponse(
            {"error": "Round must be published before results can be simulated."},
            status=409,
        )
    return None


class SimulateMatchView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Simulate a single match for a test division and create a result slip."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        if not division.can_simulate:
            return JsonResponse(
                {"error": "Simulation is only available for test divisions."},
                status=403,
            )

        data, error = _read_request_data(request)
        if error:
            return error

        round_num = data.get("round")
        # The client posts player numbers; the field names stay "first"/"second"
        # because they are positions on a board, not names.
        first_key = data.get("first")
        second_key = data.get("second")
        if not all([round_num, first_key, second_key]):
            return JsonResponse({"error": "Missing required fields."}, status=400)

        error = _require_published_round(division, round_num)
        if error:
            return error

        entrants = {e.key: e for e in division.entrants.select_related("player")}
        first_entrant = entrants.get(first_key)
        second_entrant = entrants.get(second_key)
        if not first_entrant or not second_entrant:
            return JsonResponse({"error": "Entrant not found."}, status=400)

        simulate_match_cmd(
            division.tournament,
            request.user,
            {
                "division": division.name,
                "round": round_num,
                "first_player": first_key,
                "second_player": second_key,
            },
        )
        return _simulation_response(request, division)


class SimulateRoundView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Simulate all remaining matches in a round for a test division."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        if not division.can_simulate:
            return JsonResponse(
                {"error": "Simulation is only available for test divisions."},
                status=403,
            )

        data, error = _read_request_data(request)
        if error:
            return error

        round_num = data.get("round")
        if not round_num:
            return JsonResponse({"error": "Missing required fields."}, status=400)

        error = _require_published_round(division, round_num)
        if error:
            return error

        simulate_round_cmd(
            division.tournament,
            request.user,
            {"division": division.name, "round": round_num},
        )
        return _simulation_response(request, division)
