# Surface: email templates & automation messages

Two distinct resources, easy to confuse:

| resource | path | what it is |
|---|---|---|
| **Email template** | `/api/messages/templates` | the reusable library template you author in the email builder |
| **Automation message** | `/api/messages/automations/...` | one automation step's own message instance, usually cloned *from* a template |

`kizen messages templates list` reads the library. `kizen messages create <automation>
--template <name|uuid>` creates the automation message a `notify_member_via_email`
step points at.

## Building a template from a spec file — `messages templates create`/`update --spec-file`

`craft_json` (the editable tree) and `content` (the compiled, Outlook-safe
HTML that is actually sent) are independent stored fields, and the server
compiles neither from the other on `POST` or `PATCH` — see "Two content
fields that must be kept in sync" below. So a spec never names either field
directly; both are built together, from one pass over one node tree, by
`kizen messages templates create --spec-file <f>` (and `update <tmpl>
--spec-file <f>`, an alternative to that command's raw
`--craft-json-file`/`--content-file` PATCH path). Preview what a spec would
produce, offline, with `messages templates craft-config --spec-file <f>
[--out-html <file>]` — no args lists the available block kinds and layouts.

### Spec shape

```json
{
  "name": "Newsletter",
  "subject": "This month's update",
  "sections": [
    {
      "background_color": "#FFFFFF",
      "max_width": "600",
      "container_width": "900",
      "padding": {"top": "10", "right": "10", "bottom": "10", "left": "10"},
      "rows": [
        {
          "layout": "2 Columns",
          "width": "100",
          "container_width": "580",
          "padding": {"top": "10", "right": "10", "bottom": "10", "left": "10"},
          "cells": [
            {"blocks": [{"kind": "text", "paragraphs": [
              {"text": "Left column, hi {{ business.city }}", "bold": true, "size": 16}
            ]}]},
            {"blocks": [{"kind": "image", "file": "/path/to/logo.png", "alt": "Logo"}]}
          ]
        }
      ]
    }
  ]
}
```

- `subject` is optional. Omitted, it is not sent: a create stores Kizen's
  blank default, and `update --spec-file` leaves the live subject as it is
  (`"subject": ""` clears it).
- `sections[].rows[].layout` is one of **4 v1 presets**, a closed enum — a
  typo'd name is a spec-validation error, not a bad fractions array to catch
  later. `cells` must have exactly the count the preset needs.

  | preset | `columns` | `Cell.__width` |
  |---|---|---|
  | `1 Column` | `[1]` | `1` |
  | `2 Columns` | `[0.5, 0.5]` | `0.5`, `0.5` |
  | `2 Columns (1/3 and 2/3)` | `[0.3333333333333333, 0.6666666666666666]` | same |
  | `2 Columns (2/3 and 1/3)` | `[0.6666666666666666, 0.3333333333333333]` | same |

  Confirmed live 2026-08-25, byte-exact — not rounded, not recomputed as
  `1/3`. Five more presets (`3`/`4`/`5`/`6 Columns`, `3 Columns (gutters)`)
  are confirmed live but out of scope for this spec format; naming one is a
  clear error, not a silent reshape.
