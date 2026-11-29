"""The public API's documents: what a logged-out visitor can see, as JSON.

Pure builders returning plain dicts (plans/PLAN_PUBLIC_API.md); the views in
``api_views.py`` only parse parameters and serialize. Every field is named here
on purpose, never by serializing a model, so a private field added later
(``paid``, ``payment_note``, an email) cannot leak by default. Tests pin each
document's exact keys.

What is public is decided once, in ``public_tournaments`` and
``public_divisions``: never a test or what-if tournament (``is_fake``), never a
test or deleted division. Ids are public ids, never database keys.
"""

import hashlib
import json
from datetime import UTC

from django.conf import settings
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from .live_ratings import project_ratings
from .models import BYE_PLAYER_NUMBER, Player, RoundPairings, Tournament
from .pairing.base import PairingData, standings_after_round

SCHEMA_INDEX = "baxter.tournaments/1"
SCHEMA_TOURNAMENT = "baxter.tournament/1"
SCHEMA_PLAYERS = "baxter.players/1"

UPCOMING, IN_PROGRESS, FINISHED = "upcoming", "in_progress", "finished"
OFFICIAL, PROJECTED, PARTIAL = "official", "projected", "partial"


def _end_date(tournament):
    """The last day; a one-day event (no end date) ends on its start date."""
    return (tournament.end_date or tournament.start_date).isoformat()


