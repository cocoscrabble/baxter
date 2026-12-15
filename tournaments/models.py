import secrets

from coco_ratings.identity import canonical_player_number
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from .pairing.base import is_bye_key


def random_pairing_seed():
    """A fresh non-negative seed that fits both a signed BigInteger column and
    the Rust engine's u64 seed."""
    return secrets.randbelow(2**63)


# Public ids: the permanent, database-independent name of a tournament or a
# division, for anything outside this database to hold on to — the central
# ratings database's link to the division it rated (``baxter:d_…``), the public
# API's ids. Never the pk: a pk is this database's, and the event log replays
# into fresh databases with fresh pks. Never the slug: slugs follow renames.
#
# Minted once at creation, carried in the creating event's payload, and
# reinstated by replay (``claim_public_id``). Lowercase Crockford base32 (no
# i, l, o, u), so an id read aloud or retyped from a page survives.
PUBLIC_ID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
PUBLIC_ID_LENGTH = 8
TOURNAMENT_ID_PREFIX = "t_"
DIVISION_ID_PREFIX = "d_"


def new_public_id(prefix):
    """A fresh random id: ``t_8k2m9q4x``. 40 bits, so a collision is a
    curiosity rather than a risk; ``claim_public_id`` handles it anyway."""
    body = "".join(secrets.choice(PUBLIC_ID_ALPHABET) for _ in range(PUBLIC_ID_LENGTH))
    return prefix + body


def claim_public_id(model, prefix, wanted=None):
    """``wanted`` if it is free in this database, otherwise a fresh id.

    Replay passes the id the creating event recorded, so a log replayed into a
    fresh database recreates the same public ids. A log replayed into the
    database it came from (the fuzzer, ``replay_tournament --from-slug``) makes a
    *copy*, which must not take the original's id — so it gets a new one. The id
    is outside the digest for exactly this reason.
    """
    manager = getattr(model, "all_objects", model.objects)
    candidate = wanted or new_public_id(prefix)
    while manager.filter(public_id=candidate).exists():
        candidate = new_public_id(prefix)
    return candidate


# Slugs that would shadow a sibling static route's own detail page (the static
# routes themselves always win at request time thanks to URL ordering; this set
# only stops a generated slug from making an object's own page unreachable).
RESERVED_SLUGS = {"create", "fake-tournament", "create-player", "players"}


def unique_slug(base, queryset, max_length, fallback):
    """A unique slug for ``base``, deduped against ``queryset`` (which must
    already exclude the object being saved). A reserved or empty slugify result
    is treated as a collision and gets a numeric ``-2``/``-3``… suffix."""
    root = slugify(base)[:max_length] or fallback
    candidate = root
    n = 2
    while candidate in RESERVED_SLUGS or queryset.filter(slug=candidate).exists():
        suffix = f"-{n}"
        candidate = f"{root[: max_length - len(suffix)]}{suffix}"
        n += 1
    return candidate


def record_slug_alias(alias_model, *, scope, old_slug, new_slug, owner):
    """On rename, reclaim ``new_slug`` from any stale alias, then record
    ``old_slug`` as an alias pointing back at the renamed object.

    ``scope`` is the namespace filter (empty for the global tournament namespace,
    ``{"tournament": …}`` for the per-tournament division namespace); ``owner`` is
    the FK back to the object (e.g. ``{"division": self}``)."""
    alias_model.objects.filter(**scope, slug=new_slug).delete()
    alias_model.objects.update_or_create(**scope, slug=old_slug, defaults=owner)


# Central time: where most of Baxter's events are. Observes daylight saving,
# so it shows CST in winter and CDT in summer.
DEFAULT_TIME_ZONE = "America/Chicago"


class TournamentQuerySet(models.QuerySet):
    def with_whatif_flag(self):
        """Annotate each row with ``is_whatif``.

        **Both sandbox kinds set ``is_fake``**, so that flag alone cannot tell a
        what-if import from a tournament made by the fake-tournament tool. What
        separates them is the divisions: ``import_division`` forces every
        imported division ``is_test``, while ``fake_tournament`` deliberately
        does not (a fake tournament is meant to be fully visible; ``is_test`` is
        what hides a division from logged-out users).

        Annotated rather than a per-row property, so a list of tournaments costs
        one query instead of one per row.
        """
        return self.annotate(
            is_whatif=models.Exists(
                Division.all_objects.filter(
                    tournament=models.OuterRef("pk"), is_test=True
                )
            )
        )


class Tournament(models.Model):
    """A scrabble tournament."""

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, editable=False)
    # Permanent and database-independent; see PUBLIC_ID_ALPHABET.
    public_id = models.CharField(max_length=16, unique=True, editable=False)
    location = models.CharField(max_length=200)
    start_date = models.DateField()
    # The last day; null for a one-day event. Public (the API reports a null as
    # the start date).
    end_date = models.DateField(null=True, blank=True)
    # Who directed it, as it should be published. Free text, because the owner
    # is a login account (often a helper's) whose username must never be shown.
    director = models.CharField(max_length=200, blank=True, default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="owned_tournaments",
    )
    editors = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="editable_tournaments",
        blank=True,
    )
    # True for tournaments generated by the fake-tournament tool (random players,
    # auto-simulated rounds). Used to offer a delete link and to let admins, not
    # just the owner, clean them up.
    is_fake = models.BooleanField(default=False)
    # IANA zone the tournament's pages show times in (activated per request by
    # TournamentTimezoneMiddleware). Storage stays UTC.
    time_zone = models.CharField(max_length=64, default=DEFAULT_TIME_ZONE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TournamentQuerySet.as_manager()

    class Meta:
        ordering = ["-start_date"]

    def __str__(self):
        return self.name

    def slug_kwargs(self):
        """URL kwargs identifying this tournament. Spread into ``reverse``/
        ``redirect`` for any tournament-scoped route."""
        return {"tournament_slug": self.slug}

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = claim_public_id(Tournament, TOURNAMENT_ID_PREFIX)
        old_slug = self.slug if self.pk else None
        self.slug = unique_slug(
            self.name, Tournament.objects.exclude(pk=self.pk), 220, "tournament"
        )
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"slug"}
        super().save(*args, **kwargs)
        if old_slug and old_slug != self.slug:
            record_slug_alias(
                TournamentSlugAlias,
                scope={},
                old_slug=old_slug,
                new_slug=self.slug,
                owner={"tournament": self},
            )

    def get_absolute_url(self):
        return reverse("tournament_detail", kwargs=self.slug_kwargs())

    def can_edit(self, user):
        """Check if user can edit this tournament. Anonymous users always return False.

        Supervisors and above hold director-level access to *every* tournament.
        That membership is silent by design: it is derived here rather than
        stored, so it never appears in ``editors`` — not on the tournament page,
        not in the edit form, and not in the event log, which records only the
        editors a director actually named. A role change takes effect everywhere
        at once, and revoking it revokes it everywhere.
        """
        if not user.is_authenticated:
            return False
        from users.models import User

        if user.has_role_at_least(User.Role.SUPERVISOR):
            return True
        # ``owner_id``, not ``owner``: comparing the objects dereferences the FK,
        # which is a query per row anywhere this is asked about a list.
        return user.pk == self.owner_id or self.editors.filter(pk=user.pk).exists()

    def can_delete(self, user):
        """Who may delete this tournament: its owner, or an Admin. Editors and
        Supervisors may not, though they can edit it — a delete takes the event
        log with it, so it is kept to the person the tournament belongs to and
        the people who answer for the whole site. Every delete is recorded in
        the admin log with a copy of the event log (``TournamentDeleteView``).
        """
        if not user.is_authenticated:
            return False
        # ``owner_id`` rather than ``owner``: the tournament list asks this once
        # per row, and comparing the objects fetched the owner each time.
        if user.pk == self.owner_id:
            return True
        from users.models import User

        return user.has_role_at_least(User.Role.ADMIN)

    def division_buckets(self):
        """Return divisions grouped into regular, test, and deleted lists."""
        return {
            "regular_divisions": self.divisions.filter(is_test=False),
            "test_divisions": self.divisions.filter(is_test=True),
            "deleted_divisions": Division.all_objects.filter(
                tournament=self, is_deleted=True
            ),
        }


class ActiveDivisionManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class Division(models.Model):
    """A division within a tournament."""

    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=120, editable=False)
    # Permanent and database-independent; see PUBLIC_ID_ALPHABET. Unique across
    # every tournament, so ``baxter:d_…`` alone names a division.
    public_id = models.CharField(max_length=16, unique=True, editable=False)
    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="divisions",
    )
    is_test = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = ActiveDivisionManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["name"]
        unique_together = [["tournament", "name"], ["tournament", "slug"]]

    def __str__(self):
        return self.name

    @property
    def games_per_day(self):
        try:
            return self.settings.games_per_day
        except DivisionSettings.DoesNotExist:
            return DivisionSettings._meta.get_field("games_per_day").default

    def day_of_round(self, round):
        """The day (1-based) a round is played on."""
        return (round - 1) // max(self.games_per_day, 1) + 1

    def slug_kwargs(self):
        """URL kwargs identifying this division: its tournament and own slug.
        Spread into ``reverse``/``redirect`` for any division-scoped route."""
        return {"tournament_slug": self.tournament.slug, "division_slug": self.slug}

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = claim_public_id(Division, DIVISION_ID_PREFIX)
        old_slug = self.slug if self.pk else None
        self.slug = unique_slug(
            self.name,
            # all_objects so a soft-deleted sibling's slug isn't reused.
            Division.all_objects.filter(tournament=self.tournament).exclude(pk=self.pk),
            120,
            "division",
        )
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"slug"}
        super().save(*args, **kwargs)
        if old_slug and old_slug != self.slug:
            record_slug_alias(
                DivisionSlugAlias,
                scope={"tournament": self.tournament},
                old_slug=old_slug,
                new_slug=self.slug,
                owner={"division": self},
            )

    def soft_delete(self):
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save()

    def restore(self):
        self.is_deleted = False
        self.deleted_at = None
        self.save()

    def max_round(self):
        return (
            self.result_slips.aggregate(max_round=models.Max("round"))["max_round"] or 0
        )

    def current_round(self):
        """The latest round with a game actually played — what standings run to.

        Not ``max_round``: a bye is recorded the moment its round is published,
        so a director who prints rounds ahead would otherwise have every future
        bye counted (a player 6-1 after seven rounds shown as 7-1). A round's
        byes count once any game in it is in.
        """
        return self.result_slips.played().aggregate(r=models.Max("round"))["r"] or 0

    def under_way(self):
        """Whether any round has left draft.

        Two things hang off this and they are not the same kind of thing, which
        is why it sits on the division rather than beside either of them: the
        seeding freezes here (``commands.reseed_entrants``), and so do entrant
        ratings, which follow the player table until then
        (``entrant_sync.refresh_before_start``). It used to live with the second, which
        made the first look like a detail of rating sync.
        """
        return self.round_pairings_set.exclude(status=RoundPairings.DRAFT).exists()

    def bye_entrant(self):
        """Get or create this division's bye entrant (one per division, all
        referencing the singleton bye Player). Hidden from ``entrants`` by the
        default manager; used as the opponent in a bye pairing/result."""
        bye, _ = Entrant.all_objects.get_or_create(
            division=self,
            player=Player.get_bye(),
            defaults={"number": 0},
        )
        return bye

    def pairings_by_round_pair(self):
        """Return {(round, frozenset({first_id, second_id})): Pairing} for all pairings."""
        return {
            (p.round, frozenset({p.first_id, p.second_id})): p
            for p in self.pairings.all()
        }

    @property
    def can_simulate(self):
        """Whether results may be simulated here: a test division, or any
        division of a generated test tournament (whose divisions are not
        ``is_test``, so that they stay visible to everyone)."""
        return self.is_test or self.tournament.is_fake

    def configured_round_numbers(self, default=range(1, 16)):
        """Return sorted round numbers configured in DivisionSettings, or a default range."""
        try:
            rps = self.settings.round_pairings
            return sorted({rp["round"] for rp in rps})
        except AttributeError, KeyError, TypeError, DivisionSettings.DoesNotExist:
            return list(default)


class TournamentSlugAlias(models.Model):
    """A previous slug of a tournament, kept so its old-slug URLs can 301-redirect
    to the current slug after a rename."""

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="slug_aliases"
    )
    slug = models.SlugField(max_length=220, unique=True)

    def __str__(self):
        return self.slug


class DivisionSlugAlias(models.Model):
    """A previous slug of a division (per-tournament namespace); see
    :class:`TournamentSlugAlias`."""

    division = models.ForeignKey(
        Division, on_delete=models.CASCADE, related_name="slug_aliases"
    )
    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="division_slug_aliases"
    )
    slug = models.SlugField(max_length=120)

    class Meta:
        unique_together = ["tournament", "slug"]

    def __str__(self):
        return self.slug


# Default COP prize/tuning config. Seeded when a COP schedule is saved, and used
# as the settings form's field defaults so the two never drift.
#
# hopefulness and control_loss_threshold are upstream COP's recommended values
# (README at jvc56/tournament_pairing_algorithms 126363a). The rest are not:
#
# - gibson_spread stays at Baxter's 500 (de1cd8a) rather than upstream's
#   [250, 200], which it deliberately departed from.
# - The simulation counts are sized to finish inside gunicorn's 30s request
#   timeout, because COP runs synchronously in the request. Upstream's
#   100000/10000 are calibrated for its API server and take 36s for a 60-player
#   division here, 142s for 100. `simulations` is cheap and hopefulness 0.02
#   is a rare event to estimate, so it goes up tenfold; `always_wins_simulations`
#   dominates the cost and already resolves the 0.30 threshold to about ±3%,
#   so it stays. See PLAN_COP.md.
#
# Changing a value here changes only what *new* seeds write: the schedule
# command records what it seeded (payload v3), and anything older replays with
# LEGACY_DEFAULT_COP_CONFIG below.
DEFAULT_COP_CONFIG = {
    "place_prizes": 3,
    "gibson_spread": 500,
    "hopefulness": 0.02,
    "control_loss_threshold": 0.30,
    # None: control loss in the last few rounds, however long the schedule
    # (scrabble-pairing's CONTROL_LOSS_DEFAULT_ROUNDS_LEFT).
    "control_loss_activation_round": None,
    "simulations": 10000,
    "always_wins_simulations": 1000,
    "disallow_repeat_byes": True,
    "top_down_byes": False,
}

# What every COP seed wrote before seeds were recorded in the log. cop_config is
# in division_digest, so a seed that isn't in its event payload has to replay to
# exactly the value it originally wrote — these, the defaults in force until
# payload v3. **Never change this dict**: every such log would stop verifying.
# (Seeds from before de1cd8a wrote gibson_spread 250, and already replay as 500;
# no log records which era a seed came from, so that can't be recovered.)
LEGACY_DEFAULT_COP_CONFIG = {
    "place_prizes": 3,
    "gibson_spread": 500,
    "hopefulness": 0.05,
    "control_loss_threshold": 0.25,
    "control_loss_activation_round": 0,
    "simulations": 1000,
    "always_wins_simulations": 1000,
    "disallow_repeat_byes": True,
}


def default_cop_config() -> dict:
    """A fresh copy of the default COP config."""
    return dict(DEFAULT_COP_CONFIG)


# Tuning for the Swiss family (Swiss, SwissPlusRandom). These were hardcoded in
# the engine; the values here are those constants, so an empty config pairs
# exactly as before. The Google Sheets script Baxter's Swiss was ported from
# exposes swiss_weight and swiss_distance, and uses swiss_distance for *both*
# max_distance and spr_split — set the two equal to reproduce a sheet.
DEFAULT_SWISS_CONFIG = {
    # Cost of a repeat pairing, relative to one place of standings distance.
    "swiss_weight": 30,
    # Don't pair candidates this many places apart or more.
    "max_distance": 11,
    # SwissPlusRandom: size of the Swiss-paired top slice; the rest go random.
    "spr_split": 10,
}


def default_swiss_config() -> dict:
    """A fresh copy of the default Swiss config."""
    return dict(DEFAULT_SWISS_CONFIG)


