"""One entrant's history in a division: the director's Player tab.

Read straight off the result slips, so it shows what has been recorded — a round
with no slip for this player yet is not listed. Byes and forfeits are rows of
their own (they count in the record and spread, as in the standings) but are
not opponents: the opponent tally is other entrants only.
"""

from dataclasses import dataclass, field

from tournaments.display import division_labels, label_entrants
from tournaments.models import Entrant


@dataclass
class RoundRow:
    round: int
    opponent: Entrant | None  # None for a bye or forfeit
    kind: str  # "game", "bye" or "forfeit"
    score: int
    opponent_score: int
    started: bool
    record: str = ""  # after this round
    total_spread: int = 0  # after this round

    @property
    def spread(self):
        return self.score - self.opponent_score

    @property
    def result(self):
        if self.spread > 0:
            return "W"
        if self.spread < 0:
            return "L"
        return "T"


@dataclass
class OpponentRow:
    entrant: Entrant
    rounds: list[int] = field(default_factory=list)
    wins: int = 0
    losses: int = 0
    ties: int = 0

    @property
    def games(self):
        return len(self.rounds)

    @property
    def record(self):
        return _record(self.wins, self.losses, self.ties)


def _record(wins, losses, ties):
    def fmt(value):
        return f"{value:.1f}".rstrip("0").rstrip(".")

    return f"{fmt(wins + 0.5 * ties)}-{fmt(losses + 0.5 * ties)}"


def player_history(division, entrant):
    """``(rounds, opponents)`` for ``entrant``.

    ``rounds`` is one :class:`RoundRow` per result slip, in round order, each
    carrying the running record and spread. ``opponents`` is every other
    entrant, most-played first, then most recently played, so the ones never
    met come last (in seed order).
    """
    slips = (
        division.result_slips.filter(winner=entrant)
        | division.result_slips.filter(loser=entrant)
    ).select_related("winner__player", "loser__player")
    slips = sorted(slips, key=lambda s: (s.round, s.pk))

    others = list(
        division.entrants.exclude(pk=entrant.pk)
        .select_related("player")
        .order_by("number")
    )
    labels = division_labels(division)
    label_entrants(labels, others, [entrant])
    by_pk = {e.pk: OpponentRow(e) for e in others}

    rounds = []
    wins = losses = ties = total = 0
    for slip in slips:
        won = slip.winner_id == entrant.pk
        opp = slip.loser if won else slip.winner
        if opp.player.is_bye:
            # The bye beating the player is a forfeit (plans/PLAN_FORFEITS.md).
            kind, opponent = ("bye" if won else "forfeit"), None
        else:
            kind = "game"
            opponent = by_pk[opp.pk].entrant if opp.pk in by_pk else opp
        row = RoundRow(
            round=slip.round,
            opponent=opponent,
            kind=kind,
            score=slip.winner_score if won else slip.loser_score,
            opponent_score=slip.loser_score if won else slip.winner_score,
            started=slip.winner_started == won,
        )
        if row.result == "W":
            wins += 1
        elif row.result == "L":
            losses += 1
        else:
            ties += 1
        total += row.spread
        row.record = _record(wins, losses, ties)
        row.total_spread = total
        rounds.append(row)

        tally = by_pk.get(opp.pk) if kind == "game" else None
        if tally is not None:
            tally.rounds.append(slip.round)
            if row.result == "W":
                tally.wins += 1
            elif row.result == "L":
                tally.losses += 1
            else:
                tally.ties += 1

    # Most-played first, then most recently played; the unmet keep seed order.
    opponents = sorted(
        by_pk.values(),
        key=lambda o: (-o.games, -o.rounds[-1] if o.rounds else 0),
    )
    return rounds, opponents
