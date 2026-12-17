"""Pairing generation and round status management.

Generates pairings from the pairing algorithm, resolves fixed table assignments,
assigns table numbers, and persists RoundPairings + Pairing records.
"""

import contextvars
from collections import defaultdict

from django.db import transaction
from django.db.models import Q

from .assign_tables import assign_tables, parse_board_table_map
from .events import as_derived, derived_writes
from .models import (
    BYE_PLAYER_NUMBER,
    LEGACY_DEFAULT_COP_CONFIG,
    DivisionSettings,
    Pairing,
    Playoff,
    ResultSlip,
    RoundPairings,
)
from .pairing.base import (
    PairingData,
    PairingError,
    Starts,
    is_bye_key,
    standings_after_round,
)
from .pairing.base import Pairing as EnginePairing
from .pairing.base import Player as EnginePlayer
from .pairing.base import Repeats as EngineRepeats
from .pairing.engine import pair_with_engine
from .pairing.round_pairing import RP
from .playoff import (
    build_bracket,
    close_empty_rounds,
    playoff_for,
    prune_unnecessary_pairings,
    sync_series,
)

# The spread a bye or forfeit is scored at, when a division has no settings row
# to say otherwise. Jurisdictional rather than universal — see
# ``DivisionSettings.bye_spread``/``forfeit_spread``, which every live path reads.
BYE_WINNER_SCORE = 50
FORFEIT_WINNER_SCORE = 100
BYE_LOSER_SCORE = 0


def absence_spread(division, *, forfeit=False):
    """Points awarded for a bye (or, with ``forfeit``, charged for a forfeit)
    in this division."""
    try:
        settings = division.settings
    except DivisionSettings.DoesNotExist:
        return FORFEIT_WINNER_SCORE if forfeit else BYE_WINNER_SCORE
    return settings.forfeit_spread if forfeit else settings.bye_spread


def withdrawal_policy(division):
    """How this division records the rounds a withdrawn entrant misses."""
    try:
        return division.settings.withdrawal
    except DivisionSettings.DoesNotExist:
        return DivisionSettings.OMIT


# The strategies that lay out several rounds at once over a *fixed* field: the
# block is a template — a rotation, or a grouping into quads — decided when it
# begins rather than round by round from results. Losing a player partway
# through must not re-cut it.
#
# These are exactly the strategies that call ``guard_no_dropped_in_block`` in the
# engine (`strategies/roundrobin.rs`, `strategies/quads.rs`), which is the list
# to check this against: a strategy that guards there and is missing here goes
# back to refusing outright, and one added here that does not guard there is
# being handed a field it never asked to keep.
_FIXED_FIELD_STRATEGIES = frozenset(
    str(rp)
    for rp in (
        RP.RoundRobin,
        RP.DoubleRoundRobin,
        RP.Charlottesville,
        RP.Quads_Clustered,
        RP.Quads_Distributed,
        RP.Quads_Equalized,
        RP.Sixes,
    )
)


def committed_field_rounds(division, pd):
    """Rounds whose field is fixed because their block has already started.

    A round robin over N players is an N-1 round rotation of a template; a quad
    block is a grouping into fours. Either way the schedule is decided when the
    block begins, and it belongs to the players who began it. Losing one of them
    partway through does not re-cut it — it voids that player's remaining
    fixtures and leaves everyone else's alone.

    So for a block already under way the engine is handed the field that
    *started* it, withdrawals included, and ``regenerate_pairings`` dissolves the
    withdrawn player's fixtures when the pairings come back. A block that has not
    started yet is not committed to anybody and is simply solved for whoever is
    left, which is the better tournament.

    Blocks are keyed as the engine keys them (`strategies/roundrobin.rs`): the
    rounds sharing a pairing *and* a start_round.
    """
    started = set(
        division.round_pairings_set.exclude(status=RoundPairings.DRAFT).values_list(
            "round", flat=True
        )
    )
    if not started:
        return set()
    blocks = defaultdict(set)
    for rp in pd.round_pairings:
        if str(rp.pairing) in _FIXED_FIELD_STRATEGIES:
            blocks[(str(rp.pairing), rp.start_round)].add(rp.round)
    return {
        round_num
        for rounds in blocks.values()
        if rounds & started
        for round_num in rounds
    }


def _started_field(division, committed):
    """Keys of the field a ``committed`` block started with: everyone not
    withdrawn when one of its rounds was printed (``printed_field``).

    Returns None when a printed round predates the snapshot: then nobody can
    say, and every withdrawn entrant is restored, as before it was kept.
    """
    if not committed:
        return set()
    keys = set()
    for field in (
        division.round_pairings_set.filter(round__in=committed)
        .exclude(status=RoundPairings.DRAFT)
        .values_list("printed_field", flat=True)
    ):
        if field is None:
            return None
        keys.update(field)
    return keys


