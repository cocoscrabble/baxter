import json
import secrets
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.conf import settings
from django.db import models, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils.text import slugify
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
)

from .datastar_utils import fragment_response, is_datastar, redirect_response
from .display import division_labels, label_entrants, label_standings
from .entrant_sync import (
    payload_for,
    rating_drift,
    refresh_before_start,
)
from .live_ratings import project_ratings
from .statistics import division_statistics
from .player_history import player_history
from .player_source import get_player_source
from datastar_py.django import read_signals
from .forms import (
    AbsenceSettingsForm,
    CopConfigForm,
    FakeTournamentForm,
    GamesPerDayForm,
    GuestForm,
    RegistrationForm,
    ResultSlipForm,
    TournamentForm,
    WhatIfImportForm,
)
from .fake_tournament import create_fake_tournament, default_fake_tournament_name
from .fixed_pairings import (
    FIXED_BYE_CHOICE,
    bye_is_offered,
)
from .commands import (
    StartFixError,
    fix_playoff_start,
    unfix_playoff_start,
    add_entrant,
    refresh_entrant_ratings,
    add_fixed_pairing_cmd,
    add_result,
    bulk_import_entrants,
    create_division,
    create_player,
    reseed_entrants,
    update_entrant,
    create_playoff,
    create_tournament,
    edit_result,
    delete_division,
    delete_playoff,
    delete_tournament,
    import_division,
    publish_all_rounds,
    publish_round,
    remove_fixed_pairing_cmd,
    remove_fixed_pairings_cmd,
    rename_division,
    restore_division,
    save_cop_config,
    save_games_per_day,
    save_settings,
    simulate_match_cmd,
    simulate_round_cmd,
    reset_round,
    unpublish_round,
    update_playoff,
    update_tournament,
)
from .forfeits import (
    ForfeitError,
    forfeit_game,
    rejoin_entrant,
    save_absence_settings,
    withdraw_entrant,
)
from .grids import (
    BoardTableMapGrid,
    EntrantsGrid,
    FixedPairingsGrid,
    FixedTablesGrid,
    ResultsGrid,
)
from coco_ratings.identity import canonical_player_number
from .admin_log import logged
from .models import (
    BYE_PLAYER_NAME,
    BYE_PLAYER_NUMBER,
    EDIT_SCOPES,
    AdminAction,
    Division,
    Entrant,
    DivisionSettings,
    DivisionSlugAlias,
    Pairing,
    Player,
    ResultSlip,
    RosterSync,
    RoundPairings,
    Tournament,
    TournamentSlugAlias,
    WespaPlayer,
    WespaSync,
)
from editgrid.concurrency import check_conflict
from editgrid.models import EditVersion
from editgrid.views import BaseEditGridView, EditPresenceBaseView, build_grid_context
from .pairing.round_pairing import (
    RP,
    blocks_to_round_pairings,
    default_block_rounds,
    round_pairings_to_blocks,
)
from .pairing.methods import (
    PairingMethod,
    pairing_method_schedule,
)
from .player_merge import merge_candidates, merge_guest
from .player_sync import import_players
from .roster_import import (
    RosterParseError,
    resolve_number,
    roster_endpoint_configured,
)
from .roster_sync import forget_resolution, pending_resolutions, run_sync
from . import wespa_sync
from .wespa_api import wespa_endpoint_configured
from .wespa_ratings import link_player, unlink_player
from users.models import User
from .generate_pairings import (
    regenerate_pairings,
    withdrawal_policy,
)
from .pairing.base import PairingData, PairingError, standings_after_round
from .pairing.round_pairing import STRATEGY_TYPES
from .pairings_view import (
    PairingsPresenter,
    PublishedPairingsPresenter,
    annotate_published_rounds,
)
from .playoff import (
    QUALIFIER_COUNTS,
    SERIES_LABELS,
    Timing,
    build_bracket,
    default_stage_games,
    final_placements,
    placement_keys,
    playoff_for,
    qualification_seeds,
    schedule_conflicts,
    selectable_qualification_rounds,
    series_keys,
    series_sides,
    validate_config,
)
from .scorecards import ScorecardResult, ScorecardSpec, make_rounds, render_scorecards
from .results_export import ResultRow, render_results_csv

DOCX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


class TournamentListView(ListView):
    model = Tournament
    template_name = "tournaments/tournament_list.html"
    context_object_name = "tournaments"

    def get_queryset(self):
        return super().get_queryset().with_whatif_flag()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Drives the per-row delete link, shown only for fake tournaments the
        # current user is allowed to remove.
        user = self.request.user
        for tournament in context["tournaments"]:
            tournament.user_can_delete = tournament.can_delete(user)
        # Three groups, so the first table is only the club's actual schedule.
        # Both sandbox kinds set ``is_fake``; ``is_whatif`` (annotated by
        # ``with_whatif_flag``) is what separates an import from a
        # fake-tournament-tool one.
        #
        # A what-if is listed only to someone who can open it: its divisions are
        # ``is_test``, which ``_ensure_visible_division`` hides behind
        # ``can_edit``, so a row anybody else clicks is a 404. A test tournament
        # has no such restriction — ``fake_tournament`` deliberately leaves its
        # divisions visible — so it is listed for everyone.
        real, test, whatif = [], [], []
        for tournament in context["tournaments"]:
            if tournament.is_whatif:
                if tournament.can_edit(user):
                    whatif.append(tournament)
            elif tournament.is_fake:
                test.append(tournament)
            else:
                real.append(tournament)
        context["tournaments"] = real
        context["test_tournaments"] = test
        context["whatif_tournaments"] = whatif
        return context


def _tournament_payload(form):
    return {
        "name": form.cleaned_data["name"],
        "location": form.cleaned_data["location"],
        "start_date": form.cleaned_data["start_date"].isoformat(),
        "end_date": (
            form.cleaned_data["end_date"].isoformat()
            if form.cleaned_data.get("end_date")
            else None
        ),
        "director": form.cleaned_data.get("director", ""),
        "time_zone": form.cleaned_data["time_zone"],
        "editors": [u.username for u in form.cleaned_data.get("editor_usernames", [])],
    }


class TournamentCreateView(LoginRequiredMixin, CreateView):
    model = Tournament
    form_class = TournamentForm
    template_name = "tournaments/tournament_form.html"

    def get_initial(self):
        # A suggestion only: the person creating it is usually, not always,
        # the director, and their username is never what gets published.
        return {**super().get_initial(), "director": self.request.user.get_full_name()}

    def form_valid(self, form):
        self.object = create_tournament(
            None, self.request.user, _tournament_payload(form)
        )
        return redirect(self.get_success_url())

    def get_success_url(self):
        return self.object.get_absolute_url()


class FakeTournamentCreateView(LoginRequiredMixin, View):
    """Generate a fully-simulated test tournament from random players."""

    template_name = "tournaments/fake_tournament_form.html"

    def get(self, request):
        form = FakeTournamentForm(initial={"name": default_fake_tournament_name()})
        return render(request, self.template_name, {"form": form})

    def post(self, request):
        form = FakeTournamentForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})
        num_players = form.cleaned_data["num_players"]
        num_rounds = form.cleaned_data["num_rounds"]
        division = create_fake_tournament(
            request.user, num_players, num_rounds, name=form.cleaned_data["name"]
        )
        if not num_rounds:
            messages.success(
                request,
                f"Created test tournament “{division.tournament.name}” with "
                f"{num_players} players and no regular rounds. Set up its "
                "playoff below.",
            )
            return redirect("division_playoff_setup", **division.slug_kwargs())
        messages.success(
            request,
            f"Created test tournament “{division.tournament.name}” "
            f"with {num_players} players over {num_rounds} rounds.",
        )
        return redirect("division_pair_rounds", **division.slug_kwargs())


def _default_whatif_name(source_name, filename=None):
    from pathlib import Path

    stem = Path(filename).stem if filename else None
    label = source_name or stem or "import"
    stamp = timezone.now().strftime("%Y-%m-%d %H:%M")
    return f"What-if: {label} {stamp}"


class WhatIfImportView(LoginRequiredMixin, View):
    """Import a historical division (JSON bundle or coco-ratings CSV) into a
    sandbox tournament the user owns, for what-if exploration. GET renders the
    form; POST parses, builds the sandbox via commands, and shows a summary."""

    template_name = "tournaments/whatif_import.html"

    def get(self, request):
        return render(request, self.template_name, {"form": WhatIfImportForm()})

    def post(self, request):
        from .whatif_import import ImportParseError, parse_import

        form = WhatIfImportForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        upload = form.cleaned_data.get("upload")
        filename = upload.name if upload is not None else None
        if upload is not None:
            try:
                text = upload.read().decode("utf-8")
            except UnicodeDecodeError:
                form.add_error("upload", "The file isn't valid UTF-8 text.")
                return render(request, self.template_name, {"form": form})
        else:
            text = form.cleaned_data["pasted"]

        try:
            source_name, divisions = parse_import(text)
        except ImportParseError as e:
            form.add_error(None, str(e))
            return render(request, self.template_name, {"form": form})

        name = form.cleaned_data.get("name") or _default_whatif_name(
            source_name, filename
        )
        # All-or-nothing: a failure importing any division rolls back the whole
        # sandbox (each command is atomic; the outer atomic ties them together).
        with transaction.atomic():
            tournament = create_tournament(
                None,
                request.user,
                {
                    "name": name,
                    "location": "What-if sandbox",
                    "start_date": timezone.now().date().isoformat(),
                    "is_fake": True,
                    "default_division": {"name": divisions[0]["name"]},
                },
            )
            summaries = [
                import_division(tournament, request.user, d) for d in divisions
            ]

        first_division = tournament.divisions.get(name=divisions[0]["name"])
        return render(
            request,
            "tournaments/whatif_import_summary.html",
            {
                "tournament": tournament,
                "division": first_division,
                "summaries": summaries,
            },
        )


