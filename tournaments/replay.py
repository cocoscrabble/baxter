"""Replay a tournament's event log into the current database.

Each event is applied through the same command functions that recorded it
(registered in ``events.COMMAND_REGISTRY``), or, for the grid-save events, by
re-driving the grid's persist from the portable payload — expanding a delta
payload back into the whole collection first, so every write path still sees the
same thing it always did. Derived state
(generated pairings, materialized byes) is *not* in the log — it is recomputed
here at the points where the live app would have, which is what makes replay a
faithful reconstruction and, with ``--verify``, a test.

See PLAN_EVENT_LOG.md.
"""

import json

from django.contrib.auth import get_user_model

from tournaments.events import COMMAND_REGISTRY, command_context, division_digest
from tournaments.grids import GRID_BY_EVENT

User = get_user_model()


class ReplayError(Exception):
    pass


# Grid-save events aren't @records_event commands; replay re-drives the grid
# (``GRID_BY_EVENT`` lives in grids.py — the activity page reads it too).

# Events that consume draft pairings; regenerate the division first so the draft
# they act on exists (reproducing the lazy Pair-Rounds render the director did).
# Only for a publish logged before publishes recorded their rows: one that
# carries ``pairings`` installs those instead (``commands._publish``).
NEEDS_REGEN = {"round_published", "rounds_published"}

# ---------------------------------------------------------------------------
# Schema upgrades
# ---------------------------------------------------------------------------

# v1 payloads identified players by name; v2 identifies them by player number
# (plans/PLAN_PLAYER_IDENTITY.md). Upgrading is *safe* only because v1 Baxter
# enforced globally unique player names, so a v1 name resolves to exactly one
# player — an assumption that stops holding the moment phase 4 lands, which is
# why the upgrade happens on read and the log is backfilled rather than
# reinterpreted every time.
#
# Two v1 shapes need no upgrader at all, because their player references are
# internal to the payload rather than pointers into the database: a
# ``state_snapshot`` and an ``entrants_saved`` row carry whatever token they
# carry, and the readers below only require those tokens to match each other.


def _number_for(name):
    """The player number of the (unique, under v1) player called ``name``.

    Resolved against the database as it stands at this point in the replay,
    which is where the earlier events have already put the roster. An unknown
    name is left alone: the command that consumes it will fail loudly rather
    than silently act on the wrong person.
    """
    from tournaments.models import Player

    player = Player.objects.filter(name__iexact=name).first()
    return player.player_number if player else name


def _rename(payload, mapping):
    """Rename payload keys, resolving each renamed value from a name to a number."""
    out = dict(payload)
    for old, new in mapping.items():
        if old in out:
            out[new] = _number_for(out.pop(old))
    return out


_RESULT_FIELDS = {
    "first_name": "first_player",
    "second_name": "second_player",
    "winner_name": "winner_player",
    "loser_name": "loser_player",
}
_PAIR_FIELDS = {"name1": "player1", "name2": "player2"}


def _upgrade_pair(payload, from_version):
    return payload if from_version >= 2 else _rename(payload, _PAIR_FIELDS)


def _upgrade_result(payload, from_version):
    return payload if from_version >= 2 else _rename(payload, _RESULT_FIELDS)


def _upgrade_kept_pairings(payload, from_version):
    """``kept`` holds [round, name1, name2] triples, sorted by name.

    Re-sorting after the rename matters: the consumer compares against a tuple
    sorted by *number*, and name order and number order are unrelated.
    """
    if from_version >= 2:
        return payload
    kept = [
        [round_number, *sorted([_number_for(a), _number_for(b)])]
        for round_number, a, b in payload.get("kept", [])
    ]
    return {**payload, "kept": kept}


def _upgrade_simulated_match(payload, from_version):
    if from_version >= 2:
        return payload
    out = _rename(payload, _RESULT_FIELDS)
    if "result" in out:
        out["result"] = _rename(out["result"], _RESULT_FIELDS)
    return out


def _upgrade_simulated_round(payload, from_version):
    if from_version >= 2:
        return payload
    return {
        **payload,
        "results": [_rename(r, _RESULT_FIELDS) for r in payload.get("results", [])],
    }


