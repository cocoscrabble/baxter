"""Seed a throwaway database for the UI sweep and list the pages to capture.

Run by ``run.sh`` against an empty, migrated database (``DATABASE_URL``), never
the dev one. Writes ``{"login": {...}, "editor": [urls], "public": [urls]}`` to
the path given as the only argument.

The data is deterministic (``random.seed``), so two sweeps of the same code
render the same pages, and is shaped to exercise the layouts: an odd field
(byes), long and non-ASCII names, a withdrawn entrant, a round in progress
with forfeit controls, a test division, and a playoff part-way through.

Pages are found from the URL resolver rather than listed by hand, so a new view
is swept without anyone remembering to add it. Each candidate is fetched with
the test client and kept only if it answers 200 with a whole HTML page:
exports, POST-only actions and Datastar fragments drop out on their own.
"""

import json
import os
import random
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "baxter.settings")

import django  # noqa: E402

django.setup()

from django.test import Client, override_settings  # noqa: E402
from django.urls import URLResolver, get_resolver  # noqa: E402

from tournaments.commands import create_playoff  # noqa: E402
from tournaments.fake_tournament import create_fake_tournament  # noqa: E402
from tournaments.forfeits import withdraw_entrant  # noqa: E402
from tournaments.generate_pairings import (  # noqa: E402
    publish_rounds,
    regenerate_pairings,
)
from tournaments.match_simulation import simulate_match, simulate_round  # noqa: E402
from tournaments.models import Division, Entrant, Player, Playoff  # noqa: E402
from tournaments.playoff import default_stage_games, qualification_seeds  # noqa: E402
from users.models import User  # noqa: E402

USERNAME = "sweep"
PASSWORD = "sweep-pass-123"
DAY = date(2026, 3, 14)

# Long, hyphenated and accented names are what break narrow layouts.
NAMES = [
    "Christopher Alexander-Lewis",
    "Alec Sjöholm",
    "Jennifer Clinchy",
    "Evans Clinchy",
    "Eric Fox",
    "Maximiliano Fernández-Oyarzún",
    "Ng Wei",
    "Siobhán Ní Bhriain",
    "Kenji Watanabe",
    "Priya Raghunathan-Iyer",
    "Bo",
    "Elizabeth Montgomery-Whitfield",
    "Tomasz Wiśniewski",
    "Ana Lima",
    "Oluwaseun Adebayo-Okonkwo",
    "Joe Smith",
    "Marguerite Dubois",
    "Hamish MacLeod",
    "Yuki Tanaka",
    "Dmitri Volkov",
]

# Routes the sweep must not visit as a logged-in user, or must not visit at all.
SKIP_NAMES = {
    "logout",  # would end the editor's session mid-sweep
    "edit_presence",  # a Datastar heartbeat, not a page
    "admin_action_attachment",  # a download
}
SKIP_PREFIXES = ("admin/", "api/", "__debug__/")


def seed():
    random.seed(7)
    user = User.objects.create_user(
        username=USERNAME,
        password=PASSWORD,
        is_staff=True,
        is_superuser=True,
        role=User.Role.ADMIN,
    )
    # A plain account, so the per-user password page has a target below the
    # sweeper (User.can_set_password_for).
    User.objects.create_user(username="director", password=PASSWORD)
    for i, name in enumerate(NAMES):
        Player.objects.create(
            name=name,
            player_number=f"S{i + 1:03d}",
            rating=2100 - 47 * i,
            is_provisional=False,
        )

    # 1. An odd field (a bye every round), six rounds played, one withdrawal,
    #    round 7 printed with one result in.
    main = create_fake_tournament(user, 13, 7, name="Sweep Open")
    regenerate_pairings(main)
    publish_rounds(main, [7])
    game = next(
        p
        for p in main.pairings.filter(round=7).select_related("first", "second")
        if not (p.first.player.is_bye or p.second.player.is_bye)
    )
    simulate_match(main, 7, game.first, game.second)
    dropped = main.entrants.select_related("player").order_by("-number").first()
    withdraw_entrant(
        main.tournament, user, {"division": main.name, "player": dropped.key}
    )
    # A test division beside it: shown to editors, hidden from the public.
    test = Division.objects.create(
        tournament=main.tournament, name="Test Division", is_test=True
    )
    for i, player in enumerate(Player.objects.order_by("player_number")[:4], 1):
        Entrant.enter(test, player, i)

    # 2. A postscript Final Four: four rounds played, semifinal game 1 played,
    #    game 2 printed.
    po = create_fake_tournament(user, 8, 4, name="Sweep Playoffs")
    regenerate_pairings(po)
    publish_rounds(po, [4])
    simulate_round(po, 4)
    create_playoff(
        po.tournament,
        user,
        {
            "division": po.name,
            "qualification_round": 4,
            "qualifier_count": 4,
            "timing": Playoff.POSTSCRIPT,
            "stage_games": default_stage_games(4, 3),
            "seeds": qualification_seeds(po, 4, 4),
        },
    )
    regenerate_pairings(po)
    publish_rounds(po, [5])
    simulate_round(po, 5)
    regenerate_pairings(po)
    publish_rounds(po, [6])

    # 3. Two rounds played and the third pairable but unpublished: the Pair
    #    Rounds tab shows the fixed-pairings panel beside the draft.
    draft = create_fake_tournament(user, 6, 3, name="Sweep Draft")

    # Public ids are minted at random and printed on every division page, so
    # they are pinned here or no two sweeps would match.
    for n, division in enumerate((main, test, po, draft), 1):
        t = division.tournament
        t.start_date = DAY
        t.public_id = f"t_sweep{t.slug.removeprefix('sweep-')}"
        t.save(update_fields=["start_date", "public_id"])
        Division.objects.filter(pk=division.pk).update(public_id=f"d_sweep{n}")
    return user, [main, test, po, draft]