def _resolve_tournament(slug):
    """``(tournament, is_canonical)``: resolve a tournament by its current slug,
    then by a :class:`TournamentSlugAlias`. ``(None, False)`` if nothing matches."""
    tournament = Tournament.objects.filter(slug=slug).first()
    if tournament is not None:
        return tournament, True
    alias = (
        TournamentSlugAlias.objects.select_related("tournament")
        .filter(slug=slug)
        .first()
    )
    if alias is not None:
        return alias.tournament, False
    return None, False


def _resolve_division(tournament_slug, division_slug, manager=None):
    """``(division, is_canonical)`` from the two URL slugs, following tournament and
    division slug aliases. ``is_canonical`` is False when either slug was an alias
    (caller should 301 to the canonical URL). Raises ``Http404`` if unresolved."""
    manager = (manager or Division.objects).select_related("tournament")
    # Fast path: both slugs canonical — one query, with the tournament prefetched
    # for the can_edit/redirect lookups every division view makes.
    division = manager.filter(
        tournament__slug=tournament_slug, slug=division_slug
    ).first()
    if division is not None:
        return division, True
    # Otherwise one or both slugs is an alias; resolve each namespace in turn.
    tournament, _ = _resolve_tournament(tournament_slug)
    if tournament is None:
        raise Http404
    division = manager.filter(tournament=tournament, slug=division_slug).first()
    if division is None:
        alias = DivisionSlugAlias.objects.filter(
            tournament=tournament, slug=division_slug
        ).first()
        if alias is not None:
            division = manager.filter(pk=alias.division_id).first()
    if division is None:
        raise Http404
    return division, False


def _redirect_to_canonical(request, kwargs, obj):
    """301 to the current view with ``obj``'s canonical slug(s), preserving the
    other kwargs and the query string. Used when an old (aliased) slug is requested."""
    new_kwargs = {**kwargs, **obj.slug_kwargs()}
    url = reverse(request.resolver_match.url_name, kwargs=new_kwargs)
    query = request.META.get("QUERY_STRING")
    if query:
        url = f"{url}?{query}"
    return redirect(url, permanent=True)


class TournamentURLMixin:
    """Resolve a tournament from the ``tournament_slug`` URL kwarg (following slug
    aliases, 301-ing an old slug to the canonical one) and expose it as the view's
    object."""

    def dispatch(self, request, *args, **kwargs):
        self.tournament, canonical = _resolve_tournament(kwargs["tournament_slug"])
        if self.tournament is None:
            raise Http404
        if not canonical:
            return _redirect_to_canonical(request, kwargs, self.tournament)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        return self.tournament


class CanEditTournamentMixin(UserPassesTestMixin):
    """Mixin that checks if user can edit the tournament."""

    def test_func(self):
        return self.get_object().can_edit(self.request.user)


class DivisionURLMixin:
    """Resolve a division from the ``tournament_slug``/``division_slug`` URL kwargs
    (following slug aliases, 301-ing old slugs to canonical) and expose it via
    ``get_division`` / ``get_object``. Set ``division_manager`` to
    ``Division.all_objects`` on views that act on soft-deleted divisions."""

    division_manager = None

    def dispatch(self, request, *args, **kwargs):
        self.division, canonical = _resolve_division(
            kwargs["tournament_slug"], kwargs["division_slug"], self.division_manager
        )
        if not canonical:
            return _redirect_to_canonical(request, kwargs, self.division)
        return super().dispatch(request, *args, **kwargs)

    def get_division(self):
        return self.division

    def get_object(self, queryset=None):
        return self.division


class CanEditDivisionMixin(DivisionURLMixin, UserPassesTestMixin):
    """Mixin that checks if user can edit the division's tournament."""

    def test_func(self):
        return self.division.tournament.can_edit(self.request.user)


class IsAdminMixin(UserPassesTestMixin):
    """Allow only Django superusers or users with the Admin role.

    With the default ``raise_exception = False``, Django redirects anonymous
    users to the login page but returns 403 for an authenticated non-admin.
    """

    def test_func(self):
        user = self.request.user
        return user.is_authenticated and user.has_role_at_least(User.Role.ADMIN)


def _ensure_visible_division(division, user):
    """Raise Http404 if this is a test division the user is not allowed to see."""
    if division.is_test and not division.tournament.can_edit(user):
        raise Http404


def edit_key(division, scope):
    """Opaque editgrid key identifying one division's editable grid.

    The editgrid app (version tokens, presence) is domain-agnostic and keys
    everything on this string; Baxter composes it from the division and scope.
    """
    return f"division:{division.pk}:{scope}"


class VisibleDivisionMixin(DivisionURLMixin):
    """Resolve the division (via :class:`DivisionURLMixin`) and 404 for test
    divisions the user is not allowed to see."""

    def get_object(self, queryset=None):
        _ensure_visible_division(self.division, self.request.user)
        return self.division


class PubliclyVisibleDivisionMixin(DivisionURLMixin):
    """Resolve the division **as a signed-out visitor would see it**.

    For a page that is embedded in someone else's site: an embedded view must
    contain strictly what an anonymous request would get, and nothing more.

    The distinction matters because an iframe is loaded by the *visitor's*
    browser, carrying the visitor's cookies. A director browsing the CoCo site
    while signed into Baxter would otherwise be served a different page from
    everyone else — a test division, say, which ``VisibleDivisionMixin`` shows
    to editors. Nobody chose to visit an embed; it must not vary by who is
    looking.

    Views using this must also refuse to render editor-only fields regardless of
    ``request.user`` — see ``DivisionEntrantsEmbedView``.
    """

    def get_object(self, queryset=None):
        _ensure_visible_division(self.division, AnonymousUser())
        return self.division


class DivisionNavMixin:
    """Adds active_tab and can_edit to context for the division navbar."""

    active_tab = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        division = self.object
        user = self.request.user
        if "can_edit" not in context:
            context["can_edit"] = division.tournament.can_edit(user)
        context["active_tab"] = self.active_tab
        return context


class TournamentDetailView(TournamentURLMixin, DetailView):
    model = Tournament
    template_name = "tournaments/tournament_detail.html"
    context_object_name = "tournament"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_edit = self.object.can_edit(user)
        context["can_edit"] = can_edit
        context["can_delete"] = self.object.can_delete(user)
        if can_edit:
            context.update(self.object.division_buckets())
            context.update(_rating_submission_context(self.object))
        else:
            context["divisions"] = self.object.divisions.filter(is_test=False)
        return context


def _rating_submission_context(tournament):
    """The "Submit for rating" panel: what was sent, what cocodb said, and
    whether it may be sent (again) now."""
    from .rating_submission import changed_since_submitted, eligibility

    latest = tournament.rating_submissions.first()
    ok, reasons, warnings = eligibility(tournament)
    changed = changed_since_submitted(latest) if latest else []
    return {
        "rating_submission": latest,
        "rating_submission_changed": changed,
        "can_submit_for_rating": ok
        # Refused or returned: whatever the director fixed (a player's number,
        # say) need not show in the results digest, so it may go again as is.
        and (
            latest is None
            or changed
            or latest.status in (latest.REJECTED, latest.REFUSED)
        ),
        "submit_refusals": reasons,
        "submit_warnings": warnings,
    }


@method_decorator(csrf_exempt, name="dispatch")
class SyncTriggerView(View):
    """``POST /api/sync/``: the ratings database asks Baxter to sync now.

    cocodb calls this after a deploy that changed its official-ratings feed
    (a newly rated tournament, a re-rating), so Baxter shows the official
    numbers within seconds rather than at its next hourly run. It runs the
    same ``run_sync`` as the cron and the admin button, recorded as
    "requested by the ratings database", and answers with its summary.

    Machine-facing and token-authenticated (``SYNC_TRIGGER_TOKEN``), so
    csrf_exempt; an unset token disables it. A forged request could only make
    Baxter pull public data early, but it still needs the token. Not an event:
    a sync is not tournament state.
    """

    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        expected = settings.SYNC_TRIGGER_TOKEN
        header = request.headers.get("Authorization", "")
        presented = header[len("Bearer ") :] if header.startswith("Bearer ") else ""
        if not (expected and presented and secrets.compare_digest(presented, expected)):
            return JsonResponse(
                {"error": "A valid token is required."},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        record = run_sync(RosterSync.TRIGGERED)
        return JsonResponse(
            {"ok": record.ok and not record.feed_error, "summary": record.summary()}
        )


class TournamentSubmitRatingView(
    TournamentURLMixin, LoginRequiredMixin, CanEditTournamentMixin, View
):
    """Submit the finished tournament to the CoCo ratings database.

    The director's whole part (plans/PLAN_RATINGS_INTERCHANGE.md §2): build the
    document, send it, show what cocodb's dry run said. Not a command and not
    an event (replaying a log must never submit anything); recorded in the
    admin log instead, like the other outward actions.
    """

    def post(self, request, *args, **kwargs):
        from .rating_submission import submit

        tournament = self.tournament
        context = _rating_submission_context(tournament)
        if not context["can_submit_for_rating"]:
            for reason in context["submit_refusals"] or [
                "It has already been submitted, and nothing has changed since."
            ]:
                messages.error(request, reason)
            return redirect(tournament.get_absolute_url())

        with logged(AdminAction.RATING_SUBMISSION, request.user) as entry:
            submission = submit(tournament, request.user, request.POST.get("note", ""))
            entry.summary = f"{tournament.name}: {submission.get_status_display()}"
            if submission.error:
                entry.fail(submission.error)

        if submission.status == submission.REFUSED:
            messages.error(
                request,
                f"Not submitted: the CoCo ratings database refused it. "
                f"{submission.error} Fix that and submit again.",
            )
        elif submission.error:
            messages.warning(
                request,
                f"Saved, but not sent yet: {submission.error} Baxter will keep "
                f"trying every hour.",
            )
        elif submission.problems:
            messages.error(
                request,
                "Submitted, but the ratings database found problems with the "
                "games. Fix them and submit again.",
            )
        else:
            messages.success(
                request,
                "Submitted for rating. Let the CoCo ratings staff know it is "
                "waiting for sign-off.",
            )
        return redirect(tournament.get_absolute_url())


class TournamentUpdateView(
    TournamentURLMixin, LoginRequiredMixin, CanEditTournamentMixin, UpdateView
):
    model = Tournament
    form_class = TournamentForm
    template_name = "tournaments/tournament_form.html"
    context_object_name = "tournament"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.object.division_buckets())
        return context

    def form_valid(self, form):
        update_tournament(self.object, self.request.user, _tournament_payload(form))
        return redirect(self.get_success_url())

    def get_success_url(self):
        return self.object.get_absolute_url()


