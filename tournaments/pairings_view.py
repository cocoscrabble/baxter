"""Presenter for the division pairings page.

Owns a single ``PairingData`` per render, caches the derived querysets,
and exposes the context fields needed by ``DivisionPairingsView``, the
Datastar fragment endpoint ``RoundPairingsTabView``, and the public
``PublishedPairingsView``.

Tab status is read from ``RoundPairings.status`` (the DB lifecycle field);
result slips are only consulted to decorate per-pairing rows, never to
infer round-level state.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from itertools import groupby

from .display import division_labels, label_entrants
from .models import Pairing, RoundPairings
from .pairing.base import PairingData
from .pairing.round_pairing import RP
from .playoff import build_bracket, playoff_for, series_label


@dataclass(frozen=True)
class AnnotatedPairing:
    """A division Pairing decorated with its result and fixed-status flags."""

    pairing: Pairing
    result: str = ""
    is_fixed: bool = False
    # Earlier rounds in which these two players already met (the repeat rounds).
    # Empty for a first meeting; populated only when the pair repeats.
    repeat_rounds: tuple[int, ...] = field(default_factory=tuple)
    # "Semifinal 1, game 2" for a playoff game; empty for an ordinary pairing.
    playoff_label: str = ""
    # The director fixed who starts this (unpublished) playoff game.
    start_fixed: bool = False

    @property
    def absence(self) -> str:
        """ "bye", "forfeit", or "" — what this row is instead of a game.

        A bye and a forfeit are the same shape (one real entrant against the bye
        entrant) and only ``Pairing.forfeit`` tells them apart, so every surface
        that renders "Bye" has to ask here rather than looking at the opponent.
        """
        if self.pairing.forfeit:
            return "forfeit"
        if self.pairing.first.player.is_bye or self.pairing.second.player.is_bye:
            return "bye"
        return ""

    @property
    def sides(self):
        """The two entrants of an ordinary game; empty on a bye or forfeit row.

        Named rather than positional so a template can offer "Alice forfeits"
        instead of "1st forfeits" — a director looking at a board knows who did
        not turn up, not which side of the slip they were on.
        """
        if self.absence:
            return ()
        return (self.pairing.first, self.pairing.second)

    @property
    def absent_player(self):
        """The real entrant on a bye or forfeit row (they are stored first)."""
        if not self.absence:
            return None
        return (
            self.pairing.second
            if self.pairing.first.player.is_bye
            else self.pairing.first
        )


def _playoff_label(pairing) -> str:
    """ "Semifinal 1, game 2" for a playoff game, else empty."""
    if pairing.series_id is None:
        return ""
    return series_label(
        pairing.series.key, pairing.series.position, pairing.game_number
    )


class RoundTabStatus(Enum):
    """Status of a round tab on the pairings page.

    Distinct from ``RoundPairings.STATUS_CHOICES`` (the lifecycle status):
    a tab can be FUTURE/PAIRABLE/ERROR_NO_PAIRINGS even without any
    corresponding RoundPairings row.
    """

    FINISHED = "finished"
    IN_PROGRESS = "in_progress"
    PUBLISHED = "published"
    PAIRABLE = "pairable"
    FUTURE = "future"
    ERROR_NO_PAIRINGS = "error_no_pairings"

    @property
    def css_class(self) -> str:
        return self.value

    @property
    def badge_class(self) -> str:
        return _BADGE_CLASSES[self]

    @property
    def badge_label(self) -> str:
        return _BADGE_LABELS[self]


_BADGE_CLASSES = {
    RoundTabStatus.FINISHED: "badge-finished",
    RoundTabStatus.IN_PROGRESS: "badge-in-progress",
    RoundTabStatus.PUBLISHED: "badge-published",
    RoundTabStatus.PAIRABLE: "badge-pairable",
    RoundTabStatus.FUTURE: "badge-future",
    RoundTabStatus.ERROR_NO_PAIRINGS: "badge-error",
}

_BADGE_LABELS = {
    RoundTabStatus.FINISHED: "Finished",
    RoundTabStatus.IN_PROGRESS: "In Progress",
    RoundTabStatus.PUBLISHED: "Published",
    RoundTabStatus.PAIRABLE: "Pairable",
    RoundTabStatus.FUTURE: "Future",
    RoundTabStatus.ERROR_NO_PAIRINGS: "error: results but no pairing",
}


NO_GAMES_NEEDED = "Playoff (no games needed)"


class PairingsPresenter:
    """View-state for the division pairings page."""

    def __init__(self, division):
        self.division = division
        self._explicit_selected: int | None = None

    def select(self, round_num):
        """Override the default selected round (used by the fragment endpoint)."""
        self._explicit_selected = int(round_num)
        for attr in ("selected_round", "selected_tab"):
            self.__dict__.pop(attr, None)
        return self

    # --- Cached data sources ---

    @cached_property
    def pd(self) -> PairingData:
        return PairingData.for_division(self.division)

    @cached_property
    def db_status_map(self) -> dict[int, str]:
        return dict(self.division.round_pairings_set.values_list("round", "status"))

    def _can_pair(self, rp) -> bool:
        """Whether the settings entry's round can currently be (re)paired.

        Mirrors ``pairing.pair.can_pair`` but reads the DB lifecycle status
        from ``db_status_map`` instead of inferring from result slips.
        """
        db_status = self.db_status_map.get(rp.round)
        if db_status in (
            RoundPairings.PUBLISHED,
            RoundPairings.IN_PROGRESS,
            RoundPairings.FINISHED,
        ):
            return False
        if RP.is_round_robin(rp.pairing):
            return True
        # A start before round 1 ("pair from 2" on a block starting at round
        # 1) is the seedings, like round 0; the engine reads it the same way.
        if rp.start_round <= 0:
            return True
        return self.db_status_map.get(rp.start_round) == RoundPairings.FINISHED

    @cached_property
    def rounds_with_pairings(self) -> set[int]:
        return set(self.division.pairings.values_list("round", flat=True).distinct())

    @cached_property
    def rounds_with_results(self) -> set[int]:
        return set(
            self.division.result_slips.values_list("round", flat=True).distinct()
        )

    @cached_property
    def rounds_with_real_results(self) -> set[int]:
        """Rounds with a director-entered result. Auto-materialized bye and
        forfeit slips don't count, so a freshly published round (those aside)
        reads as unplayed and can still be unpublished."""
        return set(
            self.division.result_slips.played()
            .values_list("round", flat=True)
            .distinct()
        )

    @cached_property
    def db_pairings(self):
        pairings = list(
            self.division.pairings.select_related(
                "first", "first__player", "second", "second__player"
            ).order_by("round", "table")
        )
        # A board has to name two distinguishable people, so entrants who share
        # a name get their number appended here (tournaments/display.py).
        label_entrants(
            division_labels(self.division),
            (p.first for p in pairings),
            (p.second for p in pairings),
        )
        return pairings

    @cached_property
    def pair_meeting_rounds(self) -> dict[frozenset, list[int]]:
        """Every round each unordered entrant pair is scheduled in, drawn from all
        persisted pairings. Used to list the rounds a repeat pairing already met
        in. Rounds come out sorted (``db_pairings`` is ordered by round)."""
        meetings: dict[frozenset, list[int]] = defaultdict(list)
        for p in self.db_pairings:
            meetings[frozenset({p.first_id, p.second_id})].append(p.round)
        return meetings

    @cached_property
    def played(self):
        return {
            (slip.round, frozenset({slip.winner_id, slip.loser_id})): slip
            for slip in self.division.result_slips.all()
        }

    @cached_property
    def fixed_lookup(self):
        return {
            (fp.round_number, frozenset({fp.entrant1_id, fp.entrant2_id}))
            for fp in self.division.fixed_pairings.all()
        }

    @cached_property
    def fixed_for_selected(self):
        if self.selected_round is None:
            return []
        return list(
            self.division.fixed_pairings.filter(
                round_number=self.selected_round
            ).select_related("entrant1__player", "entrant2__player")
        )

    @cached_property
    def has_draft_rounds(self) -> bool:
        return self.division.round_pairings_set.filter(
            status=RoundPairings.DRAFT
        ).exists()

    @cached_property
    def has_published_rounds(self) -> bool:
        return self.division.round_pairings_set.filter(
            status__in=[RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
        ).exists()

    # --- Tab derivation ---

    @cached_property
    def bracket(self):
        """The division's derived bracket, or None."""
        playoff = playoff_for(self.division)
        if playoff is None:
            return None
        return build_bracket(playoff.config(), self.pd.result_slips)

    @cached_property
    def playoff_round_labels(self) -> dict[int, str]:
        """``{round: label}`` for the rounds a bracket owns.

        A postscript playoff's rounds are not in the configured schedule, so they
        would otherwise have no tab at all. The label names the series playing
        that round ("Semifinal, game 2"), or says the window is closed.
        """
        if self.bracket is None:
            return {}
        labels: dict[int, list[str]] = {r: [] for r in self.bracket.rounds}
        for series in self.bracket.series:
            for game in series.games:
                if game.round in labels and game.status != "not_needed":
                    labels[game.round].append(
                        series_label(series.key, series.position, game.number)
                    )
        return {
            r: ", ".join(names) if names else NO_GAMES_NEEDED
            for r, names in labels.items()
        }

    @cached_property
    def tabs(self):
        scheduled = {rp.round for rp in self.pd.round_pairings}
        tabs = [self._build_tab(rp) for rp in self.pd.round_pairings]
        # Rounds the bracket owns that the schedule doesn't cover (postscript).
        for round_num, label in sorted(self.playoff_round_labels.items()):
            if round_num not in scheduled:
                tabs.append(self._build_playoff_tab(round_num, label))
        tabs.sort(key=lambda t: t["round"])
        return tabs

    def _build_playoff_tab(self, round_num, label):
        db_status = self.db_status_map.get(round_num)
        status = {
            RoundPairings.FINISHED: RoundTabStatus.FINISHED,
            RoundPairings.IN_PROGRESS: RoundTabStatus.IN_PROGRESS,
            RoundPairings.PUBLISHED: RoundTabStatus.PUBLISHED,
        }.get(db_status, RoundTabStatus.PAIRABLE)
        return {
            "round": round_num,
            "status": status.value,
            "label": label,
            "_enum": status,
        }

    def _build_tab(self, rp):
        r = rp.round
        if r in self.playoff_round_labels and self.bracket is not None:
            if self.bracket.config.timing == "postscript":
                # A postscript playoff owns the round outright.
                return self._build_playoff_tab(r, self.playoff_round_labels[r])
        db_status = self.db_status_map.get(r)
        if db_status == RoundPairings.FINISHED:
            tab_status = RoundTabStatus.FINISHED
        elif db_status == RoundPairings.IN_PROGRESS:
            tab_status = RoundTabStatus.IN_PROGRESS
        elif db_status == RoundPairings.PUBLISHED:
            tab_status = RoundTabStatus.PUBLISHED
        elif self._can_pair(rp):
            tab_status = RoundTabStatus.PAIRABLE
        else:
            tab_status = RoundTabStatus.FUTURE
        # Defensive: any round with slips but no Pairings is in a broken state.
        # Post edit-results validation, this only happens via direct DB writes
        # (e.g. the import_results management command, or shell sessions).
        if r in self.rounds_with_results and r not in self.rounds_with_pairings:
            tab_status = RoundTabStatus.ERROR_NO_PAIRINGS
        label = rp.pairing
        if rp.start_round:
            label += f" (from round {rp.start_round})"
        return {
            "round": r,
            "status": tab_status.value,
            "label": label,
            "_enum": tab_status,
        }

    # --- Selected round ---

    @cached_property
    def selected_round(self):
        if self._explicit_selected is not None:
            return self._explicit_selected
        tabs = self.tabs
        if not tabs:
            return None
        for preference in ("in_progress", "published", "pairable"):
            for tab in tabs:
                if tab["status"] == preference:
                    return tab["round"]
        finished = [t for t in tabs if t["status"] == "finished"]
        if finished:
            return finished[-1]["round"]
        return tabs[0]["round"]

    @cached_property
    def selected_tab(self):
        if self.selected_round is None:
            return None
        return next((t for t in self.tabs if t["round"] == self.selected_round), None)

    # --- Row builders ---

    def _annotate(self, round_pairings, round_num):
        rows = []
        for p in round_pairings:
            key = (round_num, frozenset({p.first_id, p.second_id}))
            slip = self.played.get(key)
            if slip:
                scores = {
                    slip.winner_id: slip.winner_score,
                    slip.loser_id: slip.loser_score,
                }
                result = f"{scores[p.first_id]} - {scores[p.second_id]}"
            else:
                result = ""
            # Prior rounds in which this same pair already met (a repeat). Earlier
            # rounds only, so the list matches the running Repeats count shown.
            meetings = self.pair_meeting_rounds.get(
                frozenset({p.first_id, p.second_id}), []
            )
            repeat_rounds = tuple(r for r in meetings if r < round_num)
            rows.append(
                AnnotatedPairing(
                    pairing=p,
                    result=result,
                    is_fixed=key in self.fixed_lookup,
                    repeat_rounds=repeat_rounds,
                    playoff_label=_playoff_label(p),
                    start_fixed=self._start_fixed(p, round_num),
                )
            )
        return rows

    @cached_property
    def _playoff(self):
        from tournaments.playoff import playoff_for

        return playoff_for(self.division)

    def _start_fixed(self, p, round_num):
        if p.series_id is None or self._playoff is None:
            return False
        return (
            self._playoff.fixed_start(round_num, p.first.key, p.second.key) is not None
        )

    def _rows_for_selected(self):
        tab = self.selected_tab
        if tab is None:
            return None
        round_num = tab["round"]
        status = tab["status"]
        if status not in ("finished", "in_progress", "pairable", "published"):
            return None  # 'future' or 'error_no_pairings' — body shows a message.
        round_pairings = [p for p in self.db_pairings if p.round == round_num]
        if not round_pairings:
            return None
        return self._annotate(round_pairings, round_num)

    # --- Edit-only fields ---

    @cached_property
    def available_rounds(self):
        rounds = [rp.round for rp in self.pd.round_pairings if self._can_pair(rp)]
        # A postscript playoff's rounds are outside the configured schedule, so
        # they'd otherwise never be offered for pairing (or auto-generated).
        scheduled = {rp.round for rp in self.pd.round_pairings}
        for round_num in self.playoff_round_labels:
            if round_num in scheduled:
                continue
            if self.db_status_map.get(round_num) in (
                RoundPairings.PUBLISHED,
                RoundPairings.IN_PROGRESS,
                RoundPairings.FINISHED,
            ):
                continue
            rounds.append(round_num)
        return sorted(rounds)

    @cached_property
    def waiting_message(self) -> str | None:
        if not self.pd.round_pairings and not self.playoff_round_labels:
            return "No round pairings configured."
        for rp in self.pd.round_pairings:
            db_status = self.db_status_map.get(rp.round)
            if db_status in (RoundPairings.FINISHED, RoundPairings.IN_PROGRESS):
                continue
            # A round robin's start_round is its block's first round, which can
            # be this round itself; it pairs up front and waits on nothing.
            if RP.is_round_robin(rp.pairing):
                return None
            if (
                rp.start_round > 0
                and self.db_status_map.get(rp.start_round) != RoundPairings.FINISHED
            ):
                return (
                    f"Round {rp.round} is waiting for round {rp.start_round} results."
                )
            return None
        # The main schedule is done; a playoff may still have rounds to play.
        for round_num in sorted(self.playoff_round_labels):
            if self.db_status_map.get(round_num) != RoundPairings.FINISHED:
                return None
        return "All rounds are finished."

    @cached_property
    def rounds_needing_generation(self) -> list[int]:
        """Pairable rounds that have no pairings yet (need auto-generation)."""
        return [r for r in self.available_rounds if r not in self.rounds_with_pairings]

    # --- Context builders ---

    def as_context(self) -> dict:
        """Context dict for the full page and the round-tab fragment."""
        public_tabs = [
            {k: v for k, v in t.items() if not k.startswith("_")} for t in self.tabs
        ]
        context = {"division": self.division, "round_tabs": public_tabs}
        if not self.tabs:
            context["pairings_message"] = "No round pairings configured."
            return context
        context["selected_round"] = self.selected_round
        sel = self.selected_tab
        if sel:
            context["selected_status"] = sel["status"]
            context["selected_status_badge_class"] = sel["_enum"].badge_class
            context["selected_status_badge_label"] = sel["_enum"].badge_label
            context["round_label"] = sel["label"]
            if sel["status"] == "pairable":
                context["fixed_pairings_for_round"] = self.fixed_for_selected
            context["can_unpublish_selected"] = (
                sel["status"] in ("published", "in_progress")
                and sel["round"] not in self.rounds_with_real_results
            )
            context["can_reset_selected"] = sel["status"] in (
                "published",
                "in_progress",
                "finished",
            )
            # Resetting the earliest started round un-starts the division, so
            # the next publish re-pins ratings and renumbers entrants. Intended
            # (a reset is a clean slate), but the director should know.
            context["reset_restarts_division"] = not any(
                r < sel["round"] and status != RoundPairings.DRAFT
                for r, status in self.db_status_map.items()
            )
        rows = self._rows_for_selected()
        if rows is not None:
            context["round_pairings"] = rows
        elif self.playoff_round_labels.get(self.selected_round) == NO_GAMES_NEEDED:
            # Not "not yet generated": every series this window held is
            # decided, and publishing the round just closes it.
            context["empty_round_message"] = (
                "No games needed: every playoff series in this round is already decided."
            )
        context["has_draft_rounds"] = self.has_draft_rounds
        context["has_published_rounds"] = self.has_published_rounds
        return context