def _upgrade_rows(*fields):
    """An upgrader for a grid-save payload whose ``rows`` name players."""

    def upgrade(payload, from_version):
        if from_version >= 2:
            return payload
        rows = [
            {**r, **{f: _number_for(r[f]) for f in fields if r.get(f) is not None}}
            for r in payload.get("rows", [])
        ]
        return {**payload, "rows": rows}

    return upgrade


def _upgrade_settings_saved(payload, from_version):
    """Before v3 the schedule command re-derived any COP config it seeded from
    the defaults of the moment, so a replay wrote today's defaults instead of
    the ones it had seeded. Those were the legacy defaults; pin them. The command
    only reads this if it seeds, so a schedule with no COP round is unaffected."""
    if from_version >= 3:
        return payload
    from tournaments.models import LEGACY_DEFAULT_COP_CONFIG

    return {"seeded_cop_config": dict(LEGACY_DEFAULT_COP_CONFIG), **payload}


# Schema-version upgrade hooks: event_type -> function(payload, from_version) ->
# payload.
SCHEMA_UPGRADES: dict = {
    "division_settings_saved": _upgrade_settings_saved,
    "fixed_pairing_added": _upgrade_pair,
    "fixed_pairing_removed": _upgrade_pair,
    "fixed_pairings_removed": _upgrade_kept_pairings,
    "result_added": _upgrade_result,
    "result_edited": _upgrade_result,
    "match_simulated": _upgrade_simulated_match,
    "round_simulated": _upgrade_simulated_round,
    "results_saved": _upgrade_rows("winner", "loser"),
    "fixed_pairings_saved": _upgrade_rows("entrant1", "entrant2"),
    "fixed_tables_saved": _upgrade_rows("entrant"),
}


class ReplayContext:
    def __init__(self, players=None):
        self.tournament = None
        # The export header's players, by number: created on first entry when
        # this database does not have them (see ``events.export_jsonl``).
        self._players = {p["player_number"]: p for p in players or ()}
        # Numbers the log assigns to a renamed guest (``note_renumbered``).
        self._renumbered = set()
        self._actors = {}
        # Engine drift: recorded publishes today's engine would pair differently
        # (``generate_pairings.install_published``). Informational — the
        # recorded board is what replays.
        self.drift = []
        self.applied = 0
        # Divisions whose log entered someone without recording the rating it
        # pinned (entrant_added before it carried one). Replay pins the header's
        # rating instead, which a v2 digest — ratings and all — can disagree
        # with; such a mismatch says nothing about the seeding, so ``--verify``
        # lists it in ``unverified`` (seqs) rather than failing.
        self.unrecorded_ratings = set()
        self.unverified = []

    def actor(self, username):
        if not username:
            return None
        if username not in self._actors:
            self._actors[username], _ = User.objects.get_or_create(username=username)
        return self._actors[username]

    def ensure_player(self, number):
        """Create a player the log enters but this database lacks.

        Only ever *creates*: a player already here is used as it is, so
        replaying into the database the log came from changes nothing.
        """
        from tournaments.models import Player, canonical_player_number

        if not number:
            return
        number = canonical_player_number(str(number))
        spec = self._players.get(number)
        if spec is None or Player.objects.filter(player_number=number).exists():
            return
        Player.objects.create(**spec)

    def ensure_player_named(self, name):
        """``ensure_player`` for an entry path that names its player instead
        (a CSV row without a number, an imported division). Only an exact,
        unique name in the header counts — the same guess the importer itself
        makes — and only when this database has nobody by that name."""
        from tournaments.models import Player

        if not name or Player.objects.filter(name__iexact=name).exists():
            return
        specs = [
            p for p in self._players.values() if p["name"].casefold() == name.casefold()
        ]
        # A number the log itself assigns later belonged to a guest at this
        # point: the importer mints that guest, and the renumber event renames
        # it, as they did the first time.
        if len(specs) == 1 and specs[0]["player_number"] not in self._renumbered:
            self.ensure_player(specs[0]["player_number"])

    def note_renumbered(self, events):
        """Remember every number a ``player_number_changed`` in the log assigns."""
        from tournaments.models import canonical_player_number

        self._renumbered = {
            canonical_player_number(str(e["payload"].get("new", "")))
            for e in events
            if e.get("event_type") == "player_number_changed"
        }

    def renumber_already_applied(self, payload):
        """Whether a ``player_number_changed`` is one the header already shows.

        The header lists players as the table has them *now*, so a guest the
        log later renumbered (T-2 -> 0237) is created under the new number, and
        the rename then has nothing to rename.
        """
        from tournaments.models import Player, canonical_player_number

        old = canonical_player_number(str(payload.get("old", "")))
        new = canonical_player_number(str(payload.get("new", "")))
        return (
            new in self._players
            and not Player.objects.filter(player_number=old).exists()
            and Player.objects.filter(player_number=new).exists()
        )

    def renumber_guest_minted_here(self, payload):
        """Point a renumber at the guest this replay minted for that player.

        A guest's temporary number is whatever was free in the database that
        minted it, so the T-2 a log renames may be T-1 here. The header names
        who the new number belongs to; a guest by that name is the one meant.
        """
        from tournaments.models import Player, canonical_player_number

        old = canonical_player_number(str(payload.get("old", "")))
        spec = self._players.get(canonical_player_number(str(payload.get("new", ""))))
        if spec is None or Player.objects.filter(player_number=old).exists():
            return payload
        guests = list(
            Player.objects.filter(name__iexact=spec["name"], is_provisional=True)
        )
        if len(guests) != 1:
            return payload
        return {**payload, "old": guests[0].player_number}

    def ensure_imported_players(self, event_type, payload):
        """Create the header players a bulk entry event enters."""
        if event_type == "entrants_bulk_imported":
            from tournaments.import_entrants import parse_csv

            rows, _errors = parse_csv(payload.get("csv", ""))
            for number, name, _rating in rows:
                if number:
                    self.ensure_player(number)
                else:
                    self.ensure_player_named(name)
        elif event_type == "division_imported":
            for entrant in payload.get("entrants", []):
                self.ensure_player_named(entrant.get("player"))