class CanReadTournamentLogMixin(UserPassesTestMixin):
    """Who may read a tournament's event log.

    The people running the event, plus the roles that oversee every event: a
    Supervisor asked what happened at somebody else's tournament has to be able
    to look, and the log is the answer. A plain Director sees the log of a
    tournament they run — which is the one they were asking about — and not a
    stranger's, since Director is the default role every account holds.
    """

    def test_func(self):
        user = self.request.user
        if not user.is_authenticated:
            return False
        return self.get_object().can_edit(user) or user.has_role_at_least(
            User.Role.SUPERVISOR
        )


class TournamentActivityView(
    TournamentURLMixin, LoginRequiredMixin, CanReadTournamentLogMixin, DetailView
):
    """The tournament's event log, newest first, with what each event changed."""

    model = Tournament
    template_name = "tournaments/tournament_activity.html"
    context_object_name = "tournament"
    per_page = 100

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator

        from tournaments.events import describe_events

        context = super().get_context_data(**kwargs)
        events = self.object.events.order_by("-seq").select_related("actor", "division")
        # The filters come from the log itself rather than from the catalog: a
        # list of every event type Baxter can record would offer dozens that
        # this tournament has never produced.
        #
        # Distinct in the database, not in Python: collecting these from the
        # event objects pulled the tournament's *whole* log into memory on every
        # page view, which is the one thing paging is here to avoid.
        # ``order_by()`` clears the ``-seq`` ordering first — Postgres rejects a
        # SELECT DISTINCT ordered by a column it does not select, and SQLite
        # does not, so leaving it on is a bug that would only appear in
        # production.
        context["event_types"] = sorted(
            events.order_by().values_list("event_type", flat=True).distinct()
        )
        context["divisions"] = sorted(
            events.order_by()
            .exclude(division=None)
            .values_list("division__name", flat=True)
            .distinct()
        )
        selected_type = self.request.GET.get("type", "")
        selected_division = self.request.GET.get("division", "")
        if selected_type:
            events = events.filter(event_type=selected_type)
        if selected_division:
            events = events.filter(division__name=selected_division)
        page = Paginator(events, self.per_page).get_page(self.request.GET.get("page"))
        context["page_obj"] = page
        # One pass over the page rather than a description and a detail per
        # row: every person the page names is resolved in a single query.
        context["events"] = [
            (event, description, detail)
            for event, (description, detail) in zip(
                page.object_list, describe_events(page.object_list)
            )
        ]
        context["selected_type"] = selected_type
        context["selected_division"] = selected_division
        # Carried on the pager links so paging does not drop the filters.
        context["filter_query"] = urlencode(
            {
                k: v
                for k, v in (("type", selected_type), ("division", selected_division))
                if v
            }
        )
        return context


class TournamentEventLogExportView(
    TournamentURLMixin, LoginRequiredMixin, CanReadTournamentLogMixin, View
):
    """Download the tournament's event log as JSONL (same readers as the page)."""

    def get_object(self, queryset=None):
        return self.tournament

    def get(self, request, *args, **kwargs):
        from tournaments.events import export_jsonl

        content = export_jsonl(self.tournament)
        response = HttpResponse(content, content_type="application/x-ndjson")
        response["Content-Disposition"] = (
            f'attachment; filename="{self.tournament.slug}-eventlog.jsonl"'
        )
        return response


class CanDeleteTournamentMixin(UserPassesTestMixin):
    """Mixin that checks whether the user may delete the tournament."""

    def test_func(self):
        tournament = self.get_object()
        return tournament.can_delete(self.request.user)


class TournamentDeleteView(
    TournamentURLMixin, LoginRequiredMixin, CanDeleteTournamentMixin, DeleteView
):
    model = Tournament
    template_name = "tournaments/tournament_confirm_delete.html"
    context_object_name = "tournament"
    success_url = reverse_lazy("tournament_list")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tournament = self.object
        # What the director is about to lose, so the confirmation says it.
        context["division_count"] = Division.all_objects.filter(
            tournament=tournament
        ).count()
        context["entrant_count"] = Entrant.objects.filter(
            division__tournament=tournament
        ).count()
        context["result_count"] = ResultSlip.objects.filter(
            division__tournament=tournament
        ).count()
        guests = Player.objects.filter(
            is_provisional=True,
            is_bye=False,
            entries__division__tournament=tournament,
        ).distinct()
        context["orphan_guests"] = sorted(
            g.name
            for g in guests
            if not g.entries.exclude(division__tournament=tournament).exists()
        )
        return context

    def post(self, request, *args, **kwargs):
        from tournaments.events import export_jsonl

        tournament = self.get_object()
        # Logged here rather than in the command: the command's own log is
        # about to be deleted with it, so the admin log is the only record
        # left, and it keeps the event log for a replay.
        with logged(AdminAction.TOURNAMENT_DELETE, request.user) as entry:
            entry.attachment = export_jsonl(tournament)
            entry.attachment_name = f"{tournament.slug}-eventlog.jsonl"
            entry.summary = f"Deleted {tournament.name} ({tournament.start_date})"
            removed = delete_tournament(tournament, request.user, {})
            if removed:
                entry.summary += f", and guest(s) {', '.join(removed)}"
        messages.success(request, f"Deleted {tournament.name}.")
        return redirect(self.success_url)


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
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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


class DivisionRefreshRatingsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Re-pin the ticked entrants' seeds from the player table.

    The entrant snapshot freezes when the division starts, so a roster pull
    cannot move a running tournament (PLAN_ENTRANTS decision 3); before that it
    follows the player table by itself (``entrant_sync.refresh_upcoming``). This
    is the director choosing to move it anyway, for the entrants they picked — so it is a logged command, unlike
    the global rating refreshes, because it mutates state the digest covers.

    The seeds are re-read here rather than taken from the form: this means
    "update from the player table", and a form carrying rating values would be a
    way to set arbitrary ones without them being marked manual. The cost is a
    race — the cron could pull between render and submit — which is benign,
    since the newer value is the one the director was asking for.
    """

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        back = redirect("division_entrants", division.tournament.slug, division.slug)
        picked = set(request.POST.getlist("entrants"))
        if not picked:
            messages.error(request, "No entrants selected.")
            return back

        drifted = [d for d in rating_drift(division) if d.key in picked]
        if not drifted:
            # Everything ticked has been refreshed or hand-edited since the page
            # was drawn. Nothing to do, and nothing worth logging.
            messages.info(request, "Those entrants already match the player table.")
            return back

        moved = sum(1 for d in drifted if d.rating_changed)
        refresh_entrant_ratings(
            division.tournament, request.user, payload_for(division, drifted)
        )
        # Numbers are a seeding off the pinned rating, so re-pinning moves them
        # — while the division is still in draft. Once it is under way the
        # command records nothing, which is the whole point: this page already
        # warns that a round has left draft, and it should not renumber the
        # field it warned about.
        reseed_entrants(division.tournament, request.user, {"division": division.name})
        messages.success(
            request,
            f"Refreshed {len(drifted)} entrant(s) from the player table; "
            f"{moved} rating(s) changed.",
        )
        return back


class DivisionReseedEntrantsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Renumber the field by pinned rating, on the director's say-so.

    Every path that changes the order already reseeds, so this is a recovery
    lever rather than a workflow step: if some path ever leaves the numbers out
    of rating order, the director can put them right on the spot. Only before
    the division is under way — after that the numbering is what the division
    started as, and ``reseed_entrants`` would record nothing anyway.
    """

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        back = redirect("division_entrants", **division.slug_kwargs())
        if division.under_way():
            messages.error(
                request,
                "Seeding is fixed once a round has been published. Reset the "
                "published rounds first to reseed.",
            )
            return back
        changed = reseed_entrants(
            division.tournament, request.user, {"division": division.name}
        )
        if changed:
            messages.success(
                request,
                f"Reseeded by rating; {len(changed)} entrant number(s) changed.",
            )
        else:
            messages.info(request, "Entrants are already numbered in rating order.")
        return back


class _EntrantAbsenceView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Shared plumbing for the two withdrawal controls on the entrants page."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        back = redirect("division_entrants", division.tournament.slug, division.slug)
        key = request.POST.get("player", "")
        entrant = (
            division.entrants.filter(player__player_number=key)
            .select_related("player")
            .first()
        )
        if entrant is None:
            messages.error(request, "No such entrant in this division.")
            return back
        try:
            self.apply(division, request, entrant)
        except ForfeitError as exc:
            messages.error(request, str(exc))
        return back


class DivisionWithdrawEntrantView(_EntrantAbsenceView):
    """Withdraw an entrant: no more pairings, and — if the division records
    absences — a forfeit for every round from here on."""

    def apply(self, division, request, entrant):
        withdraw_entrant(
            division.tournament,
            request.user,
            {"division": division.name, "player": entrant.key},
        )
        if withdrawal_policy(division) == DivisionSettings.FORFEIT:
            messages.success(
                request,
                f"{entrant.name} withdrew; the rounds they miss from here on "
                "will be recorded as forfeits.",
            )
        else:
            messages.success(
                request,
                f"{entrant.name} withdrew. This division leaves the rounds they "
                "miss blank — change that under Settings if you want forfeits.",
            )


