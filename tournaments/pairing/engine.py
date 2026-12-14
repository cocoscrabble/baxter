"""Engine adapter: run pairing through the `scrabble_pairing_py` Rust extension.

The ORM-facing layer (``PairingData`` assembly, standings display, the
publish/regenerate lifecycle) stays in Python; only the pairing *computation* is
the Rust engine. ``pair_with_engine`` is the single entry point.
"""

import json
import re

from tournaments.models import DEFAULT_COP_CONFIG
from tournaments.pairing.base import (
    DisplayPairing,
    PairingData,
    PairingError,
    Player,
)


def _cop_config_to_input(c: dict | None) -> dict | None:
    """Expand DivisionSettings' scalar ``cop_config`` into the engine's
    ``CopConfig`` shape (``scrabble-pairing/src/model.rs``): the per-round-array
    fields become single-element arrays (the engine forward-fills them to the
    round count). Returns ``None`` when there's nothing usable, so a COP round
    without config fails loudly in the engine rather than pairing on defaults."""
    if not c or not c.get("place_prizes"):
        return None

    def arr(v):
        return v if isinstance(v, list) else [v]

    return {
        "place_prizes": int(c["place_prizes"]),
        "gibson_spreads": arr(
            c.get("gibson_spread", DEFAULT_COP_CONFIG["gibson_spread"])
        ),
        "hopefulness": arr(c.get("hopefulness", 0.05)),
        "control_loss_thresholds": arr(c.get("control_loss_threshold", 0.25)),
        # None: the engine's default, control loss in the last few rounds.
        "control_loss_activation_round": (
            None
            if c.get("control_loss_activation_round") is None
            else int(c["control_loss_activation_round"])
        ),
        "simulations": int(c.get("simulations", 1000)),
        "always_wins_simulations": int(c.get("always_wins_simulations", 1000)),
        "disallow_repeat_byes": bool(c.get("disallow_repeat_byes", False)),
        # Neither is in the settings form yet; both default off/engine-chosen.
        "top_down_byes": bool(c.get("top_down_byes", False)),
        "max_simulations": int(c.get("max_simulations", 0)),
    }


def pairing_data_to_input(pd: PairingData) -> dict:
    """Serialize a ``PairingData`` into the Rust engine's JSON boundary shape
    (``scrabble-pairing/src/model.rs``).

    **This is the one place the two vocabularies meet.** Every ``name`` field
    below is an *opaque key* to the engine — it is the player number, not the
    player's name. The engine only ever compares these strings for equality (and
    case-insensitively against ``BYE_NAME``), so it neither knows nor cares which
    it is given; keeping the field spelled ``name`` is what lets the identity
    change land without touching the crate or its frozen corpus
    (plans/PLAN_PLAYER_IDENTITY.md, decision 3). Sending display names here
    would be a correctness bug the moment two entrants share one.
    """
    return {
        "players": [
            {
                "name": e.player.key,
                "rating": e.player.rating,
                "dropped": e.dropped,
                **({"seed": e.player.seed} if e.player.seed is not None else {}),
            }
            for e in pd.entrants
        ],
        "result_slips": [
            {
                "round": s.round,
                "winner_name": s.winner_key,
                "loser_name": s.loser_key,
                "winner_score": s.winner_score,
                "loser_score": s.loser_score,
                "winner_started": s.winner_started,
            }
            for s in pd.result_slips
        ],
        "round_pairings": [
            {"round": r.round, "start_round": r.start_round, "pairing": str(r.pairing)}
            for r in pd.round_pairings
        ],
        # JSON object keys are strings; the Rust side parses them back to i32.
        "fixed_pairings": {
            str(k): [[a, b] for (a, b) in v] for k, v in pd.fixed_pairings.items()
        },
        "published_pairings": {
            str(k): [[a, b] for (a, b) in v] for k, v in pd.published_pairings.items()
        },
        "inactive_players": {str(k): list(v) for k, v in pd.inactive_players.items()},
        "seed": pd.seed,
        "cop_config": _cop_config_to_input(pd.cop_config),
        # Omitted keys fall back to the engine's defaults, so a partial config
        # (or none at all) pairs exactly as the hardcoded constants used to.
        "swiss_config": pd.swiss_config or {},
    }


def pair_with_engine(pd: PairingData) -> list[tuple[int, list[DisplayPairing]]]:
    """Pair a whole tournament, returning ``[(round, [DisplayPairing, ...]), ...]``."""
    import scrabble_pairing_py

    raw = scrabble_pairing_py.pair_json(json.dumps(pairing_data_to_input(pd)))
    return _rounds_to_display(json.loads(raw), _display_names(pd))


def _display_names(pd: PairingData) -> dict[str, str]:
    """{player number -> name} for error messages, which the engine writes in
    the keys it was handed. A name two entrants share keeps its number."""
    names = {e.player.key: e.player.name for e in pd.entrants}
    counts: dict[str, int] = {}
    for name in names.values():
        counts[name] = counts.get(name, 0) + 1
    return {
        key: name if counts[name] == 1 else f"{name} (#{key})"
        for key, name in names.items()
    }


def _readable(message: str, names: dict[str, str]) -> str:
    """The engine's message with player numbers turned back into names."""
    if not names:
        return message
    keys = sorted(names, key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w-])(" + "|".join(re.escape(k) for k in keys) + r")(?![\w-])"
    )
    return pattern.sub(lambda m: names[m.group(1)], message)


def _error_message(rounds: list, names: dict[str, str]) -> str | None:
    """One message for every round the engine could not pair, or None.

    Pairing is all or nothing: one bad round and no round is re-paired, so the
    message names each bad round and says what else is held up, so the director
    knows the drafts on the page are not the new ones.
    """
    bad = [r for r in rounds if r.get("error")]
    if not bad:
        return None
    # The first failure in full; the rest usually fail the same way, so they
    # are listed rather than repeated.
    first = bad[0]
    text = _readable(first["error"], names)
    # Most messages already name their round; prefix the rest.
    if f"round {first['round']}" not in text.lower():
        text = f"Round {first['round']}: {text[:1].upper()}{text[1:]}"
    lines = [text if text.endswith(".") else text + "."]
    if len(bad) > 1:
        others = [str(r["round"]) for r in bad[1:]]
        lines.append(
            f"Round{'s' if len(others) > 1 else ''} {', '.join(others)} "
            "cannot be paired either."
        )
    held = sorted(r["round"] for r in rounds if not r.get("error") and r["pairings"])
    if held:
        rounds_text = ", ".join(str(n) for n in held)
        lines.append(
            f"Nothing has been re-paired until this is fixed: "
            f"round{'s' if len(held) > 1 else ''} {rounds_text} "
            f"{'are' if len(held) > 1 else 'is'} left as "
            f"{'they were' if len(held) > 1 else 'it was'}."
        )
    return " ".join(lines)


def _rounds_to_display(
    rounds: list, names: dict[str, str] | None = None
) -> list[tuple[int, list[DisplayPairing]]]:
    # The engine reports a bad round as ``error``; surface it as a PairingError
    # so the atomic regenerate_pairings rolls back cleanly (all-or-nothing).
    error = _error_message(rounds, names or {})
    if error:
        raise PairingError(error)
    return [
        (
            r["round"],
            [
                # The engine echoes back the keys it was given; display names
                # are attached by the caller, which has the entrants to hand.
                DisplayPairing(Player(p["first"]), Player(p["second"]), p["repeats"])
                for p in r["pairings"]
            ],
        )
        for r in rounds
    ]
