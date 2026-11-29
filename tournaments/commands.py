"""The command hub.

Commands are the only functions that mutate tournament state, each wrapped in
``@records_event`` so the mutation and its log entry commit together. Most
command *bodies* live in their natural domain modules (fixed_pairings.py,
generate_pairings.py, …); this module holds the registry, the CRUD commands that
have no other home (tournament/division lifecycle), and imports of the domain
modules so their decorators register on load.

Every command has the signature ``(tournament, actor, payload) -> EventResult``.
The payload is natural-key based (names, not pks) so it survives replay into a
fresh database.
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.db.models import Q

from tournaments.events import EventResult, command_context, records_event
from tournaments.models import (
    DEFAULT_TIME_ZONE,
    DIVISION_ID_PREFIX,
    TOURNAMENT_ID_PREFIX,
    Division,
    DivisionSettings,
    ResultSlip,
    Tournament,
    claim_public_id,
    default_cop_config,
)
from tournaments.playoff import refresh_after_results

# Imported for its @records_event side effect: the start-correction command lives
# with the policy it enforces, but has to be registered before a replay can
# dispatch it.
from tournaments import starts  # noqa: F401

User = get_user_model()


def _resolve_editors(usernames):
    return list(User.objects.filter(username__in=usernames))


def _apply_seed(division, payload):
    """Ensure the division's settings (hence pairing_seed) exist, and reconcile
    the seed with the payload.

    A fresh division draws a random seed; record it so a replay reproduces the
    same random-strategy pairings. A replayed division carries the seed in its
    payload; set it explicitly. Returns the (possibly seed-augmented) payload.
    """
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    seed = payload.get("pairing_seed")
    if seed is None:
        return {**payload, "pairing_seed": settings_obj.pairing_seed}
    if settings_obj.pairing_seed != seed:
        settings_obj.pairing_seed = seed
        settings_obj.save(update_fields=["pairing_seed"])
    return payload


# ---------------------------------------------------------------------------
# Tournament lifecycle
# ---------------------------------------------------------------------------


def _optional_date(value):
    return date.fromisoformat(value) if value else None


@records_event("tournament_created")
def create_tournament(tournament, actor, payload):
    """payload: {name, location, start_date (ISO), end_date (ISO or null),
    director, time_zone, editors: [username], is_fake, public_id,
    default_division: {name, pairing_seed, public_id}}. end_date and director
    are absent from payloads logged before they existed.
    ``actor`` becomes the owner. ``is_fake`` marks a sandbox tournament (e.g. a
    what-if import).

    The public ids are minted here when the caller gives none and written back
    into the payload, like the pairing seed, so replay recreates the same ids.
    Payloads logged before ids existed mint fresh ones on replay."""
    t = Tournament.objects.create(
        public_id=claim_public_id(
            Tournament, TOURNAMENT_ID_PREFIX, payload.get("public_id")
        ),
        name=payload["name"],
        location=payload["location"],
        start_date=date.fromisoformat(payload["start_date"]),
        end_date=_optional_date(payload.get("end_date")),
        director=payload.get("director", ""),
        owner=actor,
        is_fake=payload.get("is_fake", False),
        # Absent from payloads written before tournaments had a zone.
        time_zone=payload.get("time_zone", DEFAULT_TIME_ZONE),
    )
    editors = set(_resolve_editors(payload.get("editors", [])))
    editors.add(actor)
    t.editors.set(editors)

    # Every tournament starts with one division. Record its name + seed so a
    # replay reproduces it identically.
    default = dict(payload.get("default_division") or {})
    div = Division.objects.create(
        tournament=t,
        name=default.get("name", "Division 1"),
        public_id=claim_public_id(
            Division, DIVISION_ID_PREFIX, default.get("public_id")
        ),
    )
    default = {
        **default,
        "name": div.name,
        "public_id": div.public_id,
        **_apply_seed(div, default),
    }
    out_payload = {**payload, "public_id": t.public_id, "default_division": default}
    return EventResult(payload=out_payload, tournament=t, result=t)


@records_event("tournament_updated")
def update_tournament(tournament, actor, payload):
    """payload: {name, location, start_date (ISO), end_date, director, time_zone,
    editors: [username]}. An update logged before end_date and director
    existed leaves them alone."""
    tournament.name = payload["name"]
    tournament.location = payload["location"]
    tournament.start_date = date.fromisoformat(payload["start_date"])
    if "end_date" in payload:
        tournament.end_date = _optional_date(payload["end_date"])
    if "director" in payload:
        tournament.director = payload["director"]
    # An update logged before tournaments had a zone leaves it alone.
    tournament.time_zone = payload.get("time_zone", tournament.time_zone)
    tournament.save()
    editors = set(_resolve_editors(payload.get("editors", [])))
    editors.add(tournament.owner)
    tournament.editors.set(editors)
    return EventResult(payload=payload, tournament=tournament, result=tournament)


def delete_tournament(tournament, actor, payload):
    """Hard delete: the tournament and everything under it (divisions, entrants,
    results, pairings, playoffs, its event log) by cascade, plus the guests it
    leaves orphaned. Returns the names of the guests removed.

    Can't record an event — a tournament_deleted row would cascade away with
    the tournament — so this runs in a command context (for the write guard)
    without logging; the view records it in the admin log instead, with a copy
    of the event log.

    A guest is a provisional player (a ``T-`` number the central database has
    never seen), minted at this tournament's registration desk. Once its last
    entrant anywhere is gone it is a row nobody can reach and the next roster
    pull would offer for confirmation, so it goes too. Numbered players are the
    central database's and are never deleted here.
    """
    from django.db import transaction

    from tournaments.models import Entrant, Player

    guest_ids = set(
        Entrant.all_objects.filter(
            division__tournament=tournament,
            player__is_provisional=True,
            player__is_bye=False,
        ).values_list("player_id", flat=True)
    )
    with transaction.atomic(), command_context():
        tournament.delete()
        orphans = Player.objects.filter(pk__in=guest_ids, entries__isnull=True)
        removed = sorted(orphans.values_list("name", flat=True))
        orphans.delete()
    return removed


# ---------------------------------------------------------------------------
# Division lifecycle
# ---------------------------------------------------------------------------


@records_event("division_created")
def create_division(tournament, actor, payload):
    """payload: {name, is_test, pairing_seed, public_id}. The public id is
    minted when absent and written back, as in ``create_tournament``."""
    div = Division.objects.create(
        tournament=tournament,
        name=payload["name"],
        is_test=payload.get("is_test", False),
        public_id=claim_public_id(
            Division, DIVISION_ID_PREFIX, payload.get("public_id")
        ),
    )
    out_payload = {**_apply_seed(div, payload), "public_id": div.public_id}
    return EventResult(payload=out_payload, division=div, result=div)


@records_event("division_renamed")
def rename_division(tournament, actor, payload):
    """payload: {old_name, new_name}."""
    div = Division.objects.get(tournament=tournament, name=payload["old_name"])
    div.name = payload["new_name"]
    div.save(update_fields=["name", "slug"])
    return EventResult(payload=payload, division=div, result=div)


@records_event("division_deleted")
def delete_division(tournament, actor, payload):
    """payload: {name}. Soft delete."""
    div = Division.objects.get(tournament=tournament, name=payload["name"])
    div.soft_delete()
    return EventResult(payload=payload, division=div, result=div)


@records_event("division_restored")
def restore_division(tournament, actor, payload):
    """payload: {name}. Restore a soft-deleted division."""
    div = Division.all_objects.get(tournament=tournament, name=payload["name"])
    div.restore()
    return EventResult(payload=payload, division=div, result=div)


# ---------------------------------------------------------------------------
# Publishing (thin adapters over generate_pairings; the bodies stay there)
# ---------------------------------------------------------------------------


def _division(tournament, name):
    return Division.objects.get(tournament=tournament, name=name)


def _invalidate_drafts(division):
    """Drop draft rounds paired around a field that has since changed.

    Drafts are derived (and outside the digest), so deleting them is safe inside
    a command; the lazy Pair Rounds render re-pairs, and replay regenerates
    before every publish. Regenerating here instead would let a PairingError
    abort an unrelated change.
    """
    from tournaments.models import RoundPairings

    division.round_pairings_set.filter(status=RoundPairings.DRAFT).delete()


def _publish(division, rounds, payload):
    """Publish, recording what went out; or, replaying, put back what did.

    A published round is a printed board, so the event records its rows
    (``pairings``) and replay installs them rather than asking today's engine
    — otherwise every engine bug fix would silently rewrite old tournaments on
    replay. See ``generate_pairings.install_published``.

    A payload without ``pairings`` is either a live publish or one logged before
    publishes were recorded (only in tournaments that had already finished;
    they were not backfilled); both publish the drafts as they stand (replay
    regenerates them first), and the returned payload records the result.
    """
    from tournaments.generate_pairings import (
        install_published,
        publish_rounds,
        published_rows,
        regenerate_pairings,
    )
    from tournaments.pairing.base import PairingError

    recorded = payload.get("pairings")
    if recorded is None:
        published = publish_rounds(division, rounds)
    else:
        # Regenerate first: it syncs a playoff's series rows, which recorded
        # playoff games point at, and it is what drift is measured against.
        # An engine that can no longer pair this position is drift too, not a
        # reason to lose the record of what was published.
        try:
            regenerate_pairings(division)
        except PairingError:
            pass
        install_published(division, recorded)
        published = publish_rounds(
            division, [int(r) for r in recorded], regenerate=False
        )
    return published, {
        **payload,
        "pairings": recorded
        if recorded is not None
        else published_rows(division, published),
    }


@records_event("rounds_published")
def publish_all_rounds(tournament, actor, payload):
    """payload: {division} -> recorded {division, rounds, pairings}.

    Publishes every draft round; records which, and what they held.
    """
    division = _division(tournament, payload["division"])
    published, out = _publish(division, None, payload)
    out = {**out, "rounds": published}
    return EventResult(
        payload=out, division=division, result=published, record=bool(published)
    )


@records_event("round_published")
def publish_round(tournament, actor, payload):
    """payload: {division, round} -> recorded {division, round, pairings}."""
    division = _division(tournament, payload["division"])
    published, out = _publish(division, [payload["round"]], payload)
    return EventResult(
        payload=out, division=division, result=published, record=bool(published)
    )


@records_event("round_unpublished")
def unpublish_round(tournament, actor, payload):
    """payload: {division, round}."""
    from tournaments.generate_pairings import unpublish_rounds

    division = _division(tournament, payload["division"])
    unpublished = unpublish_rounds(division, [payload["round"]])
    return EventResult(
        payload=payload, division=division, result=unpublished, record=bool(unpublished)
    )


@records_event("round_reset")
def reset_round(tournament, actor, payload):
    """Explicitly discard a round's results and boards, retaining its schedule."""
    from tournaments.generate_pairings import reset_round_pairings

    division = _division(tournament, payload["division"])
    reset = reset_round_pairings(division, payload["round"])
    refresh_after_results(division)
    return EventResult(
        payload=payload, division=division, result=reset, record=bool(reset)
    )


