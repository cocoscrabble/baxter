"""The UI component guard: pages are built from templates/components/.

The components exist so that a layout fix, above all a phone fix, is made
once (plans/PLAN_UI_COMPONENTS.md). That holds only while new markup uses
them, so this reads every template and fails on the hand-built version of a
component. Each test's message says which component to use; the catalogue
is templates/components/README.md.

The allow-lists are the deliberate exceptions, each with its reason. An entry
that no longer matches anything fails too, so the lists cannot go stale.
"""

import re
from pathlib import Path

from django.conf import settings
from django.template import Context, Template
from django.test import SimpleTestCase

from tournaments.templatetags.ui import phone_hidden_columns

TEMPLATE_DIRS = [
    settings.BASE_DIR / "templates",
    settings.BASE_DIR / "tournaments" / "templates",
    settings.BASE_DIR / "users" / "templates",
    settings.BASE_DIR / "editgrid" / "templates",
]

# Markup for other websites, pasted into their pages: it carries its own
# inline styles and cannot depend on Baxter's stylesheet or components.
FOREIGN_MARKUP = {"division_standings_embed.html"}

# The live display runs on venue screens, sized in Python (live_layout.py),
# and is out of the component layer's scope. The 500 page is standalone so
# that it renders when little else does.
OUT_OF_SCOPE = {"live.html", "500.html"}

# A bare <button> is the primary action; these are the shared variants.
BUTTON_VOCABULARY = {
    "btn-primary",
    "btn-secondary",
    "btn-danger",
    "btn-save",  # a real save only: grey means "nothing to save"
    "unimportant",
}

# Button classes outside the vocabulary, and why each exists.
BUTTON_ONE_OFFS = {
    # Neutral outlined button that backs out of an inline edit.
    "btn-cancel": "the Cancel beside an inline form's Save",
    # Compact buttons sized to sit in a table row or round header. Five
    # sizes for one idea; the visual pass may merge them into one modifier.
    "btn-small": "Withdraw/Rejoin in an entrant row",
    "btn-sim": "Simulate in a pairings row",
    "btn-forfeit": "per-player forfeit in a pairings row",
    "btn-publish-round": "Publish in the round header",
    "btn-unpublish-round": "Unpublish in the round header, muted",
    # Red: drafts are out of date and must be published again.
    "btn-publish-needed": "Publish when the drafts changed",
    # No CSS of their own (primary buttons); names for the page's script
    # hooks and for reading the template.
    "btn-redraw-drafts": "Redraw drafts",
    "btn-reset-round": "Reset round",
    # A small x beside each fixed pairing.
    "fixed-pairing-remove": "remove a fixed pairing",
    # Log out is a POST, so a button styled as a nav link.
    "nav-link-btn": "Log out in the nav bar",
}

# Inline styles that are not just custom properties (which are data a
# stylesheet reads, and allowed anywhere): (file, style) pairs.
INLINE_STYLES = {
    # Column widths of the two table variants, in a colgroup; they move into
    # CSS with the table's phone layout.
    ("_published_pairings_table.html", "width: 12%"),
    ("_published_pairings_table.html", "width: 44%"),
    ("_published_pairings_table.html", "width: 10%"),
    ("_published_pairings_table.html", "width: 38%"),
    ("_published_pairings_table.html", "width: 14%"),
    # A games-per-series box in the bracket table.
    ("division_playoff_setup.html", "width: 5em"),
}

# Class names a component replaced. Their CSS is gone, so markup copied from
# old code would silently lose its look.
RETIRED_CLASSES = {
    "error": 'the message component, {% message kind="error" %}',
    "info": 'the message component, {% message kind="info" %}',
    "round-status-badge": "components/badge.html",
    "playoff-tag": "components/badge.html",
    "test-badge": "components/badge.html",
    "split-main-side": "{% split %}",
    "explore-compare": "{% split %}",
    "editgrid-columns": "{% split %}",
    "pairings-body--split": "{% split %}",
}
RETIRED_PREFIXES = {"tag-": "components/badge.html"}