class DivisionSettings(models.Model):
    """Settings for a division."""

    division = models.OneToOneField(
        Division,
        on_delete=models.CASCADE,
        related_name="settings",
    )
    round_pairings = models.JSONField(default=list)
    board_table_map = models.JSONField(default=list)
    # Source of truth for the round-pairings editor; round_pairings is derived
    # from it. Each block: {"pairing", "rounds", "pair_from"}.
    pairing_blocks = models.JSONField(default=list)
    # Seed for the pairing engine's random strategies, stable across regenerations
    # so lazy draft re-pairing doesn't reshuffle random rounds on every render.
    # Re-rolled only by an explicit reshuffle action.
    pairing_seed = models.BigIntegerField(default=random_pairing_seed)
    # Prize + tuning config for the COP pairing strategy. Empty unless a round
    # uses COP.
    cop_config = models.JSONField(default=dict)
    # Tuning for the Swiss family (swiss_weight, max_distance, spr_split). Empty
    # means the engine's built-in defaults, which are DEFAULT_SWISS_CONFIG.
    swiss_config = models.JSONField(default=dict)

    # How many rounds are played on each day of the event. Per division, since
    # divisions can play different numbers of games. Display only: it groups
    # the round tabs by day, and nothing about pairing reads it.
    games_per_day = models.PositiveSmallIntegerField(
        default=7, validators=[MinValueValidator(1)]
    )

    # -- how this division scores absences ----------------------------------

    # Points of spread awarded for a bye, and charged for a forfeit. **Not
    # constants, because they are jurisdictional**: each rules body sets its
    # own, and they change, so Baxter states no table of them — the director
    # sets them from their tournament's rules. They are separate because rules
    # commonly charge a no-show more than they award a bye. 50 for a bye is
    # what CoCo runs on; 100 for a forfeit is the common default. TSH carries
    # the same numbers per `realm`.
    bye_spread = models.IntegerField(default=50)
    forfeit_spread = models.IntegerField(default=100)

    # What a withdrawal does to the rounds the entrant is no longer playing.
    #
    # A *division* setting, not a per-entrant flag: "is this player out" is a
    # fact about an entrant, but "how does this tournament record an absence" is
    # a rule, answered once from the rulebook. An earlier draft put it on the
    # entrant and produced three valid states across two booleans with one
    # meaningless combination, which is the usual sign of a rule wearing a
    # fact's clothes.
    #
    # TSH is per-player here (``Deactivate($spread)``), and the reason is real —
    # a round-1 no-show, a player leaving after round 5, and a lenient exit are
    # different calls in one event. A per-entrant override can be added on top
    # of this default when somebody asks for it; the reverse leaves both to
    # maintain.
    #
    # OMIT is the default because it is what Baxter did before the setting
    # existed, so a division that never saw this field behaves as it always did.
    OMIT, FORFEIT = "omit", "forfeit"
    WITHDRAWAL_CHOICES = [
        # Paired around, and nothing recorded: the rounds simply are not theirs.
        (OMIT, "Leave the rounds blank"),
        # A loss of ``forfeit_spread`` to the bye entrant, every round they miss.
        (FORFEIT, "Record forfeit losses"),
    ]
    # A CharField rather than a boolean because TSH shows the space has four
    # points, not two: it also supports scoring an absence as a bye every round
    # (``off 50``) and as an unscored non-event that is neither win nor loss
    # (``off 0``). Those are not built; this field takes them without changing
    # shape when they are.
    withdrawal = models.CharField(
        max_length=16, choices=WITHDRAWAL_CHOICES, default=OMIT
    )

    def __str__(self):
        return f"Settings for {self.division}"


# Reserved namespace for player numbers minted locally in Baxter for players
# that are not yet known to the registry. The hyphen guarantees these never
# collide with canonical registry numbers, and it makes them non-numeric, so
# canonical_player_number leaves them alone. The registry never receives them:
# a tournament export blocks until an admin has assigned real numbers centrally
# and Baxter has pulled them.
TEMP_NUMBER_PREFIX = "T-"


def next_temp_player_number():
    """Generate the next temporary player number for a locally-created player.

    Numbers live in the reserved ``T-`` namespace and are sequenced over the
    existing provisional players only, so they never clash with registry numbers.
    """
    max_n = 0
    for number in Player.objects.filter(
        is_provisional=True, player_number__startswith=TEMP_NUMBER_PREFIX
    ).values_list("player_number", flat=True):
        try:
            max_n = max(max_n, int(number[len(TEMP_NUMBER_PREFIX) :]))
        except ValueError:
            continue
    return f"{TEMP_NUMBER_PREFIX}{max_n + 1}"


# The singleton bye player's name and reserved number. The engine recognises a
# bye by name (Player.is_bye → name == "bye"), so this name must stay "Bye".
BYE_PLAYER_NAME = "Bye"
BYE_PLAYER_NUMBER = "BYE"


def is_reserved_player_number(number):
    """True for the bye's reserved number, in any casing (``is_bye_key``, which
    the Django-free pairing layer defines)."""
    return is_bye_key(number)


def division_named(tournament, name):
    """The division a command payload names. Payloads key divisions on their
    name within the tournament, so they replay into a fresh database."""
    return Division.objects.get(tournament=tournament, name=name)


def entrant_numbered(division, key):
    """The entrant a payload's player *number* refers to.

    Payloads are pk-free so they replay into a fresh database, but they are not
    name-keyed: two entrants may share a name, and a payload that named one of
    them would be ambiguous forever after. See plans/PLAN_PLAYER_IDENTITY.md.
    """
    return division.entrants.get(player__player_number=key)


def resolve_player(key, name=None, rating=0, wespa_rating=None):
    """The Player with ``key`` (a player number), created if absent.

    Used by replay to rebuild a roster in a fresh database. The number is the
    identity, so a replayed player keeps the number the log recorded — including
    a ``T-`` number, which is portable precisely because it was minted locally.
    ``name`` and ``rating`` are creation data, never lookup keys.

    ``key=None`` falls back to matching on name, for the two name-keyed payloads
    that carry no numbers at all (``entrants_bulk_imported`` and
    ``division_imported``, whose payloads are the historical documents
    themselves). That path mints a fresh ``T-`` number for anyone new.
    """
    if key:
        player = Player.objects.filter(
            player_number=canonical_player_number(key)
        ).first()
        if player is not None:
            return player
    elif name is not None:
        player = Player.objects.filter(name__iexact=name).first()
        if player is not None:
            return player
    return Player.objects.create(
        name=name or key,
        player_number=key or next_temp_player_number(),
        rating=rating,
        wespa_rating=wespa_rating,
        is_provisional=not key or str(key).startswith("T-"),
    )


def effective_rating(rating, wespa_rating):
    """``(rating, source)`` — CoCo, else WESPA, else 0.

    **The one place this cascade lives.** It is a free function rather than a
    method because two things need it and only one of them is a model:
    ``Player.effective_rating`` below, and ``player_source.PlayerRecord``, which
    describes a player some other source is offering and holds no model at all.

    A CoCo rating of 0 means "no CoCo rating", so it falls through. A WESPA
    rating of 0 does not: NULL is how WESPA says "not known".
    """
    if rating:
        return rating, Entrant.COCO
    if wespa_rating is not None:
        return wespa_rating, Entrant.WESPA
    return 0, Entrant.NONE


