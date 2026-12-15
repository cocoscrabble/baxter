"""Presenter for a division's playoff: the bracket, its series and the
placements, flattened for the playoff tab and the live bracket.

Reads only. The bracket itself is derived in ``playoff.py``; this names its
players and groups its series for display.
"""

from .display import label_standings
from .pairing.base import PairingData, standings_after_round
from .playoff import build_bracket, final_placements


def series_row(series, names):
    """One series flattened for the bracket template.

    A ``Series`` carries participant *keys*; the template needs names to show.
    The "who won" highlights are resolved here, on the keys, rather than left to
    the template to rederive by comparing the rendered strings — two players in
    one bracket may share a name, and that comparison would light up both rows.
    """

    def name(key):
        return names.get(key, key) if key else key

    return {
        "label": series.label,
        "status": series.status,
        "max_games": series.max_games,
        "high": name(series.high),
        "low": name(series.low),
        "high_score": series.high_score,
        "low_score": series.low_score,
        "high_spread": series.high_spread,
        "high_won": series.winner is not None and series.winner == series.high,
        "low_won": series.winner is not None and series.winner == series.low,
        "winner": name(series.winner),
        "decided_by": series.decided_by,
        "games": [
            {
                "number": g.number,
                "round": g.round,
                "status": g.status,
                "played": g.played,
                "tied": g.tied,
                "high_score": g.high_score,
                "low_score": g.low_score,
                "winner": name(g.winner),
            }
            for g in series.games
        ],
    }


def playoff_context(division, playoff):
    """Bracket, placements and headline state for a division's playoff pages."""
    pd = PairingData.for_division(division)
    bracket = build_bracket(playoff.config(), pd.result_slips)
    standings = standings_after_round(pd, division.max_round(), include_dropped=True)
    numbers = {
        e.player.player_number: e.number
        for e in division.entrants.select_related("player")
    }
    # Disambiguate first: the bracket, the placements and the qualifiers table
    # all take their names from these rows.
    label_standings(division, standings)
    names = {p.key: p.name for p in standings}
    placements = final_placements(bracket, standings, numbers)
    # Group the series into their windows so the template can render the bracket
    # column by column, which is how a bracket is read.
    windows = [
        {
            "index": window.index,
            "rounds": list(window.rounds),
            "series": [
                series_row(s, names) for s in bracket.series if s.window == window.index
            ],
        }
        for window in bracket.windows
    ]
    return {
        "division": division,
        "playoff": playoff,
        "bracket": bracket,
        "windows": windows,
        "names": names,
        "placements": placements,
        "bracket_placements": placements[: playoff.qualifier_count],
        "field_placements": placements[playoff.qualifier_count :],
        # The recorded snapshot's stored name may predate a later clash, so show
        # the same label the rest of the page uses.
        "seeds": [
            {**seed, "player": names.get(seed.get("key"), seed.get("player"))}
            for seed in playoff.seeds
        ],
    }