class DivisionRejoinEntrantView(_EntrantAbsenceView):
    """Put a withdrawn entrant back in the field. The rounds they missed keep
    whatever was recorded while they were out."""

    def apply(self, division, request, entrant):
        rejoin_entrant(
            division.tournament,
            request.user,
            {"division": division.name, "player": entrant.key},
        )
        messages.success(
            request,
            f"{entrant.name} rejoined. The rounds they missed are unchanged.",
        )


class FixPlayoffStartView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """The director fixes who starts an unpublished playoff game, or hands it
    back to the starts rule (``clear``)."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
    needing = PairingsPresenter(division).rounds_needing_generation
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


def _read_int(data, key):
    """Parse an integer datastar/POST signal.

    Returns ``(value, None)`` on success or ``(None, JsonResponse(status=400))``
    when the key is missing or non-numeric, so a malformed signal yields a clean
    400 instead of an unhandled 500.
    """
    try:
        return int(data[key]), None
    except KeyError, TypeError, ValueError:
        return None, JsonResponse({"error": f"missing or invalid '{key}'"}, status=400)


class PublishRoundView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Publish a single draft round and live-swap the pairings body."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
        data = (read_signals(request) or {}) if is_datastar(request) else request.POST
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
    }
    msg = presenter.waiting_message
    if msg:
        context["waiting_message"] = msg
    return context


def _autogenerate_pairable_rounds(division):
    """Generate pairings for any pairable round that has none yet, returning an
    error message if generation fails (else None).

    Makes 'pairable' imply 'has draft pairings', so the pairings tab only needs
    a Publish action rather than a manual Generate step. Regeneration only
    touches draft rounds and is idempotent for the deterministic strategies, so
    running it lazily on render is safe; it is a no-op once every pairable round
    has pairings. A ``PairingError`` (e.g. a stored set of fixed pairings that
    became unsatisfiable after the field changed) is caught here — regeneration
    is atomic so the schedule is untouched — and surfaced as a banner instead of
    a 500.
    """
    if PairingsPresenter(division).rounds_needing_generation:
        try:
            regenerate_pairings(division)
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
        from .whatif import (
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
            from .pairing.base import PairingData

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


LIVE_REFRESH_SECONDS = 15
LIVE_RECENT_RESULTS = 25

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


class _LiveDisplayMixin(VisibleDivisionMixin):
    """A page for an unattended screen at the venue: no site chrome, no controls,
    and the content re-fetched every ``LIVE_REFRESH_SECONDS`` by datastar.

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
        ctx = _playoff_context(division, playoff)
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
                    "height": LIVE_COLUMN_HEADING_EMS
                    + sum(live_card_ems(c["max_games"]) for c in cards),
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
                    "height": LIVE_COLUMN_HEADING_EMS
                    + len(places) * LIVE_PLACE_ROW_EMS,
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
        settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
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


class DivisionEditGridView(LoginRequiredMixin, CanEditDivisionMixin, BaseEditGridView):
    """Baxter base for editable grids: division-scoped and permission-gated.

    Concrete grids subclass this and set ``grid`` (an EditGrid) and
    ``active_tab`` as class attributes."""

    active_tab = ""

    def get_parent(self):
        return self.get_division()

    def grid_key(self, division):
        return edit_key(division, self.grid.scope)

    def presence_url(self, division):
        return reverse(
            "edit_presence",
            kwargs={**division.slug_kwargs(), "scope": self.grid.scope},
        )

    def get_context_data(self, division):
        context = super().get_context_data(division)
        context.update(
            {"division": division, "active_tab": self.active_tab, "can_edit": True}
        )
        return context

    def save_context(self):
        # Run the grid write inside an event-log command context.
        from tournaments.events import command_context

        return command_context()

    def on_saved(self, division, rows, before):
        # Record a grid-save event (in the same transaction) with a pk-free,
        # replay-safe payload: what the save changed where the grid's rows can
        # be told apart, the whole collection where they cannot. Grids without
        # an event_type opt out, and so does a save that changed nothing — an
        # audit trail of no-ops is one nobody reads (the same call
        # ``reseed_entrants`` makes).
        from tournaments.events import division_digest, record_event

        if not self.grid.event_type:
            return
        payload = self.grid.save_payload(division, rows, before)
        if payload is None:
            return
        actor = self.request.user if self.request.user.is_authenticated else None
        record_event(
            division.tournament,
            self.grid.event_type,
            {"division": division.name, **payload},
            actor=actor,
            division=division,
            digest=division_digest(division),
        )


class DivisionEntrantsEditView(DivisionEditGridView):
    grid = EntrantsGrid()
    active_tab = "edit_entrants"

    def get_context_data(self, division):
        context = super().get_context_data(division)
        # Rounds a removal would unpublish: printed, nothing played yet.
        context["printed_rounds"] = self.grid.printed_rounds(division)
        return context

    def post(self, request, *args, **kwargs):
        self._printed_before = self.grid.printed_rounds(self.get_parent())
        return super().post(request, *args, **kwargs)

    def save_notices(self, division, before):
        printed_after = set(self.grid.printed_rounds(division))
        unpublished = [r for r in self._printed_before if r not in printed_after]
        if not unpublished:
            return []
        rounds = ", ".join(str(r) for r in unpublished)
        return [
            {
                "text": (
                    f"Removing an entrant unpublished round(s) {rounds}. "
                    "They have been re-paired as drafts — check them on Pair "
                    "Rounds and publish again."
                )
            }
        ]

    def on_saved(self, division, rows, before):
        # The grid's "#" is an auto-increment for new rows, so a bulk add leaves
        # the field in entry order rather than rating order. Renumber it —
        # after the save event, so the log holds what was entered and then what
        # it was renumbered to, in that order, which is also the order a replay
        # applies them in. Recording it separately is what leaves every grid
        # save written before numbers were derived replaying exactly as it did.
        super().on_saved(division, rows, before)
        actor = self.request.user if self.request.user.is_authenticated else None
        reseed_entrants(division.tournament, actor, {"division": division.name})


