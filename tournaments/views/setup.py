"""Division setup: settings, the round-pairings schedule editor and its previews,
and the fixed pairings, tables, fixtures and board-table grids.
"""

import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from ..forms import (
    AbsenceSettingsForm,
    CopConfigForm,
    GamesPerDayForm,
)
from ..commands import (
    save_cop_config,
    save_games_per_day,
    save_settings,
)
from ..forfeits import save_absence_settings
from ..grids import (
    BoardTableMapGrid,
    FixedPairingsGrid,
    FixedTablesGrid,
)
from ..models import (
    EDIT_SCOPES,
    DivisionSettings,
)
from editgrid.concurrency import check_conflict
from editgrid.models import EditVersion
from editgrid.views import EditPresenceBaseView, build_grid_context
from ..pairing.round_pairing import (
    RP,
    blocks_to_round_pairings,
    default_block_rounds,
    round_pairings_to_blocks,
)
from ..pairing.methods import (
    PairingMethod,
    pairing_method_schedule,
)
from ..pairing.round_pairing import STRATEGY_TYPES
from .base import CanEditDivisionMixin, DivisionEditGridView, edit_key


class DivisionSettingsEditView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Per-division configuration. Currently the COP pairing strategy's prize +
    tuning settings (round pairings have their own tab)."""

    template_name = "tournaments/division_settings_edit.html"

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        cop_config = self._cop_config(division)
        form = CopConfigForm(initial=cop_config or None)
        return render(request, self.template_name, self._context(division, form))

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        # Two independent forms on one page, told apart by the submit button's
        # name so neither validates the other's fields.
        if "schedule" in request.POST:
            schedule = GamesPerDayForm.for_division(division, request.POST)
            if schedule.is_valid():
                save_games_per_day(
                    division.tournament,
                    request.user,
                    {"division": division.name, **schedule.cleaned_data},
                )
                messages.success(request, "Schedule saved.")
                return redirect("division_settings", **division.slug_kwargs())
            return render(
                request,
                self.template_name,
                self._context(
                    division,
                    CopConfigForm(initial=self._cop_config(division)),
                    schedule=schedule,
                ),
            )
        if "absence" in request.POST:
            absence = AbsenceSettingsForm.for_division(division, request.POST)
            if absence.is_valid():
                save_absence_settings(
                    division.tournament,
                    request.user,
                    {"division": division.name, **absence.cleaned_data},
                )
                messages.success(request, "Absence settings saved.")
                return redirect("division_settings", **division.slug_kwargs())
            return render(
                request,
                self.template_name,
                self._context(
                    division,
                    CopConfigForm(initial=self._cop_config(division)),
                    absence=absence,
                ),
            )
        form = CopConfigForm(request.POST)
        if form.is_valid():
            save_cop_config(
                division.tournament,
                request.user,
                {"division": division.name, "cop_config": form.to_config()},
            )
            messages.success(request, "COP settings saved.")
            return redirect("division_settings", **division.slug_kwargs())
        return render(request, self.template_name, self._context(division, form))

    def _cop_config(self, division) -> dict:
        try:
            return division.settings.cop_config or {}
        except DivisionSettings.DoesNotExist:
            return {}

    def _uses_cop(self, division) -> bool:
        try:
            rps = division.settings.round_pairings or []
        except DivisionSettings.DoesNotExist:
            return False
        return any(rp.get("pairing") == str(RP.COP) for rp in rps)

    def _context(self, division, form, absence=None, schedule=None) -> dict:
        return {
            "division": division,
            "active_tab": "settings",
            "can_edit": True,
            "form": form,
            "absence_form": absence or AbsenceSettingsForm.for_division(division),
            "schedule_form": schedule or GamesPerDayForm.for_division(division),
            "uses_cop": self._uses_cop(division),
        }


def _validate_blocks(raw):
    """Validate raw pairing-block dicts. Returns ``(blocks, errors)``."""
    valid = {str(s) for s in STRATEGY_TYPES}
    blocks, errors = [], []
    for i, b in enumerate(raw):
        pairing = b.get("pairing")
        if pairing not in valid:
            errors.append(f"Row {i + 1}: choose a pairing type.")
            continue
        try:
            rounds = int(b.get("rounds"))
            pair_from = int(b.get("pair_from") or 1)
        except TypeError, ValueError:
            errors.append(f"Row {i + 1}: rounds and pair-from must be whole numbers.")
            continue
        if rounds < 1:
            errors.append(f"Row {i + 1}: rounds must be at least 1.")
            continue
        blocks.append({"pairing": pairing, "rounds": rounds, "pair_from": pair_from})
    return blocks, errors


class DivisionRoundPairingsEditView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Block-based round-pairings editor. Blocks are the source of truth; the
    per-round ``round_pairings`` the engine reads are derived from them."""

    template_name = "tournaments/division_round_pairings_edit.html"

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        # Read-only: an unsaved row with the defaults stands in for a missing
        # one, which the save command creates.
        settings_obj = DivisionSettings.objects.filter(
            division=division
        ).first() or DivisionSettings(division=division)
        blocks = settings_obj.pairing_blocks
        # Seed the editor from an existing schedule if blocks were never saved.
        if not blocks and settings_obj.round_pairings:
            blocks = round_pairings_to_blocks(settings_obj.round_pairings)
        preview = [rp.to_dict() for rp in blocks_to_round_pairings(blocks)]
        method_total_rounds = len(preview) or 24
        key = edit_key(division, "round_pairings")
        return render(
            request,
            self.template_name,
            {
                "division": division,
                "blocks_json": json.dumps(blocks),
                "preview_json": json.dumps(preview),
                "default_rounds_json": json.dumps(
                    default_block_rounds(division.entrants.count())
                ),
                "strategy_types_json": json.dumps(
                    [{"value": str(s), "label": s.label} for s in STRATEGY_TYPES]
                ),
                "pairing_methods": [(str(m), m.label) for m in PairingMethod],
                "method_total_rounds": method_total_rounds,
                "edit_version": EditVersion.version_for(key),
                "presence_url": reverse(
                    "edit_presence",
                    kwargs={**division.slug_kwargs(), "scope": "round_pairings"},
                ),
                "preview_url": reverse(
                    "division_round_pairings_preview", kwargs=division.slug_kwargs()
                ),
                "method_preview_url": reverse(
                    "division_pairing_method_preview", kwargs=division.slug_kwargs()
                ),
                "active_tab": "round_pairings",
                "can_edit": True,
            },
        )

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"errors": ["Invalid JSON."]}, status=400)
        blocks, errors = _validate_blocks(data.get("blocks", []))
        if errors:
            return JsonResponse({"errors": errors}, status=400)
        with check_conflict(
            edit_key(division, "round_pairings"), data.get("_version")
        ) as guard:
            if guard.conflict:
                return guard.conflict
            save_settings(
                division.tournament,
                request.user,
                {"division": division.name, "blocks": blocks},
            )
        return guard.response


