"""The event log in words, for the Activity page.

Reads ``TournamentEvent`` rows and says what they did: a one-line summary per
event (``describe_events``), and the detail beneath it (``event_detail``) — a
grid save shown in the grid's own vocabulary, anything else as its payload.
Formatted on read, never stored, so a wording fix reaches the whole history.

Kept out of ``events.py``, which records the log and must not depend on the
grids it describes.
"""

import json
import re

from .grids import GRID_BY_EVENT
from .models import BYE_PLAYER_NUMBER, Player


def describe_event(event, names=None) -> str:
    """A short human-readable description of an event, for the Activity page.

    ``names`` is the page's already-resolved {identifier: name} map; without it
    the lookup below runs per event, which is one query per row.
    """
    p = event.payload or {}
    div = event.division.name if event.division else p.get("division", "")
    t = event.event_type

    def rows(n=None):
        n = len(p.get("rows", [])) if n is None else n
        return f"{n} row{'s' if n != 1 else ''}"

    def changes():
        """What a grid save did: "2 added, 1 changed" for a delta payload, or
        the row count for a whole-collection one (every payload written before
        grid saves were logged as deltas, and the grids still logged that way).
        """
        if "rows" in p:
            return rows()
        counted = [
            f"{len(p[k])} {k}" for k in ("added", "changed", "removed") if p.get(k)
        ]
        return ", ".join(counted) or "no changes"

    def resolved():
        """ " (N round(s) repaired)" — what a withdrawal did to printed rounds."""
        n = len(p.get("resolved", []))
        return f" ({n} printed round{'s' if n != 1 else ''} repaired)" if n else ""

    def who(*fields):
        """Names for the players a payload's ``fields`` refer to.

        Payloads identify people by number; an activity feed has to show names.
        Anything that does not resolve is shown as-is — which for a v1 payload
        is already the name, so old log lines still read correctly.
        """
        values = [p.get(f) or "" for f in fields]
        found = names
        if found is None:
            found = dict(
                Player.objects.filter(
                    player_number__in=[v for v in values if v]
                ).values_list("player_number", "name")
            )
        return [found.get(v, v) for v in values]

    templates = {
        "tournament_created": lambda: f"Created tournament “{p.get('name', '')}”",
        "tournament_updated": lambda: "Updated tournament details",
        "tournament_deleted": lambda: "Deleted the tournament",
        "division_created": lambda: f"Created division “{p.get('name', '')}”",
        "division_renamed": lambda: (
            f"Renamed “{p.get('old_name', '')}” to “{p.get('new_name', '')}”"
        ),
        "division_deleted": lambda: f"Deleted division “{p.get('name', '')}”",
        "division_restored": lambda: f"Restored division “{p.get('name', '')}”",
        "division_settings_saved": lambda: f"Saved pairing schedule for {div}",
        "division_cop_config_saved": lambda: f"Saved COP settings for {div}",
        "division_games_per_day_saved": lambda: (
            f"Set {div} to {p.get('games_per_day', '')} games per day"
        ),
        "division_absence_settings_saved": lambda: (
            f"Set {div} to score absences as “{p.get('withdrawal', '')}”: "
            f"byes at {p.get('bye_spread', '')} points, forfeits at "
            f"{p.get('forfeit_spread', p.get('bye_spread', ''))}"
        ),
        "division_imported": lambda: (
            f"Imported division “{p.get('name', '')}” from history"
        ),
        "entrants_saved": lambda: f"Saved entrants for {div} ({changes()})",
        "entrants_bulk_imported": lambda: f"Imported entrants for {div}",
        "results_saved": lambda: f"Saved results for {div} ({changes()})",
        "result_added": lambda: f"Entered a result in {div} round {p.get('round', '')}",
        "result_edited": lambda: f"Edited a result in {div} round {p.get('round', '')}",
        "result_starts_corrected": lambda: (
            f"Corrected {len(p.get('corrections', []))} start(s) in {div} to match "
            "the published pairings"
        ),
        "fixed_pairings_saved": lambda: f"Saved fixed pairings for {div}",
        "fixed_tables_saved": lambda: f"Saved fixed tables for {div}",
        "board_tables_saved": lambda: f"Saved the board/table map for {div}",
        # v1 payloads spelled these name1/name2; who() shows either verbatim
        # when it cannot resolve them, so both forms read the same.
        "fixed_pairing_added": lambda: "Fixed {} vs {} in {} round {}".format(
            *who(
                "player1" if "player1" in p else "name1",
                "player2" if "player2" in p else "name2",
            ),
            div,
            p.get("round", ""),
        ),
        "fixed_pairing_removed": lambda: (
            f"Removed a fixed pairing in {div} round {p.get('round', '')}"
        ),
        "fixed_pairings_removed": lambda: f"Removed fixed pairings in {div}",
        "rounds_published": lambda: f"Published rounds {p.get('rounds', '')} in {div}",
        "round_published": lambda: f"Published round {p.get('round', '')} in {div}",
        "round_reset": lambda: (
            f"Reset round {p.get('round', '')} and discarded its results in {div}"
        ),
        "round_unpublished": lambda: f"Unpublished round {p.get('round', '')} in {div}",
        "entrant_withdrawn": lambda: "{} withdrew from {}{}".format(
            *who("player"), div, resolved()
        ),
        "entrant_rejoined": lambda: "{} rejoined {}".format(*who("player"), div),
        "game_forfeited": lambda: "{} forfeited round {} in {}".format(
            *who("player"), p.get("round", ""), div
        ),
        "playoff_created": lambda: (
            f"Created a {p.get('qualifier_count', '')}-player playoff in {div}"
        ),
        "playoff_start_fixed": lambda: (
            "Fixed {} to start against {} in {} round {}".format(
                *who("first", "second"), div, p.get("round", "")
            )
        ),
        "playoff_start_unfixed": lambda: (
            "Unfixed the start of {} v {} in {} round {}".format(
                *who("first", "second"), div, p.get("round", "")
            )
        ),
        "playoff_updated": lambda: f"Reconfigured the playoff in {div}",
        "playoff_deleted": lambda: f"Removed the playoff in {div}",
        "match_simulated": lambda: (
            f"Simulated a match in {div} round {p.get('round', '')}"
        ),
        "round_simulated": lambda: f"Simulated round {p.get('round', '')} in {div}",
        "player_created": lambda: (
            f"Created player {p.get('name', '')} (#{p.get('player_number', '')})"
        ),
        "entrant_added": lambda: "Entered {} in {}".format(*who("player"), div),
        "entrant_updated": lambda: "Updated {}'s registration in {}".format(
            *who("player"), div
        ),
        "entrant_ratings_refreshed": lambda: (
            f"Refreshed {len(p.get('entrants') or [])} entrant rating(s) in {div} "
            f"from the player table"
        ),
        "entrants_reseeded": lambda: (
            f"Renumbered {len(p.get('seeding') or [])} entrant(s) in {div} by rating"
        ),
        "player_number_changed": lambda: (
            f"Changed a player number from {p.get('old', '')} to {p.get('new', '')}"
        ),
        "player_merged": lambda: (
            f"Merged guest player {p.get('guest', '')} into {p.get('into', '')}"
        ),
        # A snapshot is the whole tournament, so it names no division — and
        # "…snapshot for " with nothing after it is what that used to read as.
        "state_snapshot": lambda: (
            f"Recorded a state snapshot for {div}"
            if div
            else "Recorded a state snapshot of the tournament"
        ),
    }
    render = templates.get(t)
    return render() if render else t.replace("_", " ").capitalize()