class DivisionRegisterView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Register entrants one at a time — the primary *add* flow.

    The edit grid stays the bulk surface (dropped, ratings, quick flag edits);
    this page is where a director adds someone, creates a guest, or
    confirms/fixes one entrant without touching a spreadsheet.

    Neither surface asks for an entrant *number*. That number is a seeding —
    the entrant's number for this tournament, not a seat or a board — so it is
    derived from the pinned rating (``commands.reseed_entrants``) and frozen
    once a round has left draft.

    Three actions, all POSTing here:

    - ``add`` — an existing player, chosen by number.
    - ``guest`` — a name and a rating, which mints a provisional player and
      enters them in one step (decision 4).
    - ``update`` — the same registration fields over an entrant that exists.

    Player lookup goes through ``player_source`` so the same page works against
    the central roster later without any change here (decision 11).
    """

    template_name = "tournaments/division_register.html"
    # Matches the player search's own limit: this is an autocomplete beside it,
    # not a browse of nine thousand names.
    WESPA_LIMIT = 20

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        overrides = {}
        if request.GET.get("entrant"):
            entrant = (
                division.entrants.filter(pk=request.GET["entrant"])
                .select_related("player")
                .first()
            )
            if entrant is None:
                messages.error(request, "That entrant is not in this division.")
                return self._redirect(division)
            overrides["editing"] = entrant
            overrides["registration_form"] = RegistrationForm(
                initial={
                    "rating": entrant.rating,
                    "tentative": entrant.tentative,
                    "playing_up": entrant.playing_up,
                    "payment_note": entrant.payment_note,
                }
            )
        elif "q" in request.GET:
            query, results = self._search(request, division)
            overrides["search_query"] = query
            overrides["search_results"] = results
            overrides["wespa_results"] = self._wespa_search(query)
            # The name they searched for is almost always the name they want,
            # and re-typing it to add a guest is the sort of thing that gets a
            # visitor entered as "Nadia" because the desk was busy.
            overrides["guest_form"] = GuestForm(initial={"name": query.strip()})
        return self._render(request, division, **overrides)

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        action = request.POST.get("action")
        # All three ways in post the same *add* form, because they are the same
        # act, carrying the same registration fields; what differs
        # is only which button was pressed, and each carries its own name. A
        # second hidden ``action`` per button would just fight with the first.
        if action == "add":
            if request.POST.get("wespa"):
                return self._wespa_guest(request, division)
            if request.POST.get("guest"):
                return self._guest(request, division)
        handler = {
            "add": self._add,
            "guest": self._guest,
            "update": self._update,
        }.get(action)
        if handler is None:
            messages.error(request, "Unknown action.")
            return redirect("division_register", **division.slug_kwargs())
        return handler(request, division)

    # -- context -----------------------------------------------------------

    def _context(self, division, **overrides):
        entrants = list(division.entrants.select_related("player").order_by("number"))
        label_entrants(division_labels(division), entrants)
        context = {
            "division": division,
            "tournament": division.tournament,
            "entrants": entrants,
            "can_edit": True,
            "active_tab": "entrants",
            "registration_form": RegistrationForm(),
            # The same fieldset appears twice on this page, so the guest copy is
            # prefixed. Without it both render identical element ids and the
            # guest form's labels silently point at the add form's inputs.
            "guest_form": GuestForm(),
            # Set only when a guest's name is already taken; see _guest.
            "duplicate_name": "",
            "duplicate_candidates": [],
            "search_query": "",
            "search_results": [],
            "wespa_results": [],
            "editing": None,
        }
        context.update(overrides)
        return context

    def _search(self, request, division):
        query = request.GET.get("q", "")
        found = get_player_source().search(query)
        entered = set(division.entrants.values_list("player__player_number", flat=True))
        return query, [r for r in found if r.player_number not in entered]

    def _wespa_search(self, query):
        """WESPA players Baxter has never seen, for the same query.

        The second half of the search, and the reason the WESPA list is mirrored
        at all: an overseas visitor has no CoCo number, so the player table can
        never find them, and until now their rating was typed in from a website
        at the registration desk (plans/PLAN_WESPA.md).

        Rows already linked to a Baxter player are left out — those people are in
        the results above, under the number they will actually be entered on,
        and offering both would be offering a way to mint a duplicate.
        """
        query = (query or "").strip()
        if not query:
            return []
        known = Player.objects.filter(wespa_id__isnull=False).values_list(
            "wespa_id", flat=True
        )
        return list(
            WespaPlayer.objects.filter(name__icontains=query)
            .exclude(wespa_id__in=known)
            .order_by("name")[: self.WESPA_LIMIT]
        )

    # -- actions -----------------------------------------------------------

    def _redirect(self, division):
        return redirect("division_register", **division.slug_kwargs())

    def _reseed(self, request, division):
        """Renumber by rating after anything that could change the order.

        An entrant's number is a seeding, so entering somebody — or correcting a
        rating — moves it. The command is a no-op once a round has left draft,
        and records nothing when no number actually moves, so these calls can be
        unconditional.
        """
        reseed_entrants(division.tournament, request.user, {"division": division.name})

    def _render(self, request, division, **overrides):
        """The page again, with whatever the handler wants shown on it."""
        return render(request, self.template_name, self._context(division, **overrides))

    def _mint_guest(self, request, division, name, *, wespa=None):
        """Create a provisional player for somebody Baxter has never seen.

        Both guest paths end here. They differ only in where the name and the
        rating came from — a WESPA row the director picked, or a name they
        typed — not in what minting a guest means: a ``T-`` number, no CoCo
        rating (that is what makes them a guest), and the link back to the WESPA
        list when there is one.
        """
        payload = {
            "player_number": get_player_source().mint_number(name),
            "name": name,
            "rating": 0,
            "wespa_rating": wespa.rating if wespa is not None else None,
        }
        if wespa is not None:
            payload["wespa_id"] = wespa.wespa_id
        return create_player(division.tournament, request.user, payload)

    def _enter(self, request, division, player_number, form, label, **overrides):
        """Enter a player who exists by now, renumber the field, and say so.

        The tail all three ways in share. They differ in how they arrive at a
        player — pick one, take a WESPA row, mint a stranger — and not at all in
        what entering one means, which is why the seeding call lives here and
        cannot be forgotten by one of them.
        """
        try:
            add_entrant(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "player": player_number,
                    **form.registration(),
                },
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return self._render(request, division, registration_form=form, **overrides)
        self._reseed(request, division)
        messages.success(request, f"Entered {label}.")
        return self._redirect(division)

    def _add(self, request, division):
        """Enter somebody Baxter already has."""
        form = RegistrationForm(request.POST)
        record = get_player_source().fetch(request.POST.get("player", ""))
        if record is None:
            messages.error(request, "Pick a player first.")
            return self._render(request, division)
        if not form.is_valid():
            return self._render(request, division, registration_form=form)
        return self._enter(request, division, record.player_number, form, record.name)

    def _wespa_guest(self, request, division):
        """Enter someone who exists only in the WESPA list.

        The flow the WESPA integration was built for. It is ``_guest`` with the
        typing removed: the name and the rating come from the row the director
        picked, and ``wespa_id`` records *which* row, so no later pull has to
        guess at the name again.
        """
        row = WespaPlayer.objects.filter(
            wespa_id=request.POST.get("wespa") or 0
        ).first()
        if row is None:
            messages.error(request, "That WESPA player is no longer listed.")
            return self._redirect(division)
        form = RegistrationForm(request.POST)
        if not form.is_valid():
            return self._render(request, division, registration_form=form)

        # Somebody may have been minted from this row since the page was drawn —
        # by another director, or by this one in another division. Entering them
        # is right; minting a second player for the same human is not.
        player = Player.objects.filter(wespa_id=row.wespa_id).first()
        if player is None:
            player = self._mint_guest(request, division, row.name, wespa=row)
        return self._enter(
            request,
            division,
            player.player_number,
            form,
            f"{row.name} from the WESPA list",
        )

    def _guest(self, request, division):
        """Enter somebody neither list has heard of.

        The third outcome of one search: no player here, no WESPA row, so the
        only thing anybody knows about them is the name that was typed and
        whatever the director judges them to be worth. That judgement rides on
        the ordinary rating box and pins as ``manual``, so no later sync moves
        it; left blank, they enter unrated, which is the truth about a genuine
        newcomer and something the cascade already handles.

        The player carries no WESPA rating. If they turn out to have one, the
        honest way to attach it is to link them to the WESPA list at
        ``/players/wespa/``, not to type a number nobody can source.
        """
        form = RegistrationForm(request.POST)
        guest = GuestForm(request.POST)
        if not (form.is_valid() and guest.is_valid()):
            return self._render(
                request, division, registration_form=form, guest_form=guest
            )
        name = guest.cleaned_data["name"]

        # Sharing a name is legal — the number is the identity — but it is far
        # more often a typo than two real people, so an unconfirmed guest whose
        # name is already taken is shown who is already here and asked. The
        # search above is the first guard against this and catches most of it;
        # this catches the case where a director searched one thing and typed
        # another, which is exactly when it happens.
        existing = Player.same_named(name)
        if request.POST.get("guest") != "confirm" and existing.exists():
            return self._render(
                request,
                division,
                registration_form=form,
                guest_form=guest,
                duplicate_name=name,
                duplicate_candidates=list(existing),
            )

        player = self._mint_guest(request, division, name)
        return self._enter(
            request, division, player.player_number, form, name, guest_form=guest
        )

    def _update(self, request, division):
        entrant = (
            division.entrants.filter(pk=request.POST.get("entrant"))
            .select_related("player")
            .first()
        )
        if entrant is None:
            messages.error(request, "That entrant is no longer in this division.")
            return self._redirect(division)
        form = RegistrationForm(request.POST)
        if not form.is_valid():
            return self._render(
                request, division, registration_form=form, editing=entrant
            )
        registration = form.registration()
        # A rating equal to the one already pinned is not a hand-edit; sending
        # it would convert a `coco` snapshot into a `manual` one just because
        # the form pre-filled it. Same question the grid asks in _pin_ratings.
        if not Entrant.is_rating_override(entrant.rating, registration.get("rating")):
            registration.pop("rating", None)
        try:
            update_entrant(
                division.tournament,
                request.user,
                {
                    "division": division.name,
                    "player": entrant.key,
                    **registration,
                },
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return self._redirect(division)
        self._reseed(request, division)
        messages.success(request, f"Updated {entrant.player.name}.")
        return self._redirect(division)


class AdminIndexView(LoginRequiredMixin, IsAdminMixin, TemplateView):
    """The one page listing everything only an admin can do.

    Before this, the admin pages linked to each other and to nothing else: no
    navbar entry, nothing on the tournament list, so they were reachable only by
    typing a URL. That was survivable while every one of them was something an
    admin went looking for. It stopped being survivable when the roster pull
    started running on a timer, because a scheduled pull can now leave a guest
    waiting for a director's confirmation on a page nobody navigates to.

    So this page carries the roster's state, not just a link to it — the point is
    that an admin who visits sees whether anything needs them.

    ``test_admin_index`` asserts every ``IsAdminMixin`` view appears here, so a
    new admin page cannot quietly become unreachable the way these three were.
    """

    template_name = "tournaments/admin_index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["player_count"] = Player.objects.filter(is_bye=False).count()
        context["provisional_count"] = Player.objects.filter(
            is_bye=False, is_provisional=True
        ).count()
        context["last_sync"] = RosterSync.latest()
        context["pending_count"] = len(pending_resolutions())
        # The WESPA list's state, for the same reason as the roster's: its pull
        # is scheduled too, so a source that has gone away and an ambiguous name
        # both arrive with nobody watching.
        context["last_wespa_sync"] = WespaSync.latest()
        context["wespa_pending_count"] = len(wespa_sync.pending_links())
        context["wespa_mirror_count"] = WespaPlayer.objects.count()
        context["merge_count"] = len(merge_candidates())
        # A week of failures, so one that nobody watched happen is flagged here
        # even when it was not the latest attempt at that action.
        context["recent_failures"] = AdminAction.objects.filter(
            ok=False, created_at__gte=timezone.now() - timedelta(days=7)
        ).count()
        return context


class DatabaseExportView(LoginRequiredMixin, IsAdminMixin, View):
    """Download the whole database as a ``loaddata`` fixture (``db_export``).

    POST only, from a button on ``/manage/``: it reads every table, so it must
    not be something a link prefetch or a stray GET can set off. The file
    holds every player and every account (without password hashes), so the
    export is recorded in the admin log under who took it.
    """

    def post(self, request):
        from .db_export import export_database
        from .events import code_revision

        with logged(AdminAction.DATABASE_EXPORT, request.user) as entry:
            data, count = export_database()
            entry.summary = (
                f"Exported the database ({count} row{'' if count == 1 else 's'})"
            )
        stamp = timezone.now().strftime("%Y%m%d-%H%M")
        rev = code_revision()[:12] or "unknown"
        response = HttpResponse(data, content_type="application/gzip")
        response["Content-Disposition"] = (
            f'attachment; filename="baxter-db-{stamp}-{rev}.json.gz"'
        )
        return response


class AdminActionAttachmentView(LoginRequiredMixin, IsAdminMixin, View):
    """Download the file kept with an admin-log row — a deleted tournament's
    event log. Admin-only like the log itself: it is a whole tournament's
    history, including who did what."""

    def get(self, request, pk):
        action = get_object_or_404(AdminAction, pk=pk)
        if not action.attachment:
            raise Http404("Nothing kept with this action.")
        response = HttpResponse(action.attachment, content_type="application/x-ndjson")
        name = action.attachment_name or f"admin-action-{action.pk}.jsonl"
        response["Content-Disposition"] = f'attachment; filename="{name}"'
        return response


class AdminLogView(LoginRequiredMixin, IsAdminMixin, TemplateView):
    """The admin log: every site-wide admin action, newest first, and whether it
    worked (``admin_log``). Filterable by action and to failures only, by GET,
    so a filtered view is a link an admin can send to someone."""

    template_name = "tournaments/admin_log.html"
    per_page = 100

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator

        context = super().get_context_data(**kwargs)
        actions = AdminAction.objects.select_related("actor")
        kinds = dict(AdminAction.KINDS)
        selected_kind = self.request.GET.get("kind", "")
        failed_only = self.request.GET.get("failed") == "1"
        if selected_kind in kinds:
            actions = actions.filter(kind=selected_kind)
        else:
            selected_kind = ""
        if failed_only:
            actions = actions.filter(ok=False)
        context["page_obj"] = Paginator(actions, self.per_page).get_page(
            self.request.GET.get("page")
        )
        context["kinds"] = AdminAction.KINDS
        context["selected_kind"] = selected_kind
        context["failed_only"] = failed_only
        context["filter_query"] = urlencode(
            {
                k: v
                for k, v in (
                    ("kind", selected_kind),
                    ("failed", "1" if failed_only else ""),
                )
                if v
            }
        )
        return context


def can_set_password_for(actor, target):
    """May ``actor`` set a new password on ``target``'s account?

    Only on an account ranked strictly below their own. Setting a password is
    taking the account over, so an admin who could do it to another admin — or
    to a superuser, or to a Django staff account, whose powers the Admin role
    does not carry — could use this page to become something they are not. A
    superuser outranks everything, so may reset anyone. Nobody resets their own
    here; that is the ordinary change-password page, which asks for the old one.
    """
    if actor.pk == target.pk:
        return False
    if actor.is_superuser:
        return True
    if target.is_superuser or (target.is_staff and not actor.is_staff):
        return False
    return not target.has_role_at_least(actor.role)


class UserListView(LoginRequiredMixin, IsAdminMixin, TemplateView):
    """Every account, so an admin can help a director without Django's admin."""

    template_name = "tournaments/user_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        actor = self.request.user
        users = list(User.objects.order_by("username"))
        for user in users:
            user.can_set_password = can_set_password_for(actor, user)
        context["users"] = users
        return context