class Player(models.Model):
    """A tournament player.

    ``player_number`` is the identity, since names need not be unique.
    """

    name = models.CharField(max_length=200)
    # Canonical form is the central database's: zero-padded to four digits
    # ("0233"). Wider than the 4 that form needs, because Baxter also stores
    # "T-" placeholders for players the central database has not numbered yet.
    player_number = models.CharField(max_length=16)
    # The CoCo rating, and what the central roster pull writes. 0 means "no CoCo
    # rating".
    rating = models.IntegerField()
    # The WESPA rating, which is nobody else's business: it never syncs to the
    # central database and is only consulted when there is no CoCo rating.
    # NULL means "not known", which is distinct from a rating of 0.
    wespa_rating = models.IntegerField(null=True, blank=True)
    # Which row of the WESPA mirror this player is, if anyone has said. Set
    # when a guest is minted from a WESPA row (a human picked it) or when a
    # name is unique on both sides; left NULL when it would be a guess. Once
    # set it is what a pull matches on, so a player who is spelled differently
    # in the two lists keeps working.
    wespa_id = models.IntegerField(null=True, blank=True, unique=True)

    # The rest of the rating seed, mirrored from the central roster alongside
    # ``rating``. Used by the live rating projection. NULL means the roster
    # has never told us, which the calculator reads as an unrated player.
    deviation = models.FloatField(null=True, blank=True)
    # Every game in the player's record, byes and forfeits included.
    career_games = models.IntegerField(default=0)
    # Played games only: the count the rating formula reads (its multiplier).
    # The live projection uses this one. See plans/PLAN_UNPLAYED_GAMES.md.
    rated_games = models.IntegerField(default=0)
    last_played = models.DateField(null=True, blank=True)
    # True for players created locally that the registry has not yet seen; their
    # player_number is a temporary T- value the registry replaces on upload.
    is_provisional = models.BooleanField(default=False)
    # The single synthetic "bye" opponent. Exactly one such Player exists (see
    # get_bye); it is never sent to the registry and never shown as a competitor.
    is_bye = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]
        constraints = [
            # Uniqueness is on the *canonical* form. canonical_player_number
            # already collapses 233/0233/00233 onto one key, so what is left for
            # the index to catch is case: the non-numeric keys ("T-7", "BYE")
            # pass through canonicalization untouched, and bye detection is
            # case-insensitive on both sides of the engine boundary.
            models.UniqueConstraint(
                Lower("player_number"), name="unique_player_number_ci"
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if is_reserved_player_number(self.player_number) and not self.is_bye:
            raise ValidationError(
                {"player_number": f"'{BYE_PLAYER_NUMBER}' is reserved for the bye."}
            )

    def save(self, *args, **kwargs):
        """Normalize the number on the way in, so the stored key is canonical by
        construction.

        This mirrors the central database, which funnels every write through the
        same function. One un-normalized write is enough to split a person into
        two identities, and ``objects.create``, the admin and the shell all come
        through here. ``bulk_create``/``bulk_update`` bypass ``save`` as they
        always do — the migration that backfills canonical numbers calls
        ``canonical_player_number`` directly for that reason.
        """
        self.player_number = canonical_player_number(self.player_number)
        super().save(*args, **kwargs)

    @classmethod
    def get_bye(cls):
        """Return the singleton bye player, creating it once if needed."""
        player, _ = cls.objects.get_or_create(
            is_bye=True,
            defaults={
                "name": BYE_PLAYER_NAME,
                "player_number": BYE_PLAYER_NUMBER,
                "rating": 0,
                "is_provisional": True,
            },
        )
        return player

    @property
    def effective_rating(self):
        """``(rating, source)`` — CoCo, else WESPA, else 0.

        An entrant snapshots the result at entry (``Entrant.enter``) so a later
        drift in either rating cannot reshuffle a running tournament.
        """
        return effective_rating(self.rating, self.wespa_rating)

    @classmethod
    def same_named(cls, name):
        """Existing players with this name, case-insensitively.

        Sharing a name is legal — the number is the identity — but it is far
        more often a typo than two real people, so the create flow shows these
        and asks rather than either refusing or silently adding a twin.
        """
        name = (name or "").strip()
        if not name:
            return cls.objects.none()
        return cls.objects.filter(name__iexact=name).order_by("player_number")

    @classmethod
    def create(cls, name, rating=0):
        """Create a Player with an auto-assigned temporary number.

        Returns (player, error_message). The name is not checked for uniqueness:
        two people may genuinely share one. Callers that want the director to
        confirm a duplicate ask ``same_named`` first.
        """
        name = (name or "").strip()
        if not name:
            return None, "Name is required."
        try:
            rating = int(rating)
        except ValueError, TypeError:
            rating = 0
        player = cls.objects.create(
            name=name,
            player_number=next_temp_player_number(),
            rating=rating,
            is_provisional=True,
        )
        return player, None


class RealEntrantManager(models.Manager):
    """Default manager that hides the synthetic bye entrant.

    Every ``division.entrants`` query (the reverse relation uses this manager)
    therefore sees only real competitors, so the bye never appears in rosters,
    counts, edit grids, exports, or pairing data. The bye entrant is reached
    explicitly via ``Entrant.all_objects`` / ``Division.bye_entrant`` and through
    forward FK access (``pairing.first``), which uses the unfiltered base manager.
    """

    def get_queryset(self):
        return super().get_queryset().filter(player__is_bye=False)


class Entrant(models.Model):
    """A player entered in a division, with their registration state."""

    # Where the pinned rating came from. NONE is "no rating at all", which is
    # not the same as a rating that happens to be 0 — a rated player can be on
    # zero, an unrated one has nothing.
    COCO, WESPA, MANUAL, NONE = "coco", "wespa", "manual", "none"
    RATING_SOURCES = [
        (COCO, "CoCo"),
        (WESPA, "WESPA"),
        (MANUAL, "Manual"),
        (NONE, "None"),
    ]

    division = models.ForeignKey(
        Division,
        on_delete=models.CASCADE,
        related_name="entrants",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    # The entrant's number for this tournament (based on seeding, except for
    # late entrants).
    number = models.IntegerField()
    # A dropped (withdrawn) entrant is excluded from all future pairing but keeps
    # their played results, which still count for everyone else's standings,
    # repeats, and spread. Finished rounds are never re-paired, so a boolean is
    # enough — we never need to know *when* they withdrew.
    dropped = models.BooleanField(default=False)

    # -- pinned ratings -----------------------------------------------------

    # Pinned rating, snapshotted at entry. Seeding, display and replay read
    # this, so a running tournament is isolated from Player.rating and
    # Player.wespa_rating. Until the division is under way it is re-pinned
    # whenever those move (entrant_sync.refresh_upcoming), always by a logged
    # command carrying the values -- never re-derived on read.
    rating = models.IntegerField(default=0)
    rating_source = models.CharField(max_length=8, choices=RATING_SOURCES, default=NONE)
    # The rest of the rating seed, frozen with the rating, for live ratings.
    deviation = models.FloatField(default=0.0)
    career_games = models.IntegerField(default=0)
    rated_games = models.IntegerField(default=0)
    last_played = models.DateField(null=True, blank=True)

    # -- registration state -------------------------------------------------

    # tentative: entered but not confirmed.
    tentative = models.BooleanField(default=False)
    # Payment information is editor-only, never rendered publicly.
    paid = models.BooleanField(default=False)
    payment_note = models.TextField(blank=True, default="")
    # Playing above their rating band (set manually, not automated)
    playing_up = models.BooleanField(default=False)

    objects = RealEntrantManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["number"]
        unique_together = [("division", "number"), ("division", "player")]
        base_manager_name = "all_objects"

    def __str__(self):
        return f"{self.number}: {self.player.name}"

    @property
    def name(self):
        return self.player.name

    @property
    def key(self):
        """The entrant's identity for the pairing layer — never the name."""
        return self.player.player_number

    @staticmethod
    def is_rating_override(pinned, submitted):
        """Whether ``submitted`` is a director overriding ``pinned`` by hand.

        The rule both editing surfaces need, in one place. Every form that can
        edit a rating pre-fills it with the value already pinned, so treating a
        value's mere *presence* as an override would flip an entrant to
        ``manual`` on any save that touched anything at all — silently making
        them immune to a later sync. Only an actual change is an override.

        Blank is never an override: on the registration page it means "use the
        player's own rating", and in the grid it means the column was not
        touched.
        """
        return submitted is not None and submitted != pinned

    @classmethod
    def next_number(cls, division):
        """The number a new entrant takes when the seeding is frozen.

        Counts the bye, unlike ``seeding_for``: ``(division, number)`` is unique
        across every entrant, so a number the bye is sitting on is taken whether
        or not the bye is a competitor.
        """
        return (
            cls.all_objects.filter(division=division).aggregate(m=models.Max("number"))[
                "m"
            ]
            or 0
        ) + 1

    @classmethod
    def seeding_for(cls, division):
        """``[[player_number, n], …]`` — this division in rating order.

        Highest rating is 1. Ties break on the player number, because a tie has
        to break on *something* and the number is the identity everywhere else
        outside the database. Anything less deterministic would make a replay's
        numbering depend on row order.

        Withdrawn entrants are numbered along with everyone else: they keep
        their place in the field they entered, and their results still count.
        The **bye** is not: it is not a competitor, it lives at number 0, and
        including it here handed it a seed and left a gap in the real field
        (``division.entrants`` is the manager that hides it).

        Two other places order a field and must not drift from this one:
        ``division_view.entrants_for_display`` reads the number this writes, and
        ``pairing.base.seedings`` re-sorts by rating with the order
        ``PairingData`` was built in as its tiebreak — which is this order.
        """
        entrants = sorted(
            division.entrants.select_related("player"),
            key=lambda e: (-e.rating, e.player.player_number),
        )
        return [[e.player.player_number, i] for i, e in enumerate(entrants, 1)]

    @classmethod
    def apply_seeding(cls, division, seeding):
        """Write a ``seeding_for``-shaped list. Returns the entrants changed.

        Done in two passes through negative numbers. ``(division, number)`` is
        unique, so assigning the final numbers directly would collide the moment
        two entrants swap places — and a swap is the common case, not a corner
        one.
        """
        # all_objects, not division.entrants: a seeding recorded before the bye
        # was excluded from ``seeding_for`` names it, and a replay has to be able
        # to reproduce what happened rather than refuse it.
        by_key = {
            e.player.player_number: e
            for e in cls.all_objects.filter(division=division).select_related("player")
        }
        targets = []
        for key, number in seeding:
            entrant = by_key.get(key)
            if entrant is None:
                raise ValueError(
                    f"No entrant with player number {key!r} in {division.name}."
                )
            targets.append((entrant, number))

        # Send the bye home to 0 unless the seeding itself placed it. A division
        # seeded while it was still included is holding a number in the middle of
        # the field, which would collide with the entrant now taking that seat —
        # so this is a repair, not only a tidy-up, and it rides in the same
        # two-pass move below.
        named = {e.pk for e, _ in targets}
        bye = next((e for e in by_key.values() if e.player.is_bye), None)
        if bye is not None and bye.pk not in named:
            targets.append((bye, 0))

        changed = [(e, n) for e, n in targets if e.number != n]
        if not changed:
            return []
        for i, (entrant, _) in enumerate(changed, 1):
            cls.all_objects.filter(pk=entrant.pk).update(number=-i)
        for entrant, number in changed:
            cls.all_objects.filter(pk=entrant.pk).update(number=number)
            entrant.number = number
        return [entrant for entrant, _ in changed]

    @classmethod
    def enter(
        cls,
        division,
        player,
        number,
        *,
        rating=None,
        rating_source=None,
        **registration,
    ):
        """Enter ``player`` in ``division``, pinning their rating.

        The rating is snapshotted from ``Player.effective_rating`` unless one is
        passed explicitly, which marks it ``manual`` and immune to any later
        sync. This is deliberately *not* done in ``save()``: that would fire on
        every unrelated write and silently re-pin a rating a director had fixed
        by hand.

        ``rating_source`` overrides that derivation, and exists for one caller:
        replay, which is restoring a snapshot rather than making a decision. A
        recorded ``(0, "none")`` must come back as ``none``, not as the
        ``manual`` that passing a rating would otherwise imply.
        """
        if rating_source is not None:
            source = rating_source
            rating = rating or 0
        elif rating is None:
            rating, source = player.effective_rating
        else:
            source = cls.MANUAL
        # The rest of the seed is frozen with the rating, and always from the
        # player: a director overriding a rating by hand is saying what this
        # player is worth, not rewriting their playing history.
        registration.setdefault("deviation", player.deviation or 0.0)
        registration.setdefault("career_games", player.career_games)
        registration.setdefault("rated_games", player.rated_games)
        registration.setdefault("last_played", player.last_played)
        return cls.objects.create(
            division=division,
            player=player,
            number=number,
            rating=rating,
            rating_source=source,
            **registration,
        )

    @property
    def display_name(self):
        """The name as it should be shown, disambiguated if it has to be.

        Falls back to the bare name. ``tournaments.display.label_entrants``
        sets it per instance where a scope is known, so a template gets the
        disambiguated label there and the plain name everywhere else. The value
        is kept under a private key because a property is a data descriptor and
        would otherwise win over anything put in ``__dict__``.
        """
        return self.__dict__.get("_display_name") or self.player.name

    @display_name.setter
    def display_name(self, value):
        self.__dict__["_display_name"] = value


class ResultSlipQuerySet(models.QuerySet):
    def played(self):
        """Games that were actually contested — no byes, no forfeits.

        The one predicate for "this was a real game". It replaced a scatter of
        ``exclude(loser__player__is_bye=True)`` filters, which assumed the bye
        could only ever *win*; a forfeit puts it on the other side, and every
        one of those filters mis-handled it.

        The bye on *either* side is the whole test. A forfeit is a bye with the
        winner the other way round, and since a game already printed when a
        player withdraws is split rather than annotated
        (plans/PLAN_FORFEITS.md §4), there is no forfeit that does not carry it.
        """
        return self.exclude(
            models.Q(winner__player__is_bye=True) | models.Q(loser__player__is_bye=True)
        )

    def not_played(self):
        """The complement: the derived slips (byes and forfeits).

        These are re-derived rather than entered, so the paths that rebuild a
        round delete them and let publish write them again.
        """
        return self.filter(
            models.Q(winner__player__is_bye=True) | models.Q(loser__player__is_bye=True)
        )


class ResultSlip(models.Model):
    """A game result slip."""

    division = models.ForeignKey(
        Division,
        on_delete=models.CASCADE,
        related_name="result_slips",
    )
    round = models.IntegerField()
    pairing = models.OneToOneField(
        "Pairing",
        on_delete=models.SET_NULL,
        related_name="result",
        null=True,
        blank=True,
    )
    winner = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="wins",
    )
    winner_score = models.IntegerField()
    loser = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="losses",
    )
    loser_score = models.IntegerField()
    winner_started = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True, null=True)

    objects = ResultSlipQuerySet.as_manager()

    class Meta:
        ordering = ["round"]

    @property
    def winner_name(self):
        return self.winner.player.name

    @property
    def loser_name(self):
        return self.loser.player.name

    @property
    def is_played(self):
        """Instance-level ``ResultSlipQuerySet.played``, for the callers holding
        slips rather than a queryset. Kept next to it so the two cannot drift."""
        return not (self.winner.player.is_bye or self.loser.player.is_bye)

    @property
    def winner_key(self):
        return self.winner.player.player_number

    @property
    def loser_key(self):
        return self.loser.player.player_number

    def to_dict(self):
        return {
            "id": self.pk,
            "round": self.round,
            "winner": self.winner_id,
            "winner_score": self.winner_score,
            "loser": self.loser_id,
            "loser_score": self.loser_score,
            "winner_started": self.winner_started,
        }

    def __str__(self):
        return f"R{self.round}: {self.winner_name} {self.winner_score}-{self.loser_score} {self.loser_name}"


