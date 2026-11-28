"""Mirror the central database's official ratings for Baxter's own divisions.

The central database (cocodb, ``../ratings``) publishes ``coco.ratings/1``:
every rated tournament, each player's before/after rating and record, and —
for a tournament Baxter ran — a ``source`` naming the division it came from
(``baxter:<tournament pk>:<division pk>``). This module fetches that feed,
links each entry to its division, and keeps :class:`OfficialRatings` /
:class:`OfficialResult` in step with it. See
plans/PLAN_RATINGS_INTERCHANGE.md §4.

**The whole feed every time, diffed here.** cocodb rebuilds its projection on
every deploy, and a late addition or an amendment re-rates every tournament
after it, so the feed has no per-row modified time to trust. A division's
mirror is rewritten only when what the feed says about it differs from what we
hold, and only then does its ``updated_at`` move — which is what the public
API's last-modified time reads. A conditional GET (ETag) makes the usual poll,
where nothing changed, a bodiless 304.

**A link has to be believable.** A source names *this* database's primary
keys, so a feed read by any other database — a laptop, a staging copy — would
otherwise attach production's results to whatever local division happens to
have that pk. A link is accepted only when the division exists, belongs to the
named tournament, is not a sandbox, and its tournament started within a fortnight
before the feed's date. Anything else is reported, never applied.

Like the roster pull, this writes no event: the mirror is the central
database's account, not tournament state, and is in no digest.
"""

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Division, OfficialRatings, OfficialResult
from .roster_import import FETCH_TIMEOUT

SCHEMA = "coco.ratings/1"
SOURCE = re.compile(r"^baxter:(?P<tournament>[1-9]\d*):(?P<division>[1-9]\d*)$")
# How far after a Baxter tournament's start date a rated division may be dated.
# Long enough for a multi-day event (the feed dates each division by its own
# day: NACC's playoff divisions are a day after the main ones), short enough
# that a colliding pk in another database is caught.
DATE_WINDOW = timedelta(days=14)

RESULT_KEYS = (
    "player_number",
    "name",
    "old_rating",
    "new_rating",
    "old_deviation",
    "new_deviation",
    "games",
    "wins",
    "losses",
    "spread",
)


class RatingsFeedError(Exception):
    """The feed could not be fetched or read. Worded for an admin."""


@dataclass(frozen=True)
class FeedTournament:
    filename: str
    division: str
    date: date
    source: str
    results_sha256: str
    # One dict per player, exactly RESULT_KEYS.
    results: tuple


@dataclass
class FeedOutcome:
    # "Tournament / Division" for each division whose mirror changed.
    changed: list
    # A line per feed entry that names a Baxter division but was not linked.
    unlinked: list


# ---------------------------------------------------------------------------
# Fetch and parse
# ---------------------------------------------------------------------------


def feed_configured() -> bool:
    return bool(settings.RATINGS_API_URL and settings.ROSTER_API_TOKEN)