class UserSetPasswordView(LoginRequiredMixin, IsAdminMixin, View):
    """Set a new password on another account, e.g. for a director locked out.

    Not in any tournament's log — accounts are not tournament state — but in
    the admin log, since setting a password is taking an account over. The
    password itself is never recorded. Django rotates the session auth hash
    with the password, so the account is signed out everywhere.
    """

    template_name = "tournaments/user_set_password.html"

    def test_func(self):
        # Admin first, so a non-admin cannot tell which account ids exist.
        if not super().test_func():
            return False
        self.target = get_object_or_404(User, pk=self.kwargs["pk"])
        return can_set_password_for(self.request.user, self.target)

    def get(self, request, pk):
        return self._render(SetPasswordForm(self.target))

    def post(self, request, pk):
        form = SetPasswordForm(self.target, request.POST)
        if not form.is_valid():
            # A mistyped confirmation is not an action; nothing was changed.
            return self._render(form)
        with logged(AdminAction.PASSWORD_SET, request.user) as entry:
            form.save()
            entry.summary = f"Set a new password for {self.target.username}"
        messages.success(request, f"Set a new password for {self.target.username}.")
        return redirect("user_list")

    def _render(self, form):
        return render(
            self.request,
            self.template_name,
            {
                "form": form,
                "target": self.target,
            },
        )


class PlayerImportView(LoginRequiredMixin, IsAdminMixin, View):
    """Admin-only page to upsert the global player roster from a JSON upload.

    Pairs with the ``export_players`` management command: export on the source
    machine, upload the file here. Players are matched on player_number, so
    re-uploading is safe and only adds/updates rows.
    """

    template_name = "tournaments/player_import.html"

    def get(self, request):
        return render(
            request,
            self.template_name,
            {
                "player_count": Player.objects.count(),
            },
        )

    def post(self, request):
        uploaded = request.FILES.get("players_file")
        if not uploaded:
            messages.error(request, "No file uploaded.")
            return redirect("player_import")

        with logged(AdminAction.PLAYER_IMPORT, request.user) as entry:
            entry.summary = uploaded.name
            result, errors = import_players(uploaded.read(), actor=request.user)
            if errors:
                more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
                entry.fail(f"Nothing imported: {errors[0]}{more}")
                for error in errors[:25]:
                    messages.error(request, error)
                if len(errors) > 25:
                    messages.error(request, f"... and {len(errors) - 25} more.")
            else:
                entry.summary = (
                    f"Imported {result['total']} player(s) from {uploaded.name}: "
                    f"{result['added']} added, {result['updated']} updated, "
                    f"{result['unchanged']} unchanged"
                )
                messages.success(request, entry.summary + ".")
        return redirect("player_import")


class RosterImportView(LoginRequiredMixin, IsAdminMixin, View):
    """Admin-only page to pull the central roster.

    The "before" half of the registry sync: once this has run, Baxter can run a
    whole tournament with no connection to the central database
    (``plans/PLAN_COCO_PROGRAM.md``). The authenticated endpoint is the normal
    path and the file is the offline one, but both produce the same document and
    ``import_roster`` is one code path — so this page did not change when the
    endpoint arrived, and did not change again when the pull became scheduled.

    Every pull from here goes through ``run_sync``, which is also what the
    ``pull_roster`` command runs on its cron tick. So a hand pull and an
    unattended one leave the same kind of record, and this page shows whichever
    happened last — including one that failed while nobody was looking.

    Global, and in no tournament's log: entrants' rating seeds freeze once
    their division is under way, so a pull cannot move a running tournament
    (and the re-pinning of divisions not yet started logs itself, through
    ``player_ratings``). Every action here lands in the admin log instead.
    """

    template_name = "tournaments/roster_import.html"

    def _context(self, **overrides):
        context = {
            "player_count": Player.objects.filter(is_bye=False).count(),
            "provisional_count": Player.objects.filter(
                is_bye=False, is_provisional=True
            ).count(),
            "endpoint_configured": roster_endpoint_configured(),
            "endpoint_url": settings.ROSTER_API_URL,
            # The last attempt, so a scheduled pull that has been failing since
            # a token rotation says so here rather than nowhere.
            "last_sync": RosterSync.latest(),
            # …but held-back rows come from the last attempt that read a
            # roster, so a failure does not hide them.
            "pending": pending_resolutions(),
        }
        context.update(overrides)
        return context

    def get(self, request):
        return render(request, self.template_name, self._context())

    def post(self, request):
        """Two transports, one importer, plus the confirm step.

        ``fetch`` goes to the central database; ``resolve`` confirms one held-back
        rename; anything else is a file upload. Both pull paths end up in
        ``run_sync``, so they differ only in where the bytes came from and how
        the record spells its source.
        """
        if request.POST.get("action") == "resolve":
            return self._resolve(request)

        if request.POST.get("source") == "fetch":
            record = run_sync(RosterSync.MANUAL, actor=request.user)
        else:
            uploaded = request.FILES.get("roster_file")
            if not uploaded:
                messages.error(request, "No file uploaded.")
                return redirect("roster_import")
            record = run_sync(RosterSync.UPLOAD, uploaded.read(), actor=request.user)

        if not record.ok:
            messages.error(request, record.error)
            return redirect("roster_import")

        messages.success(request, record.summary())
        if record.pending:
            messages.warning(
                request,
                f"{len(record.pending)} player(s) look like guests who have since "
                f"been given a number. Nothing was changed for them — confirm "
                f"each below.",
            )
        return redirect("roster_import")

    def _resolve(self, request):
        """Confirm one held-back rename."""
        key = request.POST.get("pending", "")
        record = RosterSync.latest_successful()
        entry = next((p for p in pending_resolutions(record) if p.key == key), None)
        if entry is None:
            messages.error(request, "That resolution is no longer pending.")
            return redirect("roster_import")
        with logged(AdminAction.ROSTER_RESOLUTION, request.user) as log:
            log.summary = (
                f"{entry.name}: {entry.local_number} to #{entry.roster_number}"
            )
            try:
                player = resolve_number(entry, actor=request.user)
            except (RosterParseError, ValueError) as exc:
                log.fail(exc)
                messages.error(request, str(exc))
                return redirect("roster_import")
            forget_resolution(record, key)
        messages.success(
            request,
            f"{player.name} is now #{player.player_number}, "
            f"keeping their entrants and results.",
        )
        return redirect("roster_import")


class PlayerMergeView(LoginRequiredMixin, IsAdminMixin, View):
    """Merge guest players into the CoCo players who share their name.

    For the duplicates the roster pull leaves behind when a name belongs to more
    than one guest (``player_merge``). Keyed on the guests: each is listed with
    the CoCo player(s) it could be, and nothing merges until an admin says so.
    """

    template_name = "tournaments/player_merge.html"

    def get(self, request):
        return render(
            request,
            self.template_name,
            {
                "candidates": merge_candidates(),
            },
        )

    def post(self, request):
        guest = Player.objects.filter(
            player_number=request.POST.get("guest", ""), is_bye=False
        ).first()
        into = Player.objects.filter(
            player_number=request.POST.get("into", ""), is_bye=False
        ).first()
        if guest is None or into is None:
            messages.error(
                request, "That player is no longer there; nothing was merged."
            )
            return redirect("player_merge")
        if guest.name.casefold() != into.name.casefold():
            messages.error(
                request, "Only players with the same name can be merged here."
            )
            return redirect("player_merge")
        with logged(AdminAction.PLAYER_MERGE, request.user) as entry:
            entry.summary = (
                f"Guest {guest.player_number} into {into.name} (#{into.player_number})"
            )
            try:
                merge_guest(guest, into, actor=request.user)
            except ValueError as exc:
                entry.fail(exc)
                messages.error(request, str(exc))
                return redirect("player_merge")
        messages.success(
            request,
            f"Merged guest {guest.player_number} into {into.name} "
            f"(#{into.player_number}), keeping their entrants and results.",
        )
        return redirect("player_merge")


