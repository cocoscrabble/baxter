from django import forms

from users.models import User

from django.forms import formset_factory

from .models import (
    DEFAULT_COP_CONFIG,
    DEFAULT_TIME_ZONE,
    DivisionSettings,
    Entrant,
    Pairing,
    Player,
    ResultSlip,
    Tournament,
)
from .pairing.round_pairing import STRATEGY_TYPES


def clean_multiline_text(text):
    """Parse multiline text into a list of unique, non-empty lines."""
    if not text.strip():
        return []

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    # Remove duplicates while preserving order
    seen = set()
    unique_lines = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            unique_lines.append(line)
    return unique_lines


def time_zone_choices():
    """Every IANA zone a tournament can be in, as (value, label) pairs. The
    region/city names only: the bare aliases (EST, US/Central, …) and the Etc/
    offsets duplicate them and make the list harder to scan."""
    from zoneinfo import available_timezones

    zones = sorted(
        z
        for z in available_timezones()
        if "/" in z and not z.startswith(("Etc/", "SystemV/", "US/"))
    )
    return [("UTC", "UTC")] + [(z, z.replace("_", " ")) for z in zones]


class TournamentForm(forms.ModelForm):
    """Form for creating and editing tournaments."""

    # Help text in <small>, as these rows had when built by hand; see
    # templates/components/form_field.html.
    small_help = True

    editor_usernames = forms.CharField(
        label="Additional editors",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Enter usernames, one per line.",
    )

    time_zone = forms.ChoiceField(
        label="Time zone",
        choices=time_zone_choices,
        required=False,
        initial=DEFAULT_TIME_ZONE,
        help_text="Times on this tournament's pages are shown in this zone.",
    )

    class Meta:
        model = Tournament
        fields = ["name", "location", "start_date", "end_date", "director", "time_zone"]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }
        labels = {"end_date": "End date"}
        help_texts = {
            "end_date": "The last day of play: the same as the start date for a "
            "one-day event. It is the date the tournament is rated on.",
            "director": "As it should be published. Shown on the site and to the "
            "ratings database.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Required here, though nullable in the model: the official ratings run
        # dates a tournament by its last day and ages deviations to it, so the
        # live projection has to know it (a blank one silently projected a
        # multi-day event as of its first day). The column stays nullable so old
        # events and imports that never carried an end date still load.
        self.fields["end_date"].required = True
        if self.instance.pk:
            # Populate editor_usernames for existing tournament
            editor_names = self.instance.editors.exclude(
                pk=self.instance.owner.pk
            ).values_list("username", flat=True)
            self.fields["editor_usernames"].initial = "\n".join(editor_names)

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start_date"), cleaned.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", "The end date is before the start date.")
        return cleaned

    def clean_time_zone(self):
        return self.cleaned_data.get("time_zone") or DEFAULT_TIME_ZONE

    def clean_editor_usernames(self):
        """Validate that all usernames exist."""
        usernames = clean_multiline_text(self.cleaned_data.get("editor_usernames", ""))
        valid_users = []
        invalid_usernames = []

        for username in usernames:
            try:
                user = User.objects.get(username=username)
                valid_users.append(user)
            except User.DoesNotExist:
                invalid_usernames.append(username)

        if invalid_usernames:
            raise forms.ValidationError(
                f"Users not found: {', '.join(invalid_usernames)}"
            )

        return valid_users

    def save(self, commit=True):
        tournament = super().save(commit=commit)
        if commit:
            editor_users = self.cleaned_data.get("editor_usernames", [])
            all_editors = set(editor_users)
            all_editors.add(tournament.owner)
            tournament.editors.set(all_editors)
        return tournament