# ---------------------------------------------------------------------------
# Fixed pairings (thin adapters; pk args translated to/from player numbers)
# ---------------------------------------------------------------------------


def _entrant(division, key):
    """The entrant a payload's player *number* refers to.

    Payloads are pk-free so they replay into a fresh database, but they are not
    name-keyed: two entrants may share a name, and a payload that named one of
    them would be ambiguous forever after. See plans/PLAN_PLAYER_IDENTITY.md.
    """
    return division.entrants.get(player__player_number=key)


def _fixture_entrant(division, key):
    """Like ``_entrant``, but a fixed pairing may also name the bye — a director
    deciding who sits out an odd round. Created on demand, as replay does."""
    from tournaments.models import is_reserved_player_number

    if is_reserved_player_number(key):
        return division.bye_entrant()
    return _entrant(division, key)


class StartFixError(ValueError):
    """A playoff start that cannot be fixed (shown to the director)."""


def _fixable_playoff(division, payload):
    """The division's playoff, refusing a fix that could no longer take effect:
    a published board is printed, and its start is what it is."""
    from tournaments.models import RoundPairings
    from tournaments.playoff import playoff_for

    playoff = playoff_for(division)
    if playoff is None:
        raise StartFixError("This division has no playoff.")
    if payload["first"] == payload["second"]:
        raise StartFixError("A game needs two different players.")
    printed = (
        division.round_pairings_set.filter(round=payload["round"])
        .exclude(status=RoundPairings.DRAFT)
        .exists()
    )
    if printed:
        raise StartFixError(
            f"Round {payload['round']} is already published; its starts are on the boards."
        )
    return playoff


