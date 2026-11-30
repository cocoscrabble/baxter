"""Submitting a finished tournament to the central database for rating.

The director presses **Submit for rating** and their part is done
(plans/PLAN_RATINGS_INTERCHANGE.md §2). Baxter sends a ``coco.submission/1``
document: structure, not files, because the ratings repo owns its file formats.
cocodb dry-runs it at once and answers with any problem in the games, which is
the one thing the director may need to fix. Everything else (who each guest is,
filenames, rating order, the sign-off itself) is decided by cocodb staff.

After that, the hourly sync (``roster_sync``) polls each open submission. When
staff approve one, its **id map** (``{"T-7": "0266"}``) says which number each
guest became, and Baxter applies it at once: an exact mapping staff already
made, so no director confirms it again (principle 8).

A submission is not tournament state: no event, no digest, never replayed. A
log replayed anywhere must never submit anything. The renumbering the id map
causes does go through logged commands (``roster_import.renumber_player``,
``player_merge.merge_guest``).
"""

import json
import logging
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction

from .events import division_digest
from .models import BYE_PLAYER_NUMBER, Player, RatingSubmission, RoundPairings
from .roster_import import FETCH_TIMEOUT

logger = logging.getLogger(__name__)

SCHEMA = "coco.submission/1"


class SubmissionTransportError(Exception):
    """cocodb could not be reached or refused us. Worded for a director."""


class SubmissionRefused(SubmissionTransportError):
    """cocodb read the request and cannot accept the document as it stands.

    Unlike an outage, sending it again cannot help: the director must fix
    what it names and submit again.
    """


# ---------------------------------------------------------------------------
# What may be submitted
# ---------------------------------------------------------------------------


def public_divisions(tournament):
    """The divisions a submission carries: live, not test, with games."""
    return [
        d
        for d in tournament.divisions.filter(is_test=False).order_by("name")
        if d.result_slips.exists()
    ]


def eligibility(tournament):
    """``(ok, reasons, warnings)``: may this tournament be submitted now?

    Refused for a sandbox (a fake or what-if tournament can never be rated)
    and while any round of a public division is unfinished. A division that
    played fewer rounds than it scheduled is a warning, not a refusal: events
    get cut short, and staff see the warning too.
    """
    reasons, warnings = [], []
    if tournament.is_fake:
        reasons.append("A test or what-if tournament cannot be rated.")
        return False, reasons, warnings
    divisions = public_divisions(tournament)
    if not divisions:
        reasons.append("No division has any results yet.")
    for d in divisions:
        unfinished = d.round_pairings_set.exclude(status=RoundPairings.FINISHED)
        if unfinished.exists():
            rounds = ", ".join(
                str(r) for r in unfinished.values_list("round", flat=True)
            )
            reasons.append(f"{d.name}: round {rounds} is not finished.")
        played = d.round_pairings_set.filter(status=RoundPairings.FINISHED).count()
        scheduled = len(d.configured_round_numbers(default=[]))
        if scheduled and played < scheduled:
            warnings.append(
                f"{d.name}: {played} of {scheduled} scheduled rounds were played."
            )
    return not reasons, reasons, warnings


def open_submission(tournament):
    """The submission cocodb is still working on, if any."""
    return (
        tournament.rating_submissions.exclude(status__in=RatingSubmission.FINAL)
        .order_by("-created_at")
        .first()
    )


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


def _number(entrant):
    return BYE_PLAYER_NUMBER if entrant.player.is_bye else entrant.player.player_number


def build_document(tournament, user=None, note=""):
    """``(document, digests)`` for ``tournament``. Pk-free throughout.

    ``note`` is the director's "what changed" on a resubmission: cocodb shows
    it to staff, and a correction of a tournament frozen in the rating
    milestone uses it as the amendment's reason (staff can edit it)."""
    divisions, digests = [], {}
    for d in public_divisions(tournament):
        entrants = [
            {
                "player_number": e.player.player_number,
                "name": e.player.name,
                "rating": e.rating,
                "rating_source": e.rating_source,
            }
            for e in d.entrants.select_related("player").order_by("number")
        ]
        slips = d.result_slips.select_related("winner__player", "loser__player")
        games = [
            {
                "round": s.round,
                "winner": _number(s.winner),
                "winner_score": s.winner_score,
                "loser": _number(s.loser),
                "loser_score": s.loser_score,
                "winner_started": s.winner_started,
            }
            for s in slips.order_by("round", "pk")
        ]
        digest = division_digest(d)
        digests[d.public_id] = digest
        divisions.append(
            {
                "division": d.public_id,
                "name": d.name,
                "digest": digest,
                "entrants": entrants,
                "games": games,
            }
        )
    document = {
        "schema": SCHEMA,
        "source": {"system": "baxter", "tournament": tournament.public_id},
        "submitted_by": getattr(user, "username", "") or "",
        "tournament": {
            "name": tournament.name,
            "location": tournament.location,
            "start_date": tournament.start_date.isoformat(),
            "end_date": (tournament.end_date or tournament.start_date).isoformat(),
            "director": tournament.director,
        },
        "divisions": divisions,
    }
    if note.strip():
        document["note"] = note.strip()[:500]
    return document, digests