class RoundPairingsQuerySet(models.QuerySet):
    def revert_published_to_draft(self, round_numbers=None):
        """Move PUBLISHED rounds back to DRAFT so they can be regenerated.

        If ``round_numbers`` is provided, the change is scoped to those rounds.
        Caller is responsible for confirming none of these rounds have results.
        """
        qs = self.filter(status=RoundPairings.PUBLISHED)
        if round_numbers is not None:
            if not round_numbers:
                return 0
            qs = qs.filter(round__in=round_numbers)
        return qs.update(status=RoundPairings.DRAFT)


class RoundPairings(models.Model):
    """Lifecycle container for all pairings in a division round."""

    DRAFT = "draft"
    PUBLISHED = "published"
    IN_PROGRESS = "in_progress"
    FINISHED = "finished"
    STATUS_CHOICES = [
        (DRAFT, "Draft"),
        (PUBLISHED, "Published"),
        (IN_PROGRESS, "In Progress"),
        (FINISHED, "Finished"),
    ]

    division = models.ForeignKey(
        Division,
        on_delete=models.CASCADE,
        related_name="round_pairings_set",
    )
    round = models.IntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DRAFT)
    # The schedule entry the board was paired under: strategy and the round its
    # standings came from. Blank for a board paired before this was kept, or one
    # no schedule entry produced (a playoff-only round). Unpublishing compares it
    # with the schedule, so a board whose strategy has since changed is drawn
    # again rather than coming back as a draft (`unpublish_rounds`).
    paired_with = models.CharField(max_length=40, blank=True, default="")
    paired_from = models.IntegerField(null=True, blank=True)
    # The field the round was printed for: the player numbers of the entrants
    # not withdrawn when it was published. Derived at publish, so replay writes
    # it the same way; outside the digest. A committed block belongs to the
    # field that started it, and a withdrawal rewrites the printed rows (the
    # dissolved game leaves no trace of the player), so this is what still
    # says who that was (`generate_pairings._started_field`). Null for a round
    # published before it was kept.
    printed_field = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    objects = RoundPairingsQuerySet.as_manager()

    def paired_under(self, schedule):
        """Whether this board came from ``schedule``'s entry for its round
        (``RoundPairing`` dicts, as stored on the settings). A board with no
        record is given the benefit of the doubt."""
        if not self.paired_with:
            return True
        entry = next((r for r in schedule if r["round"] == self.round), None)
        return entry is not None and (entry["pairing"], entry["start_round"]) == (
            self.paired_with,
            self.paired_from,
        )

    class Meta:
        unique_together = ["division", "round"]
        ordering = ["round"]

    def __str__(self):
        return f"R{self.round} ({self.get_status_display()}) - {self.division}"

    def update_status(self):
        """Recompute lifecycle status from the current count of results."""
        total = self.pairings.count()
        with_results = self.pairings.filter(result__isnull=False).count()
        # A bye or forfeit is auto-recorded at publish time but isn't a played
        # game, so it doesn't make a round "in progress" — only a contested
        # result does. Both still count toward `with_results` for reaching
        # FINISHED below.
        real_results = (
            ResultSlip.objects.filter(pairing__round_pairings=self).played().count()
        )
        if self.status == RoundPairings.DRAFT:
            return  # Refreshing results must never publish an unseen board.
        if total > 0 and with_results == total:
            status = RoundPairings.FINISHED
        elif real_results > 0:
            status = RoundPairings.IN_PROGRESS
        else:
            status = RoundPairings.PUBLISHED
        # Completion is reversible: deleting results from a finished round
        # reopens its existing published board, so it is visible again and can
        # be unpublished/re-paired once no contested results remain.
        if status != self.status:
            self.status = status
            self.save(update_fields=["status"])


class Pairing(models.Model):
    """A generated pairing for a division round."""

    division = models.ForeignKey(
        Division,
        on_delete=models.CASCADE,
        related_name="pairings",
    )
    round = models.IntegerField()
    round_pairings = models.ForeignKey(
        RoundPairings,
        on_delete=models.CASCADE,
        related_name="pairings",
        null=True,
        blank=True,
    )
    first = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="pairings_as_first",
    )
    second = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="pairings_as_second",
    )
    repeats = models.IntegerField(default=0)
    # Set on a bye-shaped row whose real player is *absent*, not byed: the bye
    # entrant wins it and the player takes the loss (plans/PLAN_FORFEITS.md).
    #
    # A bye and a forfeit are the same shape — one real entrant against the bye —
    # so something has to say which this is. Not derived from the entrant's
    # ``dropped`` flag at publish time, because that flag moves: a player who
    # forfeits round 5 and rejoins for round 7 would make the round-5 row read as
    # an ordinary bye afterwards. The row is a record of what was decided when
    # the round was paired, so it carries the decision.
    #
    # Not encoded in which side the bye sits on either, tempting as that is
    # (TSH distinguishes them by the sign of the spread). Encoding "not played"
    # implicitly in an orientation is what produced the asymmetry that
    # ``ResultSlipQuerySet.played`` had to clean up.
    forfeit = models.BooleanField(default=False)
    # ``table`` is the integer order index (also groups boards that share a
    # physical double table). ``table_label`` is the display string shown to
    # organizers (e.g. "S1" for a streamed table); empty falls back to ``table``.
    table = models.IntegerField(default=0)
    table_label = models.CharField(max_length=8, default="", blank=True)
    # Set on a playoff game: which series it belongs to and its 1-based game
    # number within that series. Null for every ordinary pairing.
    series = models.ForeignKey(
        "PlayoffSeries",
        on_delete=models.SET_NULL,
        related_name="pairings",
        null=True,
        blank=True,
    )
    game_number = models.IntegerField(null=True, blank=True)

    class Meta:
        ordering = ["round", "table"]

    def __str__(self):
        return f"R{self.round}: {self.first.name} vs. {self.second.name}"