@records_event("playoff_start_fixed")
def fix_playoff_start(tournament, actor, payload):
    """payload: {division, round, first, second} — players by number: ``first``
    starts against ``second`` in that round's playoff game.

    The director's override of the starts rule, on a game not yet published:
    every redraw orients it so (``generate_pairings``), and once it is
    published the board owns the start like any other. Drafts are dropped so
    the next render redraws with it.
    """
    division = _division(tournament, payload["division"])
    playoff = _fixable_playoff(division, payload)
    _entrant(division, payload["first"])
    _entrant(division, payload["second"])
    pair = {payload["first"], payload["second"]}
    kept = [
        fix
        for fix in playoff.fixed_starts
        if not (fix[0] == payload["round"] and {fix[1], fix[2]} == pair)
    ]
    playoff.fixed_starts = kept + [
        [payload["round"], payload["first"], payload["second"]]
    ]
    playoff.save(update_fields=["fixed_starts"])
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=playoff)


@records_event("playoff_start_unfixed")
def unfix_playoff_start(tournament, actor, payload):
    """payload: {division, round, first, second} — hand that game's start back
    to the starts rule."""
    division = _division(tournament, payload["division"])
    playoff = _fixable_playoff(division, payload)
    pair = {payload["first"], payload["second"]}
    kept = [
        fix
        for fix in playoff.fixed_starts
        if not (fix[0] == payload["round"] and {fix[1], fix[2]} == pair)
    ]
    if len(kept) == len(playoff.fixed_starts):
        return EventResult(
            payload=payload, division=division, result=playoff, record=False
        )
    playoff.fixed_starts = kept
    playoff.save(update_fields=["fixed_starts"])
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=playoff)


@records_event("fixed_pairing_added")
def add_fixed_pairing_cmd(tournament, actor, payload):
    """payload: {division, round, player1, player2} — players by number."""
    from tournaments.fixed_pairings import add_fixed_pairing

    division = _division(tournament, payload["division"])
    e1 = _fixture_entrant(division, payload["player1"])
    e2 = _fixture_entrant(division, payload["player2"])
    ok, error = add_fixed_pairing(division, payload["round"], e1.pk, e2.pk)
    return EventResult(
        payload=payload, division=division, result=(ok, error), record=ok
    )


@records_event("fixed_pairing_removed")
def remove_fixed_pairing_cmd(tournament, actor, payload):
    """payload: {division, round, player1, player2} — players by number."""
    from tournaments.fixed_pairings import remove_fixed_pairing
    from tournaments.models import FixedPairing

    division = _division(tournament, payload["division"])
    e1 = _fixture_entrant(division, payload["player1"])
    e2 = _fixture_entrant(division, payload["player2"])
    fp = (
        FixedPairing.objects.filter(division=division, round_number=payload["round"])
        .filter(Q(entrant1=e1, entrant2=e2) | Q(entrant1=e2, entrant2=e1))
        .first()
    )
    if fp is None:
        return EventResult(payload=payload, result=(False, None), record=False)
    ok, error = remove_fixed_pairing(division, fp.pk)
    return EventResult(
        payload=payload, division=division, result=(ok, error), record=ok
    )


# ---------------------------------------------------------------------------
# Single result entry (ResultSlipCreateView; the form only validates now)
# ---------------------------------------------------------------------------


def _find_pairing(division, round_number, first_key, second_key):
    keys = {first_key, second_key}
    for p in division.pairings.filter(round=round_number).select_related(
        "first__player", "second__player"
    ):
        if {p.first.key, p.second.key} == keys:
            return p
    return None


def _write_result(division, pairing, payload, instance):
    winner = (
        pairing.first
        if pairing.first.key == payload["winner_player"]
        else pairing.second
    )
    loser = pairing.second if winner.pk == pairing.first_id else pairing.first
    fields = dict(
        division=division,
        round=pairing.round,
        pairing=pairing,
        winner=winner,
        winner_score=payload["winner_score"],
        loser=loser,
        loser_score=payload["loser_score"],
        winner_started=winner.pk == pairing.first_id,
    )
    if instance is not None:
        for name, value in fields.items():
            setattr(instance, name, value)
        instance.save()
        slip = instance
    else:
        slip = ResultSlip.objects.create(**fields)
    # Recompute round status inside the command so the recorded digest reflects
    # it (a replay must see the same status). Same for retiring the playoff games
    # this result may just have made unnecessary.
    if pairing.round_pairings_id:
        pairing.round_pairings.update_status()
    refresh_after_results(division)
    return slip


@records_event("result_added")
def add_result(tournament, actor, payload):
    """payload: {division, round, first_player, second_player, winner_player,
    winner_score, loser_score} — players by number. Records a new game result."""
    division = _division(tournament, payload["division"])
    pairing = _find_pairing(
        division, payload["round"], payload["first_player"], payload["second_player"]
    )
    slip = _write_result(division, pairing, payload, instance=None)
    return EventResult(payload=payload, division=division, result=slip)


@records_event("result_edited")
def edit_result(tournament, actor, payload):
    """payload as add_result. Updates the pairing's existing slip in place."""
    division = _division(tournament, payload["division"])
    pairing = _find_pairing(
        division, payload["round"], payload["first_player"], payload["second_player"]
    )
    instance = getattr(pairing, "result", None)
    slip = _write_result(division, pairing, payload, instance=instance)
    return EventResult(payload=payload, division=division, result=slip)


# ---------------------------------------------------------------------------
# Settings, bulk import, simulation
# ---------------------------------------------------------------------------