- `cells[].blocks[].kind` is one of `text`, `image`, `button`, `divider` — a
  closed set, same reasoning. There is no `attachments` kind and no raw-HTML
  escape hatch (no `HTMLBlock` on this surface at all, confirmed live).
  - `text`: `{"kind": "text", "paragraphs": [{"text": "...", "size": null,
    "bold": false, "color": null, "link": null, "align": null}]}` — at least
    one paragraph is required (an empty `paragraphs` list fails validation;
    a paragraph with `text: ""` is the way to author a spacer). Each
    paragraph is rendered into the canonical markup Kizen's own rich-text
    editor normalises **to** on save for the single-run, single-style,
    single-link case (`<p data-line-height="default" style="line-height:
    1.25;">` + a `<span style="font-size: Npx; color: ...;">` when `size`
    or `color` is set + `<strong>` + `<a rel="noopener noreferrer
    nofollow">`), not raw HTML — there is no
    raw-HTML escape hatch on this surface (`TextBlockDef.html` was removed;
    a lingering `html` key fails validation loudly, naming `paragraphs` as
    the expected field). `size` omitted writes no font size, as the editor
    does until a size is picked, so the text takes the template's 14px.
    `text` may contain `{{ namespace.field }}`
    merge-field tokens, rendered inline — see
    "Merge fields in message content" below. `automation_variable.*` tokens
    are rejected at spec-validation time: library templates aren't scoped
    to one automation.

    This is a closed vocabulary, and it does not cover every paragraph
    shape the live editor produces: the same reference template used to
    derive this format also contains spans with a `<strong>`-wrapped run
    alongside plain text in the same span (bold on part of a run, not the
    whole paragraph). That is not representable via `paragraphs`, and —
    because `html` is gone — cannot be authored from this CLI at all. Not
    supported. (Its bare-`<a>` paragraphs are: a `link` with no `size` or
    `color`.)
  - `image`: `{"kind": "image", "file": "<local path>", "alt": "", "link": "", "width": 150,
    "container_width": null, "max_width": null, "max_height": null}`.
    `file` is a **local path**, not a `file_id` — there is no CLI surface to
    look one up afterward (`GET /api/files` is broken; see below), so the
    spec captures the upload at the point it happens. **PNG and JPEG only**
    (pixel dimensions are read from the file's own header bytes, no
    dependency); GIF/WebP/SVG are rejected outright. Uploaded with
    `is_public=true` (confirmed live 2026-08-25 via `GET /api/docs/schema`
    on `POST /api/s3/success`) so the emitted `src` is reachable by a real
    recipient, not just an authenticated session. Uploading happens for real
    when a `create`/`update --spec-file` is actually applied; under
    `--dry-run` the CLI resolves images offline instead (a placeholder
    `fileId`/`src`, real dimensions still read from the file's own header
    bytes) so a dry run never writes. `container_width`/`max_width`/
    `max_height` default to `null`, meaning the corresponding `Image.props`
    key is not sent.
  - `button`: `{"kind": "button", "label": "...", "url": "...", "color": null,
    "border_radius": null, "padding_left": null, "padding_right": null,
    "alignment": null}`. `alignment` is a closed enum
    (`left`/`center`/`right`).
  - `divider`: `{"kind": "divider", "color": null, "size": null}` — `size` is
    the rule's thickness in px.
  - Every styling key left `null` (or out) keeps the email builder's own
    default; see "Styling defaults" below.