class FixedPairing(models.Model):
    """A fixed (pre-set) pairing for a division round."""

    division = models.ForeignKey(
        Division, on_delete=models.CASCADE, related_name="fixed_pairings"
    )
    round_number = models.IntegerField()
    entrant1 = models.ForeignKey(
        Entrant, on_delete=models.CASCADE, related_name="fixed_pairings_as_first"
    )
    entrant2 = models.ForeignKey(
        Entrant, on_delete=models.CASCADE, related_name="fixed_pairings_as_second"
    )

    class Meta:
        ordering = ["round_number"]

    def __str__(self):
        return f"R{self.round_number}: {self.entrant1.name} vs. {self.entrant2.name}"


class FixedTable(models.Model):
    """A fixed (pre-set) table assignment for an entrant in a division round."""

    division = models.ForeignKey(
        Division, on_delete=models.CASCADE, related_name="fixed_tables"
    )
    round_number = models.IntegerField()
    entrant = models.ForeignKey(
        Entrant, on_delete=models.CASCADE, related_name="fixed_tables"
    )
    # The display label of the table this entrant is pinned to (e.g. "S1", "4").
    table_label = models.CharField(max_length=8)

    class Meta:
        ordering = ["round_number", "table_label"]

    def __str__(self):
        return f"R{self.round_number}: {self.entrant.player.name} at table {self.table_label}"


class Playoff(models.Model):
    """A championship playoff attached to a division.

    Holds only the director's *intent*: which round qualifies, how many
    qualifiers, the timing mode, the length of each series, and the confirmed
    seed snapshot. The brackets are then derived automatically.
    """

    POSTSCRIPT = "postscript"
    CONCURRENT = "concurrent"
    TIMING_CHOICES = [
        (POSTSCRIPT, "Postscript"),
        (CONCURRENT, "Concurrent"),
    ]

    division = models.OneToOneField(
        Division, on_delete=models.CASCADE, related_name="playoff"
    )
    # Seeds come from the standings after this round.
    qualification_round = models.IntegerField()
    qualifier_count = models.IntegerField()
    timing = models.CharField(max_length=20, choices=TIMING_CHOICES, default=POSTSCRIPT)
    # Series key -> maximum games (see playoff.SERIES_LABELS). A placement key
    # that is missing or 0 means that series is not played.
    stage_games = models.JSONField(default=dict)
    # The confirmed qualifiers, best seed first, as recorded at creation:
    # [{"seed": 1, "key": "0233", "player": "…", "wins": 5.0, "spread": 412}, …].
    # ``key`` is the player number — the identity the bracket derives from —
    # and ``player`` is carried alongside it so the snapshot stays readable and
    # the qualifiers table needs no lookup. Both are portable (no pks), so this
    # replays into a fresh database. Frozen here so an exact tie in the
    # qualification standings is resolved once, by the director, rather than
    # re-derived from an unstable sort.
    seeds = models.JSONField(default=list)
    # Starts the director fixed on unpublished games: [round, first, second],
    # players by number. Recorded intent, like the seeds: every redraw orients
    # that game so, until it is published (``commands.fix_playoff_start``).
    fixed_starts = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.qualifier_count}-player playoff — {self.division}"

    def fixed_start(self, round_num, key1, key2):
        """Who the director fixed to start ``key1`` v ``key2`` in ``round_num``,
        or None. A fix names both players, so it lapses if the bracket ends up
        drawing someone else into that game."""
        pair = {key1, key2}
        for r, first, second in self.fixed_starts:
            if r == round_num and {first, second} == pair:
                return first
        return None

    def config(self):
        """The plain-data config the derivation takes."""
        from tournaments.playoff import PlayoffConfig

        return PlayoffConfig.from_model(self)

    def bracket(self, slips=None):
        """The derived bracket. Pass ``slips`` to reuse an existing queryset."""
        from tournaments.playoff import build_bracket

        if slips is None:
            slips = self.division.result_slips.select_related(
                "winner__player", "loser__player"
            )
        return build_bracket(self.config(), slips)


class PlayoffSeries(models.Model):
    """One series in a playoff bracket — structure only.

    Derived rows, like ``RoundPairings``: the pairing generator upserts them on
    ``(playoff, key, position)`` and never deletes them while the playoff
    exists, so a ``Pairing.series`` reference stays valid. Score, winner, loser
    and status are deliberately absent: they are computed from results.
    """

    playoff = models.ForeignKey(
        Playoff, on_delete=models.CASCADE, related_name="series"
    )
    # A ``tournaments.playoff`` series key: "semifinal", "championship", …
    key = models.CharField(max_length=32)
    position = models.IntegerField(default=0)
    # The better-seeded participant, once known.
    high = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="playoff_series_as_high",
        null=True,
        blank=True,
    )
    low = models.ForeignKey(
        Entrant,
        on_delete=models.CASCADE,
        related_name="playoff_series_as_low",
        null=True,
        blank=True,
    )
    max_games = models.IntegerField(default=1)
    # First round of this series' stage window.
    start_round = models.IntegerField()

    class Meta:
        unique_together = [("playoff", "key", "position")]
        ordering = ["start_round", "key", "position"]

    def __str__(self):
        return f"{self.key} {self.position} ({self.playoff.division})"


# The bulk-editable grids. Used as the ``scope`` half of the editgrid key
# (see ``edit_key`` in views) for the optimistic-concurrency token and editing
# presence, both of which now live in the reusable ``editgrid`` app.
EDIT_SCOPES = frozenset(
    {
        "entrants",
        "results",
        "fixed_pairings",
        "fixed_tables",
        "board_table_map",
        "round_pairings",
    }
)


class TournamentEvent(models.Model):
    """One entry in a tournament's append-only event log.

    Records the *inputs* of a state-changing command (never the resulting rows);
    derived state is recomputed on replay. Append-only: there are no update or
    delete code paths (deleting a tournament cascades its log). The catalog of
    valid ``event_type`` values and the recording machinery live in
    ``tournaments/events.py``.
    """

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="events"
    )
    seq = models.PositiveIntegerField()  # 1-based, contiguous per tournament
    created_at = models.DateTimeField(auto_now_add=True)
    # Null actor = anonymous (e.g. a player submitting a result); the hashed
    # session key still identifies the browser for the audit trail.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    actor_session = models.CharField(max_length=64, blank=True)
    # Convenience filter only — the payload carries the division *name*, which is
    # what replay keys on (this FK is nulled if the division is later deleted).
    division = models.ForeignKey(
        Division, on_delete=models.SET_NULL, null=True, blank=True
    )
    event_type = models.CharField(max_length=50)
    schema_version = models.PositiveSmallIntegerField(default=1)
    payload = models.JSONField()
    # sha256 of the affected division's canonical state after the command, so a
    # replay can compare digests per event and pinpoint the first divergence.
    digest = models.CharField(max_length=64, blank=True)
    # Which ``events.division_state`` vocabulary ``digest`` is in. Rows from
    # before this was recorded are v2; ``record_event`` writes the current one.
    digest_version = models.PositiveSmallIntegerField(default=2)
    # The code revision that wrote this event (``events.code_revision``), so a
    # production log says which version produced it. Blank for events logged
    # before this was recorded, or where the revision was unknown. Not part of
    # the payload or the digest: replay does not depend on it.
    code_rev = models.CharField(max_length=40, blank=True)

    class Meta:
        unique_together = [["tournament", "seq"]]
        ordering = ["tournament", "seq"]

    def __str__(self):
        return f"{self.tournament} #{self.seq} {self.event_type}"


def repinned_clause(labels, shown=3):
    """``"; re-pinned entrants in 2 upcoming divisions (A / Open, B / Open)"``,
    or nothing. A pull's summary, so a rating change that moved a tournament
    still being entered for says which."""
    if not labels:
        return ""
    names = ", ".join(labels[:shown])
    if len(labels) > shown:
        names += f" and {len(labels) - shown} more"
    return (
        f"; re-pinned entrants in {len(labels)} upcoming "
        f"division{'s' if len(labels) != 1 else ''} ({names})"
    )


