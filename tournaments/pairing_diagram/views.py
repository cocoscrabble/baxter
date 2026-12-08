"""The public pairing-diagram page: pick a strategy and a field size, see how
the engine pairs it. Unlinked for now; testers are given the URL directly.

Public and read-only: a GET runs the engine on a synthetic field and draws the
result. Nothing is stored. The bounds on the form keep a request cheap (every
strategy pairs 64 players in well under a tenth of a second).
"""

from django import forms
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.safestring import mark_safe
from django.views import View

from tournaments.pairing.round_pairing import RP, default_block_rounds

from .driver import spec_from_engine
from .render import render_html, render_svg

MAX_PLAYERS = 64
MAX_ROUNDS = 15

# COP needs a config and results to mean anything; there are neither here.
STRATEGIES = [(str(rp), rp.label) for rp in RP if rp != RP.COP]


def pairs_ahead(rp):
    """Whether the strategy lays out several rounds before any are played.
    Everything else pairs each round from the results so far, which a
    synthetic field does not have, so only its first round is meaningful."""
    return RP.is_round_robin(rp) or RP.is_quad(rp)


class PairingDiagramForm(forms.Form):
    strategy = forms.ChoiceField(choices=STRATEGIES, initial=str(RP.Quads_Equalized))
    players = forms.IntegerField(min_value=2, max_value=MAX_PLAYERS, initial=10)
    rounds = forms.IntegerField(
        min_value=1,
        max_value=MAX_ROUNDS,
        required=False,
        help_text="Blank for the block's usual length.",
    )
    groups = forms.BooleanField(required=False, initial=True, label="Colour groups")

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        rp = RP(data["strategy"])
        if not pairs_ahead(rp):
            data["rounds"] = 1
        elif data["rounds"] is None:
            data["rounds"] = min(
                default_block_rounds(data["players"]).get(rp, 1), MAX_ROUNDS
            )
        return data


class PairingDiagramView(View):
    template_name = "tournaments/pairing_diagram.html"

    def get(self, request):
        # Unsubmitted: show the form with its defaults (a checkbox left unticked
        # is absent from a submitted form, so only a submission is bound).
        form = PairingDiagramForm(request.GET if "strategy" in request.GET else None)
        context = {"form": form, "max_rounds": MAX_ROUNDS}
        if form.is_bound and form.is_valid():
            data = form.cleaned_data
            try:
                spec = spec_from_engine(
                    data["strategy"],
                    data["players"],
                    data["rounds"],
                    groups=data["groups"],
                )
            except ValueError as e:
                context["error"] = str(e)
            else:
                fmt = request.GET.get("format")
                slug = f"{data['strategy'].lower()}-{data['players']}"
                if fmt == "svg":
                    return _download(render_svg(spec), "image/svg+xml", f"{slug}.svg")
                if fmt == "html":
                    return _download(render_html(spec), "text/html", f"{slug}.html")
                # Our own SVG: every text in it is escaped by the renderer, and
                # the names are "Player n".
                context["svg"] = mark_safe(render_svg(spec))
                context["results_driven"] = not pairs_ahead(RP(data["strategy"]))
                query = request.GET.copy()
                query.pop("format", None)
                context["query"] = query.urlencode()
        return render(request, self.template_name, context)


def _download(text, content_type, filename):
    response = HttpResponse(text, content_type=f"{content_type}; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