def _repair_past_dissolved_rounds(
    division, pd, engine_rounds, committed, committed_keys
):
    """Re-pair the rounds after a committed draft round that loses a game.

    The engine pairs a committed block with its absentee in their template slot
    and draws the rounds after it in the same run; the absentee's games are
    dissolved only afterwards (the opponent's bye). Those later rounds were
    drawn from the undissolved board — a game that will not happen, a bye not
    counted — and changed once the block's round was published. So when a
    dissolution touches a draft committed round with later rounds outside the
    block, pair again with the committed drafts handed over as printed boards,
    in their final shape (with the bye results a publish records), and take
    the later rounds from that pass.
    """
    from tournaments.pairing.base import ResultSlipData

    drafts = sorted(r for r in committed if r in engine_rounds)
    if not committed_keys or not drafts:
        return engine_rounds

    def touched(r):
        return any(
            p.first.key in committed_keys or p.second.key in committed_keys
            for p in engine_rounds[r]
        )

    later = [r for r in engine_rounds if r not in committed and r > drafts[0]]
    if not later or not any(touched(r) for r in drafts):
        return engine_rounds
    # The shape a publish leaves: bye rows bye-first (the ledger convention),
    # each with its recorded result, the absentee's forfeit included when the
    # division records absences.
    record_absence = withdrawal_policy(division) == DivisionSettings.FORFEIT
    bye_spread = absence_spread(division)
    forfeit_spread = absence_spread(division, forfeit=True)
    boards, results = {}, []
    for r in drafts:
        board = []
        for p in engine_rounds[r]:
            a, b = p.first.key, p.second.key
            if is_bye_key(a) or is_bye_key(b):
                player = b if is_bye_key(a) else a
                if player in committed_keys:
                    continue  # an absentee's own bye: dissolved to nothing
                board.append((BYE_PLAYER_NUMBER, player))
                results.append(
                    ResultSlipData(r, player, BYE_PLAYER_NUMBER, bye_spread, 0, False)
                )
                continue
            if a not in committed_keys and b not in committed_keys:
                board.append((a, b))
                continue
            for k in (a, b):
                if k not in committed_keys:
                    board.append((BYE_PLAYER_NUMBER, k))
                    results.append(
                        ResultSlipData(r, k, BYE_PLAYER_NUMBER, bye_spread, 0, False)
                    )
                elif record_absence:
                    board.append((BYE_PLAYER_NUMBER, k))
                    results.append(
                        ResultSlipData(r, BYE_PLAYER_NUMBER, k, forfeit_spread, 0, True)
                    )
        boards[r] = board
    saved = pd.published_pairings, pd.result_slips
    pd.published_pairings = {**saved[0], **boards}
    pd.result_slips = [*saved[1], *results]
    try:
        second = dict(pair_with_engine(pd))
    finally:
        pd.published_pairings, pd.result_slips = saved
    out = {r: games for r, games in engine_rounds.items() if r in committed}
    out.update({r: games for r, games in second.items() if r not in committed})
    return out


def commit_withdrawn_to_field(pd, committed, started_field):
    """Restore withdrawn entrants to the field for ``committed`` rounds.

    Two edits to the engine input, no engine change (the rules here are
    Baxter's, not the pairer's):

    * the withdrawal is lifted, so the round-robin template is cut for the field
      that started the block and every other player's fixtures stay put;
    * the entrant is marked *inactive* in every round outside those blocks,
      which is the engine's existing "no game, no bye, not withdrawn" — exactly
      what a withdrawal means to an ordinary round, and what playoffs already
      use to pair around reserved players.

    Returns the keys restored, which are the ones whose fixtures the caller has
    to dissolve on the way back.
    """
    if not committed:
        return set()
    # Only the field that *started* a committed block: a withdrawn player
    # with a game on one of its printed boards. Someone who left before the
    # block began was never in it; restoring them dissolved fixtures that never
    # existed, handed their would-be opponents byes, and made the drafts drawn
    # before the first publish stale the moment it happened. The printed rows
    # cannot say who was there (a withdrawal dissolves the absentee's game),
    # so ``started_field`` comes from the snapshot taken at publish.
    restored = {
        e.player.key
        for e in pd.entrants
        if e.dropped and (started_field is None or e.player.key in started_field)
    }
    if not restored:
        return set()
    for entrant in pd.entrants:
        if entrant.player.key in restored:
            entrant.dropped = False
    # A committed round already printed or played is history the engine only
    # replays, so the template no longer needs them there. Left active, they
    # would count towards that round's expected field: under OMIT they have no
    # result in it, the round reads as unfinished, and a later block paired
    # from it is silently skipped.
    history = set(pd.published_pairings) | {s.round for s in pd.result_slips}
    for rp in pd.round_pairings:
        if rp.round not in committed or rp.round in history:
            pd.inactive_players.setdefault(rp.round, [])
            pd.inactive_players[rp.round] = list(
                dict.fromkeys([*pd.inactive_players[rp.round], *sorted(restored)])
            )
    return restored


def absence_row(division, round_pairings, entrant, *, forfeit):
    """One bye-shaped row: a bye when ``forfeit`` is false, else a forfeit.

    The single place a bye-shaped ``Pairing`` is built, so the three callers
    that need one — pair time, the withdrawal repair, and a hand-entered row in
    the results grid — cannot disagree about its shape.
    """
    return Pairing.objects.create(
        division=division,
        round=round_pairings.round,
        round_pairings=round_pairings,
        first=entrant,
        second=division.bye_entrant(),
        table=0,
        forfeit=forfeit,
    )


