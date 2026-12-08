"""Baxter's driver for ``pairing_diagram``: turns pairings into its input spec.

The renderer knows nothing about Baxter. This is the other half: it builds the
spec from either

* the engine, for a strategy over a synthetic field (``Player 1`` .. ``Player
  n``, seeded in that order) — what documentation wants, or
* a division's stored pairings, for the rounds asked for.

Brackets can be coloured by the groups the rounds form (``group_by_block``):
players joined by any game across the rounds shown are one group, which for a
quads or sixes block is exactly its quads and sixes.
"""

import json

from tournaments.pairing.round_pairing import RP, default_block_rounds

BYE = "Bye"


def spec_from_engine(strategy, n_players, rounds=None, *, title=None, groups=True):
    """The diagram spec for ``strategy`` pairing ``n_players`` from scratch.

    ``rounds`` defaults to the strategy's default block length (3 for quads, 5
    for sixes, n-1 for a round robin), else 1. Seeds follow the names: Player 1
    is the top seed.
    """
    import scrabble_pairing_py

    rp = RP(strategy)  # refuses an unknown strategy with the valid ones
    if rounds is None:
        rounds = default_block_rounds(n_players).get(rp, 1)
    names = [f"Player {i}" for i in range(1, n_players + 1)]
    engine_input = {
        "players": [
            {"name": name, "rating": 2000 - 10 * i} for i, name in enumerate(names)
        ],
        "round_pairings": [
            {"round": r, "start_round": 0, "pairing": str(rp)}
            for r in range(1, rounds + 1)
        ],
    }
    out = json.loads(scrabble_pairing_py.pair_json(json.dumps(engine_input)))
    index = {name: i for i, name in enumerate(names)}
    spec_rounds = []
    for rnd in out:
        if rnd.get("error"):
            raise ValueError(f"round {rnd['round']}: {rnd['error']}")
        spec_rounds.append(
            {
                "label": f"Round {rnd['round']}",
                "pairs": [
                    _pair(index, p["first"], p["second"]) for p in rnd["pairings"]
                ],
            }
        )
    spec = {
        "title": title or f"{rp.label}, {n_players} players",
        "players": names,
        "rounds": spec_rounds,
    }
    return group_by_block(spec) if groups else spec


def spec_from_division(division, round_numbers, *, title=None, groups=True):
    """The diagram spec for ``division``'s stored pairings in ``round_numbers``.

    Players are the division's entrants in seed order, withdrawn ones included
    (they may be on the boards shown).
    """
    entrants = list(division.entrants.select_related("player").order_by("number"))
    names = [e.player.name for e in entrants]
    index = {e.pk: i for i, e in enumerate(entrants)}
    spec_rounds = []
    for r in round_numbers:
        pairs = []
        for p in division.pairings.filter(round=r).select_related(
            "first__player", "second__player"
        ):
            ends = [
                None if e.player.is_bye else index.get(e.pk)
                for e in (p.first, p.second)
            ]
            ends.sort(key=lambda i: i is None)
            if ends[0] is None:
                continue
            pairs.append({"players": ends})
        spec_rounds.append({"label": f"Round {r}", "pairs": pairs})
    spec = {
        "title": title or f"{division.tournament.name} — {division.name}",
        "players": names,
        "rounds": spec_rounds,
    }
    return group_by_block(spec) if groups else spec


def _pair(index, first, second):
    ends = [None if n == BYE else index[n] for n in (first, second)]
    ends.sort(key=lambda i: i is None)
    return {"players": ends}


def group_by_block(spec):
    """Colour each bracket by the group its players form across the rounds.

    A group is a connected component of "played each other in these rounds".
    Its legend label names its size (a quad, a six, else a group of n) and its
    seeds; a group that includes the bye counts the bye as a member, so a quad
    of three players and the bye is still a quad.
    """
    n = len(spec["players"])
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    has_bye = set()
    for rnd in spec["rounds"]:
        for p in rnd["pairs"]:
            a, b = p["players"]
            if b is None:
                has_bye.add(a)
            else:
                parent[find(a)] = find(b)
    members = {}
    for i in range(n):
        members.setdefault(find(i), []).append(i)
    # One group spanning the field, or groups that are only the pairs (a
    # single Swiss round), is no grouping: leave the brackets uncoloured.
    if len(members) == 1 or all(len(m) <= 2 for m in members.values()):
        return spec
    groups, key_of = {}, {}
    for k, root in enumerate(sorted(members, key=lambda r: min(members[r])), 1):
        seeds = members[root]
        bye = any(s in has_bye for s in seeds)
        size = len(seeds) + bye
        kind = {4: "Quad", 6: "Six"}.get(size, f"Group of {size}")
        seed_list = ", ".join([str(s + 1) for s in seeds] + (["bye"] if bye else []))
        key = f"g{k}"
        groups[key] = {"label": f"{kind}: {seed_list}"}
        key_of[root] = key
    rounds = [
        {
            **rnd,
            "pairs": [
                {**p, "group": key_of[find(p["players"][0])]} for p in rnd["pairs"]
            ],
        }
        for rnd in spec["rounds"]
    ]
    return {**spec, "rounds": rounds, "groups": groups}