class ResultSlipForm(forms.Form):
    """Form for entering game results via pairing selection."""

    round = forms.IntegerField(widget=forms.Select())
    pairing = forms.IntegerField(widget=forms.Select())
    winner = forms.IntegerField(widget=forms.Select())
    winner_score = forms.IntegerField()
    loser_score = forms.IntegerField(label="Opponent score")
    # Not stored: a gate forcing the submitter to confirm the opponent agreed the
    # result before it can be saved. Required, so an unchecked box fails validation.
    verified_by_opponent = forms.BooleanField(
        required=True,
        label="Verified by opponent",
        error_messages={
            "required": "The result must be verified by the opponent before saving."
        },
    )

    def __init__(
        self, *args, division=None, pairings_by_round=None, instance=None, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self._division = division
        # When set, the form edits this existing ResultSlip in place instead of
        # creating a new one.
        self.instance = instance
        # pairings_by_round: {round_num: [(pairing_pk, first_pk, first_name, second_pk, second_name), ...]}
        self._pairings_by_round = pairings_by_round or {}
        self._pairing_lookup = {}  # pk -> Pairing data

        round_choices = [("", "---")]
        for r in sorted(self._pairings_by_round.keys()):
            round_choices.append((r, str(r)))
        self.fields["round"].widget = forms.Select(choices=round_choices)

        # Build flat pairing choices and lookup.
        pairing_choices = [("", "---")]
        # (pk, label, round) per pairing, for rendering the pairing options.
        # The template shows all of them and filters to the selected round
        # client-side (data-show), so a JS failure just leaves the full list.
        pairing_options = []
        # entrant pk -> (name, [pairing pks the entrant plays in]). Drives the
        # winner dropdown, which is filtered client-side to the selected pairing.
        winner_options = {}
        for r, pairing_list in sorted(self._pairings_by_round.items()):
            for p_pk, first_pk, first_name, second_pk, second_name in pairing_list:
                label = f"{first_name} vs. {second_name}"
                pairing_choices.append((p_pk, label))
                pairing_options.append((p_pk, label, r))
                self._pairing_lookup[p_pk] = (
                    first_pk,
                    first_name,
                    second_pk,
                    second_name,
                    r,
                )
                for ent_pk, ent_name in (
                    (first_pk, first_name),
                    (second_pk, second_name),
                ):
                    entry = winner_options.setdefault(ent_pk, (ent_name, []))
                    entry[1].append(p_pk)

        self.pairing_options = pairing_options
        self.fields["pairing"].widget = forms.Select(choices=pairing_choices)
        # (pk, name, [pairing pks]) per entrant, for rendering the winner options.
        self.winner_options = [
            (ent_pk, name, pairings)
            for ent_pk, (name, pairings) in winner_options.items()
        ]
        # The winner field accepts any entrant pk; the Select widget is only for
        # non-JS fallback (the template renders its own filtered options).
        self.fields["winner"].widget = forms.Select(
            choices=[("", "---")] + [(pk, name) for pk, name, _ in self.winner_options]
        )

        for field_name, field in self.fields.items():
            field.widget.attrs["data-bind"] = field_name

        # Picking a different pairing clears any winner chosen for the previous
        # one; the winner dropdown is restricted client-side to the two players
        # in the selected pairing (see _resultslip_form.html).
        self.fields["pairing"].widget.attrs["data-on:change"] = "$winner = ''"
        # Changing the round clears the pairing (and winner): the pairing
        # dropdown is filtered to the selected round, so a pairing picked for a
        # different round must not linger. JS-only refinement — without it the
        # server-rendered options still all submit correctly.
        self.fields["round"].widget.attrs["data-on:change"] = (
            "$pairing = ''; $winner = ''"
        )

    def clean_pairing(self):
        pairing_pk = self.cleaned_data.get("pairing")
        if not pairing_pk:
            raise forms.ValidationError("Please select a pairing.")
        if pairing_pk not in self._pairing_lookup:
            raise forms.ValidationError("Invalid pairing selection.")
        # Verify no result already exists for this pairing.
        try:
            pairing_obj = Pairing.objects.get(pk=pairing_pk)
        except Pairing.DoesNotExist:
            raise forms.ValidationError("Pairing not found.")
        existing = pairing_obj.result if hasattr(pairing_obj, "result") else None
        if existing is not None and not (
            self.instance is not None and existing.pk == self.instance.pk
        ):
            raise forms.ValidationError("This pairing already has a result.")
        return pairing_obj

    def clean_winner(self):
        winner_pk = self.cleaned_data.get("winner")
        if not winner_pk:
            raise forms.ValidationError("Please select a winner.")
        try:
            return Entrant.objects.get(pk=winner_pk)
        except Entrant.DoesNotExist:
            raise forms.ValidationError("Winner not found.")

    def clean(self):
        cleaned_data = super().clean()
        pairing = cleaned_data.get("pairing")
        winner = cleaned_data.get("winner")
        if pairing and winner:
            valid_ids = {pairing.first_id, pairing.second_id}
            if winner.pk not in valid_ids:
                raise forms.ValidationError(
                    "Winner must be one of the players in the pairing."
                )
        winner_score = cleaned_data.get("winner_score")
        loser_score = cleaned_data.get("loser_score")
        if (
            winner_score is not None
            and loser_score is not None
            and winner_score < loser_score
        ):
            raise forms.ValidationError(
                "Winner score must be greater than or equal to the opponent score."
            )
        # A correction that would rewrite a playoff bracket under games already
        # played is refused rather than applied silently.
        if pairing and winner and winner_score is not None and loser_score is not None:
            from tournaments.playoff import conflicts_for_single_result

            conflicts = conflicts_for_single_result(
                self._division,
                pairing,
                winner.key,
                winner_score,
                loser_score,
            )
            if conflicts:
                raise forms.ValidationError(conflicts)
        return cleaned_data

    def save(self):
        pairing = self.cleaned_data["pairing"]
        winner = self.cleaned_data["winner"]
        loser = pairing.first if winner.pk == pairing.second_id else pairing.second
        # The pairing records who goes first (the `first` entrant starts), so
        # derive winner_started from it rather than asking the submitter.
        winner_started = winner.pk == pairing.first_id
        rp = pairing.round_pairings
        fields = dict(
            division=rp.division,
            round=rp.round,
            pairing=pairing,
            winner=winner,
            winner_score=self.cleaned_data["winner_score"],
            loser=loser,
            loser_score=self.cleaned_data["loser_score"],
            winner_started=winner_started,
        )
        if self.instance is not None:
            for name, value in fields.items():
                setattr(self.instance, name, value)
            self.instance.save()
            return self.instance
        return ResultSlip.objects.create(**fields)


class FakeTournamentForm(forms.Form):
    """Parameters for generating a fully-simulated test tournament."""

    name = forms.CharField(max_length=200, label="Tournament name")
    num_players = forms.IntegerField(min_value=2, label="Number of players")
    # A playoff-only division has no regular rounds, so the round count is
    # hidden (and ignored) when this is ticked.
    playoff_only = forms.BooleanField(
        required=False,
        label="Playoffs only",
        widget=forms.CheckboxInput(attrs={"data-bind": "playoffOnly"}),
    )
    num_rounds = forms.IntegerField(
        min_value=1, required=False, label="Number of rounds"
    )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("playoff_only"):
            cleaned["num_rounds"] = 0
        elif cleaned.get("num_rounds") is None and "num_rounds" not in self.errors:
            self.add_error("num_rounds", "This field is required.")
        return cleaned

    def clean_num_players(self):
        num = self.cleaned_data["num_players"]
        # Odd fields are fine now — the pairing engine adds a bye automatically.
        # Provisional players are excluded from fake tournaments, so only count
        # the eligible roster here (matches create_fake_tournament).
        available = Player.objects.filter(is_provisional=False).count()
        if num > available:
            raise forms.ValidationError(
                f"Only {available} non-provisional player(s) available to choose from."
            )
        return num


class WhatIfImportForm(forms.Form):
    """Paste or upload a historical division (JSON bundle or coco-ratings CSV)
    to build a what-if sandbox. The file wins if both are given."""

    name = forms.CharField(
        max_length=200,
        required=False,
        label="Tournament name",
        help_text="Leave blank to name it from the import.",
    )
    pasted = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 10}),
        required=False,
        label="Paste JSON or CSV",
    )
    upload = forms.FileField(required=False, label="…or upload a file")

    def clean(self):
        cleaned = super().clean()
        if not (cleaned.get("pasted", "").strip() or cleaned.get("upload")):
            raise forms.ValidationError("Paste or upload a JSON bundle or CSV file.")
        return cleaned


