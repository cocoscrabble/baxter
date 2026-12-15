"""Shared plumbing for the views: the permission and URL mixins, the slug
resolvers, and the grid-editing base view.
"""

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import AnonymousUser
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from ..models import (
    Division,
    DivisionSlugAlias,
    Tournament,
    TournamentSlugAlias,
)
from editgrid.views import BaseEditGridView
from users.models import User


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


class CanDeleteTournamentMixin(UserPassesTestMixin):
    """Mixin that checks whether the user may delete the tournament."""

    def test_func(self):
        tournament = self.get_object()
        return tournament.can_delete(self.request.user)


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
