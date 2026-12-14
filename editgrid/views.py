import contextlib
import json
from dataclasses import asdict

from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views import View

from .concurrency import check_conflict
from .grids import GENERIC_JS, GridContext
from .models import EditPresence, EditVersion


def build_grid_context(grid, parent, *, key, presence_url="", save_url=""):
    """Assemble the GridContext the template tags render for one grid.

    The host supplies the domain-specific URLs/key; this fills in the rows,
    lookups, and current version. Used both by the single-grid view and by
    pages that compose several grids.
    """
    return GridContext(
        dom_id=grid.dom_id,
        rows=grid.rows_for(parent),
        lookups=grid.lookups(parent),
        version=EditVersion.version_for(key),
        key=key,
        presence_url=presence_url,
        js_module=grid.js_module,
        save_url=save_url,
        columns=[asdict(c) for c in grid.columns],
        auto_init=(grid.js_module == GENERIC_JS),
        focus_field=grid.focus_field,
    )


class BaseEditGridView(View):
    """Config-driven GET/POST for one editable grid.

    Set ``grid`` (an :class:`~editgrid.grids.EditGrid`) via ``as_view(grid=...)``.
    Subclasses supply the host-domain bits: ``get_parent()``, ``grid_key(parent)``
    (the opaque editgrid key), ``presence_url(parent)``, and ``save_url(parent)``
    (defaults to the current page, fine for a single-grid page).
    """

    grid = None

    def get_parent(self):
        raise NotImplementedError

    def grid_key(self, parent):
        raise NotImplementedError

    def presence_url(self, parent):
        return ""

    def save_url(self, parent):
        return ""

    def get_grid_context(self, parent):
        return build_grid_context(
            self.grid,
            parent,
            key=self.grid_key(parent),
            presence_url=self.presence_url(parent),
            save_url=self.save_url(parent),
        )

    def get_context_data(self, parent):
        return {"grid": self.get_grid_context(parent)}

    def get(self, request, *args, **kwargs):
        parent = self.get_parent()
        return render(request, self.grid.template_name, self.get_context_data(parent))

    def post(self, request, *args, **kwargs):
        parent = self.get_parent()
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"errors": ["Invalid JSON."]}, status=400)

        rows = self.grid.from_client(data.get(self.grid.data_key, []), parent)
        validated, errors = self.grid.validate(rows, parent)
        if errors:
            return JsonResponse({"errors": errors}, status=400)

        # Build (and any extra validation) before the transaction so a failure
        # doesn't bump the version.
        prepared, prep_errors = self.grid.prepare(parent, validated)
        if prep_errors:
            return JsonResponse({"errors": prep_errors}, status=400)

        with check_conflict(self.grid_key(parent), data.get("_version")) as guard:
            if guard.conflict:
                return guard.conflict
            # The collection as it stands, in the portable vocabulary, so
            # ``on_saved`` can log what this save *changed*. Taken here rather
            # than passed as raw rows because a grid's ``to_portable`` may read
            # values back from storage, and after the write those are the new
            # ones. Inside the version guard, so it cannot straddle another save.
            before = self.grid.to_portable(self.grid.rows_for(parent), parent)
            # ``save_context`` lets the host wrap the write (e.g. an event-log
            # command context); ``on_saved`` lets it record an event — both
            # inside the version-bump transaction. Defaults are no-ops so the
            # editgrid app stays domain-agnostic.
            with self.save_context():
                self.grid.persist(parent, prepared)
                self.grid.after_save(parent)
                self.on_saved(parent, rows, before)
        notices = self.save_notices(parent, before)
        if not notices:
            return guard.response
        return JsonResponse({**json.loads(guard.response.content), "notices": notices})

    def save_context(self):
        return contextlib.nullcontext()

    def save_notices(self, parent, before):
        """Warnings to show beside the grid after a successful save.

        A list of ``{"text": ..., "action": {"label", "url", "fields"}}``, the
        action optional: the client renders it as a button posting ``fields`` as
        a form to ``url``. ``before`` is as for ``on_saved``."""
        return []

    def on_saved(self, parent, rows, before):
        """Hook called after a successful save, inside the transaction.

        ``rows`` is what the client sent; ``before`` is the portable snapshot of
        the collection as it was before the write, for a host that logs the
        difference (``EditGrid.save_payload``)."""


class EditPresenceBaseView(View):
    """Generic editing-presence endpoint, keyed by an opaque string.

    Subclasses supply ``get_key()`` (returning None for a 404) and any
    permission mixins. A heartbeat POST records the caller as present and
    returns the other editors active on the same key; a ``release`` POST drops
    the caller (sent via ``navigator.sendBeacon`` on tab close, with the CSRF
    token in the form body so the standard CSRF check still applies). If the
    heartbeat carries a ``known_version`` query param, the response also reports
    whether the version has moved on, so the client can warn before a conflict.
    """

    def get_key(self):
        raise NotImplementedError

    def post(self, request, *args, **kwargs):
        key = self.get_key()
        if key is None:
            raise Http404("Unknown edit grid.")
        if request.POST.get("release"):
            EditPresence.release(key, request.user)
            return HttpResponse(status=204)
        EditPresence.heartbeat(key, request.user)
        payload = {"editors": EditPresence.others(key, request.user)}
        try:
            known_version = int(request.GET["known_version"])
        except KeyError, ValueError:
            known_version = None
        if known_version is not None:
            current_version = EditVersion.version_for(key)
            payload["stale"] = current_version != known_version
            payload["current_version"] = current_version
        return JsonResponse(payload)
