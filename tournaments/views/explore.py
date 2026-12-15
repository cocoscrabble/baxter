"""The Explore tab: re-pair a round hypothetically. Reads only."""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.views.generic import DetailView

from ..datastar_utils import (
    fragment_response,
    is_datastar,
)
from ..models import (
    Division,
    DivisionSettings,
)
from ..pairing.base import PairingError
from ..pairing.round_pairing import STRATEGY_TYPES
from .base import CanEditDivisionMixin, DivisionNavMixin


def _int_or(value, default):
    try:
        return int(value)
    except TypeError, ValueError:
        return default


class DivisionExploreView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, DetailView
):
    """ "Explore" tab: hypothetically re-pair one round with a chosen strategy off
    a chosen based-on round. Pure read — nothing is persisted. Editor-only, like
    Pair rounds. Query params (round, strategy, based_on, seed) make results
    shareable; a datastar request swaps just the result panel."""

    model = Division
    template_name = "tournaments/division_explore.html"
    context_object_name = "division"
    active_tab = "explore"

    def get_context_data(self, **kwargs):
        from ..whatif import (
            actual_rows,
            configured_pairing,
            decorate,
            explore_pairing,
            mark_common,
        )

        context = super().get_context_data(**kwargs)
        division = self.object
        max_round = division.max_round()
        # The members themselves, so the template can render the value and the
        # label separately. RP is a StrEnum, so `s == strategy` still compares
        # against the string that came in on the query.
        strategies = list(STRATEGY_TYPES)
        get = self.request.GET
        # Only pair when the user actually asks (the Pair/Reshuffle button, or a
        # shared URL, carries `round`). A bare tab visit shows a placeholder, so
        # the page loads without an engine call.
        explored = "round" in get

        # Round to pair: 1 .. max_round + 1 (the +1 explores the next round).
        target = _int_or(get.get("round"), max(max_round, 1))
        target = max(1, min(target, max_round + 1))
        # Based-on round: 0 (seedings) .. target - 1.
        based_on = _int_or(get.get("based_on"), target - 1)
        based_on = max(0, min(based_on, target - 1))
        strategy = get.get("strategy") or "Swiss"
        if strategy not in strategies:
            strategy = "Swiss"
        seed = _int_or(get.get("seed"), _division_seed(division))

        error, rows, actual = None, [], None
        actual_strategy, actual_based_on = "", None
        if explored:
            from ..pairing.base import PairingData

            # Build the PairingData once and share it across the helpers below
            # (each would otherwise rebuild it — a costly per-call query set).
            pd = PairingData.for_division(division)
            try:
                pairings = explore_pairing(
                    division, target, strategy, based_on, seed, pd=pd
                )
                rows = decorate(division, target, based_on, pairings, pd=pd)
                # Compare against reality only when the target round was played.
                actual = (
                    actual_rows(division, target, pd=pd)
                    if target <= max_round
                    else None
                )
                rows, actual = mark_common(rows, actual)
                configured = (
                    configured_pairing(division, target, pd=pd) if actual else None
                )
                if configured is not None:
                    actual_strategy = configured.pairing
                    actual_based_on = configured.start_round
            except PairingError as e:
                error = str(e)

        context.update(
            {
                "target_round": target,
                "based_on": based_on,
                "strategy": strategy,
                "seed": seed,
                "explored": explored,
                "explore_rows": rows,
                "actual_rows": actual,
                "actual_strategy": actual_strategy,
                "actual_based_on": actual_based_on,
                "explore_error": error,
                "strategies": strategies,
                "round_choices": range(1, max_round + 2),
                "based_on_choices": range(0, max_round + 1),
                "is_random_strategy": strategy
                in ("Random", "RandomNoRepeats", "SwissPlusRandom"),
            }
        )
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        if is_datastar(request):
            return fragment_response(
                "tournaments/_explore_content.html", context, request=request
            )
        return self.render_to_response(context)


def _division_seed(division):
    try:
        return division.settings.pairing_seed
    except DivisionSettings.DoesNotExist:
        return 0
