# Kizen Admin CLI — reference router & cross-surface conventions

Everything specific to one kind of entity lives with that entity. This file
holds only what doesn't belong to any single surface: how to find the right
topic, and the conventions that hold across all of them.

## Find the surface

Read the one doc for what you're working on — it carries the spec shape *and*
the wire formats, endpoints, and confirmed quirks together.

| Working on… | `kizen docs show …` |
|---|---|
| Objects, categories, pipeline stages | `objects` |
| Custom fields, relationship fields, options | `field` |
| Records (CRUD, bulk, upsert, set-field) | `records` |
| An automation's definition | `automation` |
| Worked multi-step automations | `automation-patterns` |
| One step of an existing automation | `automation-step` |
| Starting / watching / controlling a run | `automation-runtime` |
| The Python inside a `code_step` | `code-steps` |
| Activity types, logged & scheduled activities | `activity` |
| Forms & surveys (incl. `form_ui` pages) | `form` |
| Dashboards & homepages | `dashboard` |
| MCP servers (the tools AI steps and MCP clients use) | `mcp-server` |
| Record layouts | `layout` |
| Filter groups, quick filters, column templates | `saved-views` |
| Toolbar templates (the toolbar across the top of the page) | `toolbar-templates` |
| Installed plugins and business apps, the steps they ship, and a business app's linked assets | `business-apps` |
| Roles & permission groups | `permission-group` |
| Team members and their roles | `team` |
| Service accounts (run-tools-as identities) | `service-account` |
| Business variables (`business_variable.*` merge fields) | `business-variables` |
| Smart connectors (API + local dev loop) | `smart-connectors` |
| A connector's flow spec (`configure-flow`) | `smart-connector-flow` |
| Email templates & automation messages | `email-templates` |
| Files: upload, reference, download | `files` |
| Filters — one DSL, six surfaces | `filters` |
| One build across surfaces, start to finish | `examples` |
| Profiles, credentials, app-builder variables | `environments` |
| Checking what a write looks like on screen | `verifying` |

`kizen docs list` is the live version of this table. Command **syntax** is
always `kizen <group> <cmd> --help`; how to *operate* an environment is
`kizen docs show operating`.

## Conventions that hold everywhere

### Writes take bare ids; reads expand them

Read responses expand references to full objects
(`{id, name, display_name, …}`); writes want the bare UUID string. Same for
values: a bare scalar on write, often `{value: …}` on read.

**This is a strong prior, not a law.** Several fields genuinely want an
`{"id"|"name": …}` object on write, and sending a bare string 400s or 500s —
`search_records`'s `custom_object`/`filter_groups`/`destination_variable` and
`schedule_activity`'s `assigned_to.variable` are the confirmed cases
(`find_single_record` takes the same objects for `custom_object` and
`filter_groups`). Others want the *flat* form where a read is nested
(`association_configs`), and `find_single_record`'s `sort_field` is a bare UUID
on write but expanded on read, like most references. When wiring
anything new, check the schema first.

### `GET /api/docs/schema` is the authority

The **full** schema at `GET /api/docs/schema` is the one to check for exact wire
shapes — it covers `automation2` and forms/surveys in depth. The *public* schema
at `/api/docs/public/schema` is narrower and doesn't cover forms/surveys at all.

Neither is always right: this tree records a dozen places where a field the
schema marks optional is required in practice, or where a documented shape
returns a 500. Where a surface doc says **confirmed live `<date>`**, that beat
the schema.

### Kizen derives object api_names

An object's api_name is a slug of its display name, and a supplied one is
refused (`kizen docs show objects`). An explicit activity-type api_name is kept
as given (`kizen docs show activity`). Anywhere else, read back after writing
and reference the stored name from then on.

### Where-used

A resource with a `where-used` verb lists what in Kizen uses it:
`kizen objects where-used <object>`, `kizen forms where-used <form>`,
`kizen surveys where-used <survey>`, `kizen fields where-used <object> <field>`,
`kizen roles where-used <role>`, `kizen permissions group-where-used <group>`,
`kizen automations where-used <api_name>`,
`kizen activities where-used <activity>`. The table is
`section | name | where | id`, after any counts (such as records holding a
value or team members holding a role); `-o json` and `-o csv` work as on other
reads. The resource's `delete` shows the same result as one `used_by` line in
its dry-run preview. It is a warning, not a refusal: the delete still goes
ahead. Resources with it: objects, forms, surveys, fields, roles, permission
groups, automations, activity types.

### Contacts are `client_client`

Contacts are a records-API object like any other, identified as `client_client`.
They appear in `kizen objects list` alongside custom objects, and `kizen
objects get client_client` returns their schema and option UUIDs normally —
see `kizen docs show objects`. The `/api/client/` endpoint family is
deprecated.

### Trailing slashes

Several endpoints register only the slashless path and 404 with an HTML page if
you add one — automation executions and dashboards among them. Don't add
trailing slashes, with one known exception: the object where-used endpoint
404s without its slash (`kizen docs show objects`).

### Piped JSON drops empty keys

Piped JSON is indented by one space. Summaries, meaning `get`/`list`-style
reads and apply results, also leave out keys whose value is `null`, `""`, `[]`
or `{}` (jq reads a missing key as `null`). So a cleared field and a field
the response never had look the same there; to check that a write cleared a
field, read it with `KIZEN_OUTPUT=terminal`. Everything else keeps every key:
`--raw`, plans and payloads, reads you edit and send back (`automations show`,
`steps get`, `layouts get`, `activities get`), diffs and drift, run logs and
step history, `code test`, and every other result. `KIZEN_OUTPUT=terminal`
gives every key on any command.

[`business-apps list`](specs/business-apps.md#list-columns) is an exception: its JSON rows keep every key present on the
row, including empty values.

### Everything mutating is plan → preview → confirm

Not an API property, a tool one, and the reason most of these quirks surface as
a plan-time error instead of a live 400. See `kizen docs show operating`.

## See also

- `kizen docs show commands` — the map of what exists.
- `kizen docs show operating` — the approval gate, live-state rules, conventions.