# The payload of a ``state_snapshot`` is a whole tournament, and a big
# tournament's runs to hundreds of kilobytes. The activity page shows the head of
# it and points at the download rather than pasting the lot into the page.
MAX_PAYLOAD_CHARS = 4000

# A compact line's ceiling. Past this a payload is not being skimmed any more.
MAX_LINE_CHARS = 300

# How many rows of one event's delta the page will render. Almost nothing
# reaches it — a results save is a handful of slips, a registration edit two or
# three — but the save that enters a 200-player field is one event with 200 rows
# in it, and that one event would otherwise be most of the page's weight. The
# rest is a count and a pointer to the download, which is the right tool for
# reading 200 rows anyway.
MAX_DETAIL_ROWS = 50


def _player_names(numbers) -> dict:
    """``{player number: name}`` for the identifiers a payload mentions."""
    wanted = {n for n in numbers if isinstance(n, str) and n}
    if not wanted:
        return {}
    return dict(
        Player.objects.filter(player_number__in=wanted).values_list(
            "player_number", "name"
        )
    )


def _delta_rows(payload) -> list:
    """Every row a delta payload mentions, both sides of a change included."""
    return [
        *payload.get("added", []),
        *payload.get("removed", []),
        *[c["to"] for c in payload.get("changed", [])],
        *[c["from"] for c in payload.get("changed", [])],
    ]