- `sections[].max_width`/`container_width`/`padding` and
  `sections[].rows[].width`/`container_width`/`padding` set `Section`/`Row`
  width and padding directly. `padding` is `{"top", "right", "bottom",
  "left"}`, four independent strings — not a CSS-style shorthand, since the
  wire format itself has four independent `containerPadding{Top,Right,
  Bottom,Left}` keys (a shorthand would be a lossy abstraction over that).
  **Confirmed live 2026-08-26 against the reference template
  (`0bc71ca1-72c7-4f8d-934e-322d9fd40975`): `Row` layout props are not
  uniform.** Most rows in that template share `containerWidth: '580'` and
  uniform `10` padding, but the same template also has rows with
  `containerWidth: '600'`, one with asymmetric padding
  (`containerPaddingLeft/Right: '40'`, top/bottom still `10`), one with all
  four paddings at `0`, and one with `Row.width: '75'` (not the usual
  `100`) — `Row.containerWidth` does **not** cleanly derive from
  `Section.max_width - 2*padding` across these observations. So
  `width`/`container_width`/`padding` are independent, spec-settable fields
  on both `SectionDef` and `RowDef`, never computed from one another — the
  same "redundant-but-must-agree" trust model this surface already uses for
  `Row.props.columns` vs. every `Cell.props.__width`.

  Left out, each keeps the email builder's own value (`maxWidth: "900"`,
  `width: "100"`, padding `"10"` on each side; a `padding` object that
  names only some sides changes only those). There is no `containerWidth`
  key unless the spec sets one. The reference template's own common values
  (`Section.max_width: "600"`, `Row.containerWidth: "580"`) are set
  explicitly by a spec targeting that layout.

  **These values also drive the compiled `content`'s row width — not just
  `craft_json`.** Each row's mso table width and its `.section-<rowId> {
  max-width:...px; }` rule use an explicit `Row.container_width` directly
  when the spec set one; otherwise they derive it as `Section.max_width -
  (containerPaddingLeft + containerPaddingRight)` from the row's parent
  `Section`. That result is then scaled by `Row.width` (percent, default
  `"100"`) — confirmed live against the reference template, where a
  `width: '75'` row on a `containerWidth: '580'` row compiles to `435px`
  (`580 * 0.75`), not `580px`. With every field at its default this
  reduces to `900 - 10 - 10 = 880`. A spec that sets `Section.max_width` (or a row's own `container_width`/
  `width`) without this derivation would otherwise produce a `craft_json`
  that renders at the new width in Kizen's builder while `content` — the
  HTML actually sent — stayed at the old width: `craft_summary()`'s
  `structure_coupled`/`text_in_sync` checks cannot see this class of
  divergence, since node ids and text both still match.

  **Padding follows the same rule.** Each `Section`/`Row`'s own
  `containerPadding{Top,Right,Bottom,Left}` — the builder's `"10"` or an
  explicit `padding` override — is rendered as an inline
  `padding:Tpx Rpx Bpx Lpx;` (top/right/bottom/left, the same order as
  this emitter's `Button` padding) on that node's own wrapper
  `<div class="section-<nodeId>">` in `content`. This applies to every
  section and row, not only ones that explicitly set `padding`.

  **`Section.container_width` reaches `content`, via an outer
  mso-conditional background-table wrapper.** An explicit `container_width`
  wraps the section's own div in `<!--[if mso |
  IE]><table ... width="<containerWidth>" style="width:<containerWidth>px;">
  ...<![endif]-->`, plus a `.section-<sectionId> { max-width:...px; }` rule
  — a *simplified* version of Kizen's own wrapper: this emitter has no
  background-image concept at all (only `background_color`), so it skips the
  VML `<v:rect>`/`<v:fill>` fallback Kizen's compiler always emits alongside
  it, even for a solid colour. Section's own `background_color`, when the
  spec sets one, is applied via a CSS class rule; with none, the section
  has no background of its own. When `container_width` is unset, there is
  no wrapper.
- `sender_type` and `from_name_type` are not spec keys. They are hard-coded
  to `"business"`/`"default"`, the only values ever observed live — see
  "Other top-level fields" below. There is no `--sender-type` flag.
  **`from_name_type` is required on `POST`**, confirmed live 2026-08-25: a
  create without it 400s (`{"from_name_type": ["This field is required."]}`)
  — the earlier PATCH-only probing hadn't surfaced this since PATCH only
  needs the fields actually being changed.

No flag and no spec key on `create` accepts a raw `craft_json` or `content`
value, on purpose — that's the exact "hand-author both fields and hope they
agree" foot-gun this whole surface exists to close.

### Styling defaults

Each node gets the props the Kizen email builder writes when a user adds it
from the tray: the same keys, values and types, and nothing else. A template
with no styling in the spec matches one built in the email builder without
touching a style control. Read from the Kizen web app source, 2026-11-11; the
cited source lines sit next to `EMAIL_DEFAULTS` in `tools/form_ui.py`.

| node | default |
|---|---|
| template (`Root`) | background `#F8FAFF`, content width 900, Arial 14 `rgba(74,86,96,1)`, links `rgba(82,142,249,1)`, mobile break 414, as a new template in the library |
| `Section`, `Row` | no background of its own (`inherit`), padding 10, `maxWidth` "900", `width` "100", `alignment` "center" |
| `Text` | padding 10 |
| `Button` | fill `#4BC7B4`, white (`#FFFFFF`) 12px Arial text, radius 8, padding 10/20, border `#2E373E` width 0, centred; block padding 10 above and below |
| `Divider` | `#A8B3BC`, 1px, solid, full width, padding 10 |
| `Image` | `size: "auto"`, `width: null` (the image's own size), no padding |
| every block | background `inherit`, background position `center top`, square corners (radii `"0"`), border `#4A5660` width 0 |

The settings panel writes a Section's or Row's `width`/`maxWidth`/`alignment`;
the builder opens it on the node a user has just added. Not sent:
`containerWidth` on sections, rows and images, which the builder measures and
writes when the template is next opened, and `openLinkInNewTab`, which an
email button never gets on creation.

A spec value replaces the default, an empty string or `"0"` included. A
`text` paragraph with no `size` or `color` gets no `<span>`.

**Compiled `content`.** The email builder compiles `content` by turning the
tree into MJML (`packages/mjml` in the web app) and rendering it with `mrml`.
Run on this emitter's tree for an unstyled spec, 2026-11-11, it gives the
same button `<a>` style, the same divider colour and size, image padding 0,
and no background on sections or images. This emitter's markup around those
values is simpler than Kizen's, as listed per block under "`craft_json` node
shape" below.

## Automation messages: create them *from a template*

A `notify_member_via_email` step's config has no subject/body — it is a bare
`id` pointing at an automation message. Kizen's builder UI "select email"
picker only recognizes a message as selected when it was created **from a real
template** (`base_message_id` set). A message created from raw content alone is
accepted by the API and is technically wired into the step, but shows as
*unselected* in the UI (confirmed live).

So: `kizen messages create <automation> --template <name|uuid>`, then reference
the new message's id as the step's `email_template_id`. With `--json` that id
is `.results[0].server_uuid`, and the template's is
`.results[0].raw.base_message_id`:

```bash
kizen messages create <automation> --template <name> --yes --json | jq -r '.results[0].server_uuid'
```

A message belongs to its automation and can't be deleted (`DELETE` answers
405). Deleting the automation leaves the message bound to the deleted id, so a
recreated automation needs new messages (confirmed live 2026-10-30). The full
order (template, automation, message, step) is on `kizen automations
step-types show notify_member_via_email`.

