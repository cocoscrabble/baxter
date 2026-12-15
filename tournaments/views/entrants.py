"""Entering players: registration, bulk import, the entrants grid, re-pinning
ratings and reseeding, and withdrawing or rejoining.
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views import View

from ..display import division_labels, label_entrants
from ..entrant_sync import (
    payload_for,
    rating_drift,
)
from ..player_source import get_player_source
from ..forms import (
    GuestForm,
    RegistrationForm,
)
from ..commands import (
    add_entrant,
    refresh_entrant_ratings,
    bulk_import_entrants,
    create_player,
    reseed_entrants,
    update_entrant,
)
from ..forfeits import (
    ForfeitError,
    rejoin_entrant,
    withdraw_entrant,
)
from ..grids import EntrantsGrid
from ..models import (
    Entrant,
    DivisionSettings,
    Player,
    WespaPlayer,
)
from ..generate_pairings import withdrawal_policy
from .base import CanEditDivisionMixin, DivisionEditGridView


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