def materialize_absences(division, round_num):
    """Record the automatic result for each bye and forfeit in a round.

    Called when a round is published, so the round can reach 'finished' without
    the director entering either by hand. Idempotent: only pairings with no
    result yet are touched.

    A bye and a forfeit are the same row with the winner the other way round.
    The byed player wins by the division's ``bye_spread``; the *absent* player
    loses by its ``forfeit_spread``, to the bye entrant. Which one this is comes from ``Pairing.forfeit``, recorded
    when the round was paired — not from the entrant's current ``dropped``
    state, which a rejoin moves out from under an already-published round.

    In both directions the bye entrant is the notional starter, so no real
    player is charged a start: ``winner_started`` is true exactly when the bye
    is the winner.
    """
    absences = (
        division.pairings.filter(round=round_num, result__isnull=True)
        .filter(Q(first__player__is_bye=True) | Q(second__player__is_bye=True))
        .select_related("first__player", "second__player")
    )
    # Derived state (not a command): the result is a consequence of publish,
    # re-derived on replay.
    with derived_writes():
        for p in absences:
            if p.first.player.is_bye:
                bye_entrant, real_entrant = p.first, p.second
            else:
                bye_entrant, real_entrant = p.second, p.first
            if p.forfeit:
                winner, loser = bye_entrant, real_entrant
            else:
                winner, loser = real_entrant, bye_entrant
            ResultSlip.objects.create(
                division=division,
                round=round_num,
                pairing=p,
                winner=winner,
                winner_score=absence_spread(division, forfeit=p.forfeit),
                loser=loser,
                loser_score=BYE_LOSER_SCORE,
                winner_started=winner.player.is_bye,
            )


def publish_rounds(division, round_numbers=None, *, regenerate=True):
    """Publish draft rounds, auto-record their byes, and refresh round status.

    ``round_numbers=None`` publishes every draft round. Returns the rounds
    actually published. Centralises publishing so a bye or forfeit is always
    recorded the moment its round goes live.

    ``regenerate=False`` publishes the drafts exactly as they stand — for replay
    of a recorded publish, whose drafts have just been replaced by the rows that
    were actually published (``install_published``).
    """
    if regenerate and playoff_for(division) is not None:
        # A playoff round's contents depend on results that may have landed
        # since the schedule was last rendered — a series that went 1–1 needs its
        # decider, which a stale draft round wouldn't hold. Regenerating here
        # (drafts only, and idempotent) means publishing never ships a stale
        # window, and makes the live path identical to replay, which regenerates
        # before every publish event.
        regenerate_pairings(division)
    qs = division.round_pairings_set.filter(status=RoundPairings.DRAFT)
    if round_numbers is not None:
        qs = qs.filter(round__in=round_numbers)
    # Flip the status, materialize the byes and forfeits, and refresh status
    # atomically: a crash partway through must not leave a PUBLISHED round whose
    # derived results were never recorded (it could then never reach FINISHED
    # without manual entry).
    with transaction.atomic():
        published = list(qs.values_list("round", flat=True))
        field = sorted(
            division.entrants.filter(dropped=False, player__is_bye=False).values_list(
                "player__player_number", flat=True
            )
        )
        qs.update(status=RoundPairings.PUBLISHED, printed_field=field)
        for round_num in published:
            materialize_absences(division, round_num)
            rp = division.round_pairings_set.filter(round=round_num).first()
            if rp:
                rp.update_status()
        playoff = playoff_for(division)
        if published and playoff is not None:
            # A window round whose series all clinched before it was published
            # has no games, so no result will ever finish it.
            close_empty_rounds(division, playoff.bracket())
    return published


# ---------------------------------------------------------------------------
# Recorded publishes
#
# A published round is a printed board: the fact is which games went out, not
# what the engine would say about them now. So a publish event records the rows
# it published, and replay installs them rather than re-deriving them — which is
# what keeps an old log replaying after the engine has been fixed or improved.
# Replay still regenerates first and compares, so a difference is reported as
# engine drift rather than silently absorbed (``install_published``).
# ---------------------------------------------------------------------------


# Where replay collects engine drift: a list while a replay runs, else None.
# Commands have no replay context of their own, so the recorded-publish path
# reports through this (``replay.replay`` sets it).
ENGINE_DRIFT = contextvars.ContextVar("engine_drift", default=None)


def published_rows(division, round_numbers):
    """``{"<round>": [row, …]}`` for ``round_numbers``, read back from storage.

    Pk-free like every payload: players by number (the bye by its reserved one),
    a playoff game's series by ``[key, position]``. Rows are sorted so a payload
    is stable for a given board.
    """
    out = {}
    for round_num in round_numbers:
        rows = []
        for p in division.pairings.filter(round=round_num).select_related(
            "first__player", "second__player", "series"
        ):
            rows.append(
                {
                    "first": p.first.player.player_number,
                    "second": p.second.player.player_number,
                    "table": p.table,
                    "table_label": p.table_label,
                    "repeats": p.repeats,
                    "forfeit": p.forfeit,
                    "series": [p.series.key, p.series.position] if p.series else None,
                    "game": p.game_number,
                }
            )
        rows.sort(key=lambda r: (r["table"], r["first"], r["second"]))
        out[str(round_num)] = rows
    return out


def _board(rows):
    """What drift compares: the games and where they sit, not bookkeeping."""
    return sorted(
        (tuple(sorted((r["first"], r["second"]))), r["table"], r["table_label"])
        for r in rows
    )


