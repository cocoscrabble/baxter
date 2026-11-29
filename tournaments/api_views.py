"""``/api/v1/``: the public, read-only API (plans/PLAN_PUBLIC_API.md).

The views only parse parameters and serialize; the documents are built in
``public_api.py``. GET only, no authentication (everything here is already
public on the site), CORS open so the CoCo site can fetch from a browser, and
a content ETag on every response so an unchanged document is a bodiless 304.
"""

import json
from datetime import date, datetime

from django.http import Http404, HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import http_date
from django.views.decorators.http import require_GET

from .public_api import (
    etag,
    last_modified,
    players_document,
    public_tournaments,
    tournament_document,
    tournament_index,
)


def _cors(response):
    response["Access-Control-Allow-Origin"] = "*"
    return response


def _bad(message):
    return _cors(JsonResponse({"error": message}, status=400))


def _respond(request, doc, modified=None):
    tag = etag(doc)
    presented = {
        t.strip().removeprefix("W/")
        for t in request.headers.get("If-None-Match", "").split(",")
    }
    headers = {"ETag": tag}
    if modified is not None:
        headers["Last-Modified"] = http_date(modified.timestamp())
    if tag in presented or "*" in presented:
        return _cors(HttpResponseNotModified(headers=headers))
    body = json.dumps(doc, indent=2, ensure_ascii=False)
    return _cors(HttpResponse(body, content_type="application/json", headers=headers))


def _date_param(request, name):
    value = request.GET.get(name)
    if not value:
        return None
    return date.fromisoformat(value)


def _datetime_param(request, name):
    value = request.GET.get(name)
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{name} needs a time zone, e.g. 2026-11-29T00:00:00Z")
    return parsed


@require_GET
def tournaments(request):
    try:
        params = {
            "start_after": _date_param(request, "start_after"),
            "start_before": _date_param(request, "start_before"),
            "modified_since": _datetime_param(request, "modified_since"),
        }
    except ValueError as exc:
        return _bad(
            f"{exc}. Dates are YYYY-MM-DD; modified_since is an ISO 8601 time with "
            f"a zone."
        )
    return _respond(request, tournament_index(request.build_absolute_uri, **params))


@require_GET
def tournament(request, public_id):
    # One 404 for unknown and for hidden: a test tournament's id is not
    # confirmed to exist.
    t = public_tournaments().filter(public_id=public_id).first()
    if t is None:
        raise Http404
    return _respond(request, tournament_document(t), modified=last_modified(t))


@require_GET
def players(request):
    return _respond(request, players_document())


@require_GET
def docs(request):
    """The API's own root documents it, where its users already are."""
    return render(
        request,
        "tournaments/api_docs.html",
        {"base": request.build_absolute_uri(reverse("api_v1:docs"))},
    )