@records_event("division_settings_saved")
def save_settings(tournament, actor, payload):
    """payload: {division, blocks}. round_pairings are derived from the blocks.

    The absence settings are *not* here: they have their own command, so this
    one stays the schedule's writer and nothing has to send a whole block list
    to change how a withdrawal is scored (`forfeits.save_absence_settings`).

    The first COP schedule seeds the default COP config, and the recorded
    payload carries it as ``seeded_cop_config``: cop_config is in the digest, so
    replay has to write the value that was seeded, not whatever the defaults
    have since become. A payload from before v3 has it filled in on read with
    the defaults of its day (``replay.SCHEMA_UPGRADES``).
    """
    from tournaments.pairing.round_pairing import RP, blocks_to_round_pairings

    division = _division(tournament, payload["division"])
    blocks = payload["blocks"]
    round_pairings = [rp.to_dict() for rp in blocks_to_round_pairings(blocks)]
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.pairing_blocks = blocks
    settings_obj.round_pairings = round_pairings
    update_fields = ["pairing_blocks", "round_pairings"]
    if not settings_obj.cop_config and any(
        pairing["pairing"] == str(RP.COP) for pairing in round_pairings
    ):
        seeded = payload.get("seeded_cop_config") or default_cop_config()
        settings_obj.cop_config = seeded
        update_fields.append("cop_config")
        payload = {**payload, "seeded_cop_config": seeded}
    settings_obj.save(update_fields=update_fields)
    # Drafts paired under the old schedule must not outlive it: if the new one
    # cannot be paired, regeneration rolls back and would leave them on the
    # Pair Rounds tab, publishable as if the new schedule had produced them.
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=settings_obj)


@records_event("division_games_per_day_saved")
def save_games_per_day(tournament, actor, payload):
    """payload: {division, games_per_day} — how the round tabs group into days."""
    division = _division(tournament, payload["division"])
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.games_per_day = payload["games_per_day"]
    settings_obj.save(update_fields=["games_per_day"])
    return EventResult(payload=payload, division=division, result=settings_obj)


@records_event("division_cop_config_saved")
def save_cop_config(tournament, actor, payload):
    """payload: {division, cop_config} — COP's prize/tuning config for the division."""
    division = _division(tournament, payload["division"])
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.cop_config = payload["cop_config"]
    settings_obj.save(update_fields=["cop_config"])
    # A COP draft was paired under the old prizes and tuning.
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=settings_obj)


# ---------------------------------------------------------------------------
# Playoffs
# ---------------------------------------------------------------------------

# The playoff's whole recorded intent. Everything else about a bracket — who
# meets whom, series scores, which games are still needed, final placements — is
# derived from this plus the division's results, so these three commands are the
# only playoff events the log ever carries.


def _seeds_with_keys(division, seeds):
    """Seed entries guaranteed to carry a ``key``.

    A payload written before the bracket keyed on player numbers has only
    ``player``. Resolving it by name is exact for those payloads — the schema
    they were written under enforced globally unique names — and is the one
    place that assumption is relied on.
    """
    by_name = None
    out = []
    for seed in seeds:
        if seed.get("key"):
            out.append(seed)
            continue
        if by_name is None:
            by_name = {
                e.player.name: e.player.player_number
                for e in division.entrants.select_related("player")
            }
        out.append({**seed, "key": by_name.get(seed["player"], seed["player"])})
    return out


def _playoff_payload(seeds, payload):
    """Normalize a create/update payload into a PlayoffConfig, or raise."""
    from tournaments.playoff import PlayoffConfig, validate_config

    config = PlayoffConfig(
        qualification_round=int(payload["qualification_round"]),
        qualifier_count=int(payload["qualifier_count"]),
        timing=payload["timing"],
        stage_games={k: int(v) for k, v in payload["stage_games"].items()},
        seeds=tuple(s["key"] for s in seeds),
    )
    errors = validate_config(config)
    if errors:
        raise ValueError("; ".join(errors))
    return config


def _save_playoff(division, payload):
    from tournaments.models import Playoff
    from tournaments.playoff import schedule_conflicts

    seeds = _seeds_with_keys(division, payload["seeds"])
    config = _playoff_payload(seeds, payload)
    errors = schedule_conflicts(division, config)
    if errors:
        raise ValueError("; ".join(errors))
    playoff, _ = Playoff.objects.update_or_create(
        division=division,
        defaults={
            "qualification_round": int(payload["qualification_round"]),
            "qualifier_count": int(payload["qualifier_count"]),
            "timing": payload["timing"],
            "stage_games": {k: int(v) for k, v in payload["stage_games"].items()},
            "seeds": seeds,
        },
    )
    return playoff


@records_event("playoff_created")
def create_playoff(tournament, actor, payload):
    """payload: {division, qualification_round, qualifier_count, timing,
    stage_games: {series key: games}, seeds: [{seed, key, player, wins, spread}]}.

    ``seeds`` is the confirmed qualification snapshot — the director may have
    overridden it, and freezing it here is what makes the bracket reproducible
    when two qualifiers were exactly level. ``key`` is the identity the bracket
    derives from; ``player`` rides along so the record stays readable."""
    division = _division(tournament, payload["division"])
    playoff = _save_playoff(division, payload)
    return EventResult(payload=payload, division=division, result=playoff)


@records_event("playoff_updated")
def update_playoff(tournament, actor, payload):
    """payload as create_playoff. Reconfigures a playoff that has not yet been
    played; the caller checks that no playoff game has a result."""
    division = _division(tournament, payload["division"])
    playoff = _save_playoff(division, payload)
    return EventResult(payload=payload, division=division, result=playoff)


@records_event("playoff_deleted")
def delete_playoff(tournament, actor, payload):
    """payload: {division}. Removes the playoff and its series rows; the draft
    playoff rounds regenerate away."""
    from tournaments.models import Playoff

    division = _division(tournament, payload["division"])
    deleted, _ = Playoff.objects.filter(division=division).delete()
    return EventResult(
        payload=payload, division=division, result=deleted, record=bool(deleted)
    )


@records_event("entrants_bulk_imported")
def bulk_import_entrants(tournament, actor, payload):
    """payload: {division, csv} — the raw CSV text, verbatim.

    Deliberately *not* number-keyed: the payload is the document the director
    pasted, and re-keying it would mean inventing numbers for rows that have
    none. New players are created by name and a replay resolves/creates them the
    same way, which is exactly reproducible because the CSV is byte-identical.
    Ambiguity in that CSV is the importer's problem to report, not the log's to
    hide (see phase 4)."""
    from tournaments.import_entrants import import_entrants

    division = _division(tournament, payload["division"])
    result, errors = import_entrants(division, payload["csv"])
    if errors:
        return EventResult(payload=payload, result=(None, errors), record=False)
    return EventResult(payload=payload, division=division, result=(result, errors))


