"""Tournament pages: the list, create (including fake and what-if imports),
detail, edit, delete, rating submission, and the activity log.
"""

import secrets
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    UpdateView,
)

from ..forms import (
    FakeTournamentForm,
    TournamentForm,
    WhatIfImportForm,
)
from ..fake_tournament import create_fake_tournament, default_fake_tournament_name
from ..commands import (
    create_tournament,
    delete_tournament,
    import_division,
    update_tournament,
)
from ..admin_log import logged
from ..models import (
    AdminAction,
    Division,
    Entrant,
    Player,
    ResultSlip,
    RosterSync,
    Tournament,
)
from ..roster_sync import run_sync
from .base import (
    CanDeleteTournamentMixin,
    CanEditTournamentMixin,
    CanReadTournamentLogMixin,
    TournamentURLMixin,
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
        from ..whatif_import import ImportParseError, parse_import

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
    from ..rating_submission import changed_since_submitted, eligibility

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
        from ..rating_submission import submit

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

        from tournaments.event_display import describe_events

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