def _stamp(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


# ---------------------------------------------------------------------------
# What is public
# ---------------------------------------------------------------------------


def public_tournaments():
    """Every tournament the API may show, annotated with ``last_modified``.

    ``last_modified`` is the latest of its last event (every state change goes
    through one) and its official ratings last changing (the mirror moves
    without an event), falling back to the row's own ``updated_at``. It
    over-reports (a draft regenerate moves it too), which costs a consumer a
    304, never a stale copy.
    """
    return (
        Tournament.objects.filter(is_fake=False)
        .annotate(
            last_event=Max("events__created_at"),
            last_official=Max("divisions__official_ratings__updated_at"),
        )
        .order_by("-start_date", "name")
    )


def last_modified(tournament):
    return max(
        t
        for t in (
            getattr(tournament, "last_event", None),
            getattr(tournament, "last_official", None),
            tournament.updated_at,
        )
        if t is not None
    )


def public_divisions(tournament):
    return list(tournament.divisions.filter(is_test=False).order_by("name"))


def tournament_status(tournament, divisions):
    """``upcoming``, ``in_progress`` or ``finished``.

    Upcoming until a round is published. Finished when every division has
    played all its scheduled rounds and every published round is finished,
    **or** when the director has submitted it for rating, which is their own
    statement that it is over (an event cut short never plays its last
    rounds). "Every published round finished" alone is not enough: between
    rounds of a live event, that is true until the next round is published.
    """
    published, complete = False, True
    for d in divisions:
        statuses = list(
            d.round_pairings_set.exclude(status=RoundPairings.DRAFT).values_list(
                "status", flat=True
            )
        )
        published = published or bool(statuses)
        scheduled = len(d.configured_round_numbers(default=[]))
        finished = statuses.count(RoundPairings.FINISHED)
        if not statuses or finished != len(statuses) or finished < scheduled:
            complete = False
    if not published:
        return UPCOMING
    if complete or tournament.rating_submissions.exists():
        return FINISHED
    return IN_PROGRESS


def _official(division):
    """The division's official ratings mirror, if cocodb has rated it."""
    official = getattr(division, "official_ratings", None)
    return official if official is not None and official.is_rated else None


def ratings_summary(divisions):
    """``official`` when every division is, ``partial`` when some are, else
    ``projected``."""
    rated = [_official(d) is not None for d in divisions]
    if rated and all(rated):
        return OFFICIAL
    return PARTIAL if any(rated) else PROJECTED


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------


def tournament_index(
    build_url, start_after=None, start_before=None, modified_since=None
):
    """``baxter.tournaments/1``: the public tournaments, filtered.

    ``build_url(path)`` makes an absolute URL (the request's
    ``build_absolute_uri``), so the document names its own links.
    """
    tournaments = public_tournaments()
    if start_after:
        tournaments = tournaments.filter(start_date__gte=start_after)
    if start_before:
        tournaments = tournaments.filter(start_date__lte=start_before)
    if modified_since:
        tournaments = tournaments.filter(
            Q(last_event__gt=modified_since)
            | Q(last_official__gt=modified_since)
            | Q(updated_at__gt=modified_since)
        )
    rows = []
    for t in tournaments:
        divisions = public_divisions(t)
        rows.append(
            {
                "id": t.public_id,
                "name": t.name,
                "location": t.location,
                "start_date": t.start_date.isoformat(),
                "end_date": _end_date(t),
                "status": tournament_status(t, divisions),
                "ratings": ratings_summary(divisions),
                "last_modified": _stamp(last_modified(t)),
                "url": build_url(reverse("api_v1:tournament", args=[t.public_id])),
                "html_url": build_url(t.get_absolute_url()),
            }
        )
    return {
        "schema": SCHEMA_INDEX,
        "generated_at": _stamp(timezone.now()),
        "tournaments": rows,
    }


# ---------------------------------------------------------------------------
# One tournament
# ---------------------------------------------------------------------------


def _played_through(division):
    """Results count up to the last round with a game actually played, as the
    standings page counts them: a bye printed for a future round is not a
    result yet."""
    return division.current_round()


def _game(slip):
    """One result slip, once: ``first`` is whoever started."""
    winner_bye = slip.winner.player.is_bye
    loser_bye = slip.loser.player.is_bye
    kind = "bye" if loser_bye else "forfeit" if winner_bye else "played"

    def side(entrant, score):
        if entrant.player.is_bye:
            return {"player": None, "score": 0}
        return {"player": entrant.player.player_number, "score": score}

    winner = side(slip.winner, slip.winner_score)
    loser = side(slip.loser, slip.loser_score)
    first, second = (winner, loser) if slip.winner_started else (loser, winner)
    if kind != "played":
        # The real player first, whatever the slip says about starting.
        first, second = (winner, loser) if kind == "bye" else (loser, winner)
    game = {"round": slip.round, "kind": kind, "first": first, "second": second}
    pairing = slip.pairing
    if pairing is not None and pairing.series_id:
        game["playoff"] = {
            "series": pairing.series.key,
            "position": pairing.series.position,
            "game": pairing.game_number,
        }
    return game


def _division(division):
    through = _played_through(division)
    slips = list(
        division.result_slips.filter(round__lte=through)
        .select_related("winner__player", "loser__player", "pairing__series")
        .order_by("round", "pk")
    )
    unplayed = {}  # player number -> {"byes": n, "forfeits": n}
    for s in slips:
        if s.loser.player.is_bye:
            unplayed.setdefault(s.winner_key, {"byes": 0, "forfeits": 0})["byes"] += 1
        elif s.winner.player.is_bye:
            unplayed.setdefault(s.loser_key, {"byes": 0, "forfeits": 0})[
                "forfeits"
            ] += 1

    entrants = {e.key: e for e in division.entrants.select_related("player")}

    # Official once cocodb has rated it (the mirror), projected until then.
    # Pre-rating (the seed) is a fact either way; was_unrated comes from the
    # projection in both modes, since the official record has no such flag.
    projections = project_ratings(division)
    official = _official(division)
    official_rows = (
        {r.player_number: r for r in official.results.all()} if official else {}
    )
    if official:
        ratings_block = {
            "status": OFFICIAL,
            "source": official.filename,
            "url": f"{settings.PLAYERDB_URL.rstrip('/')}/ratings/tournament/"
            f"{official.filename}/",
        }
    else:
        ratings_block = {"status": PROJECTED}
    standings = standings_after_round(
        PairingData.for_division(division), through, include_dropped=True
    )
    players = []
    for rank, p in enumerate(
        (p for p in standings if p.key.casefold() != BYE_PLAYER_NUMBER.casefold()),
        start=1,
    ):
        e = entrants.get(p.key)
        counts = unplayed.get(p.key, {"byes": 0, "forfeits": 0})
        players.append(
            {
                "rank": rank,
                "seed": e.number if e else None,
                "player": p.key,
                "name": e.player.name if e else p.name,
                "provisional": bool(e and e.player.is_provisional),
                "withdrawn": bool(e and e.dropped),
                "wins": p.wins,
                "losses": p.losses,
                "ties": p.ties,
                "byes": counts["byes"],
                "forfeits": counts["forfeits"],
                "spread": p.spread,
                "pre_rating": e.rating if e else None,
                "rating_source": e.rating_source if e else "",
                **_player_ratings(
                    projections.get(p.key), official_rows.get(p.key), official
                ),
            }
        )
    finished = division.round_pairings_set.filter(status=RoundPairings.FINISHED)
    return {
        "id": division.public_id,
        "name": division.name,
        "ratings": ratings_block,
        "rounds_scheduled": len(division.configured_round_numbers(default=[])),
        "rounds_completed": finished.count(),
        "players": players,
        "games": [_game(s) for s in slips],
    }


def _player_ratings(projection, official_row, official):
    if official:
        row = {
            "official_pre_rating": official_row.old_rating if official_row else None,
            "post_rating": official_row.new_rating if official_row else None,
            "performance_rating": official_row.performance if official_row else None,
        }
    else:
        row = {
            "post_rating": projection.new_rating if projection else None,
            "performance_rating": projection.performance if projection else None,
        }
    row["was_unrated"] = bool(projection and projection.was_unrated)
    return row


def tournament_document(tournament):
    """``baxter.tournament/1`` for a tournament from ``public_tournaments()``."""
    divisions = public_divisions(tournament)
    built = [_division(d) for d in divisions]
    entrants = {p["player"] for d in built for p in d["players"]}
    return {
        "schema": SCHEMA_TOURNAMENT,
        "generated_at": _stamp(timezone.now()),
        "id": tournament.public_id,
        "name": tournament.name,
        "location": tournament.location,
        "start_date": tournament.start_date.isoformat(),
        "end_date": _end_date(tournament),
        "director": tournament.director,
        "status": tournament_status(tournament, divisions),
        "ratings": ratings_summary(divisions),
        "last_modified": _stamp(last_modified(tournament)),
        "entrant_count": len(entrants),
        "division_count": len(built),
        "divisions": built,
    }


# ---------------------------------------------------------------------------
# Players
# ---------------------------------------------------------------------------


def public_players():
    """Every numbered player, and the guests who played in a public
    tournament. Never the bye, and never a guest who exists only in a test or
    what-if tournament: a public directory must not list made-up people."""
    guests_in_public = Q(
        entries__division__tournament__is_fake=False,
        entries__division__is_test=False,
        entries__division__is_deleted=False,
    )
    return (
        Player.objects.filter(is_bye=False)
        .filter(Q(is_provisional=False) | (Q(is_provisional=True) & guests_in_public))
        .distinct()
        .order_by("player_number")
    )


def players_document():
    """``baxter.players/1``: the player directory, from the roster mirror.

    ``rating`` is the official CoCo rating (null when the player has none: the
    table stores 0 for that). City, state and country are not here: they live
    only in the ratings database's private details.
    """
    return {
        "schema": SCHEMA_PLAYERS,
        "generated_at": _stamp(timezone.now()),
        "players": [
            {
                "player_number": p.player_number,
                "name": p.name,
                "provisional": p.is_provisional,
                "rating": p.rating or None,
                "deviation": p.deviation,
                "career_games": p.career_games,
                "last_played": p.last_played.isoformat() if p.last_played else None,
                "wespa_rating": p.wespa_rating,
            }
            for p in public_players()
        ],
    }


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------


def etag(doc):
    """A strong ETag over the document *without* ``generated_at``, the one
    field that changes on every request: the same rule cocodb's feeds use."""
    content = {k: v for k, v in doc.items() if k != "generated_at"}
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return f'"{digest[:32]}"'