The template must have compiled `content`. The endpoint copies it into the
message and rejects a blank one (`400 content: This field may not be blank.`,
confirmed live 2026-09-29), and a template made in the UI can carry a
`craft_json` with an empty `content`. `create` refuses such a template at plan
time. Fix it by re-saving it in the Kizen email builder, or by rebuilding both
fields with `kizen messages templates update <template> --spec-file <file>`.

## Merge fields in message content

A merge field is **not** a bare `{{ <namespace>.<field_api_name> }}` token —
that renders as inert literal braces in a recipient's inbox. Kizen's builder
UI always wraps the token in a `<span class="kzn-merge-field">` marker
(confirmed live 2026-08-26), and that wrapper is the real authoring/wire
format everywhere merge fields appear — automation notify steps, `call_llm`/
`file_content_extraction` prompts, dashboard static-content text blocks, and
email template `Text` blocks alike:

```html
<span class="kzn-merge-field"
      data-merge-field-fallback-label="Stage"
      data-merge-field-relationship="object_with_workflow.stage"
      data-merge-field-objectname="object with workflow">{{ object_with_workflow.stage }}</span>
```

`data-merge-field-objectname` (the object's *display* name) is present only
when the namespace is a real custom object's api_name; reserved namespaces —
`entity_record` (the triggering record, including pseudo-fields that aren't
real object fields: `link_url`, `created`, `estimated_close_date`),
`team_member` (the notified team member's own fields), `business` (tenant
settings), `contact`, `contacts` (on a Contacts automation only; elsewhere a
custom object of that name carries it), `automation_variable`,
`automation_history`, and `custom_objects` — never carry it. No API-queryable
catalog of namespaces exists; any custom object's api_name can be one. Which
one names an automation's own record depends on the step, and on whether the
automation is on Contacts: `kizen automations step-types concepts`,
merge-fields, has the table.

An automation's notify email names the record's fields by the object's
api_name, `{{ <object api_name>.<field> }}`, with `objectname` set (confirmed
live 2026-11-25). Contacts is the exception; its form is in the same table.

**A `paragraphs`-based `Text` block is one of the places this format is
authored**: a `{{ ns.field }}` token inline in a `ParagraphDef.text` string is
rendered into the span above, with the same rules as an automation step's
merge fields. A token already wrapped in the span, with only its
`data-merge-field-*` attributes, is kept as written, here and in automation
prompts and webhook headers; the text around it is still escaped. `automation_variable.*` is rejected at
spec-validation time for a `Text` block's paragraphs — that namespace only
exists in an automation-scoped message, not a portable library template.

**`messages templates craft-config`/`--dry-run` never make a live call**, so
they cannot resolve a custom object's api_name to its display name:
`data-merge-field-objectname` is **omitted for every namespace** in that
offline preview, including a real custom-object one that `create`/`update`
would resolve for real — the same class of divergence `craft-config` already
documents for Image blocks (placeholder `fileId`/`src` rather than real
ones). `data-merge-field-fallback-label` is still populated in both paths —
`merge_fields.render()`'s own built-in fallback tables answer every
namespace with no resolver at all.

## Email template wire format

Confirmed live 2026-07-21 from a real save captured out of the Kizen email
template builder — `PATCH /api/messages/templates/{id}`. Read, clone,
create, update and delete are all CLI-wired (`kizen messages templates`) —
see "Building a template from a spec file" above for `create`/`update
--spec-file`/`craft-config`.

### Two content fields that must be kept in sync

- **`craft_json`** — the editable craft.js node tree (same camelCase
  vocabulary as form pages and layout `custom_content` blocks).
- **`content`** — the **actual send-time HTML body**: a fully-compiled,
  Outlook-safe MJML 4.x render (`<!--[if mso]-->` conditional comments, VML
  fallbacks, `mj-column-per-N` responsive classes, `.mj-outlook-group-fix`,
  `.moz-text-html` rules, inlined presentational styles, per-section `<style>`
  blocks keyed by a `section-<nodeId>` class).

**The server stores both verbatim and compiles neither from the other.**
Confirmed live 2026-08-25, both directions:

| PATCH | result |
|---|---|
| modified `craft_json` alone | stored; `content` came back **byte-identical**, still carrying the old copy |
| modified `content` alone | stored; `craft_json` unchanged |
| `content: null` | `HTTP 400 — content: This field may not be null.` |
| `craft_json: null` | `HTTP 400 — craft_json: This field may not be null.` |

So there is no server-side render to lean on, and no way to clear a field and
let it regenerate. A `craft_json`-only update leaves the email that actually
gets sent out of sync with what the builder shows — silently, since the
builder only ever reads `craft_json`.

**This emitter's own `content` fidelity against Kizen's own compiler.** All
confirmed against the reference template's real compiled
`content`, not inferred from `craft_json`: `font-family` (see "Text" below),
`.moz-text-html .mj-column-per-N { ... }` rules (one per distinct column
class, scoped to `@media (min-width:<mobileBreak>px)`, matching Kizen's own
wrapping — Gecko clients key column-stacking behaviour off this selector),
the static MJML reset block (`#outlook a`/`body{margin:0}`/
`table,td{border-collapse}`/`img{...}`/`p{display:block;margin:13px 0}`),
`@media (max-width:<mobileBreak>px)`'s breakpoint reading
`Root.props.mobileBreak` instead of a hardcoded `480`, `<body>`'s
`background-color` (from `Root.props.backgroundColor`) plus a matching
outer wrapping `<div>`, and no float-formatted lengths (`880px`, never
`880.0px`) anywhere in a row's compiled width output, including its
per-column mso `<td>` widths. **Not** replicated: Kizen's
own 6-`<style>`-block structure (this emitter stays at a handful of
`<style>` tags — the block *count* is organizational, not a correctness
gap) or its full VML/background-image fallback markup on the Section
wrapper (see `Section.container_width` below — this emitter has no
background-image concept at all).

### The two fields are coupled by node id

Not merely parallel: the compiled HTML carries a `section-<nodeId>` class for
every `Section` **and** every `Row` node. Verified against two independent
captures — in both, the `section-` class set and the Section/Row id set match
exactly, with no orphans on either side (`Section`×4 + `Row`×5 = 9 classes).
`Cell`/`Text`/`Image` nodes get no class.

**A generator must therefore emit both fields from one pass over one tree with
one set of ids.** Building the tree and then compiling HTML in a second step
that mints its own ids produces a broken template.

`kizen messages templates get` reports both halves of this: `structure
coupled` (id agreement) and `text in sync` (every `Text` node's copy actually
appears in the HTML). The second check exists because text-only drift — the
exact thing a `craft_json`-only PATCH produces — leaves the structure intact
and passes the id check.

Other top-level fields: `name`, `type` (`"email"`), `base_message_id` (set when
cloned from another template), `subject`, `sender_type` (`"business"` seen
live), `sender_role_id` / `sender_field_id` / `sender_team_member_id`,
`external_account` / `external_account_id`, `from_name_type` (`"default"`),
`custom_from_name`.

### `craft_json` node shape

Same topology as a form page: `Root` → `Section` → `Row` → `Cell` → leaf
block. `Row.nodes` stays `[]` and its children hang off
`linkedNodes` as `{"column-N": <cellId>}`. Leaf blocks confirmed live
2026-08-25: `Text`, `Image`, `Button`, `Divider`, `Attachments`. There is
**no `HTMLBlock`** — confirmed directly against the real builder, so there is
no raw-HTML escape hatch on this surface.

Confirmed differences from a form page:

- **`Root.props` is a form page's key set minus `tabletBreak`** — still has
  `backgroundColor`/`color`/`fontFamily`/`fontSize`/`linkColor`/`lineHeight`/
  `width`/`maxWidth`/`alignment`/`mobileBreak` plus the full `container*` set.
  The omission is confirmed present in two independent captures, and matches
  the web app's email Root defaults (2026-11-11).
- **`Cell.props` is `{"__width": <fraction>}`** (e.g. `0.5` in a two-column
  row), not the empty `{}` that forms and layouts use — a literal
  double-underscore-prefixed key, redundant with the parent `Row`'s `columns`
  array. Kizen's email compile writes it onto the tree it saves (web app
  source, 2026-11-11). Both must be set and must agree.