COMMENTS = re.compile(r"\{% comment %\}.*?\{% endcomment %\}|\{#.*?#\}", re.S)
TEMPLATE_TAGS = re.compile(r"\{%.*?%\}", re.S)
TEMPLATE_VARS = re.compile(r"\{\{.*?\}\}", re.S)


def templates():
    """(path, source with template comments removed) for every template."""
    for root in TEMPLATE_DIRS:
        for path in sorted(root.rglob("*.html")):
            yield path, COMMENTS.sub("", path.read_text())


def class_tokens(attr):
    """The literal class names in a class attribute. Text inside {% if %}
    branches counts; a name built from a variable (`round-tab-{{ s }}`)
    cannot be checked and is skipped."""
    attr = TEMPLATE_TAGS.sub(" ", attr)
    return [t for t in TEMPLATE_VARS.sub("\0", attr).split() if "\0" not in t]


def tags(source, name):
    """The attribute text of every <name …> tag."""
    return [m.group(1) for m in re.finditer(rf"<{name}\b([^>]*)>", source, re.S)]


def classes_of(attrs):
    m = re.search(r'\bclass="([^"]*)"', attrs)
    return class_tokens(m.group(1)) if m else []


class ComponentGuardTests(SimpleTestCase):
    def test_every_table_is_inside_the_table_shell(self):
        found = []
        for path, source in templates():
            if path.name in FOREIGN_MARKUP:
                continue
            outside = re.sub(
                r"\{% data_table\b.*?\{% enddata_table %\}", "", source, flags=re.S
            )
            if re.search(r"<table\b", outside):
                found.append(path.name)
        self.assertEqual(
            found,
            [],
            "Wrap each <table> in {% data_table %} (scroll by default; "
            "scroll=False only with a reason), so wide tables behave on a phone.",
        )

    def test_every_heading_is_a_page_head(self):
        found = [
            path.name
            for path, source in templates()
            if path.name not in OUT_OF_SCOPE
            and path.parent.name != "components"
            and re.search(r"<h1\b", source)
        ]
        self.assertEqual(
            found,
            [],
            "Write the page title as {% page_head %}…{% endpage_head %}, "
            "with {% actions %} for buttons beside it.",
        )

    def test_component_includes_say_only(self):
        found = []
        for path, source in templates():
            for m in re.finditer(r'\{% include "components/[^"]+"[^%]*%\}', source):
                if not re.search(r"\bonly\s*%\}$", m.group(0)):
                    found.append(f"{path.name}: {m.group(0)}")
        self.assertEqual(
            found,
            [],
            "Include a component `with … only`: its listed inputs are its "
            "whole interface (templates/components/README.md).",
        )

    def test_button_classes_come_from_the_vocabulary(self):
        allowed = BUTTON_VOCABULARY | set(BUTTON_ONE_OFFS)
        found, used = [], set()
        for path, source in templates():
            if path.name in FOREIGN_MARKUP:
                continue
            for attrs in tags(source, "button"):
                for cls in classes_of(attrs):
                    used.add(cls)
                    if cls not in allowed:
                        found.append(f"{path.name}: <button class={cls}>")
            # Links have navigation classes of their own; only a link drawn
            # as a button must use a button class.
            for attrs in tags(source, "a"):
                for cls in classes_of(attrs):
                    if cls.startswith("btn-"):
                        used.add(cls)
                        if cls not in BUTTON_VOCABULARY:
                            found.append(f"{path.name}: <a class={cls}>")
        self.assertEqual(
            found,
            [],
            "Use btn-primary, btn-secondary, btn-danger, btn-save or "
            "unimportant; a new one-off goes in BUTTON_ONE_OFFS with its reason.",
        )
        self.assertEqual(
            sorted(set(BUTTON_ONE_OFFS) - used), [], "Unused BUTTON_ONE_OFFS entry"
        )

    def test_no_inline_styles(self):
        found, used = [], set()
        for path, source in templates():
            if path.name in FOREIGN_MARKUP:
                continue
            for m in re.finditer(r'\bstyle="([^"]*)"', source):
                style = m.group(1).strip()
                declarations = [d for d in style.split(";") if d.strip()]
                if all(d.strip().startswith("--") for d in declarations):
                    continue  # custom properties: data for the stylesheet
                key = (path.name, style)
                used.add(key)
                if key not in INLINE_STYLES:
                    found.append(f'{path.name}: style="{style}"')
        self.assertEqual(
            found,
            [],
            "Put styling in static/css/style.css (a component's own section, "
            "or the feature's); an exception goes in INLINE_STYLES.",
        )
        self.assertEqual(sorted(INLINE_STYLES - used), [], "Unused INLINE_STYLES")

    def test_no_retired_class_names(self):
        found = []
        for path, source in templates():
            if path.name in FOREIGN_MARKUP:
                continue
            for m in re.finditer(r'\bclass="([^"]*)"', source):
                for cls in class_tokens(m.group(1)):
                    instead = RETIRED_CLASSES.get(cls) or next(
                        (v for p, v in RETIRED_PREFIXES.items() if cls.startswith(p)),
                        None,
                    )
                    if instead:
                        found.append(f"{path.name}: {cls}, use {instead}")
        self.assertEqual(found, [], "A component replaced these classes")

    def test_forms_use_the_form_renderer(self):
        found = [
            path.name
            for path, source in templates()
            if re.search(r"\.as_(p|ul|table|div)\b", source)
        ]
        self.assertEqual(
            found,
            [],
            "Write {{ form }} or {{ form.x.as_field_group }}: the project "
            "form renderer (baxter/form_renderer.py) owns the row layout.",
        )