class PublishedPairingsPresenter:
    """View-state for the public pairings pages: one tab per round, no controls.

    ``include_finished`` adds the rounds already played: the in-nav Pairings
    tab does for a logged-in user. Logged-out visitors, and the standalone
    page (also the printed sheet), see only the rounds still in play.
    """

    def __init__(self, division, include_finished=False):
        self.division = division
        self.include_finished = include_finished

    def as_context(self) -> dict:
        context = {"division": self.division}
        open_statuses = [RoundPairings.PUBLISHED, RoundPairings.IN_PROGRESS]
        statuses = open_statuses + (
            [RoundPairings.FINISHED] if self.include_finished else []
        )
        shown = list(
            self.division.round_pairings_set.filter(status__in=statuses).values_list(
                "round", "status", "updated_at"
            )
        )
        if not shown:
            context["pairings_message"] = "No pairings published yet."
            return context
        status_of = {round_num: status for round_num, status, _ in shown}
        context["last_updated"] = max(
            (updated for _, _, updated in shown if updated is not None),
            default=None,
        )
        annotated = annotate_published_rounds(self.division, set(status_of))
        if not annotated:
            context["pairings_message"] = "No pairings published yet."
            return context
        context["pairings"] = annotated
        context["round_tabs"] = [
            {"round": round_num, "status": status_of[round_num]}
            for round_num, _ in annotated
        ]
        # Open on the earliest round still being played, not the latest: a
        # later publish must not hide the Submit result links for games still
        # going on in an earlier round. With every round played, the last one.
        rounds = [round_num for round_num, _ in annotated]
        context["current_round"] = next(
            (r for r in rounds if status_of[r] in open_statuses), rounds[-1]
        )
        return context


