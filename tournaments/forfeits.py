"""Withdrawals and forfeits: what happens to the rounds a player is not playing.

The two halves of a withdrawal live apart on purpose. ``Entrant.dropped`` is the
per-entrant fact — this player is out — and the engine reads it to keep them out
of the pairable field. ``DivisionSettings.withdrawal`` is the division's rule for
what their absence *records*: nothing (``OMIT``), or a loss by the division's
``forfeit_spread`` every round (``FORFEIT``). See plans/PLAN_FORFEITS.md §3.

**Future rounds need nothing from this module.** They are derived at pair and
publish time (``generate_pairings``): a dropped entrant gets a bye-shaped row in
each draft round, and publish turns it into the slip. This module exists for the
rounds that are already *printed* — published or in progress — which
regeneration will never touch again.

For those, the printed game is dissolved and each player takes a bye-shaped row
of their own: the opponent a bye, the absentee a forfeit. That is what TSH does
(``ForfeitLOSS`` repairs both players onto opponent 0), and it is what makes a
withdrawal before pairing and one after it the same thing — both end at
``Pairing(absentee, bye)``, and nothing downstream has to ask which it is
looking at.

Under ``OMIT`` the absentee simply gets no row at all, which is the honest
reading of "leave the rounds blank" and still lets the round finish: the
opponent has their bye, and the round is no longer waiting on a game nobody will
play.
"""

from django.db import models

from tournaments.events import EventResult, records_event
from tournaments.generate_pairings import (
    BYE_LOSER_SCORE,
    absence_row,
    absence_spread,
    materialize_absences,
    withdrawal_policy,
)
from tournaments.models import (
    DivisionSettings,
    ResultSlip,
    RoundPairings,
    division_named,
    entrant_numbered,
)
from tournaments.playoff import (
    conflicts_for_single_result,
    playoff_for,
    results_changed,
)

# The rounds this module can act on: printed, not yet closed. A DRAFT round is
# regenerated from scratch and needs no repair; a FINISHED one is history.
OPEN_STATUSES = (RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS)


class ForfeitError(Exception):
    """A forfeit or withdrawal that cannot be applied to the state as it is."""


def game_in_round(division, round_num, entrant):
    """The entrant's game in a round, or None.

    Refuses to guess when there are two. TSH's ``floss`` makes the same check
    from the other side — it verifies the opponent's own record names the
    forfeiting player, and warns that the file is corrupt rather than proceeding
    (``enfwop``). Baxter keeps both players on one row so they cannot disagree
    that way, but a player appearing in two games in one round is the same class
    of inconsistency, and guessing which to dissolve would make it worse.
    """
    rows = list(
        division.pairings.filter(
            models.Q(first=entrant) | models.Q(second=entrant), round=round_num
        ).select_related("first__player", "second__player")
    )
    if len(rows) > 1:
        raise ForfeitError(
            f"{entrant.name} appears in {len(rows)} games in round {round_num}; "
            "fix the pairings before recording a forfeit."
        )
    return rows[0] if rows else None


def resolve_absence(
    division, round_pairings, entrant, *, record_absence, keep_played=False
):
    """Give ``entrant`` and their opponent their rows for one printed round.

    A game that already has a result is refused, unless ``keep_played``: a
    withdrawal takes effect from here on, so a game the player has already
    played in a round still open (the usual state mid-tournament — they finish
    their game and leave before the round does) simply stands.

    Returns what was done, as ``{"round": n, "opponent": key or None}``, or None
    if there was nothing to do. The caller records that as the payload's account
    of the change; replay recomputes it rather than reading it back.
    """
    round_num = round_pairings.round
    pairing = game_in_round(division, round_num, entrant)
    opponent = None
    if pairing is not None:
        other = pairing.second if pairing.first_id == entrant.pk else pairing.first
        if other.player.is_bye:
            # Already a bye-shaped row, so there is no game to dissolve and
            # nobody to hand a bye to — but it may still be a *winning* bye,
            # and a withdrawn player never keeps one of those.
            #
            # **Checked before the result guard below, not after.** A bye's
            # result is written at publish, so asking about the result first
            # made this the "already has a result" refusal — and withdrawing
            # somebody who held the round's bye is not a corner case, an odd
            # field byes a different player every round. It refused the whole
            # withdrawal, flag included, because the command is atomic.
            return _retire_bye(
                division, round_pairings, pairing, record_absence=record_absence
            )
        if getattr(pairing, "result", None) is not None:
            if keep_played:
                return None
            raise ForfeitError(
                f"{entrant.name}'s round {round_num} game already has a result."
            )
        opponent = other
        pairing.delete()
    elif not record_absence:
        # No game to dissolve and nothing to record: the round is already blank
        # for this entrant, which is what OMIT wants.
        return None

    if opponent is not None:
        absence_row(division, round_pairings, opponent, forfeit=False)
    if record_absence:
        absence_row(division, round_pairings, entrant, forfeit=True)
    # Idempotent, and the one place a bye or forfeit slip is written.
    materialize_absences(division, round_num)
    round_pairings.update_status()
    return {
        "round": round_num,
        "opponent": opponent.key if opponent is not None else None,
    }