class AbsenceSettingsForm(forms.Form):
    """How a division scores byes and the rounds a withdrawn player misses.

    Both are rules rather than facts about anybody, which is why they live on
    the division (plans/PLAN_FORFEITS.md §3).
    """

    withdrawal = forms.ChoiceField(
        choices=DivisionSettings.WITHDRAWAL_CHOICES,
        label="When a player withdraws",
        help_text="Whether the rounds they no longer play are recorded as "
        "forfeit losses or simply left blank. Rounds already played are never "
        "affected.",
    )
    bye_spread = forms.IntegerField(
        min_value=0,
        label="Bye spread",
        help_text="Points awarded for a bye, as your tournament's rules set it.",
    )
    forfeit_spread = forms.IntegerField(
        min_value=0,
        label="Forfeit spread",
        help_text="Points charged for a forfeit, as your tournament's rules set it.",
    )

    @classmethod
    def for_division(cls, division, data=None):
        try:
            settings = division.settings
            initial = {
                "withdrawal": settings.withdrawal,
                "bye_spread": settings.bye_spread,
                "forfeit_spread": settings.forfeit_spread,
            }
        except DivisionSettings.DoesNotExist:
            initial = {
                "withdrawal": DivisionSettings.OMIT,
                "bye_spread": DivisionSettings._meta.get_field("bye_spread").default,
                "forfeit_spread": DivisionSettings._meta.get_field(
                    "forfeit_spread"
                ).default,
            }
        return cls(data, initial=initial) if data is not None else cls(initial=initial)