@as_derived
def install_published(division, recorded):
    """Replace the drafts of the recorded rounds with the rows that were published.

    Returns the rounds whose freshly regenerated drafts differ from the record —
    engine drift: the engine today would not have printed that board. Drift is
    reported, never acted on; what was published stands.
    """
    from tournaments.models import Entrant

    entrants = {
        e.player.player_number: e
        for e in Entrant.all_objects.filter(division=division).select_related("player")
    }
    playoff = playoff_for(division)
    series = {(s.key, s.position): s for s in playoff.series.all()} if playoff else {}

    drifted = []
    for round_key, rows in recorded.items():
        round_num = int(round_key)
        rp_obj, _ = RoundPairings.objects.get_or_create(
            division=division, round=round_num
        )
        if rp_obj.status != RoundPairings.DRAFT:
            raise ValueError(
                f"Round {round_num} of {division.name} is already published."
            )
        current = published_rows(division, [round_num])[round_key]
        if _board(current) != _board(rows):
            drifted.append(round_num)
            sink = ENGINE_DRIFT.get()
            if sink is not None:
                sink.append(
                    {
                        "division": division.name,
                        "round": round_num,
                        "recorded": _board(rows),
                        "regenerated": _board(current),
                    }
                )
        division.pairings.filter(round=round_num).delete()
        for row in rows:
            try:
                first, second = entrants[row["first"]], entrants[row["second"]]
            except KeyError as exc:
                raise ValueError(
                    f"Round {round_num} names player {exc.args[0]!r}, who is not "
                    f"entered in {division.name}."
                ) from None
            Pairing.objects.create(
                division=division,
                round=round_num,
                round_pairings=rp_obj,
                first=first,
                second=second,
                table=row["table"],
                table_label=row["table_label"],
                repeats=row["repeats"],
                forfeit=row["forfeit"],
                series=series.get(tuple(row["series"])) if row["series"] else None,
                game_number=row["game"],
            )
    return drifted


def _boards_miss_the_field(division, round_nums) -> list[int]:
    """The rounds among ``round_nums`` whose boards leave out an active entrant:
    one who joined or rejoined after the round was printed. A bracket's
    reserved players are out of ordinary pairing, so their absence is not a
    gap."""
    active = set(
        division.entrants.filter(dropped=False, player__is_bye=False).values_list(
            "player__player_number", flat=True
        )
    )
    playoff = playoff_for(division)
    reserved = playoff.bracket().reserved_keys_by_round() if playoff else {}
    present = defaultdict(set)
    for round_num, first, second in division.pairings.filter(
        round__in=round_nums
    ).values_list(
        "round", "first__player__player_number", "second__player__player_number"
    ):
        present[round_num].update((first, second))
    return [r for r in round_nums if active - set(reserved.get(r, ())) - present[r]]


