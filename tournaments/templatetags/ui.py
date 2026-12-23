"""Wrapper components: the template tags that wrap a block of markup.

The component layer (plans/PLAN_UI_COMPONENTS.md) has two kinds of component:

- **Leaf components** render from their inputs alone: a badge, an empty state,
  a settings field. They are templates in ``templates/components/``, used with
  ``{% include "components/<name>.html" with … only %}``. The ``only`` is not
  optional: it makes the inputs the whole interface, so a component renders
  the same wherever it is included.
- **Wrapper components** surround markup the caller writes: the table shell,
  the two-column layout, a page section. ``{% include %}`` cannot wrap a block,
  so these are block tags, defined here with ``simple_block_tag`` and loaded
  with ``{% load ui %}``. Each renders a template in ``templates/components/``
  with the wrapped content passed in as ``content``, so its markup is in a
  template beside the leaf components rather than in Python strings.

A component's CSS lives in its own labelled section of ``static/css/style.css``,
phone rules included, so a fix to it is made in one place.

Buttons and links are deliberately not components: their Datastar attributes
(``data-on:click="@post(...)"``) cannot be tag arguments, and they are the most
page-specific line in a template. They stay plain HTML with a fixed class
vocabulary.

``templates/components/README.md`` lists every component and its inputs.
"""

import html
import re

from django import template
from django.template.base import token_kwargs
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe

register = template.Library()


@register.simple_block_tag
def data_table(content, scroll=True, narrow=False):
    """The table shell: every ``<table>`` in a template sits inside one.

    ``{% data_table %}<table>…</table>{% enddata_table %}``

    - ``scroll``: wrap the table so that, wider than the page, it scrolls
      sideways inside its box instead of widening the page. ``scroll=False``
      renders the table as it is, unwrapped: the tables that did not scroll
      before the component existed, each to be decided in the phone fixes
      (plans/PLAN_UI_COMPONENTS.md, sweep finding 1).
    - ``narrow``: size the box to the table rather than the page width, for a
      table of a few short columns.

    A feature partial whose wrapping depends on the page including it (the
    standings table is scrolled on the standings page and bare on a live
    screen) passes its includer's ``table_scroll`` and ``table_narrow``, which
    are unset, and so off, unless the includer gives them.

    **Columns a phone can do without** carry ``class="phone-hide"`` on their
    ``<th>`` and every ``<td>``. On a phone they are hidden, and the shell,
    finding them in its content, puts a "Show all columns" toggle above the
    table naming them; ticked, they come back and the table scrolls sideways.
    So a column is never hidden without a way to see it.
    """
    return render_to_string(
        "components/data_table.html",
        {
            "content": content,
            "scroll": scroll,
            "narrow": narrow,
            "hidden_columns": phone_hidden_columns(content),
        },
    )


PHONE_HIDE_TH = re.compile(
    r'<th\b[^>]*\bclass="[^"]*\bphone-hide\b[^"]*"[^>]*>(.*?)</th>', re.S
)


def phone_hidden_columns(content):
    """The toggle's label for a table's phone-hidden columns: their headings,
    each once (two "Record" columns read as one), or a count when one has
    none (an actions column). Empty for none."""
    names = [
        " ".join(html.unescape(strip_tags(m)).split())
        for m in PHONE_HIDE_TH.findall(content)
    ]
    if not names:
        return ""
    if all(names):
        return ", ".join(dict.fromkeys(names))
    return f"{len(names)} more" if len(names) > 1 else "1 more"


SPLIT_LAYOUTS = ("main-side", "main-fit", "main-panel", "halves", "halves-shrink")
SPLIT_COLLAPSE = ("tablet", "wide")


@register.simple_block_tag
def split(content, layout, collapse="tablet", on=True, id="", hidden=False):
    """The two-column layout: two children side by side, one column when narrow.

    ``{% split layout="main-side" %}<main…><aside…>{% endsplit %}``

    - ``layout``, the column shapes, by name:
      - ``main-side``: the main content, and a side column up to 340px.
      - ``main-fit``: the main content, and a side column as wide as its
        content (a figure).
      - ``main-panel``: the main content up to 860px, and a 300px panel. The
        panel is written *first* and shown on the right, so on a narrow
        screen it stacks above the main content.
      - ``halves``: two equal columns.
      - ``halves-shrink``: two equal columns whose content may shrink below
        its natural width (for edit grids, which scroll inside themselves).
    - ``collapse``: where it becomes one column: ``"tablet"`` (900px and
      below), or ``"wide"`` (below 1200px, for two columns that each need
      about 600px).
    - ``on``: when false, a plain ``<div>`` with no columns, for a page that
      shows the second column only sometimes.
    - ``id``, ``hidden``: passed to the container.
    """
    if layout not in SPLIT_LAYOUTS:
        raise template.TemplateSyntaxError(f"split: unknown layout {layout!r}")
    if collapse not in SPLIT_COLLAPSE:
        raise template.TemplateSyntaxError(f"split: unknown collapse {collapse!r}")
    return render_to_string(
        "components/split.html",
        {
            "content": content,
            "layout": layout,
            "collapse": collapse,
            "on": on,
            "id": id,
            "hidden": hidden,
        },
    )


@register.tag
def page_head(parser, token):
    """The page head: the page's ``<h1>``, and its actions beside it.

    ``{% page_head %}Entrants: {{ division.name }}{% actions %}<a …>Edit</a>{% endpage_head %}``

    The title is the content, so it may hold template logic; ``{% actions %}``
    starts the optional actions, which sit on the right and wrap under the
    title when there is no room. Actions that render to nothing (all behind a
    false ``{% if %}``) leave no empty box.

    ``plain=True`` renders the bare ``<h1>`` the page had before the component:
    most pages, which had no head row. The visual pass decides whether they
    join the row; ``git grep "page_head plain"`` lists them.
    """
    bits = token.split_contents()[1:]
    kwargs = token_kwargs(bits, parser)
    if bits:
        raise template.TemplateSyntaxError(f"page_head: unexpected {bits!r}")
    title = parser.parse(("actions", "endpage_head"))
    actions = None
    if parser.next_token().contents == "actions":
        actions = parser.parse(("endpage_head",))
        parser.delete_first_token()
    return PageHeadNode(title, actions, kwargs)


class PageHeadNode(template.Node):
    def __init__(self, title, actions, kwargs):
        self.title, self.actions, self.kwargs = title, actions, kwargs

    def render(self, context):
        plain = (
            self.kwargs["plain"].resolve(context) if "plain" in self.kwargs else False
        )
        actions = self.actions.render(context).strip() if self.actions else ""
        if plain and actions:
            raise template.TemplateSyntaxError("page_head: a plain head has no actions")
        return render_to_string(
            "components/page_head.html",
            {
                "title": mark_safe(self.title.render(context).strip()),
                "actions": mark_safe(actions),
                "plain": plain,
            },
        )


MESSAGE_KINDS = ("error", "info")


@register.simple_block_tag
def message(content, kind, element="p"):
    """A message box in the page: what went wrong (``error``) or what happened
    (``info``, neutral: not an error, not a success to celebrate).

    ``{% message kind="error" %}Nothing was saved: …{% endmessage %}``

    ``element`` is ``p`` unless the content needs another (a list of problems
    is a ``ul``; a message inside a table cell, a ``div``). Flash messages,
    which Django queues across a redirect, are components/messages.html.
    """
    if kind not in MESSAGE_KINDS:
        raise template.TemplateSyntaxError(f"message: unknown kind {kind!r}")
    return render_to_string(
        "components/message.html",
        {"content": content, "kind": kind, "element": element},
    )