def annotate_published_rounds(division, rounds):
    """``[(round, [AnnotatedPairing, ...]), ...]`` for ``rounds``, in round and
    table order. A played pairing carries its score (first - second)."""
    db_pairings = list(
        division.pairings.filter(round__in=rounds)
        .select_related("first", "first__player", "second", "second__player")
        .order_by("round", "table")
    )
    label_entrants(
        division_labels(division),
        (p.first for p in db_pairings),
        (p.second for p in db_pairings),
    )
    played = {
        (s["round"], frozenset({s["winner_id"], s["loser_id"]})): s
        for s in division.result_slips.filter(round__in=rounds).values(
            "round", "winner_id", "loser_id", "winner_score", "loser_score"
        )
    }
    annotated = []
    for round_num, round_pairings in groupby(db_pairings, key=lambda p: p.round):
        rows = []
        for p in round_pairings:
            slip = played.get((round_num, frozenset({p.first_id, p.second_id})))
            if slip:
                scores = {
                    slip["winner_id"]: slip["winner_score"],
                    slip["loser_id"]: slip["loser_score"],
                }
                result = f"{scores[p.first_id]} - {scores[p.second_id]}"
            else:
                result = ""
            rows.append(
                AnnotatedPairing(
                    pairing=p,
                    result=result,
                    playoff_label=_playoff_label(p),
                )
            )
        annotated.append((round_num, rows))
    return annotated


def latest_published_rounds(division, count):
    """The latest ``count`` rounds that have left draft, newest first.

    Unlike the standalone published-pairings page this includes finished rounds: between
    the last result of one round and the publish of the next, a live display
    should keep showing the round just played rather than go blank.
    """
    return list(
        division.round_pairings_set.exclude(status=RoundPairings.DRAFT)
        .order_by("-round")
        .values_list("round", flat=True)[:count]
    )
