"""Site administration: the admin index and log, accounts, the database export, and the player, roster and WESPA imports."""

from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.conf import settings
from django.db import models
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import TemplateView

from coco_ratings.identity import canonical_player_number
from ..admin_log import logged
from ..models import (
    AdminAction,
    Player,
    RosterSync,
    WespaPlayer,
    WespaSync,
)
from ..player_merge import merge_candidates, merge_guest
from ..player_sync import import_players
from ..roster_import import (
    RosterParseError,
    resolve_number,
    roster_endpoint_configured,
)
from ..roster_sync import forget_resolution, pending_resolutions, run_sync
from .. import wespa_sync
from ..wespa_api import wespa_endpoint_configured
from ..wespa_ratings import link_player, unlink_player
from users.models import User
from .base import IsAdminMixin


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
        from ..db_export import export_database
        from ..events import code_revision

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