- **`displayName` is cosmetic.** Most nodes carry their own type name, but
  blocks inserted by the current builder get short random labels (`M1e`,
  `N1e`, `jBi`, `_F`). Nothing appears to read it.

Block props confirmed live 2026-08-25:

- **`Text`** — copy lives in `custom.text` as an HTML string, not in props.
  `content` embeds that markup **verbatim**, so comparing the two means
  tag-stripping both sides. The wrapper *around* that markup carries a
  `kizen-text-styles` class and inline typography sourced from
  `Root.props` (`fontFamily`, `fontSize`, `color` — rgba->hex converted;
  `line-height:1`/`text-align:left` are fixed literals with no controlling
  Root prop in the reference), confirmed against the reference template's
  compiled `content`. The `.kizen-text-styles` `<style>` rules themselves
  (link/paragraph/list/code styling) are static except for `linkColor`.
  Inside `custom.text` itself, the builder's own canonical per-paragraph
  markup **does** carry inline `color` at the `<span>` level — confirmed
  live 2026-08-26. A per-paragraph `font-family` at the same `<span>` level
  is also real but rarer in the reference template (a likely one-off
  override, not a general pattern) and is not spec-settable in v1 — see
  `ParagraphDef` above.
  `ParagraphDef`'s vocabulary is closed and not exhaustive of what the
  editor itself produces: re-measured 2026-08-26 against all 9 `Text` nodes
  in the reference template, 4 of 31 `<p>` blocks contain a bare `<a>` with
  no `<span>` at all (a `link` with no `size` or `color` writes this), and 2
  spans carry a `<strong>`-wrapped run alongside plain text in the same span
  (partial-run bold). `paragraphs` cannot express partial-run bold, and
  since `TextBlockDef.html` is gone, there is no fallback for authoring it
  from this CLI — not supported.