def unpublish_rounds(division, round_numbers=None, *, include_finished=False):
    """Revert published rounds with no real results back to draft.

    A round is eligible when it is PUBLISHED or IN_PROGRESS and carries no
    contested results — auto-materialized byes and forfeits do not count.
    Their slips are deleted and the status returns to DRAFT. Forfeited boards
    are removed so the editor regenerates real games rather than recreating
    the same forfeits on publish; ordinary bye-only boards remain editable,
    unless they leave out an entrant who joined after they were printed.
    ``round_numbers=None`` considers every published round.

    ``include_finished`` also takes back FINISHED rounds with no real results:
    bye-only rounds, which finish as soon as they are published. Removing an
    entrant before any game is played needs this, or deleting the entrant
    empties those rounds of boards and slips while they stay FINISHED.

    Returns the rounds actually unpublished (empty if none were eligible).
    """
    statuses = [RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
    if include_finished:
        statuses.append(RoundPairings.FINISHED)
    qs = division.round_pairings_set.filter(status__in=statuses)
    if round_numbers is not None:
        qs = qs.filter(round__in=round_numbers)
    candidates = list(qs.values_list("round", flat=True))
    if not candidates:
        return []
    rounds_with_real_results = set(
        division.result_slips.filter(round__in=candidates)
        .played()
        .values_list("round", flat=True)
    )
    to_unpublish = [r for r in candidates if r not in rounds_with_real_results]
    if not to_unpublish:
        return []
    with transaction.atomic():
        ResultSlip.objects.filter(
            division=division, round__in=to_unpublish
        ).not_played().delete()
        division.round_pairings_set.filter(round__in=to_unpublish).update(
            status=RoundPairings.DRAFT
        )
        # A forfeited game was dissolved into two absence boards. Keeping
        # those drafts would recreate the forfeits on the next publish, even
        # after the director cleared their results to start the round over.
        # Drop these rounds' boards so the ordinary lazy pairing path rebuilds
        # real games. Ordinary bye-only drafts retain their existing boards.
        reset_rounds = list(
            division.pairings.filter(round__in=to_unpublish, forfeit=True)
            .values_list("round", flat=True)
            .distinct()
        )
        # A board paired under a schedule entry that has since changed (the
        # director switched the round's strategy while it was published) is
        # stale: drop it too, so the round is drawn again under the new one.
        schedule = getattr(division, "settings", None)
        schedule = schedule.round_pairings if schedule else []
        reset_rounds += [
            rp.round
            for rp in division.round_pairings_set.filter(round__in=to_unpublish)
            if not rp.paired_under(schedule)
        ]
        # A board printed before an entrant joined (or rejoined) has no row for
        # them; kept as the draft, it would be published again without them.
        reset_rounds += _boards_miss_the_field(division, to_unpublish)
        division.pairings.filter(round__in=reset_rounds).delete()
    return to_unpublish


def reset_round_pairings(division, round_number):
    """Reset one published round; later published rounds must be undone first.

    Later drafts depend on these results and are discarded too. Earlier rounds,
    schedule blocks, and deliberately fixed pairings remain intact.
    """
    with transaction.atomic():
        rounds = division.round_pairings_set.select_for_update()
        current = rounds.filter(round=round_number).first()
        if current is None or current.status == RoundPairings.DRAFT:
            return []
        if (
            rounds.filter(round__gt=round_number)
            .exclude(status=RoundPairings.DRAFT)
            .exists()
            or division.result_slips.filter(round__gt=round_number).exists()
        ):
            raise ValueError(
                "Unpublish or reset later rounds first, starting with the last round."
            )
        division.result_slips.filter(round=round_number).delete()
        division.pairings.filter(round__gte=round_number).delete()
        rounds.filter(round__gte=round_number).update(status=RoundPairings.DRAFT)
        return [round_number]


def get_fixed_table(fixed_table_lookup, entrant_id, round_num):
    """Return (table_label, is_all) for an entrant in a round, or None.

    Round-specific assignments take priority over 'all' (-1) assignments.
    """
    specific = fixed_table_lookup.get((entrant_id, round_num))
    if specific is not None:
        return (specific, False)
    all_val = fixed_table_lookup.get((entrant_id, -1))
    if all_val is not None:
        return (all_val, True)
    return None


def resolve_fixed_table(first_ft, second_ft, first_rank, second_rank):
    """Resolve the effective table number when both players have fixed tables.

    Round-specific beats 'all'. If both are the same type, the higher-standing
    (lower rank number) player's table wins.
    """
    if first_ft[1] and not second_ft[1]:
        return second_ft[0]  # second is round-specific
    if second_ft[1] and not first_ft[1]:
        return first_ft[0]  # first is round-specific
    return first_ft[0] if first_rank < second_rank else second_ft[0]


def _ensure_cop_config(division, pd):
    """Seed COP config the first time a division with a COP round is paired, for
    a schedule that arrived without one. COP can't pair without ``cop_config``;
    rather than fail, drop in defaults (persisted, so the organizer can then tune
    them on the settings tab) and use them for this pairing. A division already
    configured is left alone; a schedule with no COP round never gets one.

    Only legacy data gets here: every schedule saved since the schedule command
    started seeding comes with its config already. And this write is not logged
    — it runs wherever pairings are regenerated, including a page render — so
    replay re-derives it. cop_config is in the digest, so it has to re-derive the
    same value every time: the frozen legacy defaults, which are also what this
    wrote when it was still being reached. Not ``DEFAULT_COP_CONFIG``, which moves."""
    if pd.cop_config or not any(rp.pairing == RP.COP for rp in pd.round_pairings):
        return
    cfg = dict(LEGACY_DEFAULT_COP_CONFIG)
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.cop_config = cfg
    settings_obj.save(update_fields=["cop_config"])
    pd.cop_config = cfg


def _playoff_history(pd):
    """Starts and repeats replayed from every played game.

    Playoff games are created here rather than by the engine, so they need the
    same first/second rule applied by hand — Baxter's ordinary one: fewest
    starts, then head-to-head, then recency. Seeding both trackers from the
    result history makes a series alternate naturally and keeps a playoff game's
    ``repeats`` count on the same footing as an ordinary pairing's.
    """
    starts = Starts()
    repeats = EngineRepeats()
    for slip in sorted(pd.result_slips, key=lambda s: s.round):
        pairing = EnginePairing(
            EnginePlayer(slip.first_key), EnginePlayer(slip.second_key)
        )
        starts.register(pairing, slip.round)
        repeats.add(pairing)
    return starts, repeats


def _orient_playoff_game(starts, playoff, high, low, round_num):
    """Who goes first in a playoff game: the start the director fixed, if any
    (``Playoff.fixed_starts``), else the ordinary starts rule. Either way it is
    recorded, so the series' later games follow on from it."""
    fixed = playoff.fixed_start(round_num, high, low) if playoff else None
    if fixed is None:
        return starts.add(
            EnginePairing(EnginePlayer(high), EnginePlayer(low)), round_num
        )
    other = low if fixed == high else high
    oriented = EnginePairing(EnginePlayer(fixed), EnginePlayer(other))
    starts.register(oriented, round_num)
    return oriented


def _add_missing_playoff_games(
    division, rp_obj, games, entrant_by_key, series_rows, starts, repeats
):
    """Create any scheduled playoff game a published round is missing.

    Published rounds are never rebuilt, so this only adds — existing pairings and
    their results are untouched. New games take the boards after the ones already
    assigned.
    """
    existing = {
        (p.series_id, p.game_number)
        for p in rp_obj.pairings.all()
        if p.series_id is not None
    }
    next_table = max((p.table for p in rp_obj.pairings.all()), default=0)
    for series, game in games:
        series_row = series_rows.get((series.key, series.position))
        if series_row is None or (series_row.pk, game.number) in existing:
            continue
        first_entrant = entrant_by_key.get(series.high)
        second_entrant = entrant_by_key.get(series.low)
        if not first_entrant or not second_entrant:
            continue
        oriented = _orient_playoff_game(
            starts, playoff_for(division), series.high, series.low, rp_obj.round
        )
        if oriented.first.key != series.high:
            first_entrant, second_entrant = second_entrant, first_entrant
        next_table += 1
        Pairing.objects.create(
            division=division,
            round=rp_obj.round,
            round_pairings=rp_obj,
            first=first_entrant,
            second=second_entrant,
            repeats=repeats.add(oriented),
            table=next_table,
            series=series_row,
            game_number=game.number,
        )
    rp_obj.update_status()


# A round in any of these states has printed boards: it is never re-paired.
_PRINTED = (RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS, RoundPairings.FINISHED)


def can_pair_round(rp, status_by_round) -> bool:
    """Whether a schedule entry's round can currently be (re)paired.

    The Python mirror of the engine's ``can_pair`` (``scrabble-pairing/src/
    pair.rs``), reading the lifecycle status (``{round: RoundPairings.status}``)
    rather than inferring it from result slips.
    """
    if status_by_round.get(rp.round) in _PRINTED:
        return False
    if RP.is_round_robin(rp.pairing):
        return True
    # A start before round 1 ("pair from 2" on a block starting at round 1) is
    # the seedings, like round 0; the engine reads it the same way.
    if rp.start_round <= 0:
        return True
    return status_by_round.get(rp.start_round) == RoundPairings.FINISHED


def pairable_rounds(round_pairings, status_by_round, bracket_rounds=()) -> list[int]:
    """The rounds that can be paired now: the schedule's, by ``can_pair_round``,
    and any unprinted round a bracket owns. A postscript playoff's rounds are
    outside the configured schedule, so they would otherwise never be paired."""
    rounds = [rp.round for rp in round_pairings if can_pair_round(rp, status_by_round)]
    scheduled = {rp.round for rp in round_pairings}
    rounds += [
        r
        for r in bracket_rounds
        if r not in scheduled and status_by_round.get(r) not in _PRINTED
    ]
    return sorted(set(rounds))


def rounds_needing_pairings(division) -> list[int]:
    """Pairable rounds with no boards yet."""
    pd = PairingData.for_division(division)
    status_by_round = dict(division.round_pairings_set.values_list("round", "status"))
    playoff = playoff_for(division)
    bracket_rounds = (
        build_bracket(playoff.config(), pd.result_slips).rounds if playoff else ()
    )
    paired = set(division.pairings.values_list("round", flat=True))
    return [
        r
        for r in pairable_rounds(pd.round_pairings, status_by_round, bracket_rounds)
        if r not in paired
    ]


def pair_unpaired_rounds(division) -> list[int]:
    """Draw every pairable round that has no boards, returning those rounds.

    Makes "pairable" imply "has draft pairings", so the Pair Rounds tab needs
    only a Publish action. A no-op once every pairable round has boards;
    otherwise a full ``regenerate_pairings``, which touches only drafts and is
    atomic, so a ``PairingError`` leaves the schedule as it was.
    """
    needing = rounds_needing_pairings(division)
    if needing:
        regenerate_pairings(division)
    return needing


@transaction.atomic
@as_derived
def regenerate_pairings(division):
    """Run the pairing algorithm and save results to the Pairing table.

    Only draft RoundPairings are deleted and recreated. Published, in-progress,
    and finished rounds are preserved. Atomic, so a PairingError (unsatisfiable
    fixed pairings) raised by ``pair()`` rolls back cleanly, leaving the existing
    schedule untouched for the caller to surface the error.

    A division with a playoff also gets its bracket's games. Those come from the
    derived bracket, not the engine: only the games the bracket says are needed
    are created, which is what keeps a clinched-away game from ever existing.
    """
    pd = PairingData.for_division(division)
    playoff = playoff_for(division)
    bracket = None
    playoff_config = None
    series_rows = {}
    if playoff is not None:
        playoff_config = playoff.config()
        bracket = build_bracket(playoff_config, pd.result_slips)
        series_rows = sync_series(playoff, bracket)
        # Reserved players sit out ordinary pairing for the whole playoff.
        pd.inactive_players = bracket.reserved_keys_by_round()
    if not pd.round_pairings and bracket is None:
        division.round_pairings_set.filter(status=RoundPairings.DRAFT).delete()
        division.pairings.filter(round_pairings__isnull=True).delete()
        return
    _ensure_cop_config(division, pd)
    # A round-robin block already under way keeps the field that started it; the
    # withdrawn player's remaining fixtures are dissolved below rather than
    # re-cut out of the template.
    committed = committed_field_rounds(division, pd)
    committed_keys = commit_withdrawn_to_field(
        pd, committed, _started_field(division, committed)
    )
    # A fixture naming a player who is out (withdrawn, and not restored to a
    # committed block above) lapses: their would-be opponent is paired like
    # anyone else. Honoured, it put a withdrawn player on a board, and the
    # board ordering below has no rank for them (a KeyError, a 500).
    out = {e.player.key for e in pd.entrants if e.dropped}
    if out:
        pd.fixed_pairings = {
            r: [pair for pair in pairs if not out.intersection(pair)]
            for r, pairs in pd.fixed_pairings.items()
        }
    engine_rounds = dict(pair_with_engine(pd)) if pd.round_pairings else {}
    engine_rounds = _repair_past_dissolved_rounds(
        division, pd, engine_rounds, committed, committed_keys
    )
    playoff_games = bracket.scheduled_by_round() if bracket is not None else {}
    if bracket is not None and playoff.timing == Playoff.POSTSCRIPT:
        # The main event ended at the qualification round, so a reserved round
        # holds playoff games and nothing else.
        for round_num in bracket.rounds:
            engine_rounds.pop(round_num, None)
    entrant_by_key = {
        e.player.player_number: e for e in division.entrants.select_related("player")
    }
    # Withdrawn entrants whose absence this division records rather than omits.
    # The policy is the division's, not the entrant's (``DivisionSettings.
    # withdrawal``); ``dropped`` is the per-entrant half — an entrant still
    # being paired plays their games and has nothing to forfeit.
    forfeiting = (
        list(division.entrants.filter(dropped=True))
        if withdrawal_policy(division) == DivisionSettings.FORFEIT
        else []
    )
    # Lazily resolve the bye opponent (created on first odd round) and map its
    # engine key to the division's bye entrant.
    bye_entrant = None

    def resolve_entrant(key):
        nonlocal bye_entrant
        if is_bye_key(key):
            if bye_entrant is None:
                bye_entrant = division.bye_entrant()
            return bye_entrant
        return entrant_by_key.get(key)

    start_round_by_round = {rp.round: rp.start_round for rp in pd.round_pairings}
    schedule_by_round = {rp.round: rp for rp in pd.round_pairings}
    fixed_table_lookup = {
        (ft.entrant_id, ft.round_number): ft.table_label
        for ft in division.fixed_tables.all()
    }
    try:
        raw_btm = division.settings.board_table_map
    except DivisionSettings.DoesNotExist:
        raw_btm = []
    board_table_map = parse_board_table_map(raw_btm)
    # Only delete draft rounds (cascades to their Pairing objects).
    # Also clean up any legacy pairings not linked to a RoundPairings.
    draft_rounds = list(
        division.round_pairings_set.filter(status=RoundPairings.DRAFT).values_list(
            "round", flat=True
        )
    )
    # Auto-created bye and forfeit results live in draft rounds until published;
    # drop them so the round can be re-paired cleanly (a draft round with a
    # lingering derived result would read as Partial and block regeneration).
    ResultSlip.objects.filter(
        division=division, round__in=draft_rounds
    ).not_played().delete()
    division.round_pairings_set.filter(status=RoundPairings.DRAFT).delete()
    division.pairings.filter(round_pairings__isnull=True).delete()

    # Seeding order, used as a fallback rank for entrants the round's standings
    # don't cover (see below).
    seed_rank = {p.key: i + 1 for i, p in enumerate(standings_after_round(pd, 0))}
    # Playoff games are oriented (and their repeats counted) here rather than by
    # the engine, from the same history the engine would have used.
    starts, repeats = _playoff_history(pd)

    def effective_fixed_table(first_entrant, second_entrant, round_num, ranks):
        """The table two players are pinned to this round, or None."""
        first_ft = get_fixed_table(fixed_table_lookup, first_entrant.pk, round_num)
        second_ft = get_fixed_table(fixed_table_lookup, second_entrant.pk, round_num)
        if first_ft and second_ft:
            return resolve_fixed_table(first_ft, second_ft, *ranks)
        if first_ft:
            return first_ft[0]
        if second_ft:
            return second_ft[0]
        return None

    rounds_to_build = set(engine_rounds) | set(playoff_games)
    if bracket is not None:
        # Every reserved round gets a container even when it holds no games —
        # a window whose series all clinched early still exists, and says so.
        rounds_to_build |= set(bracket.rounds)

    for round_num in sorted(rounds_to_build):
        # An ordinary round the engine returned empty (no field to pair yet)
        # gets no container: an empty draft would be publishable, and a round
        # printed with nobody in it stays printed after the entrants arrive. A
        # playoff window is the exception — it exists even when every series
        # clinched early, and says so.
        if (
            not engine_rounds.get(round_num)
            and not playoff_games.get(round_num)
            and (bracket is None or round_num not in bracket.rounds)
        ):
            continue
        # Create the RoundPairings container for this round.
        rp_obj, _ = RoundPairings.objects.get_or_create(
            division=division,
            round=round_num,
            defaults={"status": RoundPairings.DRAFT},
        )
        # Skip rounds that already have a non-draft status (shouldn't happen
        # since pair() skips finished rounds, but be defensive) — except that a
        # published playoff round can still *gain* a game: a director may
        # publish a whole window before a series goes 1–1 and needs its decider.
        # Adding the missing game is the mirror of the pruner removing one a
        # clinch retired; both keep a published window true to the bracket.
        if rp_obj.status != RoundPairings.DRAFT:
            if playoff_games.get(round_num) and rp_obj.status in (
                RoundPairings.PUBLISHED,
                RoundPairings.IN_PROGRESS,
            ):
                _add_missing_playoff_games(
                    division,
                    rp_obj,
                    playoff_games[round_num],
                    entrant_by_key,
                    series_rows,
                    starts,
                    repeats,
                )
            continue

        entry = schedule_by_round.get(round_num)
        if entry is not None:
            rp_obj.paired_with = str(entry.pairing)
            rp_obj.paired_from = entry.start_round
            rp_obj.save(update_fields=["paired_with", "paired_from"])

        start_round = start_round_by_round.get(round_num, 0)
        standings = standings_after_round(pd, start_round)
        rank = {p.key: i + 1 for i, p in enumerate(standings)}
        # A full round-robin schedule is generated up front, so later rounds
        # have no standings yet (no results played). Fall back to seeding order
        # for any entrant the standings don't cover, keeping board ordering and
        # fixed-table resolution well defined.
        for key, seed in seed_rank.items():
            rank.setdefault(key, len(standings) + seed)

        # Resolve entrants and effective fixed table for each pairing. Each entry
        # carries a sort key: playoff games take the top boards, best seed first,
        # then ordinary games by standings rank. Bye pairings are set aside: they
        # get no table and don't participate in the board-ordering sort.
        resolved = []
        bye_pairings = []
        # Fixtures the withdrawn player's absence dissolves in a committed
        # round-robin round: the opponent takes the bye, the absentee a forfeit.
        # Same shape as every other absence, so nothing downstream can tell a
        # dissolved fixture from a withdrawal that predated the pairing.
        dissolved = []
        for p in engine_rounds.get(round_num, []):
            first_entrant = resolve_entrant(p.first.key)
            second_entrant = resolve_entrant(p.second.key)
            if not first_entrant or not second_entrant:
                continue
            if is_bye_key(p.first.key) or is_bye_key(p.second.key):
                if p.first.key in committed_keys or p.second.key in committed_keys:
                    # The template handed the withdrawn player the round's bye.
                    # It is theirs to forfeit; nobody else gains one.
                    absent = (
                        first_entrant
                        if p.first.key in committed_keys
                        else second_entrant
                    )
                    dissolved.append((absent, None))
                    continue
                bye_pairings.append((p, first_entrant, second_entrant))
                continue
            if p.first.key in committed_keys and p.second.key in committed_keys:
                # Two absentees due to meet: nobody is left to take a bye from
                # it, and each forfeits on their own.
                dissolved += [(first_entrant, None), (second_entrant, None)]
                continue
            if p.first.key in committed_keys or p.second.key in committed_keys:
                if p.first.key in committed_keys:
                    absent, opponent = first_entrant, second_entrant
                else:
                    absent, opponent = second_entrant, first_entrant
                dissolved.append((absent, opponent))
                continue
            ranks = (rank[p.first.key], rank[p.second.key])
            effective = effective_fixed_table(
                first_entrant, second_entrant, round_num, ranks
            )
            resolved.append(
                (
                    p.repeats,
                    first_entrant,
                    second_entrant,
                    effective,
                    (1, min(ranks)),
                    None,
                    None,
                )
            )

        for series, game in playoff_games.get(round_num, []):
            # A series only schedules games once both participants are known,
            # but be defensive: an entrant withdrawn out from under the snapshot
            # should skip its game, not crash the whole regeneration.
            if series.high is None or series.low is None:
                continue
            first_entrant = entrant_by_key.get(series.high)
            second_entrant = entrant_by_key.get(series.low)
            if not first_entrant or not second_entrant:
                continue
            # Who goes first: Baxter's ordinary starts rule, so a series
            # alternates and a participant's tournament-wide starts stay level.
            oriented = _orient_playoff_game(
                starts, playoff, series.high, series.low, round_num
            )
            if oriented.first.key != series.high:
                first_entrant, second_entrant = second_entrant, first_entrant
            reps = repeats.add(oriented)
            seeds = [
                seed
                for seed in (
                    playoff_config.seed_of(series.high),
                    playoff_config.seed_of(series.low),
                )
                if seed
            ]
            ranks = (rank.get(series.high, 1), rank.get(series.low, 1))
            effective = effective_fixed_table(
                first_entrant, second_entrant, round_num, ranks
            )
            resolved.append(
                (
                    reps,
                    first_entrant,
                    second_entrant,
                    effective,
                    (0, min(seeds, default=0)),
                    series_rows.get((series.key, series.position)),
                    game.number,
                )
            )

        # Order pairings so the top game claims the first board. Fixed-table
        # pairings are placed at their forced table; the rest fill remaining
        # boards in this order.
        resolved.sort(key=lambda r: r[4])
        ids = list(range(len(resolved)))
        fixed_by_id = {i: r[3] for i, r in enumerate(resolved) if r[3] is not None}
        try:
            table_by_id = assign_tables(
                ids,
                fixed_by_id,
                board_table_map,
                describe=lambda i: (
                    f"Round {round_num}: {resolved[i][1].player.name} vs "
                    f"{resolved[i][2].player.name}"
                ),
            )
        except ValueError as e:
            # A pinned table the board map no longer has, or too few boards:
            # the director's to fix, so surface it rather than 500.
            raise PairingError(str(e)) from e

        for i, entry in enumerate(resolved):
            reps, first_entrant, second_entrant, _, _, series_row, game_number = entry
            table_order, table_label = table_by_id[i]
            Pairing.objects.create(
                division=division,
                round=round_num,
                round_pairings=rp_obj,
                first=first_entrant,
                second=second_entrant,
                repeats=reps,
                table=table_order,
                table_label=table_label,
                series=series_row,
                game_number=game_number,
            )

        # Bye pairings carry no table; the bye result is recorded when the round
        # is published (see materialize_absences). Show the real player first for
        # readability — orientation is display-only, the result encodes the win.
        for p, first_entrant, second_entrant in bye_pairings:
            if is_bye_key(p.first.key):
                first_entrant, second_entrant = second_entrant, first_entrant
            Pairing.objects.create(
                division=division,
                round=round_num,
                round_pairings=rp_obj,
                first=first_entrant,
                second=second_entrant,
                repeats=p.repeats,
                table=0,
            )

        # A dissolved fixture: the opponent's bye, then the absentee's forfeit
        # (only if this division records absences at all).
        record_absence = withdrawal_policy(division) == DivisionSettings.FORFEIT
        for absent, opponent in dissolved:
            if opponent is not None:
                absence_row(division, rp_obj, opponent, forfeit=False)
            if record_absence:
                absence_row(division, rp_obj, absent, forfeit=True)

        # A withdrawn entrant whose absence is recorded as forfeits gets the same
        # shape, flagged. These are added *on top* of what the engine returned
        # rather than mixed into it: the engine never saw the withdrawn entrant
        # (``dropped`` removes them from the pairable field), so the odd-field
        # bye above was computed on the remaining players and adding these
        # cannot disturb its parity. A committed round has already dealt with
        # them just above (the absentees it restored), so they are skipped
        # here; one who left before the block began was never restored.
        for entrant in forfeiting:
            if round_num not in committed or entrant.key not in committed_keys:
                absence_row(division, rp_obj, entrant, forfeit=True)

    if bracket is not None:
        # Published rounds are not rebuilt above, so a correction that retired
        # one of their games is applied here.
        prune_unnecessary_pairings(division, bracket)