class WespaImportView(LoginRequiredMixin, IsAdminMixin, View):
    """Admin-only page for the WESPA rating list: pull it, and resolve its names.

    The roster page's shape, for the roster page's reasons. Every pull from here
    goes through ``wespa_sync.run_sync``, which is also what the ``pull_wespa``
    command runs on its weekly cron tick, so a hand pull and an unattended one
    leave the same kind of record — and this page shows whichever happened last,
    including one that failed while nobody was looking.

    Three lists, in the order a director cares about them:

    - **Ambiguous names**, held back by the pull because a name belongs to
      several people on one side or the other. Nothing was written for these.
    - **Unlinked guests**: players with no CoCo rating and no WESPA link, whom a
      missing rating actually hurts. They are *not* in the pull's pending list —
      the overwhelming majority have simply never played a WESPA event, and a
      pending list containing most of the roster is a list nobody reads
      (``plans/PLAN_WESPA.md`` decision 4). They are here because a spelling that
      differs between the two lists can only ever be fixed by hand.
    - The search, when linking one of them.

    Global, and in no tournament's log: entrants' rating seeds freeze once
    their division is under way, so a pull cannot move a running tournament
    (and the re-pinning of divisions not yet started logs itself, through
    ``player_ratings``). Every action here lands in the admin log instead.
    """

    template_name = "tournaments/wespa_import.html"
    # An autocomplete-sized answer, not a roster dump.
    SEARCH_LIMIT = 25
    # The guest list is a worklist, not a report. Past a screenful or two of it
    # nobody is reading down the page anyway, and the unlinked ones — the only
    # actionable rows — sort first.
    GUEST_LIMIT = 100

    def _context(self, request, **overrides):
        context = {
            "player_count": Player.objects.filter(is_bye=False).count(),
            "wespa_count": Player.objects.filter(
                is_bye=False, wespa_rating__isnull=False
            ).count(),
            "linked_count": Player.objects.filter(
                is_bye=False, wespa_id__isnull=False
            ).count(),
            "mirror_count": WespaPlayer.objects.count(),
            "endpoint_configured": wespa_endpoint_configured(),
            "endpoint_url": settings.WESPA_API_URL,
            # The last attempt, so a scheduled pull that has been failing since
            # the mirror went away says so here rather than nowhere.
            "last_sync": WespaSync.latest(),
            # …but held-back names come from the last attempt that read a list,
            # so a failure does not hide them.
            "pending": wespa_sync.pending_links(),
            "linking": None,
            "search_query": "",
            "search_results": [],
        }
        context.update(self._guests())
        context.update(self._search(request))
        context.update(overrides)
        return context

    def _guests(self):
        """Players the cascade would fall through to WESPA for.

        No CoCo rating means a WESPA rating is the only one they could be seeded
        from, so these are the players a missing link actually costs something.
        Unlinked first: those are the rows with work in them.
        """
        # nulls_first explicitly: SQLite and Postgres disagree about where NULLs
        # sort, and "unlinked first" is the whole point of the ordering.
        guests = Player.objects.filter(is_bye=False, rating=0).order_by(
            models.F("wespa_id").asc(nulls_first=True), "name"
        )
        total = guests.count()
        guests = list(guests[: self.GUEST_LIMIT])
        rows = {
            w.wespa_id: w
            for w in WespaPlayer.objects.filter(
                wespa_id__in=[g.wespa_id for g in guests if g.wespa_id is not None]
            )
        }
        return {
            "guests": [{"player": g, "wespa": rows.get(g.wespa_id)} for g in guests],
            "guest_total": total,
            "guests_truncated": total > len(guests),
        }

    def _search(self, request):
        """The link-by-hand step: ``?link=<player number>`` with an optional q.

        The query defaults to the player's own name, since the common case is a
        spelling that is nearly right rather than one nobody can guess.
        """
        number = request.GET.get("link")
        if not number:
            return {}
        player = Player.objects.filter(
            player_number=canonical_player_number(number), is_bye=False
        ).first()
        if player is None:
            return {}
        query = request.GET.get("q")
        if query is None:
            query = player.name
        query = query.strip()
        results = []
        if query:
            results = list(
                WespaPlayer.objects.filter(name__icontains=query).order_by("name")[
                    : self.SEARCH_LIMIT
                ]
            )
        return {
            "linking": player,
            "search_query": query,
            "search_results": results,
        }

    def get(self, request):
        return render(request, self.template_name, self._context(request))

    def post(self, request):
        action = request.POST.get("action")
        if action == "link":
            return self._link(request)
        if action == "unlink":
            return self._unlink(request)

        if request.POST.get("source") == "fetch":
            record = wespa_sync.run_sync(WespaSync.MANUAL, actor=request.user)
        else:
            uploaded = request.FILES.get("wespa_file")
            if not uploaded:
                messages.error(request, "No file uploaded.")
                return redirect("wespa_import")
            record = wespa_sync.run_sync(
                WespaSync.UPLOAD, uploaded.read(), actor=request.user
            )

        if not record.ok:
            messages.error(request, record.error)
            return redirect("wespa_import")

        messages.success(request, record.summary())
        if record.pending:
            messages.warning(
                request,
                f"{len(record.pending)} name(s) are ambiguous. Nothing was "
                f"changed for them — resolve each below.",
            )
        return redirect("wespa_import")

    def _link(self, request):
        """Assert one link, whether from the pending list or the search."""
        player = Player.objects.filter(
            player_number=canonical_player_number(
                request.POST.get("player_number", "")
            ),
            is_bye=False,
        ).first()
        row = WespaPlayer.objects.filter(
            wespa_id=request.POST.get("wespa_id") or 0
        ).first()
        if player is None or row is None:
            messages.error(request, "That player is no longer here — try again.")
            return redirect("wespa_import")
        with logged(AdminAction.WESPA_LINK, request.user) as entry:
            entry.summary = (
                f"{player.name} (#{player.player_number}) to WESPA {row.name} "
                f"(id {row.wespa_id})"
            )
            try:
                link_player(player, row, actor=request.user)
            except ValueError as exc:
                entry.fail(exc)
                messages.error(request, str(exc))
                return redirect("wespa_import")
        # A resolved name leaves the pending list whether it was resolved from
        # there or from the search, so the same work is never offered twice.
        record = WespaSync.latest_successful()
        if record is not None:
            wespa_sync.forget_link(record, player.name.casefold())
            wespa_sync.forget_link(record, row.name.casefold())
        rating = f", rated {row.rating}" if row.rating is not None else ""
        messages.success(
            request, f"{player.name} is WESPA {row.name} (id {row.wespa_id}){rating}."
        )
        return redirect("wespa_import")

    def _unlink(self, request):
        player = Player.objects.filter(
            player_number=canonical_player_number(
                request.POST.get("player_number", "")
            ),
            is_bye=False,
        ).first()
        if player is None:
            messages.error(request, "That player is no longer here.")
            return redirect("wespa_import")
        with logged(AdminAction.WESPA_UNLINK, request.user) as entry:
            entry.summary = (
                f"{player.name} (#{player.player_number}) from WESPA id "
                f"{player.wespa_id}"
            )
            unlink_player(player)
        messages.success(
            request,
            f"{player.name} is no longer linked to a WESPA player. The rating "
            f"already recorded for them is unchanged.",
        )
        return redirect("wespa_import")


class BulkImportEntrantsView(LoginRequiredMixin, CanEditDivisionMixin, View):
    """Import entrants from a CSV file, creating new Players as needed."""

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        uploaded = request.FILES.get("csv_file")
        if not uploaded:
            return JsonResponse({"errors": ["No file uploaded."]}, status=400)

        try:
            text = uploaded.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            return JsonResponse(
                {"errors": ["File must be UTF-8 encoded text."]}, status=400
            )

        result, errors = bulk_import_entrants(
            division.tournament,
            request.user,
            {"division": division.name, "csv": text},
        )
        if errors:
            return JsonResponse({"errors": errors}, status=400)

        # The CSV lands entrants in file order; their numbers are a seeding, so
        # the import is followed by the same renumber every other entry path
        # gets. Recorded separately from the import, which stays the verbatim
        # document the director pasted.
        reseed_entrants(division.tournament, request.user, {"division": division.name})

        return JsonResponse(
            {
                "ok": True,
                "created": result.created,
                "matched": result.matched,
                "skipped": result.skipped,
                "added": result.added,
            }
        )


class DivisionFixedPairingsEditView(DivisionEditGridView):
    grid = FixedPairingsGrid()
    active_tab = "fixed_pairings"

    def save_notices(self, division, before):
        # The save re-pairs drafts only; say so for a printed round it missed.
        from .fixed_pairings import boards_missing_fixtures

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


# ---------------------------------------------------------------------------
# Playoffs
# ---------------------------------------------------------------------------