@records_event("division_imported")
def import_division(tournament, actor, payload):
    """payload: a portable division (see ``whatif_import``): {name, entrants:
    [{player, rating, number}], results: [{round, winner, loser, winner_score,
    loser_score, winner_started}]}.

    Reconstructs a finished sandbox division from historical results: entrants,
    ``Pairing`` + ``ResultSlip`` rows derived from the results (a 50–0 bye
    inferred for any entrant idle in a played round), and a nominal Swiss
    schedule with every round FINISHED. The division is ``is_test`` — hidden from
    non-editors and excluded from registry export. Bye inference lives here (not
    in the parser) so a replay reproduces it. Returns an import summary.

    Name-keyed, like ``entrants_bulk_imported`` and for the same reason: the
    payload *is* the historical document, and those documents identify people by
    name because that is all they have. ``resolve_player`` mints a ``T-`` number
    for anyone new, so the sandbox division ends up number-keyed like any other
    — but the log records what was imported, not a re-keyed rewrite of it."""
    from collections import defaultdict

    from tournaments.generate_pairings import (
        BYE_LOSER_SCORE,
        absence_row,
        absence_spread,
    )
    from tournaments.grids import resolve_player
    from tournaments.models import (
        BYE_PLAYER_NAME,
        Entrant,
        Pairing,
        Player,
        RoundPairings,
    )
    from tournaments.pairing.round_pairing import blocks_to_round_pairings

    division, _ = Division.objects.get_or_create(
        tournament=tournament, name=payload["name"]
    )
    if not division.is_test:
        division.is_test = True
        division.save(update_fields=["is_test"])

    ent_by_name = {}
    created, matched = [], []
    for e in payload["entrants"]:
        exists = Player.objects.filter(name__iexact=e["player"]).exists()
        player = resolve_player(None, e["player"], e.get("rating", 0))
        (matched if exists else created).append(player.name)
        ent_by_name[e["player"]] = Entrant.enter(division, player, e["number"])

    def entrant(name):
        ent = ent_by_name.get(name)
        if ent is None:  # a result names a non-entrant — add them at the bottom
            ent = Entrant.enter(
                division, resolve_player(None, name), 1000 + len(ent_by_name)
            )
            ent_by_name[name] = ent
        return ent

    by_round = defaultdict(list)
    for r in payload["results"]:
        by_round[r["round"]].append(r)

    inferred_byes = []
    for round_num in sorted(by_round):
        rp = RoundPairings.objects.create(
            division=division, round=round_num, status=RoundPairings.FINISHED
        )
        played = set()
        games = []
        for r in by_round[round_num]:
            # A row against the bye is a bye (the real player won) or a forfeit
            # (the bye won). Only a payload that says its bye rows mean that is
            # read this way: one logged before ``bye_rows`` entered "Bye" as an
            # ordinary player, and replays as it was.
            bye_side = payload.get("bye_rows") and next(
                (
                    side
                    for side in ("winner", "loser")
                    if r[side].casefold() == BYE_PLAYER_NAME.casefold()
                ),
                None,
            )
            if bye_side:
                real = entrant(r["loser" if bye_side == "winner" else "winner"])
                bye_ent = division.bye_entrant()
                pairing = absence_row(
                    division, rp, real, forfeit=(bye_side == "winner")
                )
                w, lo = (bye_ent, real) if bye_side == "winner" else (real, bye_ent)
                ResultSlip.objects.create(
                    division=division,
                    round=round_num,
                    pairing=pairing,
                    winner=w,
                    winner_score=r["winner_score"],
                    loser=lo,
                    loser_score=r["loser_score"],
                    # The bye is the notional starter either way.
                    winner_started=(bye_side == "winner"),
                )
                played.add(real.pk)
                continue
            w, lo = entrant(r["winner"]), entrant(r["loser"])
            games.append(
                (w, lo, r["winner_score"], r["loser_score"], r["winner_started"])
            )
            played.update({w.pk, lo.pk})
        # The top game (lowest entrant number in the pair) claims board 1.
        games.sort(key=lambda g: min(g[0].number, g[1].number))
        for table, (w, lo, wscore, lscore, wstarted) in enumerate(games, start=1):
            first, second = (w, lo) if wstarted else (lo, w)
            pairing = Pairing.objects.create(
                division=division,
                round=round_num,
                round_pairings=rp,
                first=first,
                second=second,
                table=table,
            )
            ResultSlip.objects.create(
                division=division,
                round=round_num,
                pairing=pairing,
                winner=w,
                winner_score=wscore,
                loser=lo,
                loser_score=lscore,
                winner_started=wstarted,
            )
        # Infer a bye for every non-dropped entrant idle in this played round.
        bye_ent = None
        for e in list(ent_by_name.values()):
            if e.pk in played or e.dropped:
                continue
            if bye_ent is None:
                bye_ent = division.bye_entrant()
            pairing = Pairing.objects.create(
                division=division,
                round=round_num,
                round_pairings=rp,
                first=e,
                second=bye_ent,
                table=0,
            )
            ResultSlip.objects.create(
                division=division,
                round=round_num,
                pairing=pairing,
                winner=e,
                winner_score=absence_spread(division),
                loser=bye_ent,
                loser_score=BYE_LOSER_SCORE,
                winner_started=False,
            )
            inferred_byes.append([round_num, e.player.name])

    # A nominal schedule so the Pair-rounds page renders; every round is already
    # FINISHED, so nothing is regenerated.
    max_round = max(by_round) if by_round else 0
    blocks = [{"pairing": "Swiss", "rounds": max_round, "pair_from": 1}]
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.pairing_blocks = blocks
    settings_obj.round_pairings = [
        rp.to_dict() for rp in blocks_to_round_pairings(blocks)
    ]
    settings_obj.save()

    summary = {
        "division": division.name,
        "entrants": len(ent_by_name),
        "results": len(payload["results"]),
        "created_players": sorted(set(created)),
        "matched_players": sorted(set(matched)),
        "inferred_byes": inferred_byes,
    }
    return EventResult(payload=payload, division=division, result=summary)