- **`Image`** — `src` is host-absolute. Two URL schemes are both
  confirmed live on a plain `Image` node, not just on `Attachments`:
  `https://<host>/api/files/{fileId}/download` (used by the "All Rows"
  capture and most templates) and
  `https://<host>/api/public/s3/{fileId}/download` (seen on one image in
  another template) — either is accepted; `messages templates create`/
  `craft-config` always emit the `/api/files/` form. `naturalWidth`/
  `naturalHeight` are the uploaded file's real pixel dimensions and are not
  derivable from a spec — they have to be read off the image (this surface's
  spec-file emitter parses them from the file's own PNG/JPEG header bytes).
  **The uploaded file must be `is_public: true`** or `src` 404s for anyone
  without an authenticated Kizen session — confirmed live 2026-08-25 (`POST
  /api/s3/success`'s own `is_public` field, `GET /api/docs/schema`; both URL
  schemes 200 unauthenticated once set, 404 on both when not). The
  spec-file emitter's upload path sets it; other uploads in this CLI don't
  unless asked.
  `position: "center"` (the only value ever hardcoded — not spec-settable,
  no observed alternative) compiles to `align="center"` on the block-level
  `<td>` wrapping the image (see below) — confirmed against the reference
  template; the `<img>` itself carries no centering style of its own.

  **Two sizing modes, confirmed against the reference template's
  compiled `content`**, chosen by whether `ImageBlockDef.width` is set:

  | `width` | compiled `<img>` `width` attr | `.image-<nodeId>-auto` rule |
  |---|---|---|
  | set (fixed mode) | that value | not emitted |
  | omitted (auto mode) | parent Section's `containerWidth`, falling back to `Root.maxWidth` if unset | emitted: `.image-<nodeId>-auto > table td { width:100% !important; max-width:<naturalWidth>px; }` |

  The `Root.maxWidth` fallback differs from Kizen's compile: run on an
  unstyled 1-column template (2026-11-11), it writes the column's width less
  the image's padding (`880`), where this emitter writes `900`. It also
  leaves `alt` out when empty; this emitter writes `alt=""`.

  Both modes compile the `<img>` to the same attribute/style set
  (`height="auto"`, `width:100%` in the inline style alongside the explicit
  pixel `width` attribute, `outline:none`, `text-decoration:none`,
  `font-size:13px`) and wrap it in the same two-level table Kizen's own
  compiler uses — an outer `<td align="center" class="...">` carrying the
  image block's own `container*` padding, then a nested
  `<table><td style="width:...px;">` around the `<img>`. `content`'s
  previous `data-natural-width`/`data-natural-height` attributes are gone —
  grepped as unused anywhere in this repo, so purely decorative in this
  emitter's own prior output. `container_width`/`max_width`/`max_height`
  remain spec-settable (`ImageBlockDef`) but stay **`craft_json`-only** —
  confirmed absent from the reference's compiled `content` in both sizing
  modes, not merely unused by this emitter's `Image` output.
- **`Button`** — `{color, label, textColor, action: "url", url, borderSize,
  borderRadius, borderColor, padding{Top,Right,Bottom,Left}, fontSize,
  textStyles: [], alignment, fontFamily}` plus the `container*` set. **Only the compiled `<a>` tag's own `style`** (`color`
  hex-converted; `font-weight:normal`/`line-height:120%`/`margin:0`/
  `text-transform:none`/`mso-padding-alt:0px` present, in this order) is
  checked byte-exact against a real Button in a Kizen-authored template,
  read-only, re-verified 2026-08-26 across all five Button nodes
  in that template. The enclosing `<table>`/`<td>` markup is **not**
  byte-exact against that capture — real Kizen puts no `align` attribute on
  the `<table>` at all (`Button.alignment` instead reaches `<td
  align="...">` there) and the `<td>` carries additional attributes/style
  this emitter doesn't reproduce.
  `borderRadius`/`padding{Left,Right}`/`alignment` are spec-settable
  (`ButtonBlockDef.border_radius`/`padding_left`/`padding_right`/
  `alignment`); left out, they keep the email builder's `"8"`/`"20"`/`"20"`/
  `"center"`. The reference template's own newsletter button uses
  `"20"`/`"30"`/`"30"`/`"center"`, set explicitly. The button's own
  `container*` padding (10 above and below) and its `borderSize`/
  `borderColor` reach Kizen's `<td>` but not this emitter's. `alignment` compiles to an `align="..."` attribute on
  *this emitter's own* wrapping `<table>` (not Kizen's, per above); without
  it every button renders left-aligned in its cell regardless of the spec.
