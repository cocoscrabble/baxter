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

The wrapper tags arrive with their phases (the table shell in phase 2, the
two-column layout in phase 3); ``templates/components/README.md`` lists every
component and its inputs.
"""

from django import template
from django.template.loader import render_to_string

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
    """
    return render_to_string(
        "components/data_table.html",
        {"content": content, "scroll": scroll, "narrow": narrow},
    )