def parse_jsonl(text):
    """Parse exported JSONL into (header, [event dicts]) in seq order."""
    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not lines or lines[0].get("kind") != "header":
        raise ReplayError("missing header line")
    return lines[0], lines[1:]


def _upgrade(event):
    upgrader = SCHEMA_UPGRADES.get(event["event_type"])
    if upgrader is not None:
        event = {
            **event,
            "payload": upgrader(event["payload"], event.get("schema_version", 1)),
        }
    return event


def _grid_rows(grid, event_type, division, payload):
    """The full portable row set a grid-save payload describes.

    A payload carrying ``rows`` *is* that set: the shape every grid save was
    logged in before deltas, and the shape a grid whose rows have no identity is
    still logged in. A delta instead says only what changed, and is expanded
    against the division as it stands at this point in the replay — which is
    where the events before it have already put it.

    Strictness is the point of the failure mode here: an expansion that does not
    fit reports the event it disagreed with, rather than replaying something
    plausible and failing the digest comparison at the end with nothing to say
    about where it went wrong.
    """
    if "rows" in payload:
        return payload["rows"]
    current = grid.to_portable(grid.rows_for(division), division)
    try:
        return grid.apply_delta(current, payload)
    except ValueError as exc:
        raise ReplayError(f"{event_type}: {exc}") from exc


def _replay_grid(division, event_type, payload):
    grid = GRID_BY_EVENT[event_type]
    rows = grid.from_portable(_grid_rows(grid, event_type, division, payload), division)
    validated, errors = grid.validate(rows, division)
    if errors:
        raise ReplayError(f"{event_type}: {errors}")
    prepared, errors = grid.prepare(division, validated)
    if errors:
        raise ReplayError(f"{event_type}: {errors}")
    with command_context():
        grid.persist(division, prepared)
        grid.after_save(division)