def fetch_feed(etag="", url=None, token=None):
    """GET the feed. Returns ``(body, etag)``; ``body`` is None on a 304.

    Uses the roster's token: one client, one credential, polled together.
    """
    url = url or settings.RATINGS_API_URL
    token = token or settings.ROSTER_API_TOKEN
    if not (url and token):
        raise RatingsFeedError(
            "No ratings feed is configured — set RATINGS_API_URL (or a "
            "ROSTER_API_URL ending in /roster/) and ROSTER_API_TOKEN."
        )
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            return response.read(), response.headers.get("ETag", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, exc.headers.get("ETag", "") or etag
        if exc.code == 401:
            raise RatingsFeedError(
                f"The central database rejected the token ({url})."
            ) from None
        raise RatingsFeedError(
            f"The central database returned {exc.code} {exc.reason} ({url})."
        ) from None
    except urllib.error.URLError as exc:
        raise RatingsFeedError(f"Could not reach {url}: {exc.reason}.") from None
    except TimeoutError:
        raise RatingsFeedError(
            f"{url} did not respond within {FETCH_TIMEOUT} seconds."
        ) from None


def parse_feed(raw) -> list[FeedTournament]:
    """The feed's tournaments, validated. Raises :class:`RatingsFeedError`.

    Strict about shape, because the result is written over the mirror: a feed
    missing a field must fail the sync, not quietly blank a division's ratings.
    """
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise RatingsFeedError(f"The ratings feed is not JSON: {exc}.") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        found = doc.get("schema") if isinstance(doc, dict) else None
        raise RatingsFeedError(f"Expected a {SCHEMA} document, got schema {found!r}.")
    entries = doc.get("tournaments")
    if not isinstance(entries, list):
        raise RatingsFeedError("The ratings feed has no tournaments list.")
    return [_parse_tournament(entry) for entry in entries]


def _parse_tournament(entry) -> FeedTournament:
    try:
        filename = entry["filename"]
        results = tuple(
            {key: row[key] for key in RESULT_KEYS} for row in entry["results"]
        )
        return FeedTournament(
            filename=filename,
            division=entry.get("division", ""),
            date=date.fromisoformat(entry["date"]),
            source=entry.get("source") or "",
            results_sha256=entry.get("results_sha256") or "",
            results=results,
        )
    except (KeyError, TypeError, ValueError) as exc:
        name = entry.get("filename") if isinstance(entry, dict) else entry
        raise RatingsFeedError(
            f"Ratings feed entry {name!r} is malformed: {exc!r}."
        ) from None


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _label(division):
    return f"{division.tournament.name} / {division.name}"


def link(entries):
    """``({division: entry}, [why not])`` for the entries that name Baxter.

    Entries with no source are other systems' tournaments and are not
    mentioned at all.
    """
    linked, unlinked = {}, []
    for entry in entries:
        if not entry.source:
            continue
        m = SOURCE.match(entry.source)
        if not m:
            unlinked.append(f"{entry.filename}: unrecognised source {entry.source!r}")
            continue
        division = (
            Division.objects.select_related("tournament")
            .filter(pk=int(m["division"]), tournament_id=int(m["tournament"]))
            .first()
        )
        if division is None:
            unlinked.append(f"{entry.filename}: {entry.source} names no division here")
            continue
        tournament = division.tournament
        if division.is_test or tournament.is_fake:
            unlinked.append(
                f"{entry.filename}: {entry.source} is a test division here "
                f"({_label(division)})"
            )
            continue
        if not (
            tournament.start_date <= entry.date <= tournament.start_date + DATE_WINDOW
        ):
            unlinked.append(
                f"{entry.filename}: dated {entry.date}, but {_label(division)} "
                f"started {tournament.start_date}"
            )
            continue
        if division in linked:
            unlinked.append(
                f"{entry.filename}: {entry.source} is already "
                f"{linked[division].filename}"
            )
            continue
        linked[division] = entry
    return linked, unlinked


def _held(official):
    """What we hold for a division, in the shape the feed would give it."""
    if official is None or not official.is_rated:
        return None
    rows = tuple(
        {key: getattr(r, key) for key in RESULT_KEYS}
        for r in official.results.order_by("player_number")
    )
    return official.filename, official.results_sha256, rows


def _wanted(entry):
    rows = tuple(sorted(entry.results, key=lambda r: r["player_number"]))
    return entry.filename, entry.results_sha256, rows


def apply_feed(entries, now=None) -> FeedOutcome:
    """Bring the mirror into line with ``entries``. One transaction.

    A division whose entry is unchanged is not touched. One that the feed no
    longer carries keeps its row with the results removed (see
    :class:`OfficialRatings`), so the removal has a time.
    """
    now = now or timezone.now()
    linked, unlinked = link(entries)
    changed = []
    with transaction.atomic():
        held = {
            o.division_id: o
            for o in OfficialRatings.objects.select_related("division__tournament")
        }
        for division, entry in linked.items():
            official = held.pop(division.pk, None)
            if _held(official) == _wanted(entry):
                continue
            if official is None:
                official = OfficialRatings(division=division)
            official.filename = entry.filename
            official.results_sha256 = entry.results_sha256
            official.updated_at = now
            official.save()
            official.results.all().delete()
            OfficialResult.objects.bulk_create(
                OfficialResult(official=official, **row) for row in entry.results
            )
            changed.append(_label(division))
        for official in held.values():
            if not official.is_rated:
                continue
            official.results.all().delete()
            official.filename = ""
            official.results_sha256 = ""
            official.updated_at = now
            official.save()
            changed.append(_label(official.division))
    return FeedOutcome(changed=sorted(changed), unlinked=unlinked)


def sync_feed(record):
    """Fetch and apply the feed, recording the outcome on ``record`` (unsaved).

    Expected failures land in ``record.feed_error``; nothing is raised for them,
    for the same reason as the roster pull: a scheduled run has nobody to raise
    to.
    """
    from .models import RosterSync

    record.feed_checked = True
    try:
        raw, etag = fetch_feed(etag=RosterSync.last_feed_etag())
        record.feed_etag = etag
        if raw is None:
            record.feed_unchanged = True
            return
        outcome = apply_feed(parse_feed(raw))
    except RatingsFeedError as exc:
        record.feed_error = str(exc)
        record.feed_etag = ""
        return
    record.feed_changed = outcome.changed
    record.feed_unlinked = outcome.unlinked