class GamesPerDayForm(forms.Form):
    games_per_day = forms.IntegerField(
        min_value=1,
        label="Games per day",
        help_text="Groups the round tabs by day on the pairing and standings pages.",
    )

    @classmethod
    def for_division(cls, division, data=None):
        initial = {"games_per_day": division.games_per_day}
        return cls(data, initial=initial) if data is not None else cls(initial=initial)


class CopConfigForm(forms.Form):
    """Prize + tuning config for the COP pairing strategy
    (DivisionSettings.cop_config). Stored as a scalar dict; the engine adapter
    expands the per-round-array fields."""

    # Field defaults come from DEFAULT_COP_CONFIG (applied in __init__), so the
    # form and the lazily-seeded config never drift.
    place_prizes = forms.IntegerField(
        min_value=1,
        label="Number of place prizes",
        help_text="How many top finishers win a place (cash) prize.",
    )
    gibson_spread = forms.IntegerField(
        min_value=0,
        label="Gibson spread",
        help_text="Per-round spread cushion used to decide a player is "
        "mathematically locked into a placing.",
    )
    hopefulness = forms.FloatField(
        min_value=0.0,
        max_value=1.0,
        label="Hopefulness",
        help_text="A player is a contender for a prize when they reach it in more "
        "than this fraction of simulations (0–1).",
    )
    control_loss_threshold = forms.FloatField(
        min_value=0.0,
        max_value=1.0,
        label="Control-loss threshold",
        help_text="How much control the leader may lose before COP forces a "
        "specific top pairing (0–1).",
    )
    control_loss_activation_round = forms.IntegerField(
        min_value=0,
        required=False,
        label="Control-loss activation round",
        help_text="Completed rounds after which control loss is enforced (0 = "
        "from the start). Leave blank for the last 4 rounds.",
    )
    simulations = forms.IntegerField(
        min_value=1,
        label="Simulations",
        help_text="Initial Monte Carlo runs used to identify contenders. COP then "
        "re-simulates in batches until the contenders are clear, within a fixed "
        "budget, so this mostly sets the minimum.",
    )
    always_wins_simulations = forms.IntegerField(
        min_value=1,
        label="Control-loss simulations",
        help_text="Runs used to decide whether the leader controls their own "
        "destiny. By far the slowest part of COP: raise it with care, since a "
        "large division pairs in the page request.",
    )
    disallow_repeat_byes = forms.BooleanField(
        required=False,
        label="Disallow repeat byes",
    )
    top_down_byes = forms.BooleanField(
        required=False,
        label="Top-down byes",
        help_text="Give the bye to the highest-ranked player who has had the "
        "fewest byes, instead of letting COP choose.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, value in DEFAULT_COP_CONFIG.items():
            self.fields[name].initial = value

    # Field grouping for the settings page: the basic fields show at the top, the
    # rest inside the "Advanced settings" box.
    _BASIC = ["place_prizes", "disallow_repeat_byes", "top_down_byes"]
    _ADVANCED = [
        "gibson_spread",
        "hopefulness",
        "control_loss_threshold",
        "control_loss_activation_round",
        "simulations",
        "always_wins_simulations",
    ]

    def basic_fields(self):
        return [self[name] for name in self._BASIC]

    def advanced_fields(self):
        return [self[name] for name in self._ADVANCED]

    def advanced_has_errors(self):
        """Whether the folded-away half of the form rejected anything.

        The settings page keeps the advanced fields inside a closed
        ``<details>``; a rejected save has to spring it open, or the director
        sees the form come back unchanged with the reason hidden.
        """
        return any(self[name].errors for name in self._ADVANCED)

    def to_config(self) -> dict:
        """The cleaned config dict (the shape stored in cop_config)."""
        return {f: self.cleaned_data[f] for f in self._BASIC + self._ADVANCED}


class RoundCountForm(forms.Form):
    num_rounds = forms.IntegerField(min_value=1, label="Number of rounds")


class RoundPairingForm(forms.Form):
    round = forms.IntegerField(widget=forms.HiddenInput)
    pairing_type = forms.ChoiceField(
        # (value, label): the value is the identifier the engine and the stored
        # schedule use, the label is what the director reads.
        choices=[(s, s.label) for s in STRATEGY_TYPES],
        label="Pairing type",
    )
    start_round = forms.IntegerField(min_value=0, label="Based on round")

    def clean(self):
        cleaned_data = super().clean()
        round_num = cleaned_data.get("round")
        start_round = cleaned_data.get("start_round")
        if round_num is not None and start_round is not None:
            if start_round >= round_num:
                raise forms.ValidationError(
                    f"Based on round must be less than {round_num}."
                )
        return cleaned_data


RoundPairingFormSet = formset_factory(RoundPairingForm, extra=0)


class RegistrationForm(forms.Form):
    """One entrant's registration state: the shared half of every flow on the
    registration page (add an existing player, create a guest, edit an entrant).

    The rating field is left blank to mean "snapshot the cascade". A value
    typed here is a deliberate override and becomes ``manual``, so blank and 0
    are meaningfully different and the field must not coerce one to the other.
    """

    # No entrant number here on purpose. An entrant's number is a *seeding* —
    # their number for this tournament, not a seat or a board — so it is derived
    # from the pinned rating rather than typed (``commands.reseed_entrants``).
    rating = forms.IntegerField(
        required=False,
        min_value=0,
        label="Rating",
        help_text="Leave blank to use the player's own rating.",
    )
    tentative = forms.BooleanField(required=False, label="Tentative")
    playing_up = forms.BooleanField(required=False, label="Playing up")
    payment_note = forms.CharField(
        required=False,
        label="Payment note",
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    # One attendance/payment choice: Tentative means not yet paid. Keep the
    # stored paid flag for exports and exact replay of earlier event logs.
    FLAG_FIELDS = ("tentative", "playing_up")

    def flag_fields(self):
        return [self[name] for name in self.FLAG_FIELDS]

    def clean(self):
        cleaned = super().clean()
        cleaned["paid"] = not cleaned.get("tentative", False)
        return cleaned

    def registration(self) -> dict:
        """The payload fields this form contributes, rating included only when
        the director actually supplied one."""
        data = {
            "tentative": self.cleaned_data["tentative"],
            "paid": self.cleaned_data["paid"],
            "playing_up": self.cleaned_data["playing_up"],
            "payment_note": self.cleaned_data["payment_note"],
        }
        if self.cleaned_data.get("rating") is not None:
            data["rating"] = self.cleaned_data["rating"]
        return data


class GuestForm(forms.Form):
    """Register a guest player by name.

    A guest is a player with no CoCo number, so this mints a ``T-`` number.
    """

    name = forms.CharField(max_length=200, label="Name")
