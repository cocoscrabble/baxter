"""Running a roster pull and recording what it did.

``roster_import`` knows how to fetch and how to upsert; this is the thin layer
that does both and writes a :class:`~tournaments.models.RosterSync` row for it.
It exists because the pull now has two callers with nothing in common — an admin
clicking a button, and a cron tick with no session, no request and nobody
reading its stdout — and the difference between them must not be a difference in
what gets recorded.

**Expected failures are recorded, not raised.** A central database that is down,
or a token that has been rotated out from under us, is a normal thing for a
scheduled pull to meet; it should leave a legible row behind rather than a
traceback in a log nobody reads. Unexpected exceptions still propagate.

Nothing here decides anything about players — ``import_roster`` remains the only
code that writes to the ``Player`` table, and it is as atomic as it ever was.
"""

import logging

from .admin_log import logged
from .models import AdminAction, RosterSync
from .official_ratings import feed_configured, sync_feed
from .roster_import import (
    PendingResolution,
    RosterFetchError,
    RosterParseError,
    fetch_roster,
    import_roster,
)

logger = logging.getLogger(__name__)


def run_sync(source, raw=None, actor=None) -> RosterSync:
    """Pull the roster (or import ``raw``), apply it, and record the outcome.

    ``source`` is one of the :class:`RosterSync` source constants. Pass ``raw``
    for an uploaded snapshot; leave it out to fetch from the configured
    endpoint. Returns the saved record either way — check ``record.ok``.

    Also lands a row in the admin log, attributed to ``actor`` (None for the
    scheduled pull) — including when the pull crashes outright.
    """
    with logged(AdminAction.ROSTER_PULL, actor) as entry:
        record = _run_sync(source, raw)
        if record.ok:
            entry.summary = f"{record.get_source_display()}: {record.summary()}"
        else:
            entry.summary = record.get_source_display() + record.feed_summary()
        errors = [e for e in (record.error, record.feed_error) if e]
        if errors:
            # Each message is already a sentence, so they are joined as sentences.
            entry.fail(" ".join(errors))
    return record


def _run_sync(source, raw):
    """Submissions, the roster, then the official-ratings feed, on one record.

    Submissions go first so that an id map approved since the last pull has
    renumbered its guests before the roster arrives: the roster row then
    updates the player, rather than being held back as a name match for
    someone to confirm what staff already decided. The feed goes after the
    roster so that any number it names is one the roster has just given us.
    Both are fetched only when the roster is (not for an uploaded snapshot,
    which is the offline path), and each is attempted whatever became of the
    others: they are independent documents, and an error in one is no reason
    to leave another stale.
    """
    from .rating_submission import sync_submissions

    record = RosterSync(source=source)
    fetching = raw is None
    if fetching:
        sync_submissions(record)
    try:
        if fetching:
            raw = fetch_roster()
        result = import_roster(raw)
    except (RosterFetchError, RosterParseError) as exc:
        record.error = str(exc)
        logger.warning("Roster pull failed (%s): %s", source, exc)
        _sync_feed(record, fetching)
        record.save()
        return record

    record.ok = True
    record.generated_at = result.generated_at
    record.added = len(result.added)
    record.updated = len(result.updated)
    record.unchanged = len(result.unchanged)
    record.pending = [p.to_json() for p in result.pending]
    record.repinned = result.repinned
    _sync_feed(record, fetching)
    record.save()
    logger.info("Roster pull (%s): %s", source, record.summary())
    return record


def _sync_feed(record, fetching):
    """The official-ratings feed, only when we are online."""
    if not fetching:
        return
    if feed_configured():
        sync_feed(record)
        if record.feed_error:
            logger.warning("Ratings feed failed: %s", record.feed_error)


def pending_resolutions(record=None):
    """The held-back rows awaiting confirmation, as ``PendingResolution`` objects.

    Read from the last *successful* pull, so a failed one does not hide what the
    last good one found.
    """
    record = record or RosterSync.latest_successful()
    if record is None:
        return []
    return [PendingResolution.from_json(entry) for entry in record.pending]


def forget_resolution(record, key):
    """Drop one confirmed resolution from ``record``, leaving the rest.

    Matched through ``PendingResolution.key`` rather than by reassembling the
    key here, so there is one definition of what identifies a resolution.
    """
    remaining = [e for e in record.pending if PendingResolution.from_json(e).key != key]
    if len(remaining) != len(record.pending):
        record.pending = remaining
        record.save(update_fields=["pending"])
    return record