def changed_since_submitted(submission):
    """Division names whose results moved after ``submission`` was made."""
    divisions = {d.public_id: d for d in public_divisions(submission.tournament)}
    return sorted(
        divisions[pid].name if pid in divisions else pid
        for pid in set(divisions) | set(submission.digests)
        if pid not in divisions
        or pid not in submission.digests
        or division_digest(divisions[pid]) != submission.digests[pid]
    )


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def submission_configured() -> bool:
    return bool(settings.SUBMISSION_API_URL and settings.SUBMISSION_API_TOKEN)


def _request(url, token, body=None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SubmissionTransportError(
                "The CoCo ratings database refused Baxter's credentials."
            ) from None
        if exc.code == 400:
            detail = ""
            try:
                detail = json.loads(exc.read()).get("error", "")
            except ValueError:
                pass
            detail = detail.strip().rstrip(".")
            raise SubmissionRefused(
                f"{detail}." if detail else "The submission could not be read."
            ) from None
        raise SubmissionTransportError(
            f"The CoCo ratings database returned {exc.code} {exc.reason}."
        ) from None
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise SubmissionTransportError(
            f"Could not reach the CoCo ratings database: {reason}."
        ) from None


def _absorb(submission, answer):
    """Take cocodb's account of a submission onto ours."""
    submission.remote_id = answer.get("id", submission.remote_id)
    submission.status = answer.get("status", submission.status)
    submission.problems = answer.get("problems", [])
    submission.reject_reason = answer.get("reject_reason", "")
    if answer.get("id_map"):
        submission.id_map = answer["id_map"]
    submission.error = ""


def send(submission):
    """POST a queued submission. Records the outcome; raises nothing expected."""
    try:
        answer = _request(
            settings.SUBMISSION_API_URL,
            settings.SUBMISSION_API_TOKEN,
            body=submission.document,
        )
    except SubmissionRefused as exc:
        submission.status = RatingSubmission.REFUSED
        submission.error = str(exc)
        submission.save()
        return False
    except SubmissionTransportError as exc:
        submission.error = str(exc)
        submission.save()
        return False
    _absorb(submission, answer)
    submission.save()
    return True


def poll(submission):
    """Refresh an open submission from cocodb. Records the outcome."""
    url = f"{settings.SUBMISSION_API_URL.rstrip('/')}/{submission.remote_id}/"
    try:
        answer = _request(url, settings.ROSTER_API_TOKEN)
    except SubmissionTransportError as exc:
        submission.error = str(exc)
        submission.save()
        return False
    _absorb(submission, answer)
    submission.save()
    return True


def submit(tournament, user, note=""):
    """Create and send a submission. Returns it, sent or queued."""
    document, digests = build_document(tournament, user, note)
    submission = RatingSubmission.objects.create(
        tournament=tournament, submitted_by=user, document=document, digests=digests
    )
    if submission_configured():
        send(submission)
    else:
        submission.error = "Submission to the CoCo ratings database is not configured."
        submission.save()
    return submission


# ---------------------------------------------------------------------------
# The id map
# ---------------------------------------------------------------------------


def apply_id_map(submission, actor=None):
    """Give each guest the number cocodb staff decided. Idempotent.

    A guest whose new number Baxter already has (an existing player, or one a
    roster pull has since brought in) is *merged* into that player; otherwise
    the guest is *renumbered*, and the next roster pull fills in their data.
    Both are logged in every tournament the guest played.
    """
    from .player_merge import merge_guest
    from .roster_import import renumber_player

    applied = []
    with transaction.atomic():
        for guest_number, number in sorted(submission.id_map.items()):
            guest = Player.objects.filter(player_number=guest_number).first()
            if guest is None:
                continue  # already applied, or merged by hand since
            target = Player.objects.filter(player_number=number).first()
            if target is not None:
                merge_guest(guest, target, actor=actor)
            else:
                renumber_player(guest, number, actor=actor)
                Player.objects.filter(pk=guest.pk).update(is_provisional=False)
            applied.append(f"{guest.name}: {guest_number} -> {number}")
        submission.id_map_applied = True
        submission.save(update_fields=["id_map_applied"])
    return applied


# ---------------------------------------------------------------------------
# The sync's part
# ---------------------------------------------------------------------------


def sync_submissions(record):
    """Send what is queued, poll what is open, apply new id maps.

    Notes land on the sync ``record`` (unsaved), one line per submission that
    did something, so an unattended run leaves a legible account.
    """
    if not submission_configured():
        return
    notes = []
    for s in RatingSubmission.objects.exclude(status__in=RatingSubmission.FINAL):
        before = s.status
        ok = send(s) if s.remote_id is None else poll(s)
        if not ok:
            notes.append(f"{s.tournament.name}: {s.error}")
            continue
        if s.status != before:
            notes.append(f"{s.tournament.name}: {s.get_status_display().lower()}")
        if s.id_map and not s.id_map_applied:
            for line in apply_id_map(s):
                notes.append(f"{s.tournament.name}: {line}")
    record.submission_notes = notes