def _replay_snapshot(ctx, payload):
    """Rebuild a whole tournament from a state_snapshot (recorded effect, since a
    pre-log tournament has no input history to re-derive from)."""
    from datetime import date

    from tournaments.grids import resolve_player
    from tournaments.models import (
        BYE_PLAYER_NUMBER,
        DIVISION_ID_PREFIX,
        TOURNAMENT_ID_PREFIX,
        Division,
        DivisionSettings,
        Entrant,
        Pairing,
        ResultSlip,
        RoundPairings,
        Tournament,
        claim_public_id,
    )

    t = payload["tournament"]
    owner = ctx.actor(t["owner"])
    tournament = Tournament.objects.create(
        # Reinstated when free; see claim_public_id. A snapshot taken before
        # public ids existed has none, and mints one.
        public_id=claim_public_id(Tournament, TOURNAMENT_ID_PREFIX, t.get("public_id")),
        name=t["name"],
        location=t["location"],
        start_date=date.fromisoformat(t["start_date"]),
        end_date=date.fromisoformat(t["end_date"]) if t.get("end_date") else None,
        director=t.get("director", ""),
        owner=owner,
        is_fake=t.get("is_fake", False),
    )
    tournament.editors.set(
        [u for u in [owner] + [ctx.actor(n) for n in t.get("editors", [])] if u]
    )
    ctx.tournament = tournament

    with command_context():
        for d in payload["divisions"]:
            division = Division.objects.create(
                tournament=tournament,
                name=d["name"],
                is_test=d["is_test"],
                public_id=claim_public_id(
                    Division, DIVISION_ID_PREFIX, d.get("public_id")
                ),
            )
            settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
            settings_obj.pairing_seed = d.get("pairing_seed", 0)
            settings_obj.pairing_blocks = d.get("pairing_blocks", [])
            settings_obj.round_pairings = d.get("round_pairings", [])
            settings_obj.board_table_map = d.get("board_table_map", [])
            settings_obj.cop_config = d.get("cop_config", {})
            settings_obj.save()

            # A v1 snapshot's "player" is a name and there is no "name" key;
            # a v2 snapshot's is a number. Either way the payload's references
            # to it — pairings, results — use the same token, so the map below
            # is keyed on whatever that token is and nothing else has to care.
            ent_by_key = {}
            for e in d["entrants"]:
                v2 = "name" in e
                player = resolve_player(
                    e["player"] if v2 else None,
                    e.get("name", e["player"]),
                    e.get("rating", 0),
                    e.get("wespa_rating"),
                )
                ent_by_key[e["player"]] = Entrant.enter(
                    division,
                    player,
                    e["number"],
                    # The pinned snapshot, not the player's live rating —
                    # restored verbatim, source included, because replay is
                    # reproducing a recorded state rather than deciding one. A
                    # v1 snapshot has neither key and falls back to the cascade,
                    # which is what it was recorded under.
                    rating=e.get("entrant_rating"),
                    rating_source=e.get("rating_source") or None,
                    dropped=e.get("dropped", False),
                    tentative=e.get("tentative", False),
                    paid=e.get("paid", False),
                    playing_up=e.get("playing_up", False),
                    payment_note=e.get("payment_note", ""),
                )

            def resolve(key):
                if key.casefold() == BYE_PLAYER_NUMBER.casefold():
                    return division.bye_entrant()
                return ent_by_key.get(key) or Entrant.enter(
                    division,
                    resolve_player(key),
                    1000 + len(ent_by_key),
                )

            pairing_by_key = {}
            for rd in d["rounds"]:
                rp = RoundPairings.objects.create(
                    division=division, round=rd["round"], status=rd["status"]
                )
                for p in rd["pairings"]:
                    first, second = resolve(p["first"]), resolve(p["second"])
                    pairing = Pairing.objects.create(
                        division=division,
                        round=rd["round"],
                        round_pairings=rp,
                        first=first,
                        second=second,
                        table=p.get("table", 0),
                        table_label=p.get("table_label", ""),
                    )
                    key = (rd["round"], frozenset({p["first"], p["second"]}))
                    pairing_by_key[key] = pairing

            for r in d["results"]:
                key = (r["round"], frozenset({r["winner"], r["loser"]}))
                ResultSlip.objects.create(
                    division=division,
                    round=r["round"],
                    pairing=pairing_by_key.get(key),
                    winner=resolve(r["winner"]),
                    winner_score=r["winner_score"],
                    loser=resolve(r["loser"]),
                    loser_score=r["loser_score"],
                    winner_started=r["winner_started"],
                )