def _is_delta(payload) -> bool:
    """A payload that says what changed, rather than carrying the collection."""
    return "rows" not in payload and "added" in payload


def _grid_numbers(grid, payload):
    """The player identifiers one grid-save payload mentions."""
    return {
        row.get(field)
        for row in _delta_rows(payload)
        for field in grid.portable_player_fields
    }


def _payload_strings(value):
    """Every string a payload holds, at any depth — the candidates for a name.

    A payload identifies people the way replay needs them: by the identifier
    that survives a rename and resolves in a fresh database. A reader needs the
    name. Rather than teach the page which key holds a person for each of three
    dozen event types — and miss the nested ones, where the people are inside a
    list of refreshed entrants or a seeding of pairs — every string is offered to
    the player table and the ones that are somebody come back named.
    """
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _payload_strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _payload_strings(item)


def _name_people(value, names):
    """``value`` with every string that is a player number named.

    The number is kept alongside the name: it is what the log actually recorded,
    it is what a replay acts on, and two players can share a name.
    """
    if isinstance(value, str):
        # The name alone. The number is what the log recorded and what the
        # download carries; on the page it is noise, and in a result line the
        # brackets already mean scores.
        return names.get(value, value)
    if isinstance(value, list):
        return [_name_people(item, names) for item in value]
    if isinstance(value, dict):
        return {key: _name_people(item, names) for key, item in value.items()}
    return value