- **`Divider`** — `{size, color, width, alignment, borderStyle}` plus the
  `container*` set. This emitter's Divider output is **not** verified against
  a real capture. A real Kizen
  Divider wraps the rule in a two-level `<table><td>` plus an
  MSO-conditional fallback `<table>`, none of which this emitter produces.
  `size` (thickness in px) and `color` are
  spec-settable (`DividerBlockDef.size`/`color`); left out, they keep the
  email builder's `"1"` and `#A8B3BC`. Kizen writes the rule as
  `border-top:solid 1px #A8B3BC`; this emitter writes `1px solid`.
- **`Attachments`** — `props.attachments` is a list of **full file records**
  (id, key, url, name, size_bytes, content_type, thumbnail_url, `is_public`,
  and an `employee` object naming the uploader), plus an
  `attachmentIconUrl`. Note the URL scheme differs from `Image`:
  `/api/public/s3/<id>/download?disposition=attachment`. The embedded `key`
  contains the business id, and the `employee` block carries a real user's
  name and email — treat a captured `Attachments` node as environment-bound
  and as carrying personal data.

### Copying and editing a template safely

`kizen messages templates clone` is the safe path for copying an existing
design: it copies both content fields together, so the copy is internally
consistent by construction. A source with blank `content` is refused, for the
reason given under *Automation messages* above. Build the design once in the
builder UI (or with `create --spec-file`), then clone and surgically edit it.
A **surgical** edit — replacing an exact existing substring in both
`craft_json`'s `custom.text` and the parallel `content` HTML — round-trips
and renders correctly (confirmed live 2026-07-21 by appending a merge-field
span to an existing `Text` node).

`Attachments` and five of the nine column presets can't be built from a spec;
use `clone`.

## See also

- `kizen automations step-types show notify_member_via_email` /
  `notify_member_via_text` — the steps that consume these;
  `kizen automations step-types concepts` — the per-step-type merge-field
  namespace table.
- `kizen docs show layout` / `kizen docs show form` — the same craft.js
  vocabulary, with the casing and `Root`-props differences called out.