class SyncRecord(models.Model):
    """What :class:`RosterSync` and :class:`WespaSync` share: one row per pull,
    newest first, with the rows held back for a human in ``pending``.

    No fields of its own, so the two tables are untouched; each concrete class
    declares ``ok`` and ``pending``.
    """

    class Meta:
        abstract = True

    @classmethod
    def latest(cls):
        """The most recent attempt, successful or not, or None."""
        return cls.objects.first()

    @classmethod
    def latest_successful(cls):
        """The most recent attempt that actually read its list, or None.

        Held-back rows come from here rather than from :meth:`latest`, so a
        failed pull does not hide what the last good one found.
        """
        return cls.objects.filter(ok=True).first()

    def pending_items(self, item_class):
        """``pending`` as ``item_class`` objects (``from_json`` on each)."""
        return [item_class.from_json(entry) for entry in self.pending]

    def forget_pending(self, item_class, key):
        """Drop the held-back row whose ``item_class.key`` is ``key``, leaving
        the rest — matched through the item's own key, so there is one
        definition of what identifies it."""
        remaining = [e for e in self.pending if item_class.from_json(e).key != key]
        if len(remaining) != len(self.pending):
            self.pending = remaining
            self.save(update_fields=["pending"])
        return self


class RosterSync(SyncRecord):
    """The outcome of one pull of the central roster.

    A scheduled pull has nobody watching it. Without a record, two things go
    silent: rows the pull holds back for a human to confirm would evaporate
    (they used to live in the puller's session, which a cron run does not have),
    and a rotated ``ROSTER_API_TOKEN`` would 401 every hour with no symptom
    anywhere. So every pull — scheduled, manual or uploaded — lands a row here,
    and ``/players/roster/`` reads the latest.

    Kept as a history rather than a single row so "it broke on Tuesday" is
    answerable. It is four rows a day against a table nothing joins to.
    """

    SCHEDULED = "scheduled"
    MANUAL = "manual"
    UPLOAD = "upload"
    # cocodb asked for it after a deploy changed the official ratings
    # (SyncTriggerView, ../ratings submissions.notify).
    TRIGGERED = "triggered"
    SOURCES = [
        (SCHEDULED, "Scheduled"),
        (TRIGGERED, "Requested by the ratings database"),
        (MANUAL, "Pulled by hand"),
        (UPLOAD, "Uploaded snapshot"),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    source = models.CharField(max_length=16, choices=SOURCES)
    ok = models.BooleanField(default=False)
    # Empty when ok. Carries the RosterFetchError/RosterParseError message,
    # which is already written to be read by an admin rather than a programmer.
    error = models.TextField(blank=True)
    # The document's own stamp — when the *central* database generated it, not
    # when we pulled it. A pull that keeps returning the same generated_at is a
    # central database that has stopped rebuilding.
    generated_at = models.CharField(max_length=40, blank=True)
    added = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    unchanged = models.PositiveIntegerField(default=0)
    # Rows held back for a director to confirm, as PendingResolution.to_json()
    # dicts. Nothing was written for them. Entries are removed as each is
    # confirmed, so an empty list means there is nothing left to do.
    pending = models.JSONField(default=list, blank=True)
    # "Tournament / Division" for each division not yet under way whose
    # entrants were re-pinned to the ratings this pull wrote (player_ratings).
    repinned = models.JSONField(default=list, blank=True)

    # The official-ratings feed (coco.ratings/1), fetched in the same run
    # (official_ratings.py). False when it wasn't attempted (an uploaded
    # snapshot is an offline import, so it fetches nothing).
    feed_checked = models.BooleanField(default=False)
    # Empty when the feed was read, or not attempted.
    feed_error = models.TextField(blank=True)
    # The ETag the feed was served with, sent back next time so an unchanged
    # feed is a 304.
    feed_etag = models.CharField(max_length=80, blank=True)
    # True when the server answered 304: nothing to compare, nothing changed.
    feed_unchanged = models.BooleanField(default=False)
    # "Tournament / Division" for each division whose official ratings this
    # run added, revised or removed.
    feed_changed = models.JSONField(default=list, blank=True)
    # Feed entries naming a Baxter division that could not be linked, with why.
    feed_unlinked = models.JSONField(default=list, blank=True)
    # One line per rating submission this run sent, updated or failed to reach
    # (rating_submission.sync_submissions).
    submission_notes = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        outcome = "ok" if self.ok else "failed"
        return f"{self.get_source_display()} roster pull ({outcome})"

    @classmethod
    def last_feed_etag(cls):
        """The ETag of the last feed actually read, for the next conditional
        fetch. Only a run that read the feed (or was told it still had it)
        counts; a failure says nothing about what we hold."""
        record = (
            cls.objects.filter(feed_checked=True, feed_error="")
            .exclude(feed_etag="")
            .first()
        )
        return record.feed_etag if record else ""

    @property
    def total(self):
        return self.added + self.updated + self.unchanged + len(self.pending)

    def summary(self):
        """One line for a log, a cron mail, or the page."""
        if not self.ok:
            return f"Roster pull failed: {self.error}"
        stamp = f" (generated {self.generated_at})" if self.generated_at else ""
        line = (
            f"Pulled {self.total} player(s){stamp}: {self.added} added, "
            f"{self.updated} updated, {self.unchanged} unchanged"
        )
        if self.pending:
            line += f", {len(self.pending)} awaiting confirmation"
        line += repinned_clause(self.repinned) + "." + self.feed_summary()
        if self.submission_notes:
            line += " Submissions: " + "; ".join(self.submission_notes) + "."
        return line

    def feed_summary(self):
        """`` Official ratings: …`` for the feed half of the run, or nothing."""
        if not self.feed_checked:
            return ""
        if self.feed_error:
            return f" Official ratings failed: {self.feed_error}"
        if self.feed_unchanged:
            return " Official ratings: unchanged."
        changed = len(self.feed_changed)
        line = f" Official ratings: {changed} division{'s' if changed != 1 else ''} changed"
        unlinked = len(self.feed_unlinked)
        if unlinked:
            line += (
                f", {unlinked} feed entr{'ies' if unlinked != 1 else 'y'} not linked"
            )
        return line + "."


class RatingSubmission(models.Model):
    """A tournament submitted to the central database for rating.

    The director presses Submit and is done (plans/PLAN_RATINGS_INTERCHANGE.md
    §2); everything after that happens in cocodb, where staff sign it off. This
    row is Baxter's record of the outward act and of what cocodb has said since:
    the hourly sync polls it until it is final.

    **Not tournament state**, like ``RosterSync``: it is in no event payload and
    no digest, and replay never writes it, since replaying a log must never
    submit anything. What it leads to in Baxter (guests renumbered by the id
    map) does go through logged commands.
    """

    QUEUED = "queued"  # not yet accepted by cocodb (unreachable, say)
    # cocodb could not read it (a 400): resending the same document cannot
    # help, so it is final, and the director fixes it and submits again.
    REFUSED = "refused"
    AWAITING_SIGNOFF = "awaiting_signoff"
    REJECTED = "rejected"
    APPROVED = "approved"
    RATED = "rated"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"
    # Approved, but its commit did not go through cleanly (a failing check):
    # cocodb staff are on it, and the director has nothing to do.
    NEEDS_ATTENTION = "needs_attention"
    STATUSES = [
        (QUEUED, "Waiting to send"),
        (REFUSED, "Refused"),
        (AWAITING_SIGNOFF, "Awaiting sign-off"),
        (REJECTED, "Returned"),
        (APPROVED, "Approved"),
        (RATED, "Rated"),
        (WITHDRAWN, "Withdrawn"),
        (SUPERSEDED, "Replaced by a resubmission"),
        (NEEDS_ATTENTION, "Approved; being finished by the ratings staff"),
    ]
    # Final: no more sending or polling.
    FINAL = {REFUSED, REJECTED, RATED, WITHDRAWN, SUPERSEDED}

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="rating_submissions"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # The coco.submission/1 document sent, so a retry sends exactly the same
    # bytes (cocodb treats an identical document as the same submission).
    document = models.JSONField()
    # Each division's digest at submission, by public id: how "changed since
    # submitted" is noticed.
    digests = models.JSONField(default=dict)
    # cocodb's id for it, once accepted.
    remote_id = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUSES, default=QUEUED)
    # Problems with the games, from cocodb's dry run: the director's to fix.
    problems = models.JSONField(default=list, blank=True)
    reject_reason = models.TextField(blank=True)
    # {"T-7": "0266"} once approved; applied once (id_map_applied).
    id_map = models.JSONField(default=dict, blank=True)
    id_map_applied = models.BooleanField(default=False)
    # The last transport error (cocodb unreachable, token refused). Cleared on
    # the next successful contact.
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.tournament} ({self.get_status_display()})"

    @property
    def is_open(self):
        return self.status not in self.FINAL