def _series_row(series, names):
    """One series flattened for the bracket template.

    A ``Series`` carries participant *keys*; the template needs names to show.
    The "who won" highlights are resolved here, on the keys, rather than left to
    the template to rederive by comparing the rendered strings — two players in
    one bracket may share a name, and that comparison would light up both rows.
    """

    def name(key):
        return names.get(key, key) if key else key

    return {
        "label": series.label,
        "status": series.status,
        "max_games": series.max_games,
        "high": name(series.high),
        "low": name(series.low),
        "high_score": series.high_score,
        "low_score": series.low_score,
        "high_spread": series.high_spread,
        "high_won": series.winner is not None and series.winner == series.high,
        "low_won": series.winner is not None and series.winner == series.low,
        "winner": name(series.winner),
        "decided_by": series.decided_by,
        "games": [
            {
                "number": g.number,
                "round": g.round,
                "status": g.status,
                "played": g.played,
                "tied": g.tied,
                "high_score": g.high_score,
                "low_score": g.low_score,
                "winner": name(g.winner),
            }
            for g in series.games
        ],
    }


def _playoff_context(division, playoff):
    """Bracket, placements and headline state for a division's playoff pages."""
    pd = PairingData.for_division(division)
    bracket = build_bracket(playoff.config(), pd.result_slips)
    standings = standings_after_round(pd, division.max_round(), include_dropped=True)
    numbers = {
        e.player.player_number: e.number
        for e in division.entrants.select_related("player")
    }
    # Disambiguate first: the bracket, the placements and the qualifiers table
    # all take their names from these rows.
    label_standings(division, standings)
    names = {p.key: p.name for p in standings}
    placements = final_placements(bracket, standings, numbers)
    # Group the series into their windows so the template can render the bracket
    # column by column, which is how a bracket is read.
    windows = [
        {
            "index": window.index,
            "rounds": list(window.rounds),
            "series": [
                _series_row(s, names)
                for s in bracket.series
                if s.window == window.index
            ],
        }
        for window in bracket.windows
    ]
    return {
        "division": division,
        "playoff": playoff,
        "bracket": bracket,
        "windows": windows,
        "names": names,
        "placements": placements,
        "bracket_placements": placements[: playoff.qualifier_count],
        "field_placements": placements[playoff.qualifier_count :],
        # The recorded snapshot's stored name may predate a later clash, so show
        # the same label the rest of the page uses.
        "seeds": [
            {**seed, "player": names.get(seed.get("key"), seed.get("player"))}
            for seed in playoff.seeds
        ],
    }


class DivisionPlayoffView(DivisionNavMixin, VisibleDivisionMixin, DetailView):
    """The public bracket: every series with its length, score, status, games and
    where its winner and loser go, plus the bracket-derived final placements."""

    model = Division
    template_name = "tournaments/division_playoff.html"
    context_object_name = "division"
    active_tab = "playoff"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        playoff = playoff_for(self.object)
        if playoff is None:
            context["no_playoff"] = True
            return context
        context.update(_playoff_context(self.object, playoff))
        context["active_tab"] = self.active_tab
        context["can_edit"] = self.object.tournament.can_edit(self.request.user)
        return context


class PlayoffSetupView(
    LoginRequiredMixin, DivisionNavMixin, CanEditDivisionMixin, View
):
    """Configure a playoff: pick the qualification round, size, timing and series
    lengths, preview the qualifiers the standings give, then confirm.

    The preview is a plain re-render on change (no JS needed): the director
    submits ``preview`` to refresh the qualifier list, and ``confirm`` to create
    the playoff. Seeds are editable before confirming, because the standings can
    tie exactly and only a human can settle that.
    """

    template_name = "tournaments/division_playoff_setup.html"

    def get(self, request, *args, **kwargs):
        division = self.get_division()
        return render(request, self.template_name, self._context(division))

    def post(self, request, *args, **kwargs):
        division = self.get_division()
        data = request.POST
        if data.get("action") == "delete":
            return self._delete(request, division)
        form = self._read_form(division, data)
        if data.get("action") == "confirm":
            errors = self._save(request, division, form)
            if not errors:
                messages.success(request, "Playoff created.")
                return redirect("division_playoff", **division.slug_kwargs())
            form["errors"] = errors
        return render(request, self.template_name, self._context(division, form))

    # -- helpers ---------------------------------------------------------

    def _delete(self, request, division):
        if self._has_results(division):
            messages.error(
                request,
                "This playoff already has results — delete those first.",
            )
        else:
            delete_playoff(
                division.tournament, request.user, {"division": division.name}
            )
            messages.success(request, "Playoff removed.")
        return redirect("division_playoff_setup", **division.slug_kwargs())

    def _has_results(self, division):
        """Whether any playoff game has been played. A playoff can be
        reconfigured or removed freely until then, and not afterwards."""
        playoff = playoff_for(division)
        if playoff is None:
            return False
        rounds = list(playoff.bracket().rounds)
        return division.result_slips.filter(round__in=rounds).exists()

    def _read_form(self, division, data):
        """Pull the submitted configuration out of the POST, falling back to
        sensible defaults so a half-filled form still renders."""
        try:
            count = int(data.get("qualifier_count") or 4)
        except ValueError:
            count = 4
        if count not in QUALIFIER_COUNTS:
            count = 4
        try:
            qualification_round = int(data.get("qualification_round") or 0)
        except ValueError:
            qualification_round = 0
        timing = data.get("timing") or str(Timing.POSTSCRIPT)
        stage_games = {}
        for key in series_keys(count):
            raw = data.get(f"games_{key}")
            if raw is None:
                stage_games[key] = default_stage_games(count).get(key, 3)
                continue
            try:
                stage_games[key] = int(raw)
            except ValueError:
                stage_games[key] = 0
        # Concurrent mode plays every placement series: an eliminated bracket
        # player with nothing to play would be the only idle person in the room.
        if timing == str(Timing.CONCURRENT):
            for key in placement_keys(count):
                if stage_games.get(key, 0) < 1:
                    stage_games[key] = max(
                        stage_games.get(key, 0), default_stage_games(count)[key]
                    )
        # The override selects come back as player keys, not names — the
        # option values are keys precisely so a shared name cannot pick the
        # wrong person.
        seed_keys = data.getlist("seed")
        return {
            "qualification_round": qualification_round,
            "qualifier_count": count,
            "timing": timing,
            "stage_games": stage_games,
            "seed_keys": [k for k in seed_keys if k],
            "errors": [],
        }

    def _seeds(self, division, form):
        """The seed snapshot to offer: the director's override if they supplied
        one, else the standings at the qualification round."""
        auto = qualification_seeds(
            division, form["qualification_round"], form["qualifier_count"]
        )
        keys = form.get("seed_keys") or []
        if len(keys) != form["qualifier_count"]:
            return auto
        # An override may name anyone in the standings, not just the automatic
        # top N, so fall back to the whole field for the name and record.
        everyone = {
            s["key"]: s
            for s in qualification_seeds(
                division, form["qualification_round"], count=None
            )
        }
        return [
            {
                "seed": i + 1,
                "key": key,
                "player": everyone.get(key, {}).get("player", key),
                "wins": everyone.get(key, {}).get("wins", 0),
                "spread": everyone.get(key, {}).get("spread", 0),
            }
            for i, key in enumerate(keys)
        ]

    def _save(self, request, division, form):
        from tournaments.playoff import PlayoffConfig

        seeds = self._seeds(division, form)
        config = PlayoffConfig(
            qualification_round=form["qualification_round"],
            qualifier_count=form["qualifier_count"],
            timing=form["timing"],
            stage_games=form["stage_games"],
            seeds=tuple(s["key"] for s in seeds),
        )
        errors = validate_config(config) + schedule_conflicts(division, config)
        if errors:
            return errors
        payload = {
            "division": division.name,
            "qualification_round": config.qualification_round,
            "qualifier_count": config.qualifier_count,
            "timing": config.timing,
            "stage_games": config.stage_games,
            "seeds": seeds,
        }
        command = update_playoff if playoff_for(division) else create_playoff
        try:
            command(division.tournament, request.user, payload)
        except ValueError as exc:
            return [str(exc)]
        return []

    def _context(self, division, form=None):
        playoff = playoff_for(division)
        if form is None:
            if playoff is not None:
                form = {
                    "qualification_round": playoff.qualification_round,
                    "qualifier_count": playoff.qualifier_count,
                    "timing": playoff.timing,
                    "stage_games": playoff.stage_games,
                    "seed_keys": [s["key"] for s in playoff.seeds],
                    "errors": [],
                }
            else:
                count = 4
                form = {
                    # Default to where a postscript playoff has to qualify:
                    # the last configured round, played or not.
                    "qualification_round": max(
                        selectable_qualification_rounds(division)
                    ),
                    "qualifier_count": count,
                    "timing": str(Timing.POSTSCRIPT),
                    "stage_games": default_stage_games(count),
                    "seed_keys": [],
                    "errors": [],
                }
        count = form["qualifier_count"]
        # Candidates for a manual override: everyone still standing, best first.
        pd = PairingData.for_division(division)
        field = standings_after_round(pd, form["qualification_round"])
        label_standings(division, field)
        candidates = [{"key": p.key, "name": p.name} for p in field]
        return {
            "division": division,
            "active_tab": "playoff",
            "can_edit": True,
            "form": form,
            "playoff": playoff,
            "has_results": self._has_results(division),
            "seeds": self._seeds(division, form),
            "candidates": candidates,
            "qualifier_counts": QUALIFIER_COUNTS,
            "timings": [
                (
                    str(Timing.POSTSCRIPT),
                    "Postscript — the main tournament ends at the qualification round",
                ),
                (
                    str(Timing.CONCURRENT),
                    "Concurrent — everyone else keeps playing the configured schedule",
                ),
            ],
            "series_rows": [
                {
                    "key": key,
                    "label": SERIES_LABELS[key],
                    "games": form["stage_games"].get(key, 0),
                    "optional": key in placement_keys(count),
                }
                for key in series_keys(count)
            ],
            "errors": form.get("errors", []),
            # Every configured round, not just the played ones — a postscript
            # playoff qualifies on the last round of the schedule, which is
            # normally still unplayed when the director sets the playoff up.
            "rounds": selectable_qualification_rounds(division),
        }