def apply_event(ctx, event):
    from tournaments.commands import create_tournament, delete_tournament
    from tournaments.generate_pairings import regenerate_pairings

    event = _upgrade(event)
    event_type = event["event_type"]
    payload = event["payload"]
    actor = ctx.actor(event.get("actor"))

    if event_type == "tournament_created":
        ctx.tournament = create_tournament(None, actor, payload)
        return
    if event_type == "state_snapshot":
        _replay_snapshot(ctx, payload)
        return
    if ctx.tournament is None:
        raise ReplayError(f"event {event_type} before tournament_created")
    if event_type == "tournament_deleted":
        delete_tournament(ctx.tournament, actor, payload)
        ctx.tournament = None
        return

    division = None
    if payload.get("division"):
        division = ctx.tournament.divisions.filter(name=payload["division"]).first()

    # An added entrant names its player by number alone; one this database
    # lacks comes from the export header. (Grid rows carry the name and rating
    # themselves, and ``grids.resolve_player`` rebuilds from those.)
    if event_type == "entrant_added":
        ctx.ensure_player(payload.get("player"))
        if "rating" not in payload:
            ctx.unrecorded_ratings.add(payload.get("division"))
    # The bulk paths enter many at once, from a CSV or an imported division.
    ctx.ensure_imported_players(event_type, payload)
    if event_type == "player_number_changed":
        if ctx.renumber_already_applied(payload):
            return
        payload = ctx.renumber_guest_minted_here(payload)

    if event_type in NEEDS_REGEN and division is not None and "pairings" not in payload:
        regenerate_pairings(division)

    if event_type in GRID_BY_EVENT:
        if division is None:
            raise ReplayError(
                f"{event_type}: division {payload.get('division')!r} not found"
            )
        _replay_grid(division, event_type, payload)
        return

    command = COMMAND_REGISTRY.get(event_type)
    if command is None:
        raise ReplayError(f"no replay handler for event type {event_type!r}")
    command(
        ctx.tournament, actor, payload, actor_session=event.get("actor_session", "")
    )


def replay(events, *, verify=False, upto=None, players=None):
    """Apply ``events`` (dicts in seq order) into the current DB.

    ``upto`` stops after that seq. ``verify`` compares each event's recorded
    digest against the replayed division's digest and raises on the first
    mismatch. Returns the ReplayContext (with the reconstructed tournament), whose
    ``drift`` lists the recorded publishes today's engine would have paired
    differently — reported, not failed: what was published is what replays.
    ``players`` is an export header's player list (``events.export_jsonl``).
    ``applied`` counts the events actually replayed.
    """
    from tournaments.generate_pairings import ENGINE_DRIFT

    ctx = ReplayContext(players)
    events = list(events)
    ctx.note_renumbered(events)
    token = ENGINE_DRIFT.set(ctx.drift)
    try:
        _replay_events(ctx, events, verify=verify, upto=upto)
    finally:
        ENGINE_DRIFT.reset(token)
    return ctx


def _replay_events(ctx, events, *, verify, upto):
    for event in events:
        if upto is not None and event.get("seq", 0) > upto:
            break
        try:
            apply_event(ctx, event)
        except Exception as exc:
            # Keep the exception's type (callers match on it) but say where.
            exc.add_note(f"at seq {event.get('seq')} ({event['event_type']})")
            raise
        ctx.applied += 1
        if verify and event.get("digest") and event.get("division") and ctx.tournament:
            division = ctx.tournament.divisions.filter(name=event["division"]).first()
            if division is None:
                continue
            # An event without a version predates the field: v2.
            version = event.get("digest_version") or 2
            actual = division_digest(division, version=version)
            if actual != event["digest"]:
                if version == 2 and event["division"] in ctx.unrecorded_ratings:
                    ctx.unverified.append(event.get("seq"))
                    continue
                raise ReplayError(
                    f"digest mismatch at seq {event.get('seq')} "
                    f"({event['event_type']}): recorded {event['digest']} "
                    f"!= replayed {actual}"
                )


def events_from_tournament(tournament):
    """The live event rows of ``tournament`` as replay dicts (for DB replay)."""
    events = []
    for e in tournament.events.order_by("seq").select_related("actor", "division"):
        events.append(
            {
                "seq": e.seq,
                "actor": e.actor.username if e.actor else None,
                "actor_session": e.actor_session,
                "division": e.division.name
                if e.division
                else e.payload.get("division"),
                "event_type": e.event_type,
                "schema_version": e.schema_version,
                "payload": e.payload,
                "digest": e.digest,
                "digest_version": e.digest_version,
            }
        )
    return events