def _render_value(value):
    """A payload value as the page should show it. Booleans read as yes/no —
    ``paid: False`` is a checkbox, and "no" is what the director unticked."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None or value == "":
        return "—"
    return str(value)


def _compact_value(value, names):
    """A payload value on one line, with no JSON punctuation.

    The page is read by a person looking quickly for what happened, so a list is
    a comma-separated run and a mapping is ``key=value`` pairs. The downloaded
    log is the machine-readable copy; nothing here has to parse.
    """
    if isinstance(value, dict):
        return " ".join(
            f"{key}={_compact_value(item, names)}"
            for key, item in sorted(value.items())
            if item not in (None, "", [], {})
        )
    if isinstance(value, list):
        return ", ".join(_compact_value(item, names) for item in value)
    return _render_value(_name_people(value, names))


def _already_said(value, summary) -> bool:
    """Is this value already in the line above it?

    "Published round 2 in Division 1" does not need "round 2" underneath. Word
    bounded, so a round 2 is not swallowed by a round 12.
    """
    if isinstance(value, (list, dict)) or value in (None, ""):
        return False
    return re.search(rf"\b{re.escape(str(value))}\b", summary) is not None


def _field_label(key) -> str:
    return key.replace("_", " ")


def describe_events(events) -> list:
    """``(description, detail)`` for a page of events.

    One pass, one query for the people: the page is the unit because that is
    where the cost was — a hundred rows each looking up its own handful of
    players is a hundred queries for a table that fits in one. The description is
    handed to the detail so it can leave out what the line above already said.
    """
    numbers = set()
    for event in events:
        grid = GRID_BY_EVENT.get(event.event_type)
        payload = event.payload or {}
        if grid is not None and _is_delta(payload):
            numbers |= _grid_numbers(grid, payload)
        elif _readable(payload):
            # A command payload names its people wherever it likes, so every
            # string in it is a candidate. Cheap: they all ride the one query.
            numbers |= set(_payload_strings(payload))
    names = _player_names(numbers)
    described = []
    for event in events:
        summary = describe_event(event, names)
        described.append((summary, event_detail(event, names, summary)))
    return described


def event_detail(event, names=None, summary="") -> dict:
    """What one event *did*, for the activity page to render under its summary.

    Two shapes. A grid save carries a delta, and is rendered row by row in the
    grid's own vocabulary — the entrant, the match — with the people named
    rather than numbered and, for an edited row, the fields that moved. Anything
    else is shown as its recorded payload: the summary line already says what the
    command was, and the payload is short and readable for every command that
    isn't a grid save.
    """
    payload = event.payload or {}
    grid = GRID_BY_EVENT.get(event.event_type)
    if grid is not None and "rows" in payload:
        # A grid save from before deltas: the whole collection, so there is no
        # movement to show — just what it held, in the same compact lines.
        if names is None:
            names = _player_names(
                row.get(field)
                for row in payload["rows"]
                for field in grid.portable_player_fields
            )
        rows = payload["rows"][:MAX_DETAIL_ROWS]
        lines = [
            (
                "",
                "",
                grid.portable_summary(row, names)
                or grid.portable_label(row, names)
                or "",
            )
            for row in rows
        ]
        return {"lines": lines, "more": len(payload["rows"]) - len(rows)}
    if event.event_type in ("round_published", "rounds_published") and payload.get(
        "pairings"
    ):
        return _published_detail(payload["pairings"], names)
    if grid is None or not _is_delta(payload):
        # A command payload: one compact line of what it recorded.
        return _recorded_detail(payload, names, summary, event.event_type)
    if names is None:
        names = _player_names(_grid_numbers(grid, payload))

    def summary_of(row):
        return (
            grid.portable_summary(row, names) or grid.portable_label(row, names) or ""
        )

    def change_of(before, after):
        # A grid with no compact form of its own says what it was and what it
        # became, on one line.
        return grid.portable_change(before, after, names) or (
            f"{summary_of(before)} → {summary_of(after)}"
        )

    # One budget across the three kinds, spent in the order the page renders
    # them, so what a reader sees first is what survives the cap.
    budget = MAX_DETAIL_ROWS
    lines = []
    for item in payload.get("changed", []):
        if budget <= 0:
            break
        lines.append(("changed", "~", change_of(item["from"], item["to"])))
        budget -= 1
    for row in payload.get("added", []):
        if budget <= 0:
            break
        lines.append(("added", "+", summary_of(row)))
        budget -= 1
    for row in payload.get("removed", []):
        if budget <= 0:
            break
        lines.append(("removed", "\u2212", summary_of(row)))
        budget -= 1
    total = sum(len(payload.get(key, [])) for key in ("added", "removed", "changed"))
    return {"lines": lines, "more": total - len(lines)}


def _readable(payload) -> bool:
    """Small enough to render for a person rather than dump.

    The one payload that is not is ``state_snapshot`` — a whole tournament,
    hundreds of kilobytes of it. Walking that to name its people would cost more
    than it is worth on a page where the snapshot is one row of a hundred, and
    its entrants carry their names already.
    """
    return len(json.dumps(payload, default=str)) <= MAX_PAYLOAD_CHARS


def _published_detail(pairings, names=None) -> dict:
    """The board a publish printed, a game a line: "R2  T3  Alice – Bob".

    A publish records its rows so replay can put them back
    (``commands._publish``); the same rows are the most useful thing the log
    can show about it — what actually went out.
    """
    if names is None:
        names = _player_names(_payload_strings(pairings))

    def who(number):
        return "Bye" if number == BYE_PLAYER_NUMBER else names.get(number, number)

    lines = []
    for round_key in sorted(pairings, key=int):
        for row in pairings[round_key]:
            table = f"T{row['table_label'] or row['table']}  " if row["table"] else ""
            lines.append(
                (
                    "",
                    "",
                    f"R{round_key}  {table}{who(row['first'])} – {who(row['second'])}"
                    + ("  (forfeit)" if row.get("forfeit") else ""),
                )
            )
    shown = lines[:MAX_DETAIL_ROWS]
    return {"lines": shown, "more": len(lines) - len(shown)}


def _recorded_detail(payload, names=None, summary="", event_type="") -> dict:
    """A command payload as one compact line, or nothing when the line above
    already said it.

    No JSON on the page. A director skimming the log wants "round 3 · winner
    Emmanuel Egbele", not a brace-and-quote rendering of a dict they have to read
    like code. The downloaded log stays the raw replay payload, which is what a
    machine — or a person reconstructing an event — reads instead.

    ``division`` goes, and so does anything the summary already said: an event
    described as "Published round 2 in Division 1" has nothing left to unfold.
    """
    if not _readable(payload):
        # A whole-tournament snapshot. Rendering that compactly is no service to
        # anybody; say what it holds and point at the file.
        return {"note": _snapshot_note(payload)}
    if names is None:
        names = _player_names(_payload_strings(payload))
    compact = _COMPACT_COMMANDS.get(event_type)
    if compact:
        line = compact(payload, names)
        if line:
            return {"lines": [("", "", line)]}
    parts = []
    # The payload's own key order, not sorted: a command records its arguments
    # in the order they are said, and alphabetical scatters them.
    for key, value in payload.items():
        if key == "division" or value in (None, "", [], {}):
            continue
        text = _compact_value(value, names)
        # Against the *rendered* text, so a player already named in the summary
        # drops out even though the payload holds their number.
        if not text or _already_said(text, summary):
            continue
        parts.append(f"{_field_label(key)} {text}")
    line = " · ".join(parts)
    if len(line) > MAX_LINE_CHARS:
        line = line[:MAX_LINE_CHARS].rsplit(" ", 1)[0] + " …"
    return {"lines": [("", "", line)]} if line else {}


def _one_result_line(payload, names) -> str:
    """``result_added`` / ``result_edited`` as a result rather than as the form
    that entered it: "R1  Emmanuel Egbele (300) – Cheryl Melvin (500) ✓".

    The single-result form is the commonest thing a director does, so its log
    entry is worth saying in the shape the results grid says one. Rendered *by*
    the grid, from the same row shape it saves, so the two cannot drift: the
    payload names the two sides of the board directly, which is what
    ``winner_started`` means.
    """
    winner = payload.get("winner_player")
    first, second = payload.get("first_player"), payload.get("second_player")
    loser = second if winner == first else first
    if not (winner and loser):
        return ""
    return GRID_BY_EVENT["results_saved"].portable_summary(
        {
            "round": payload.get("round"),
            "winner": winner,
            "loser": loser,
            "winner_score": payload.get("winner_score"),
            "loser_score": payload.get("loser_score"),
            "winner_started": winner == first,
        },
        names,
    )


_COMPACT_COMMANDS = {
    "result_added": _one_result_line,
    "result_edited": _one_result_line,
}


def _snapshot_note(payload) -> str:
    """One line for a payload too big to show: what it holds, and where to read
    it."""
    divisions = payload.get("divisions") or []
    entrants = sum(len(d.get("entrants") or []) for d in divisions)
    results = sum(len(d.get("results") or []) for d in divisions)
    return (
        f"A snapshot of the whole tournament — {len(divisions)} division(s), "
        f"{entrants} entrant(s), {results} result(s). Download the log to read it."
    )