def _sim_result_dict(slip):
    return {
        "first_player": slip.pairing.first.key,
        "second_player": slip.pairing.second.key,
        "winner_player": slip.winner.key,
        "loser_player": slip.loser.key,
        "winner_score": slip.winner_score,
        "loser_score": slip.loser_score,
        "winner_started": slip.winner_started,
    }


def _apply_sim_result(division, round_num, r):
    pairing = _find_pairing(division, round_num, r["first_player"], r["second_player"])
    slip = ResultSlip.objects.create(
        division=division,
        round=round_num,
        pairing=pairing,
        winner=_entrant(division, r["winner_player"]),
        winner_score=r["winner_score"],
        loser=_entrant(division, r["loser_player"]),
        loser_score=r["loser_score"],
        winner_started=r["winner_started"],
    )
    if pairing is not None and pairing.round_pairings_id:
        pairing.round_pairings.update_status()
    refresh_after_results(division)
    return slip


@records_event("match_simulated")
def simulate_match_cmd(tournament, actor, payload):
    """payload: {division, round, first_player, second_player} — players by
    number. The generated scores are recorded (the RNG is unseeded, so a replay
    applies them, not re-rolls)."""
    from tournaments.match_simulation import simulate_match

    division = _division(tournament, payload["division"])
    if "result" in payload:  # replay: apply the recorded result
        slip = _apply_sim_result(division, payload["round"], payload["result"])
        return EventResult(payload=payload, division=division, result=slip)
    first = _entrant(division, payload["first_player"])
    second = _entrant(division, payload["second_player"])
    slip = simulate_match(division, payload["round"], first, second)
    if slip.pairing_id and slip.pairing.round_pairings_id:
        slip.pairing.round_pairings.update_status()
    refresh_after_results(division)
    out = {**payload, "result": _sim_result_dict(slip)}
    return EventResult(payload=out, division=division, result=slip)


@records_event("round_simulated")
def simulate_round_cmd(tournament, actor, payload):
    """payload: {division, round}. Records every generated result for replay."""
    from tournaments.match_simulation import simulate_round

    division = _division(tournament, payload["division"])
    round_num = payload["round"]
    if "results" in payload:  # replay: apply the recorded results
        for r in payload["results"]:
            _apply_sim_result(division, round_num, r)
        # Mirror the live path even when there was nothing to apply: simulating
        # an empty round still settles its status (a playoff window round whose
        # series all clinched early is finished, not merely published).
        rp = division.round_pairings_set.filter(round=round_num).first()
        if rp:
            rp.update_status()
        refresh_after_results(division)
        return EventResult(payload=payload, division=division, result=None)
    before = set(
        division.result_slips.filter(round=round_num).values_list("pk", flat=True)
    )
    simulate_round(division, round_num)
    created = (
        division.result_slips.filter(round=round_num)
        .exclude(pk__in=before)
        .select_related(
            "pairing__first__player",
            "pairing__second__player",
            "winner__player",
            "loser__player",
        )
    )
    out = {**payload, "results": [_sim_result_dict(s) for s in created]}
    return EventResult(payload=out, division=division, result=None)


# ---------------------------------------------------------------------------
# Players and entrants
# ---------------------------------------------------------------------------


@records_event("player_created")
def create_player(tournament, actor, payload):
    """payload: {player_number, name, rating, wespa_rating, wespa_id}.

    Players are global, but a creation still belongs in *some* log — the one
    whose director created them — so a replay into a fresh database recreates
    them with their full field set rather than leaning on ``resolve_player``'s
    fallback, which can only invent a name and a CoCo rating.

    Replays as "create this player if no player with that number exists", so
    replaying two logs that both name the same player is a no-op the second time.
    """
    from tournaments.models import (
        TEMP_NUMBER_PREFIX,
        Player,
        canonical_player_number,
    )

    number = canonical_player_number(payload["player_number"])
    existing = Player.objects.filter(player_number=number).first()
    if existing is not None:
        return EventResult(
            payload=payload, tournament=tournament, result=existing, record=False
        )
    player = Player.objects.create(
        name=payload["name"],
        player_number=number,
        rating=int(payload.get("rating") or 0),
        wespa_rating=payload.get("wespa_rating"),
        # Optional, and absent from every payload written before the WESPA
        # mirror existed. Carried so a replay into a fresh database recreates a
        # guest already linked rather than as an unlinked name — the link was a
        # human's assertion, and re-deriving it by name is exactly what
        # plans/PLAN_WESPA.md refuses to do.
        wespa_id=payload.get("wespa_id"),
        is_provisional=number.startswith(TEMP_NUMBER_PREFIX),
    )
    return EventResult(
        payload={**payload, "player_number": number},
        tournament=tournament,
        result=player,
    )


@records_event("entrants_reseeded")
def reseed_entrants(tournament, actor, payload):
    """payload: {division, seeding: [[player_number, n], …]}.

    Renumber a division by pinned rating, highest first. An entrant's number is
    a *seeding* — their number for this tournament — so it belongs to the rating
    order rather than to whatever a director typed, and this is what keeps the
    two in step as people are entered and ratings corrected.

    **It stops once a round has left draft.** After that the seeding is what the
    division actually started as, and a late entrant is appended on the end
    rather than shifting every number on the standings page. Callers may invoke
    this unconditionally; a division under way records nothing.

    **The numbers are carried, not re-derived.** A payload meaning "sort by
    whatever the ratings are" would replay against a different rating table and
    renumber differently, and entrant numbers are in the division digest. So a
    fresh call derives the order and records the result, and a replay applies
    exactly what was recorded — the same rule ``entrant_ratings_refreshed``
    follows, for the same reason.

    Recorded separately from the add or edit that prompted it, rather than
    folded into that event, so that every payload written before entrant numbers
    were derived replays exactly as it always did: no reseed event, no reseed.
    """
    from tournaments.models import Entrant

    division = _division(tournament, payload["division"])
    seeding = payload.get("seeding")
    if seeding is None:
        if division.under_way():
            return EventResult(payload=payload, division=division, record=False)
        seeding = Entrant.seeding_for(division)

    changed = Entrant.apply_seeding(division, seeding)
    if not changed:
        # Nothing moved. Recording it would fill the log with no-ops, since
        # every add and rating edit calls this.
        return EventResult(payload=payload, division=division, record=False)
    # The number breaks ties between equal ratings, so drafts paired off the
    # old order are stale.
    _invalidate_drafts(division)
    return EventResult(
        payload={**payload, "seeding": seeding},
        division=division,
        result=changed,
    )