def _retire_bye(division, round_pairings, pairing, *, record_absence):
    """Take the win off a withdrawn entrant's bye.

    **A withdrawn player never gets the winning side of a bye**, whichever kind
    it was: the round's own rotation bye, or one handed over when an opponent
    withdrew first. Neither survives the player leaving, and not having to tell
    them apart is what makes the rule usable — the data does not distinguish
    them, and a policy that needed it to could not be implemented.

    Under ``FORFEIT`` the row becomes a forfeit; the slip is dropped and
    rewritten by ``materialize_absences``, so the direction and the start still
    come from the one writer. Under ``OMIT`` the row goes entirely, which is the
    same nothing that policy leaves for a dissolved game.

    Already a forfeit means already retired, and returns None so the withdrawal
    records no change for that round.
    """
    if pairing.forfeit:
        return None
    slip = getattr(pairing, "result", None)
    if not record_absence:
        if slip is not None:
            slip.delete()
        pairing.delete()
        round_pairings.update_status()
        return {"round": round_pairings.round, "opponent": None}

    pairing.forfeit = True
    pairing.save(update_fields=["forfeit"])
    if slip is None:
        materialize_absences(division, round_pairings.round)
    else:
        # Turned round rather than rewritten, so a spread the director set on
        # this row by hand survives. A slip still at the division's bye spread
        # was never overridden, so it takes the forfeit spread instead.
        slip.winner, slip.loser = slip.loser, slip.winner
        if (slip.winner_score, slip.loser_score) == (
            absence_spread(division),
            BYE_LOSER_SCORE,
        ):
            slip.winner_score = absence_spread(division, forfeit=True)
        # The bye leads either way, so the real player is charged no start.
        slip.winner_started = True
        slip.save(update_fields=["winner", "loser", "winner_score", "winner_started"])
    round_pairings.update_status()
    return {"round": round_pairings.round, "opponent": None}


def forfeit_series_game(division, round_pairings, pairing, entrant):
    """``entrant`` forfeits a playoff game: the opponent wins it by the
    division's forfeit spread, as an ordinary result on the series game.

    Not a bye and a forfeit, as an ordinary game becomes: a series game is
    derived from the bracket, which counts only a result between the series'
    two players. Dissolving the game would leave the series waiting on it, and
    the next redraw would print it again beside the bye rows, with both players
    in two games that round (plans/PLAN_PLAYOFFS.md: a withdrawal inside the
    bracket is recorded as a forfeit result). As a result, it clinches the
    series exactly as a played game would, and retires the games that makes
    unnecessary.

    ``Pairing.forfeit`` stays off: it marks a bye-shaped row, and a series game
    is a board between two players.
    """
    round_num = round_pairings.round
    if getattr(pairing, "result", None) is not None:
        raise ForfeitError(
            f"{entrant.name}'s round {round_num} game already has a result."
        )
    opponent = pairing.second if pairing.first_id == entrant.pk else pairing.first
    winner_score = absence_spread(division, forfeit=True)
    conflicts = conflicts_for_single_result(
        division, pairing, opponent.key, winner_score, BYE_LOSER_SCORE
    )
    if conflicts:
        raise ForfeitError(" ".join(conflicts))
    ResultSlip.objects.create(
        division=division,
        round=round_num,
        pairing=pairing,
        winner=opponent,
        winner_score=winner_score,
        loser=entrant,
        loser_score=BYE_LOSER_SCORE,
        # The board owns the start, as for any result on a printed game.
        winner_started=opponent.pk == pairing.first_id,
    )
    results_changed(division, round_pairings)
    return {"round": round_num, "opponent": opponent.key, "playoff": True}


def in_unfinished_bracket(division, entrant):
    """Whether ``entrant`` qualified for the division's playoff and the bracket
    still has a series to decide.

    Every qualifier is held out of ordinary pairing for the whole playoff
    (``Bracket.reserved_keys_by_round``), so the whole field of qualifiers is in
    the bracket until it is complete, not only the players with a game today.
    """
    playoff = playoff_for(division)
    if playoff is None:
        return False
    bracket = playoff.bracket()
    return entrant.key in bracket.config.seeds and not bracket.complete


def _open_rounds(division):
    return division.round_pairings_set.filter(status__in=OPEN_STATUSES).order_by(
        "round"
    )


def _resolve_open_rounds(division, entrant, *, record_absence):
    """Repair every printed round the entrant is no longer going to play."""
    resolved = []
    for rp in _open_rounds(division):
        change = resolve_absence(
            division, rp, entrant, record_absence=record_absence, keep_played=True
        )
        if change is not None:
            resolved.append(change)
    return resolved


