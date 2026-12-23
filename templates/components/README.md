# Components

The generic pieces every page builds from, so that a fix, above all a phone
fix, is made once. The rules and the reasons are in
`plans/PLAN_UI_COMPONENTS.md`; the short version:

- **Leaf components** are the templates here, used with
  `{% include "components/<name>.html" with … only %}`. Always `only`: the
  inputs listed below are the whole interface.
- **Wrapper components**, which surround markup the caller writes, are block
  tags in `tournaments/templatetags/ui.py` (`{% load ui %}`). Their markup is
  a template here too.
- Each component's CSS is its own section under "Components" at the end of
  `static/css/style.css`, phone rules included.
- Buttons and links are not components. They stay plain HTML and use the
  class vocabulary: a bare `<button>` (primary), `btn-primary` (on an `<a>`),
  `btn-secondary`, `btn-danger`, `btn-save` (only for a real save inside a
  form or an edit grid: grey means "nothing to save"), `unimportant`; and one
  size, `btn-small`, for a button in a table row or round header, combined
  with any of those.
- `.note` is a text style, not a component: a quieter paragraph (a footnote,
  the prose under a heading, a status line). Use the class.
- Feature partials (`tournaments/_standings_table.html` and so on) stay where
  they are; they are built from these.
- `tournaments/tests/test_ui_components.py` guards all of this: a table
  outside the shell, an `<h1>` outside a page head, an include without
  `only`, a button class outside the vocabulary, an inline style, a retired
  class name, `form.as_p`. Its allow-lists hold the exceptions and their
  reasons.

## Catalogue

| Component | Kind | Inputs | Phone behaviour |
|---|---|---|---|
| `badge.html` | leaf | `label`; `kind` (colour: finished, in-progress, pairable, published, future, error, ok, bye, forfeit, dropped, test); `shape` (`status`, `series`, `tag`); `title`, `extra_class` | none needed; inline, so the template emits no whitespace |
| `data_table.html`, `{% data_table %}` | wrapper | `scroll` (default on), `narrow`; a feature table partial passes its includer's `table_scroll` / `table_narrow` | with `scroll`, a table wider than the page scrolls sideways in its box; `scroll=False` tables have no box, and scroll sideways only below the tablet breakpoint. A column marked `phone-hide` (on its `th` and each `td`) is hidden on a phone, and the shell adds a "Show all columns: …" toggle naming it. `pin-end` on the last column keeps a row's actions at the box's right edge on a phone |
| `empty_state.html` | leaf | `message` | none needed |
| `form.html`, `form_field.html` | the form renderer (`baxter/form_renderer.py`) | `{{ form }}` for a whole form; `{{ form.x.as_field_group }}` for one row; a form class with `small_help = True` sets its help text in `<small>` | stacked already: label, control, help, then errors |
| `message.html`, `{% message %}` | wrapper | `kind` (`error`, `info`), `element` (default `p`) | wraps like text |
| `messages.html` | leaf | `messages` (Django's), or `text` and `kind` for one message a template writes | wraps like text |
| `page_head.html`, `{% page_head %}…{% actions %}…{% endpage_head %}` | wrapper | the title (content); actions after `{% actions %}`; `plain=True` for a bare `<h1>` | actions wrap under the title |
| `split.html`, `{% split %}` | wrapper | `layout` (`main-side`, `main-fit`, `main-panel`, `halves`, `halves-shrink`), `collapse` (`"tablet"`; or `"wide"`, below 1200px, for two columns that each need about 600px), `on`, `id`, `hidden` | one column at the collapse width; `main-panel`'s panel, written first, stacks on top |
| `settings_field.html` | leaf | `field` (a bound form field) | one column on a phone: label, control, help |

Every `<table>` sits inside `{% data_table %}`, except the standings embed's
`coco-results` table (`division_standings_embed.html`), which is markup for
other websites and carries its own styles.

Every `<h1>` is a `{% page_head %}` except the live display's (out of scope)
and the 500 page's, which is standalone so that it renders when little else
does. Four empty states hold links, script hooks or several sentences and use
the `empty-state` class directly (Round Pairings, Settings).

A Django form's stacked rows go through the form renderer: write
`{{ form }}`, or `{{ form.x.as_field_group }}` per field where the template
puts something between the rows, rather than `label_tag`/widget/errors by hand.
The rows that are a layout of their own keep their markup: the settings rows
(`settings_field.html`), Registration's inline rows, the result slip (its
selects are filtered by Datastar, so they are not the form's widgets), the
pairing-diagram toolbar and Playoff setup (not a Django form).