# The registration fields an entrant_added / entrant_updated payload may carry.
# ``rating`` is deliberately alongside ``rating_source``: an update that changes
# the rating without saying where it came from would be ambiguous.
_REGISTRATION_FIELDS = (
    "number",
    "rating",
    "rating_source",
    "tentative",
    "paid",
    "payment_note",
    "playing_up",
    "dropped",
)


@records_event("entrant_added")
def add_entrant(tournament, actor, payload):
    """payload: {division, player, number, + registration fields}.

    ``player`` is a player *number* (per PLAN_PLAYER_IDENTITY.md), never a name.
    A payload with no ``rating`` snapshots the cascade, which is what the
    registration page sends when the director does not override it.
    """
    from tournaments.models import Entrant, Player, canonical_player_number

    division = _division(tournament, payload["division"])
    number = canonical_player_number(payload["player"])
    player = Player.objects.filter(player_number=number).first()
    if player is None:
        raise ValueError(f"No player with number {payload['player']!r}.")
    if division.entrants.filter(player=player).exists():
        raise ValueError(f"{player.name} is already entered in {division.name}.")

    # ``rating`` and ``rating_source`` are handed to Entrant.enter as its own
    # arguments below, so they must not also ride along in **fields -- passing
    # both is a TypeError, which is what a payload spelling out the source used
    # to do.
    fields = {
        k: payload[k]
        for k in _REGISTRATION_FIELDS
        if k in payload and k not in ("number", "rating", "rating_source")
    }
    # ``number`` is optional now that the registration page no longer asks for
    # one: an entrant's number is a seeding derived from the rating
    # (``reseed_entrants`` below). It stays *recorded*, though — the payload
    # this event writes always carries the number that was actually assigned, so
    # a replay reproduces it without re-deriving anything.
    number = payload.get("number")
    if number is None:
        number = Entrant.next_number(division)
    entrant = Entrant.enter(
        division,
        player,
        int(number),
        rating=payload.get("rating"),
        rating_source=payload.get("rating_source"),
        **fields,
    )
    # The pinned rating is recorded for the same reason as the number: it is in
    # the digest, and the player table a replay reads may since have moved (or,
    # in a fresh database, hold a placeholder).
    return EventResult(
        payload={
            **payload,
            "number": entrant.number,
            "rating": entrant.rating,
            "rating_source": entrant.rating_source,
        },
        division=division,
        result=entrant,
    )


@records_event("entrant_updated")
def update_entrant(tournament, actor, payload):
    """payload: {division, player, + whichever registration fields changed}.

    Only the keys present are written, so a payload records an edit rather than
    a whole row — which keeps the log readable and means two directors editing
    different fields do not clobber each other on replay.
    """
    from tournaments.models import Entrant, canonical_player_number

    division = _division(tournament, payload["division"])
    number = canonical_player_number(payload["player"])
    entrant = Entrant.all_objects.filter(
        division=division, player__player_number=number
    ).first()
    if entrant is None:
        raise ValueError(
            f"No entrant with player number {payload['player']!r} in {division.name}."
        )

    changed = [k for k in _REGISTRATION_FIELDS if k in payload]
    if not changed:
        return EventResult(payload=payload, division=division, record=False)
    for field in changed:
        setattr(entrant, field, payload[field])
    # A rating typed by a director is manual unless the payload says otherwise.
    if "rating" in payload and "rating_source" not in payload:
        entrant.rating_source = Entrant.MANUAL
        changed.append("rating_source")
    entrant.save(update_fields=changed)
    return EventResult(payload=payload, division=division, result=entrant)


@records_event("entrant_ratings_refreshed")
def refresh_entrant_ratings(tournament, actor, payload):
    """payload: {division, entrants: [{player, + the five seed fields}, …]}.

    Re-pin the seeds this payload names, and only those. Entrants pin their
    rating at registration so a roster pull cannot move a running tournament
    (PLAN_ENTRANTS decision 3); this is the director deliberately taking the new
    values for the entrants they picked.

    **The values are carried, not re-derived.** Reading the player table here
    would make the event mean "whatever the roster said at replay time", and
    entrant ratings are in the division digest — so the replay would diverge
    from the run it is meant to reproduce. See tournaments/entrant_sync.py.

    A row naming an entrant who is not in the division is an error rather than a
    skip: the payload was built from this division's own drift, so a name that
    does not resolve means the log and the database disagree about who is here.
    """
    from datetime import date

    from tournaments.entrant_sync import SEED_FIELDS
    from tournaments.models import Entrant, canonical_player_number

    division = _division(tournament, payload["division"])
    rows = payload.get("entrants") or []
    if not rows:
        return EventResult(payload=payload, division=division, record=False)

    updated = []
    for row in rows:
        number = canonical_player_number(row["player"])
        entrant = Entrant.all_objects.filter(
            division=division, player__player_number=number
        ).first()
        if entrant is None:
            raise ValueError(
                f"No entrant with player number {row['player']!r} in {division.name}."
            )
        for field in SEED_FIELDS:
            if field == "rated_games" and field not in row:
                # Logged before the two counts were split: the one count it
                # carried is what the formula read then.
                value = row["career_games"]
            else:
                value = row[field]
            if field == "last_played" and isinstance(value, str):
                value = date.fromisoformat(value)
            setattr(entrant, field, value)
        entrant.save(update_fields=list(SEED_FIELDS))
        updated.append(entrant)
    # The engine pairs off these ratings, so drafts drawn from the old ones would
    # publish a round nobody asked for. The lazy Pair Rounds render re-pairs.
    _invalidate_drafts(division)

    return EventResult(payload=payload, division=division, result=updated)