def _invalidate_drafts(division):
    """Draft rounds were paired around a different field, so drop them.

    The same thing the entrants grid does on a roster change, and for the same
    reason: the lazy Pair-Rounds render re-pairs. Regenerating here would let a
    PairingError from an unrelated round abort the withdrawal.
    """
    division.round_pairings_set.filter(status=RoundPairings.DRAFT).delete()


@records_event("division_absence_settings_saved")
def save_absence_settings(tournament, actor, payload):
    """payload: {division, withdrawal, bye_spread, forfeit_spread} — how
    absences are scored. A payload logged before ``forfeit_spread`` existed
    scored forfeits at ``bye_spread``, and replays that way.

    Its own command rather than a corner of ``division_settings_saved``, which
    is the *schedule's* writer: changing how a withdrawal is scored should not
    require sending a whole block list, and a block list is not something a
    settings form should be able to get wrong.
    """
    division = division_named(tournament, payload["division"])
    settings_obj, _ = DivisionSettings.objects.get_or_create(division=division)
    settings_obj.withdrawal = payload["withdrawal"]
    settings_obj.bye_spread = payload["bye_spread"]
    settings_obj.forfeit_spread = payload.get("forfeit_spread", payload["bye_spread"])
    settings_obj.save(update_fields=["withdrawal", "bye_spread", "forfeit_spread"])
    # Draft rounds were laid out under the old rule, so they are stale — a
    # division switching to FORFEIT wants its forfeit rows, and one switching
    # away wants them gone.
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=settings_obj)


@records_event("entrant_withdrawn")
def withdraw_entrant(tournament, actor, payload):
    """payload: {division, player} — the entrant withdraws from here on.

    ``resolved`` is added to the recorded payload as the account of which
    printed rounds were repaired and against whom. Like
    ``result_starts_corrected``, replay recomputes it from the same state rather
    than reading it back, so the log stays a record of what happened and never
    becomes an instruction that could apply differently a second time.
    """
    division = division_named(tournament, payload["division"])
    entrant = entrant_numbered(division, payload["player"])
    if in_unfinished_bracket(division, entrant):
        # A dropped bracket player's series could never reach a majority, so
        # nothing after it would ever be scheduled (plans/PLAN_PLAYOFFS.md).
        raise ForfeitError(
            f"{entrant.name} is in the playoff, and a player cannot withdraw from "
            "a bracket. Forfeit their playoff games instead, on Pair Rounds, as "
            "each one is published."
        )
    record_absence = withdrawal_policy(division) == DivisionSettings.FORFEIT
    entrant.dropped = True
    entrant.save(update_fields=["dropped"])
    resolved = _resolve_open_rounds(division, entrant, record_absence=record_absence)
    _invalidate_drafts(division)
    return EventResult(
        payload={**payload, "resolved": resolved},
        division=division,
        result=entrant,
    )


@records_event("entrant_rejoined")
def rejoin_entrant(tournament, actor, payload):
    """payload: {division, player} — the entrant is pairable again.

    Nothing is undone. The rounds they missed keep the rows and slips written
    while they were out, which is the whole reason a withdrawal needs no "as of
    round N": the log already orders it against the publishes around it.
    """
    division = division_named(tournament, payload["division"])
    entrant = entrant_numbered(division, payload["player"])
    entrant.dropped = False
    entrant.save(update_fields=["dropped"])
    _invalidate_drafts(division)
    return EventResult(payload=payload, division=division, result=entrant)


@records_event("game_forfeited")
def forfeit_game(tournament, actor, payload):
    """payload: {division, round, player} — one player forfeits one printed game.

    Issue #57 scenario 1, and independent of the division's ``withdrawal``
    setting: that rule governs what a *withdrawal* records, while this is a
    director saying outright that this player forfeited this game.
    """
    division = division_named(tournament, payload["division"])
    entrant = entrant_numbered(division, payload["player"])
    round_num = payload["round"]
    rp = division.round_pairings_set.filter(round=round_num).first()
    if rp is None or rp.status not in OPEN_STATUSES:
        raise ForfeitError(
            f"Round {round_num} is not published, so it has no game to forfeit."
        )
    pairing = game_in_round(division, round_num, entrant)
    if pairing is not None and pairing.series_id is not None:
        change = forfeit_series_game(division, rp, pairing, entrant)
    else:
        change = resolve_absence(division, rp, entrant, record_absence=True)
    if change is None:
        raise ForfeitError(
            f"{entrant.name} has no game to forfeit in round {round_num}."
        )
    # The printed game became a bye and a forfeit, which changes the history
    # the drafts were drawn from: who has started, who has had a bye. Drafts
    # kept from before would publish the old starts (found by the fuzzer).
    _invalidate_drafts(division)
    return EventResult(
        payload={**payload, "resolved": [change]}, division=division, result=entrant
    )