def candidate_urls(divisions):
    """Every GET route, with its parameters filled from the seeded data."""
    patterns = []

    def walk(entries, prefix=""):
        for entry in entries:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns, prefix + str(entry.pattern))
            else:
                patterns.append((prefix + str(entry.pattern), entry.name))

    walk(get_resolver().url_patterns)
    user_pk = User.objects.get(username="director").pk
    tournaments = {d.tournament.slug: d.tournament for d in divisions}
    urls = []
    for pattern, name in patterns:
        if name in SKIP_NAMES or pattern.startswith(SKIP_PREFIXES):
            continue
        params = set(re.findall(r"<(?:\w+:)?(\w+)>", pattern))
        fills = []
        if "division_slug" in params:
            for d in divisions:
                result = d.result_slips.order_by("pk").first()
                fills.append(
                    {
                        "tournament_slug": d.tournament.slug,
                        "division_slug": d.slug,
                        "round": d.round_pairings_set.order_by("-round")
                        .values_list("round", flat=True)
                        .first()
                        or 1,
                        "result_pk": result.pk if result else 0,
                    }
                )
        elif "tournament_slug" in params:
            fills = [{"tournament_slug": slug} for slug in tournaments]
        else:
            fills = [{}]
        for fill in fills:
            fill["pk"] = user_pk
            path = re.sub(
                r"<(?:\w+:)?(\w+)>", lambda m: str(fill.get(m[1], "")), pattern
            )
            if "<" not in path:
                urls.append("/" + path)
    return sorted(set(urls))


def page_states(divisions):
    """Pages in a state their route alone does not reach.

    Explore shows the what-if beside the actual round only once asked to pair
    a played round, which it takes from the query string.
    """
    return [
        f"/tournaments/{d.tournament.slug}/division/{d.slug}/explore/?round=2"
        for d in divisions
        if d.round_pairings_set.filter(round=2).exists()
    ]


def whole_pages(client, urls):
    """The URLs that answer 200 with a full HTML document."""
    keep = []
    for url in urls:
        response = client.get(url)
        if response.status_code != 200:
            continue
        if not response.get("Content-Type", "").startswith("text/html"):
            continue
        if b"<html" not in response.content[:2000].lower():
            continue
        keep.append(url)
    return keep


def main(out_path):
    user, divisions = seed()
    candidates = candidate_urls(divisions) + page_states(divisions)
    with override_settings(ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost"]):
        editor = Client()
        editor.force_login(user)
        editor_pages = whole_pages(editor, candidates)
        public_pages = whole_pages(Client(), candidates)
    Path(out_path).write_text(
        json.dumps(
            {
                "login": {"username": USERNAME, "password": PASSWORD},
                "editor": editor_pages,
                "public": public_pages,
            },
            indent=2,
        )
    )
    print(f"seeded; {len(editor_pages)} editor pages, {len(public_pages)} public pages")


if __name__ == "__main__":
    main(sys.argv[1])