class GuardSelfTests(SimpleTestCase):
    """The guard's own parsing, on the cases that would fool a naive scan."""

    def test_class_tokens(self):
        self.assertEqual(
            class_tokens("btn-sim{% if x %} btn-forfeit{% endif %} round-tab-{{ s }}"),
            ["btn-sim", "btn-forfeit"],
        )

    def test_template_dirs_exist(self):
        for root in TEMPLATE_DIRS:
            self.assertTrue(Path(root).is_dir(), root)


class PhoneHiddenColumnTests(SimpleTestCase):
    """A column hidden on a phone always comes with the toggle that names it."""

    def render(self, table):
        return Template(
            "{% load ui %}{% data_table %}" + table + "{% enddata_table %}"
        ).render(Context())

    def test_the_toggle_names_the_hidden_columns(self):
        html = self.render(
            '<table><tr><th>Player</th><th class="phone-hide">W-L</th>'
            '<th class="num phone-hide">Spread &amp; <b>more</b></th></tr></table>'
        )
        self.assertIn('class="table-columns-toggle"', html)
        self.assertIn("Show all columns: W-L, Spread &amp; more", html)

    def test_a_table_hiding_nothing_has_no_toggle(self):
        html = self.render("<table><tr><th>Player</th></tr></table>")
        self.assertNotIn("table-columns", html)

    def test_unnamed_columns_are_counted(self):
        self.assertEqual(
            phone_hidden_columns(
                '<th class="phone-hide"></th><th class="phone-hide">x</th>'
            ),
            "2 more",
        )
        self.assertEqual(
            phone_hidden_columns('<th class="phone-hide"> </th>'), "1 more"
        )
        self.assertEqual(phone_hidden_columns('<th class="phone-hider">x</th>'), "")

    def test_a_repeated_heading_is_named_once(self):
        self.assertEqual(
            phone_hidden_columns(
                '<th class="phone-hide">Record</th><th class="phone-hide">Repeats</th>'
                '<th class="phone-hide">Record</th>'
            ),
            "Record, Repeats",
        )