class DivisionRoundPairingsPreviewView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Expand blocks into the per-round list without saving — drives the live
    preview table."""

    def post(self, request, *args, **kwargs):
        self.get_division()  # permission gate
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"errors": ["Invalid JSON."]}, status=400)
        # Lenient: expand whatever blocks are valid so partial edits still
        # preview (a half-filled row just doesn't contribute rounds yet).
        blocks, _errors = _validate_blocks(data.get("blocks", []))
        rows = [rp.to_dict() for rp in blocks_to_round_pairings(blocks)]
        return JsonResponse({"ok": True, "rows": rows})


class DivisionPairingMethodPreviewView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Compile a first-class pairing method to editable schedule blocks."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        try:
            data = json.loads(request.body)
            method = PairingMethod(data.get("method"))
            total_rounds = int(data.get("total_rounds"))
            schedule = pairing_method_schedule(
                method,
                entrants=division.entrants.filter(dropped=False).count(),
                total_rounds=total_rounds,
            )
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            return JsonResponse({"errors": [str(error)]}, status=400)

        rows = [rp.to_dict() for rp in blocks_to_round_pairings(schedule.blocks)]
        return JsonResponse(
            {
                "ok": True,
                "method": str(schedule.method),
                "blocks": schedule.blocks,
                "rows": rows,
            }
        )


class DivisionFixedPairingsEditView(DivisionEditGridView):
    grid = FixedPairingsGrid()
    active_tab = "fixed_pairings"

    def save_notices(self, division, before):
        # The save re-pairs drafts only; say so for a printed round it missed.
        from ..fixed_pairings import boards_missing_fixtures

        after = self.grid.to_portable(self.grid.rows_for(division), division)
        notices = []
        for round_number, has_results in boards_missing_fixtures(
            division, before, after
        ):
            if has_results:
                notices.append(
                    {
                        "text": (
                            f"Round {round_number} has results, so its board is unchanged. "
                            "To re-pair it, reset the round on Pair Rounds (this discards its results)."
                        )
                    }
                )
                continue
            notices.append(
                {
                    "text": (
                        f"Round {round_number} is already published, so its board does not "
                        "have these fixed pairings yet."
                    ),
                    "action": {
                        "label": f"Unpublish and re-pair round {round_number}",
                        "url": reverse(
                            "unpublish_round", kwargs=division.slug_kwargs()
                        ),
                        "fields": {"round": round_number, "repair": "1"},
                    },
                }
            )
        return notices


class DivisionFixedTablesEditView(DivisionEditGridView):
    grid = FixedTablesGrid()
    active_tab = "fixed_tables"


class DivisionFixturesEditView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Combined page editing Fixed Pairings and Fixed Tables side by side.

    GET-only: it renders two grid contexts. Each grid saves and heartbeats to
    its own existing endpoint, so the combined page never handles a POST.
    """

    template_name = "tournaments/division_fixtures_edit.html"

    GRIDS = [
        (FixedPairingsGrid(), "division_fixed_pairings", "pairings_grid"),
        (FixedTablesGrid(), "division_fixed_tables", "tables_grid"),
    ]

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        context = {"division": division, "active_tab": "fixtures", "can_edit": True}
        slug_kwargs = division.slug_kwargs()
        for grid, route, ctx_name in self.GRIDS:
            context[ctx_name] = build_grid_context(
                grid,
                division,
                key=edit_key(division, grid.scope),
                presence_url=reverse(
                    "edit_presence", kwargs={**slug_kwargs, "scope": grid.scope}
                ),
                save_url=reverse(route, kwargs=slug_kwargs),
            )
        return render(request, self.template_name, context)


class DivisionBoardTableMapEditView(DivisionEditGridView):
    grid = BoardTableMapGrid()
    active_tab = "board_tables"

    def get_context_data(self, division):
        context = super().get_context_data(division)
        context["default_board_count"] = (division.entrants.count() + 1) // 2
        return context


class EditPresenceView(LoginRequiredMixin, CanEditDivisionMixin, EditPresenceBaseView):
    """Baxter binding of the generic editgrid presence endpoint: gates on
    division-edit permission and derives the key from the division + scope."""

    def get_key(self):
        scope = self.kwargs["scope"]
        if scope not in EDIT_SCOPES:
            return None
        return edit_key(self.get_division(), scope)