# ---------------------------------------------------------------------------
# Player identity
# ---------------------------------------------------------------------------


@records_event("player_number_changed")
def change_player_number(tournament, actor, payload):
    """payload: {old, new} — rewrite a player's number in place.

    Identity is point-in-time (plans/PLAN_PLAYER_IDENTITY.md decision 2): what
    matters is that it is consistent at any given moment, not that it is
    immutable. The case this exists for is number resolution — a guest enters as
    ``T-7``, a CoCo admin assigns them ``0412`` centrally, Baxter pulls it and
    the director confirms — and the event is what keeps the append-only log
    truthful across the rewrite, since every earlier payload names the old
    number and every later one names the new.

    Recorded against the tournament whose director resolved it. A player in two
    tournaments gets one event in each log, and either log replays on its own to
    a consistent state.

    Applying the registry's whole id_map after an upload is *not* here — that
    belongs with the upload transport. This is the log half, ready before it.
    """
    from tournaments.models import (
        TEMP_NUMBER_PREFIX,
        Player,
        canonical_player_number,
    )

    old = canonical_player_number(payload["old"])
    new = canonical_player_number(payload["new"])
    if old == new:
        return EventResult(payload=payload, tournament=tournament, record=False)

    player = Player.objects.filter(player_number=old).first()
    if player is None:
        raise ValueError(f"No player with number {payload['old']!r}.")
    holder = Player.objects.filter(player_number=new).exclude(pk=player.pk).first()
    if holder is not None:
        # Replaying a log that contains a rename into a database that already
        # holds the renamed player lands here, because Player rows are global:
        # the replay rebuilt the old number as a fresh row while the original
        # already carries the new one. That is not a state a replay can
        # reconcile — the two rows are different people as far as the database
        # is concerned — so say so rather than merging them.
        raise ValueError(
            f"Player number {new!r} is already taken (by {holder.name!r}). "
            f"A log containing a number change replays only into a database "
            f"that does not already hold the new number."
        )

    player.player_number = new
    # A number outside the local T- namespace is one the registry issued, so the
    # player is no longer provisional.
    player.is_provisional = new.startswith(TEMP_NUMBER_PREFIX)
    player.save(update_fields=["player_number", "is_provisional"])
    return EventResult(
        payload={"old": old, "new": new},
        tournament=tournament,
        result=player,
    )


@records_event("player_merged")
def merge_player(tournament, actor, payload):
    """payload: {guest, into} — fold a guest player into the CoCo player they are.

    The case this exists for is the one ``change_player_number`` cannot reach: a
    guest who has since been given a real number, where the roster pull has
    *already* created that number as a separate player — which it does whenever
    the name belongs to more than one guest, since picking between them is a
    guess. Renumbering is then impossible (the number is taken), so the guest's
    entrants move onto the real player and the guest is deleted.

    For the digest this is the same event as a renumbering: entrants are keyed
    by player number and keep their pinned ratings, so the only thing a division
    can see change is ``guest`` becoming ``into``. That is also what makes the
    replay work when ``into`` does not exist yet — a fresh database has never
    seen the unlogged roster pull that created it — by renumbering instead.
    """
    from tournaments.models import canonical_player_number

    guest_number = canonical_player_number(payload["guest"])
    into_number = canonical_player_number(payload["into"])
    return EventResult(
        payload={"guest": guest_number, "into": into_number},
        tournament=tournament,
        result=apply_player_merge(guest_number, into_number),
    )


def apply_player_merge(guest_number, into_number):
    """The merge itself, unlogged; ``merge_player`` is the logged way in.

    Refused if both players are entered in the same division: that would be one
    person entered twice, and which entry is the real one is a director's call.
    Returns the surviving player.
    """
    from tournaments.models import Division, Entrant, Player

    if guest_number == into_number:
        raise ValueError("A player cannot be merged into themselves.")
    guest = Player.objects.filter(player_number=guest_number).first()
    into = Player.objects.filter(player_number=into_number).first()
    if guest is None:
        if into is not None:
            # A second tournament's log replaying a merge the first one already
            # applied: the state it describes is already here.
            return into
        raise ValueError(f"No player with number {guest_number!r}.")
    if into is None:
        guest.player_number = into_number
        guest.is_provisional = False
        guest.save(update_fields=["player_number", "is_provisional"])
        return guest

    clashes = (
        Division.objects.filter(
            pk__in=Entrant.all_objects.filter(player=guest).values("division")
        )
        .filter(pk__in=Entrant.all_objects.filter(player=into).values("division"))
        .select_related("tournament")
    )
    if clashes:
        where = ", ".join(f"{d.tournament.name} / {d.name}" for d in clashes)
        raise ValueError(
            f"{guest.name} ({guest_number}) and {into.name} ({into_number}) are "
            f"both entered in {where}. Remove one of the entries first."
        )

    Entrant.all_objects.filter(player=guest).update(player=into)
    # A WESPA link found for the guest is still true of the person. Cleared on
    # the guest first: wespa_id is unique.
    wespa_id, wespa_rating = guest.wespa_id, guest.wespa_rating
    guest.delete()
    if into.wespa_id is None:
        into.wespa_id = wespa_id
    if into.wespa_rating is None:
        into.wespa_rating = wespa_rating
    into.save(update_fields=["wespa_id", "wespa_rating"])
    return into


@records_event("fixed_pairings_removed")
def remove_fixed_pairings_cmd(tournament, actor, payload):
    """payload: {division, kept: [[round, player1, player2], ...]} — the fixed
    pairings to keep, by player number; all others are removed."""
    from tournaments.fixed_pairings import remove_fixed_pairings

    division = _division(tournament, payload["division"])
    kept = {tuple(k) for k in payload.get("kept", [])}
    keep_ids = []
    for fp in division.fixed_pairings.select_related(
        "entrant1__player", "entrant2__player"
    ):
        k1, k2 = sorted([fp.entrant1.key, fp.entrant2.key])
        if (fp.round_number, k1, k2) in kept:
            keep_ids.append(fp.pk)
    error = remove_fixed_pairings(division, keep_ids)
    return EventResult(
        payload=payload, division=division, result=error, record=error is None
    )