class OfficialRatings(models.Model):
    """A division's official result, mirrored from the central ratings feed.

    The central database (cocodb, ``coco.ratings/1``) rates tournaments; Baxter
    only projects. Once a division has been rated there, this holds what the
    official run said, so Baxter can show and serve it instead of its
    projection (plans/PLAN_RATINGS_INTERCHANGE.md §4).

    **A mirror, not tournament state.** It is in no event payload and no
    digest, and replay never writes it: it is the central database's answer,
    refetched by the next sync. Written only by ``official_ratings.apply_feed``.

    The row outlives its results. When the feed stops carrying the division (a
    tournament withdrawn, a source link removed) the results are deleted but
    this row stays, with ``filename`` blank and ``updated_at`` moved, so "the
    official ratings changed" stays answerable for the public API's
    last-modified time.
    """

    division = models.OneToOneField(
        Division, on_delete=models.CASCADE, related_name="official_ratings"
    )
    # cocodb's name for it (``nacc2026-d1``); blank once it has left the feed.
    filename = models.CharField(max_length=200, blank=True)
    # sha256 of the results file cocodb rated, as the feed reports it. How a
    # submission will recognise that *its* version was the one rated.
    results_sha256 = models.CharField(max_length=64, blank=True)
    # When the mirrored results last changed. Not when they were last checked:
    # an unchanged sync leaves it alone.
    updated_at = models.DateTimeField()

    def __str__(self):
        return f"Official ratings for {self.division}"

    @property
    def is_rated(self):
        return bool(self.filename)


class OfficialResult(models.Model):
    """One player's official before/after numbers in a division.

    Keyed by player number rather than a ``Player`` FK: the feed is the central
    database's account, and a number Baxter has since renumbered or merged
    should not make the row disappear. Joined to entrants on number for
    display, which is the identity both systems share.
    """

    official = models.ForeignKey(
        OfficialRatings, on_delete=models.CASCADE, related_name="results"
    )
    player_number = models.CharField(max_length=16)
    name = models.CharField(max_length=200)
    old_rating = models.IntegerField()
    new_rating = models.IntegerField()
    old_deviation = models.FloatField()
    new_deviation = models.FloatField()
    games = models.IntegerField()
    wins = models.FloatField()
    losses = models.FloatField()
    spread = models.IntegerField()
    # The official tournament performance rating; null when no game counted,
    # or when mirrored from a feed that predates it.
    performance = models.IntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["official", "player_number"],
                name="unique_official_result_player",
            )
        ]

    def __str__(self):
        return f"{self.name}: {self.old_rating} -> {self.new_rating}"

    @property
    def delta(self):
        return self.new_rating - self.old_rating


class WespaPlayer(models.Model):
    """One row of the WESPA rating list, mirrored locally.

    **Nothing here is a Baxter player.** A row becomes a :class:`Player` when a
    director enters one, and not before (decision 2). The link, once anyone has
    asserted it, lives on ``Player.wespa_id``.
    """

    # WESPA's own identifier, and the reason a link survives a name change on
    # either side. Not Baxter's key for anything else.
    wespa_id = models.IntegerField(unique=True)
    name = models.CharField(max_length=200)
    # Three-letter code as the source gives it, or blank: a fair number of rows
    # have none, and it is display data either way.
    country = models.CharField(max_length=8, blank=True)
    # NULL means the list carried no rating for them — the same convention as
    # ``Player.wespa_rating``, and distinct from a rating of 0. Every row has one
    # today; a row that stops having one stays searchable rather than vanishing.
    rating = models.IntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["name"])]

    def __str__(self):
        return f"{self.name} ({self.rating})"


class AdminAction(models.Model):
    """One site-wide admin action and whether it worked: the admin log.

    A tournament's own changes are in its event log, but the player and account
    tools belong to no tournament, and most of them used to leave no trace at
    all — a WESPA link, a player import, a password set on someone's account. The
    pulls left a ``RosterSync``/``WespaSync`` row, but those are state (the
    held-back rows live on them) and their pages read only the latest.

    Written through ``admin_log.logged``, which records a failure too — an
    expected refusal the caller marks, or an exception on its way out — so "did
    the pull on Tuesday work, and who linked this player" are both answerable
    at ``/manage/log/``. Not replayable and not meant to be: it is an audit
    trail, not a source of state.
    """

    ROSTER_PULL = "roster_pull"
    ROSTER_RESOLUTION = "roster_resolution"
    WESPA_PULL = "wespa_pull"
    WESPA_LINK = "wespa_link"
    WESPA_UNLINK = "wespa_unlink"
    PLAYER_IMPORT = "player_import"
    PLAYER_MERGE = "player_merge"
    PASSWORD_SET = "password_set"
    DATABASE_EXPORT = "database_export"
    TOURNAMENT_DELETE = "tournament_delete"
    RATING_SUBMISSION = "rating_submission"
    KINDS = [
        (ROSTER_PULL, "PlayerDB pull"),
        (ROSTER_RESOLUTION, "Guest number confirmed"),
        (WESPA_PULL, "WESPA pull"),
        (WESPA_LINK, "WESPA link"),
        (WESPA_UNLINK, "WESPA unlink"),
        (PLAYER_IMPORT, "Player import"),
        (PLAYER_MERGE, "Guest merged"),
        (PASSWORD_SET, "Password set"),
        (DATABASE_EXPORT, "Database export"),
        (TOURNAMENT_DELETE, "Tournament deleted"),
        (RATING_SUBMISSION, "Submitted for rating"),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    kind = models.CharField(max_length=32, choices=KINDS)
    # None for a scheduled pull. SET_NULL so deleting an account keeps its
    # history; ``actor_name`` is what the page shows then.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    actor_name = models.CharField(max_length=150, blank=True)
    ok = models.BooleanField()
    summary = models.TextField(blank=True)
    error = models.TextField(blank=True)
    # A file kept with the action, downloadable from the admin log. Today only
    # a tournament delete sets it: the deleted tournament's event log as JSONL
    # (``events.export_jsonl``), which is the one place it survives — the
    # delete cascades the log away — and which ``replay_tournament`` can
    # rebuild the tournament from, guests included (the header lists them).
    attachment = models.TextField(blank=True)
    attachment_name = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["kind", "-created_at"])]

    def __str__(self):
        outcome = "ok" if self.ok else "failed"
        return f"{self.get_kind_display()} ({outcome})"


class WespaSync(SyncRecord):
    """The outcome of one pull of the WESPA rating list.

    :class:`RosterSync`'s twin, for the same two reasons: a scheduled pull has
    nobody watching it, so a source that has gone away must leave a legible row
    rather than a silent nothing, and rows held back for a human to confirm must
    outlive the run that found them.

    The differences from ``RosterSync`` are the source's, not the design's:
    there is no token to rotate and no ``generated_at`` stamp in the document, so
    "when did this list last actually change" is answered by the counts.
    """

    SCHEDULED = "scheduled"
    MANUAL = "manual"
    UPLOAD = "upload"
    SOURCES = [
        (SCHEDULED, "Scheduled"),
        (MANUAL, "Pulled by hand"),
        (UPLOAD, "Uploaded file"),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    source = models.CharField(max_length=16, choices=SOURCES)
    ok = models.BooleanField(default=False)
    # Empty when ok. Carries the WespaFetchError/WespaParseError message, which
    # is written to be read by an admin rather than a programmer.
    error = models.TextField(blank=True)
    # The mirror: rows the pull added, changed, or found already correct.
    added = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    unchanged = models.PositiveIntegerField(default=0)
    # The players: ratings written, and links newly asserted.
    rated = models.PositiveIntegerField(default=0)
    linked = models.PositiveIntegerField(default=0)
    # Links held back for a director to confirm, as PendingLink.to_json() dicts.
    # Nothing was written for these. Entries are removed as each is confirmed,
    # so an empty list means there is nothing left to do.
    pending = models.JSONField(default=list, blank=True)
    # "Tournament / Division" for each division not yet under way whose
    # entrants were re-pinned to the ratings this pull wrote (player_ratings).
    repinned = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        outcome = "ok" if self.ok else "failed"
        return f"{self.get_source_display()} WESPA pull ({outcome})"

    @property
    def total(self):
        return self.added + self.updated + self.unchanged

    def summary(self):
        """One line for a log, a cron mail, or the page."""
        if not self.ok:
            return f"WESPA pull failed: {self.error}"
        line = (
            f"Read {self.total} WESPA player(s): {self.added} added, "
            f"{self.updated} updated, {self.unchanged} unchanged; "
            f"{self.rated} local rating(s) written"
        )
        if self.linked:
            line += f", {self.linked} newly linked"
        if self.pending:
            line += f", {len(self.pending)} awaiting confirmation"
        return line + repinned_clause(self.repinned) + "."
