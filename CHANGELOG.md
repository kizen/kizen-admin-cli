# Changelog

Notable changes to `kizen-builder`, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Entries are written by hand in the change that makes them, not generated from
commit messages — the audience is someone deciding whether to upgrade and what
will be different afterwards, which is a different document from `git log`.
Anything a user would notice belongs here; internal refactors don't.

While the version is `0.x`, a minor bump may carry a breaking change. Those are
called out explicitly under **Changed** or **Removed**.

## [Unreleased]

### Added

- **Activity types can have relationship fields.** An `ActivityFieldDef` takes
  `relation: {target_object, cardinality}`, with the related object named by
  api_name (`client_client` for Contacts). `kizen activities fields create`
  and `kizen activities create` look up its UUID. See
  `kizen docs show activity`.
- **`kizen business-apps assets|link|unlink|for`** manage what a business app
  ships with. `assets <app>` lists the linked assets and each link's origin
  (`automatic`, `import` or `manual`). `link` and `unlink` take one asset as
  `TYPE ASSET`, or a JSON list from `--spec-file` or stdin, and plan the whole
  list for one approval; an asset already linked, or not linked, is a skip.
  `unlink` warns when Kizen may re-create the link as `automatic` because the
  app still uses the asset. `for <type> <asset>` lists the business apps an
  asset is linked to. `kizen docs show business-apps` has the asset types.
  New `unlink` plans pin deletes to the linked asset's UUID, even when you pass an API name.
- **`business-apps list --own`** shows only the business's own apps, and the
  list has two new columns: `base_api_name` and `status` (`live`, `preview` or
  `disabled`).

### Changed

- **`business-apps list` shows every business app**, including a preview-only
  app whose preview you don't have in use and a disabled app. Every JSON row includes `steps`, even when piped or
  redirected: unknown counts are `null`, and known counts are integers (including `0`). Unknowns are blank in CSV and
  tables. Check for an integer before doing arithmetic. `business-apps steps` says why an app's steps aren't available.
- **An ambiguous role, permission-group or service-account name lists its
  candidates** with their UUIDs, instead of only how many matched.

## [0.10.0] — 2026-12-22

### Added

- **`kizen objects where-used`**, **`kizen forms where-used`** and **`kizen
  surveys where-used`** list what uses an object (Contacts and other built-ins
  included), a form or a survey: automations down to the step or trigger,
  dashboards, homepages, filter groups, messages, broadcasts and more.
  `objects delete`, `forms delete` and `surveys delete` show the same as a
  `used_by` line in their preview and still delete.
- **Code steps can read a field on a record variable.** A `code_step` input
  takes `input_type: entity_variable_field` with `variable_name` and
  `field_ref`, the editor's Field on Record Variable. `kizen automations
  step-types show code_step` has an example.
- **AI steps can return JSON that follows a schema.** `call_llm`,
  `file_content_extraction` and `audio_transcription` take `output_format`, a
  JSON Schema object: the workflow editor's JSON (JSON Schema) destination.
  `steps get`, `automations get --json` and `diff` show the live schema.
  `update` and `steps edit` keep it when the spec leaves it out, and `null`
  removes it. `kizen automations step-types show call_llm --variant
  json_schema` prints a step to start from.
- **AI steps and LLM Decision conditions take a fallback model.** Set
  `fallback_model_name` on `call_llm`, `file_content_extraction`,
  `audio_transcription` or a condition's `llm_decision`, and the CLI fills in
  its provider app. `steps get`, `automations get --json` and `diff` show the
  live one. `update` and `steps edit` keep it when the spec leaves it out, and
  `null` removes it. Changing `model_name` to the live fallback also removes
  it, with a warning.
- **Boolean and blank checks on an automation variable in the filter DSL.**
  `{"variable_value": "<flag>", "op": "=", "value": true}` and `"op":
  "is_blank"` / `"not_blank"` on any variable, in condition, search and
  find-single-record steps. Both used to need the raw wire form.

### Changed

- **A JSON record spec's `""` values are now skipped**, like blank CSV cells,
  instead of being sent. Use `null` to clear a field.
- **A record row with a raw `fields` list and an unknown key is now refused**,
  for example a misplaced `lookup_value` on `records create`. Before, the key
  was ignored.

### Fixed

- **`steps edit` and `roundtrip` no longer print a plugin app's masked
  secrets** when an AI step's model moves to another provider. The change shows
  the app's id.
- **`kizen code test --input` keeps a value that contains a colon.**
  `--input host=https://example.com` gave the script `https`; now it gets the
  whole URL. Text after the last colon counts as a type only if it's a known
  name or short code; otherwise the whole text is the value, so a mistyped type
  now reaches the script. `C:d` still reads as a date; add `:string` to keep
  such a value whole.
- **A form or survey named by api_name is never mistaken for another one whose
  display name is the same text.** The api_name now wins, wherever a spec or
  command takes either.
- **Workflows whose code step uses Field on Record Variable can be edited
  again.** The CLI dropped the input's variable and field when it read the
  workflow, so Kizen refused every save, including edits to other steps. A
  code or plugin step input or output type the CLI doesn't know now stops
  with an error naming it and the step.
- **Plugin steps get the secrets their app declares.** A new
  `plugin_code_step` whose spec left `secrets` out was saved with none and
  ran with an empty `secrets` dict. It now gets every secret the app declares
  for that step, as in Kizen's builder, and `--dry-run` lists them. A
  declared secret the business doesn't have is a warning. Set `secrets` to
  choose your own, or `[]` for none.
- **Updating an automation no longer removes its steps' secrets.**
  `automations update` and `steps edit` keep the live `secrets` of a code or
  plugin step whose spec leaves them out, and `update --dry-run` names the
  step under `keeps_live`. `[]` clears them. A plugin step pointed at another
  step or app gets that one's declared secrets instead.
- **A deleted secret no longer blocks step edits.** Once a secret was deleted
  from the business, `steps add|edit|remove` and `roundtrip --execute` failed
  with "Object does not exist." on any automation with a step still holding
  it. Every write now leaves it out, and the dry run names the secret and the
  step.
- **`business-apps steps` shows a step's secrets and array outputs**, and the
  step block it prints sets `is_list: true` on array inputs and outputs.
- **A global automation's condition step can use the filter DSL for variable
  rules.** `variable_value` clauses and `record_variable` field rules compile
  on an automation with no target object; a clause that tests the
  automation's own record is refused with the clause named. Before, any DSL
  `filter_config` there was refused and only the raw wire form worked. A
  `search_records` or `find_single_record` step whose `custom_object` is a
  UUID now compiles a filter spec too; it used to be refused.
- **Specs can reference objects whose api_name has a hyphen.** Automation
  `target_object`, relationship `target_object` and `create_related_entity`
  refused api_names like `example-pipeline_project`, which Kizen gives some
  objects built in the UI. **`relation.target_category` takes a category's
  display name or UUID.** It refused any name with a space. `fields
  create|update --category`, a field spec's `category` key and `categories
  update|delete` also accept a category UUID now.
- **`smart-connectors seeds add`/`remove` keep every other seed's fields.** A
  seed added with `--no-regenerate`, or re-added with new `--field`s without a
  refresh, was re-saved as `kizen_id` only by the next seed change, because its
  fields were rebuilt from the script instead of read from the connector.
  `seeds list` now shows each seed's saved fields and marks one whose script
  view is out of date. `seeds remove --dry-run --json` no longer carries
  `dropped_columns`, since a remove can't drop another seed's fields.
- **`automations steps add` of a condition or goal no longer leaves the steps
  it adopts with no branch:** pass `--adopt-branch yes|no` (or `--leaf`).
  `--parent <condition>` without `--branch` is refused, and the dry run of any
  write now flags a step under a condition or goal with no branch instead of
  reporting it valid.
- **Relationship values given by name now resolve to the related record** (by
  email for contacts) in `records create|update|upsert|set-field`, and an empty
  `--field api_name=` clears a field instead of failing with a 400. A name
  that matches no record, or more than one, is a plan error that `--dry-run`
  shows, naming the value.
- **A JSON record row can mix plain keys with a raw `fields` list.**
  `records create|update|upsert` dropped the plain keys without a warning; now
  both are sent, and the raw entry wins when both set the same field.
- **`smart-connectors configure-flow` can drop a variable whose column the
  published SQL removed.** It used to fail with `Invalid column name` on every
  run. New variables no longer collide with a dropped variable's
  `display_order`.

## [0.9.1] — 2026-12-14

### Fixed

- **Custom-object dashlets can be added to an object's chart group.**
  `dashboards create|update` refused them on anything but a homepage; they're
  now refused only on a `generic_dashboard`, as Kizen does. A chart group
  dashlet whose `custom_object` isn't the chart group's object is now a plan
  error, not a 400 at apply, and a filter spec on a chart group dashlet that
  leaves `custom_object` out compiles against the chart group's object.

## [0.9.0] — 2026-12-10

### Added

- **`kizen business-apps list|steps`** shows every installed plugin and
  business app and the automation steps each ships. `steps <api_name>
  <step>` prints a step's inputs and outputs and a `plugin_code_step` block
  that binds every required one.
- **`--dry-run` checks plugin steps** against the installed plugin. A plugin
  that isn't installed, a step it doesn't ship, or a required input or output
  left unbound is now a plan error with a did-you-mean, not a 400 at apply.
  An input or output name the step doesn't take is a warning: Kizen saves it,
  but the step never receives it.
- **Automations can call another agentic workflow and use what it returns.**
  A `call_automation` step starts it, waits, and maps its return values to
  variables or fields. A `return_values` step sets them, and
  `is_return_variable: true` on a variable makes it one. `kizen automations
  step-types show call_automation` lists the choices. `start --wait` prints
  what a run returned.
- **Concurrency settings in automation specs.** `concurrency_limit`,
  `concurrent_execution_behavior` and `trigger_throttle_seconds` set Kizen's
  Throttling and Concurrency settings, and an update keeps them when left
  out. A run queued behind another shows as waiting instead of a bare
  `blocked`.
- **Create Record can set field values on the record it creates.**
  `create_related_entity` takes `new_entity_fields`, a list of fields with a
  value from a literal, a field on the record, a related record, or a
  variable. Each field has its own resolution, so a record the step
  unarchives keeps the values it has under `update_if_blank`.
  `new_entity_owner_resolution` and `new_entity_stage_resolution` choose
  whether an unarchived record keeps its owner and stage.
  `kizen automations step-types show create_related_entity` lists the
  choices.

- **Relative date filters.** Date and date-time fields take `within_past`,
  `within_future`, `not_within_past` and `not_within_future` with `days`
  (date-time fields also `hours`), for example
  `{"field": "close_date", "op": "within_past", "days": 7}`. They work in
  `records list --filter`, filter groups, dashlet filters and automation
  condition and search steps, and show in Kizen's workflow editor as the
  relative operator.

- **Automation filters can compare to a record variable's field.** In a
  condition, `search_records` or `find_single_record` step, a field rule
  takes `"record_variable_field": "<variable>.<field>"` in place of `value`.
  A new `variable_value` clause tests a variable against a value or a record
  variable's field, so these rules no longer need the raw wire form.

- **Automation filters can test a record variable's field.** In a
  condition, `search_records` or `find_single_record` step,
  `{"record_variable": "account", "field": "status", "op": "=", "value":
  "Active"}` tests the record held in a variable. The value can also be a
  variable or another record variable's field. `variable_value` clauses take
  `within_past`, `within_future`, `not_within_past` and `not_within_future`
  on date and date-time variables.

### Changed

- **`automations activate` and `deactivate` send only the `active` flag**
  (`PATCH {active, last_revision}`) instead of re-sending the whole
  automation, so a step the CLI can't model no longer blocks them.
  `--dry-run` shows the PATCH body. Kizen accepts the PATCH even when a
  `start_automation` target is inactive, so `activate` still warns about one.

- **A spec that names a deprecated AI model is refused at plan time**, and the
  message names the replacement Kizen suggests; `diff` warns instead. Kizen
  refuses to save a step on a deprecated model. A live step already on one
  gets a warning naming the replacement from `show`, `diff`, `roundtrip`,
  `steps add|edit|remove` and `update --dry-run`. The CLI never changes the
  model itself.

- **Kizen now writes the workflow editor's layout on automation filter
  rules,** so the CLI no longer sends its own, except on the few rules Kizen
  lays out wrong or not at all, such as a variable compared to a record
  variable's field. In the editor, Kizen's layout shows `stage` and `owner`
  rules, the stage-time ops and a sample of rules on every other field type,
  including kinds the CLI never laid out. The dry run warns only about a raw
  rule compared to a record variable's field without a layout. Integer `>=`
  and decimal `<` rules send their value as a number again. `automations
  update` keeps the layout of a rule the spec leaves as it is.

- **`automations update` now sends a Create Record step's
  `new_entity_fields`, so a spec that leaves it out clears the list.** Before
  0.9.0 the CLI never sent it, and Kizen kept field values set in its
  builder. Pull the spec again before updating an automation whose Create
  Record steps set fields.

### Fixed

- **`automations steps add|edit|remove` print each warning once**, and a
  warning from checking the step spec no longer hides the others, such as a
  loop with no way out.

- **Automations with an AI step or a plugin step can be shown, diffed,
  activated, deactivated, round-tripped and edited with `steps` again.** Since
  Kizen's 2026-12-07 release the CLI refused them.

- **Automations with a Return Values or Call Agentic Workflow step can be
  edited again.** `update`, `roundtrip --execute`, `activate`, `deactivate`
  and `steps` failed on them with a 400 since Kizen's 2026-12-07 release.
- **`runs view` no longer shows a `finished_at` for a run that hasn't
  finished.**
- **`automations update` no longer resets a Create Record step's settings
  that the spec leaves out.** It used to reset the variable resolution and the
  existing- and archived-record actions to their defaults, which turned
  *unarchive* into *delete and create*. A bare field name in
  `modify_related_entities`' `fields_to_modify` now resolves on
  `object_to_modify`.

## [0.8.0] — 2026-11-30

### Added

- **Variable steps can read a field from a record variable**
  (`source_subtype: record_variable_field`); see
  `kizen automations step-types show initialize_variable`.

- **`kizen business-variables list|set|delete`** reads and writes business
  variables, the values merge fields use as `{{ business_variable.<api_name> }}`.
  `set` creates a variable or changes its value or name, and leaves the
  others alone.
- **MCP server specs can pick upstream server tools.** `upstreams` takes each
  upstream's `api_name` and `include_all: true` or `tool_names`; the CLI maps
  them to ids and refuses unknown ones. `kizen mcp-servers upstreams` lists
  upstream servers and their tools. Creating and authorizing upstreams stays
  in Kizen.

- **`kizen automations step-types`** shows what a step's or trigger's config
  block takes, with no environment. `step-types show <type>` prints entries
  to copy, the keys each choice needs, every field with its choices, and the
  values to look up first; `--variant <name>` prints one entry as JSON for a
  spec file or `steps add`, and `--json` adds the block's JSON Schema.
  `step-types list` names every wired step and trigger type,
  `step-types skeleton` prints a minimal automation to build on, and
  `step-types concepts` covers what most steps share. `step-types show`
  accepts common names such as `wait` and `ai_step`, and lists the types a
  name like `send_email` could mean; any other unwired name gets the wired
  type it most likely means. Card entries leave out `order`, which the CLI
  numbers by position. The automation doc's wired-type tables are gone;
  `step-types list` replaces them.

- **Automations can end a loop early with an `exit_loop` step again.** Kizen's
  builder now ships it. `action_exit_loop.loop_to_exit` names the loop to end,
  and omitting it ends the innermost loop around the step. `create`, `update`
  and `steps` refuse an exit loop outside a loop body, one aimed at a loop it
  isn't inside, or one that sets both `loop_to_exit` and `step`. `show` draws
  the target and warns about steps hung under it, which never run.
- **Automations can find one record with a `find_single_record` step.** It
  searches an object by filter, group or all records, sorts, and writes the
  first match to a variable or a relationship field.
  `when_no_records_found` and `when_multiple_records_found` choose between an
  error and a blank result. `kizen automations step-types show
  find_single_record` lists the choices.
- **SmartConnector SQL parameters can be set and removed.** `kizen
  smart-connectors set-sql-params <connector> --param name=value` sets the
  values a script reads from `meta.parameters`, and `--unset name` removes one.
  Both are repeatable. Names you don't pass keep their value, and the change
  applies to the next run with no publish. Like the UI, a change to an
  operational connector also sets it inactive. Run `smart-connectors activate`
  afterwards.

- **Goals can wait for one scheduled activity.** An Activity Logged trigger
  inside a goal takes `scheduled_activity_variable`, the String or UUID
  variable a Schedule Activity step saved the activity's id to. Before this,
  the CLI dropped that setting when it wrote a goal back.

- **`kizen fields where-used <object> <field>`** lists what uses a field:
  automations (down to the step, trigger or condition), forms, surveys,
  messages, dashboards, homepages, chart groups, filter groups, smart
  connectors, broadcasts, activities, and how many records hold a value.
  **`kizen roles where-used`** and **`kizen permissions group-where-used`**
  list what names a role or permission group: automations, dashboards,
  homepages, chart groups, broadcasts, filter groups, messages, sharing
  settings, roles, service accounts, and how many team members hold it.
  **`kizen automations where-used`** and **`kizen activities where-used`**
  list what uses an automation (the automations whose steps start it, plus
  objects, connectors, dashboards, filter groups, broadcasts and messages) or
  an activity type (automation steps and triggers, connectors, dashboards,
  homepages, filter groups, and its scheduled and logged counts).
  `fields delete`, `roles delete`, `permissions group-delete`,
  `automations delete` and `activities delete` show the same as a `used_by`
  line in their preview and still delete.

### Changed

- `kizen init` now asks for the API key, then the user id, then the business
  id. That is the order the Kizen UI lists a service account's credentials, so
  values copied across in sequence land in the right prompt. Before, it asked
  for the business id before the user id. `kizen init --help` lists the flags
  in the same order. Flag names, env vars and stored profiles are unchanged.

- **`kizen docs show` prints the raw markdown when piped or captured.** The
  output is the shipped file byte for byte, so `grep`, `head` and an agent's
  capture see the source instead of rich's column-padded rendering. A
  terminal still gets the rendered view. `--raw` still works, and the new
  `--rendered` forces rich output when piped.
- **Piped output (agents, scripts) prints tables as plain rows without
  borders or padding, and an apply leads with its results.** A table is a
  `title:` line, a `| h1 | h2 |` header and one `| c1 | c2 |` line per row.
  A piped apply with `--yes` prints `Plan <id> → env: <env>, <n> op(s)`
  instead of the operations table (`--dry-run` still prints it in full),
  and its results say `ok`/`failed`/`skipped`/`adjusted` instead of symbols.
  A terminal looks the same as before. `KIZEN_OUTPUT=terminal` gives the
  terminal form anywhere; `KIZEN_OUTPUT=agent` gives the piped form, for
  tables and for `docs show`.
- **Piped JSON is smaller: one-space indent, and summaries leave out empty
  values.** In `get`/`list`-style reads and apply results, keys whose value
  is `null`, `""`, `[]` or `{}` are left out; jq reads a missing key as
  `null`. So a blank field and a field the response never had look the
  same there; to check that a write cleared a field, read it with
  `KIZEN_OUTPUT=terminal`. Everything else keeps every key:
  `--raw`, plans and payloads, reads you edit and send back
  (`automations show`, `steps get`,
  `layouts get`, `activities get`), diffs, run logs, `code test` and other
  results. A terminal still gets two-space indent and every key;
  `KIZEN_OUTPUT` picks either form anywhere.
- **Apply results keep the server response's top-level values only; `--full`
  restores the whole body.** A result that lost nested values carries
  `"raw_trimmed": true` beside `raw`. `.results[].server_uuid` and scalar
  reads like `.results[0].raw.base_message_id` are unchanged. A failed
  result keeps its whole `raw`, so the server's field-level errors survive.

- **`step-types show` and dry-run now check and list every key and choice
  of `filter_config`, the `field_updated` trigger, `create_related_entity`,
  `math_operator`, code- and plugin-step inputs and outputs, and each notify
  step's recipient types.** A bare filter clause is reported with its wrapped
  form, a `field_updated` option can be given by name, and an email
  recipient of one `employee` is sent as `employees`.
- **Automation dry-runs report every spec problem at once, with the step,
  path and a suggested fix. `api_name` and step and trigger `order` default
  when left out.** `automations create|update --dry-run` lists every wrong
  choice, unknown key, placeholder, undeclared variable and graph problem
  before any live call, each with a "did you mean" and the command that
  lists the allowed values; `--json` puts them under `errors` and
  `warnings`. Before, each run stopped at the first. `api_name` defaults to
  the slugified name, a step's or trigger's `order` to its position, and the
  plan preview says so. `steps add` and `steps edit` run the same per-step
  checks.
- **schedule_activity's `schedule` and `assigned_to` are typed; a wrong
  choice fails the dry-run.** A wrong `schedule.type`, a `with_delay` or
  `on_or_around_date` type without its block, `delay_type: days`, a
  `delay_value` or `date_offset_days` below 1, or an unknown
  `assignment_type` is refused before anything is sent. Before, each came
  back from the server as a 400.
- **A `field_updated` trigger with a `from_value` or `to_value` but no match
  mode fires only on that value.** The CLI now sends `specific_value` for the
  missing mode, or `date_between` for a date range. Before, Kizen stored
  `any_including_blank` and the trigger fired on every change to the field.
  Goal steps' triggers get the same default. A trigger with an `id` keeps its
  live mode when the live trigger has that value set too, so an automation
  an earlier version built this way keeps misfiring after an `update`: state
  `from_match_mode` / `to_match_mode` in its spec to fix it.
- **A new `create_related_entity` step links the new record without
  unlinking the others.** When `context_entity_field` is to-many and the spec
  leaves `context_entity_field_resolution` out, the CLI now sends `add_only`.
  Before, it sent `overwrite`, which left the new record as the field's only
  link. A step with an `id` keeps its live value.
- **The automation spec page is now a short guide; per-step detail is in
  `kizen automations step-types show`.** `kizen docs show automation` opens
  with the build order and keeps the step graph, variables and what an update
  keeps; `kizen docs show operating` leads with the approval gate. Per-step
  notes print with `step-types show <type>`, and the rules `--dry-run`
  enforces and the API wire detail are no longer repeated. Worked examples
  moved to `kizen docs show automation-patterns` (the AI-reads-a-reply and
  knowledge-catalog ones to `docs show code-steps` and `docs show
  mcp-server`), environment setup to `docs show environments`, and what to
  check in the browser after a write to `docs show verifying`. The
  merge-field namespaces are in `step-types concepts`, and the `step-types
  show` footer now reads "See also".
- **`automations get` shows step keys and, with `--json`, each step's
  settings. Writes print the keys steps end up with. `automations update`
  accepts the api_name as an argument.** `get` leads each step row with the
  key the `steps` verbs take, and `get --json` prints an outline of every
  trigger and step, then each one with its config block, in place of the
  old summary. Strings over 2,000 characters and filter-rule view_models
  print as `<N chars elided; kizen automations steps get <api> <key>>`.
  When the read would still pass 20,000 characters (where the in-app agent
  cuts a command's output), whole config blocks, then whole steps, print
  that way too, largest first; the outline always keeps every step. A spec
  or step patch that still holds a stand-in fails its dry run. An
  automation the CLI can't translate still reads: `get` warns and prints the
  old summary, by step id. Kizen stores no step keys, so a
  read renames steps `s<NN>_<type>`: `automations create|update` now print
  `step keys after the write: wait → s00_delay` in the plan and after
  applying (`step_keys` with `--json`), and `steps add|edit|remove` name the
  step's new key and list every key when the write shifted any. `automations update <api_name>`
  fills in a spec that leaves `api_name` out and refuses one that disagrees.

- **A new `update_variable` step on an array variable appends by default.**
  When a spec or a `steps add` block leaves `value_resolution` out, the CLI now
  sends `add_only`, which Kizen's builder picks for a new step since its
  2026-11-10 release. Before, the step was saved with no value, which replaces
  the array. An update spec without step ids creates new steps, so its array
  updates now append too. A step with an `id` keeps its live value, and
  `automations diff` no longer shows that kept value as removed. Set
  `value_resolution: "overwrite"` to replace.
- **`smart-connectors activate` warns about queued live executions.** When it
  switches an inactive connector on, the preview shows how many live
  executions are pending. They resume once the connector is active. This
  matches the warning on the UI's "Active?" toggle.

### Fixed

- **`smart-connectors executions get` finds live runs again.** It reported
  `no execution <id>` for every run that wasn't a dry run, including ids taken
  straight from `executions list`. It sent `include_dry_run=true`, which the API
  treats as "dry runs only", not "include dry runs".

- **A CLI-built Initialize/Update Variable step with a text value no longer
  opens blank in Kizen's builder**, and saving it there no longer wipes the
  value. Condition LLM prompts, activity notes and new-record names also open
  with their merge fields shown, and editing a prompt in a spec from
  `automations get` (or a webhook header's value) no longer leaves the
  builder showing the old text.

- **`automations create`/`update` and `steps add`/`edit` refuse a merge field
  that names the trigger record the way another step does**, such as
  `{{ entity_record.name }}` in a `call_llm` prompt (which fails the step at
  run time), and print the form that step takes. A wrong form an existing
  step already carries live gets a warning instead.

- **`automations diff` no longer reports `value_html: ''` on
  `initialize_variable` sources.**

- **A field reference or merge field on an object that doesn't exist fails the
  dry run with the step and the reference.** It used to print only *"HTTP 404:
  No CustomObject matches the given query."* A merge-field namespace used as a
  `field_ref`, such as `custom_objects.email` or `entity_record.email`, is
  called out as one, with the api_name form to use instead
  (`client_client.email`).

- **Automations with a Create Related Record step can be updated, shown,
  diffed and round-tripped again.** Since Kizen's 2026-11-23 release the CLI
  refused them, and it refused AI steps with a fallback model set. It now
  leaves those settings as they are. `automations update` and `steps edit`
  keep a variable's `is_return_variable`, and `diff` no longer reports it as
  removed. `steps get` output for an `initialize_variable` step can be passed
  back to `steps edit` again.

- **Extraction steps always use the builder's data type.** A
  `file_content_extraction` spec with `data_type: doc` saved a step that failed
  when it ran. The CLI now always sends `image` (`audio` for
  `audio_transcription`), refuses any other value, and rewrites a `doc` step on
  any write to its automation (`automations diff` shows the change).

- **`team search --limit` returns more than 100 members.** It used to stop
  silently at 100.
- **`--limit` means the same thing on `records list`, `team search` and
  `service-accounts history`.** `-n 0` returns every row, and a negative
  `-n` is an error instead of a short or empty list. `service-accounts
  history` now pages, so a large `-n` is no longer cut to one page.
- **`automations runs list --limit` returns more than 100 runs.** It used to
  stop silently at 100. It now pages until it has `--limit` runs, and `-n 0`
  returns every run. A negative `--limit` is now an error instead of returning
  25 runs.

- **Automations with a plugin step pinned to a preview can be edited.** The
  CLI used to refuse them. `automations update` now keeps the step's
  `preview_user_id` when the spec leaves it out, and a spec can set it or set
  it to `null`.

- **The dry run refuses an array variable step with no
  `array_aggregation_mode`** on `initialize_variable` and `update_variable`.
  It used to pass, then fail live with *"Array aggregation mode is required
  for array variables"*. **It also refuses `change_field_value` in a global
  automation**, which has no record of its own for it to write, and points
  at `modify_related_entities` on the loop's item variable; a step that
  already has an `id` only warns, so an unrelated update still goes through.
  The same checks run in `steps add` and `steps edit`.

- **`archive_record` can target a related record or a variable's record.**
  Its card lists `record_source`, `relationship_fields` (field refs) and
  `automation_variable_name`, and the dry run refuses a source without its
  key. **`send_related_contact_email`/`_text` take `send_to_contact_field`
  by name and require it**: a bare name or `object.field` resolves, where it
  used to fail with *"Must be a valid UUID"*, and a missing one fails the dry
  run with the candidate fields. The text step's `relationship_field_ref` is
  an alias. **A variable source's `field_ref` is resolved** to `field`; it
  used to pass the dry run and fail with *"field is required"*.

- **Pre-wrapped merge-field spans are no longer escaped and wrapped again.**
  A token already in a `kzn-merge-field` span is sent as written, in message
  text, AI prompts and webhook headers.

- **`field_ref` in a team-member block (notify, assign, cc, and
  schedule_activity's assignee) now resolves to the field's UUID.** In the
  notify and cc selectors and schedule_activity's assignee it was dropped
  before, and the server answered with *"field_id is required"*;
  `assign_team_member` refused it at plan time. `schedule.on_or_around_date`
  takes `field_ref` too. A `field_id` beside it still wins.
- **`kizen mcp-servers get --raw` output works as an `update` spec again.**
  Since Kizen's 2026-11-10 release it failed with `upstreams: Extra inputs are
  not permitted`.
- **Editing an automation that has an exit loop step built in Kizen's builder
  no longer fails** with "Exit Loop step references a loop that does not
  exist." `steps`, `roundtrip --execute` and `update` now send the loop's key
  instead of echoing the id read back.
- **Editing an automation that has a Find Single Record step built in Kizen's
  builder no longer fails** with "Must be a valid UUID." `steps`,
  `roundtrip --execute` and `update` now send the step in the form Kizen
  accepts.
- **A code step's `related_field` input or output on a to-many relationship
  fails the dry-run.** The server refused it with *"The field must not allow
  multiple values"*. The finding says to read the relationship with
  `input_type: field` and `is_list: true`, or to write with
  `modify_related_entities`. `related_field` also takes `related_field_ref`
  and an `object.field` ref.
- **An entity variable's `data_subtype` takes the object's api_name; a
  missing one fails the dry-run.** The server wanted the UUID and answered an
  api_name with *"is not a valid UUID"*.
- **A date schedule or date trigger with no `time` fails the dry-run.** A
  schedule's `on_or_around_date` needs `time` unless `time_offset` is not
  `specific_time` or `date_offset` is `on_day_and_time`; a trigger needs
  `time` and `period` unless it's `on_day_and_time`. Each was a 400 before.
- **The dry run now rejects invalid `source_subtype`, `array_separator`,
  `value_type`, goal `delay_type` and `change_type` values, and `step-types
  show` lists the valid ones.** These used to fail only at apply.
- **Four more automation specs the server rejects fail the dry-run.** Each
  was a 400 before:
  - a `static` variable source with no `source_subtype`;
  - `date_offset: on_day_and_time` on a date field, not a datetime one, in
    an `on_or_around_date` trigger, a goal's trigger or a schedule;
  - `days_before` or `days_after` with `date_offset_days` 0 or left out;
  - two or more `destinations` on `call_llm`, `file_content_extraction` or
    `audio_transcription` without `is_advanced: true`.

  `automations steps add` and `steps edit` run the same checks.

## [0.7.0] — 2026-11-16

### Added

- `kizen toolbar-templates list|get|create|update|delete`: build a toolbar
  template from a spec of objects, plugin pages, links and categories. Plugin
  pages are rebuilt from the installed plugin on every write, and `update
  <template>` with no spec re-saves them after a plugin release; plugin
  toolbar-item references are kept as references. Nothing applies a template
  to users.

## [0.6.0] — 2026-11-11

### Added

- **Scheduled activities can be created, changed and deleted.**
  `kizen activities scheduled create` takes the activity, `--due` (ISO with a
  UTC offset), `--assignee` (email, name or UUID) or `--role`, `--record
  object:record_uuid`, `--note` and repeatable `--notification email:1:day`.
  `scheduled update` changes only what you pass, and `scheduled delete`
  removes it for good. Logging, and so completing, an activity stays in the
  Kizen UI. The activity docs' `associated_entities` example was wrong; it
  now shows the nested `{custom_object: {id}, entity: {id}}` form.
- **`kizen objects update --quick-filtering/--no-quick-filtering`** turns an
  object's quick filters on or off. Chips don't show until it's on.
- **`kizen quick-filters share`** changes who can view, edit or admin a quick
  filter: `--private/--public`, `--all <level>`, `--role NAME=LEVEL`,
  `--user UUID=LEVEL`. Grants you don't pass are kept.
- **`kizen columns create|update --column <field>`** builds a column template
  from field api_names, in order, the way the UI saves it. You no longer need
  to copy `configuration_json` from a live template; `--config-file` still
  works. The name column is always kept, first if you leave it out.
- **`kizen columns share`** changes who can view, edit or admin a column
  template, with the same flags as `quick-filters share`.

### Changed

- **`kizen quick-filters create|update` now build chips, and `--filter` /
  `--filter-file` are gone.** A quick filter picks which filter chips appear
  on the record list, not a saved query, but the CLI was saving a filter query.
  The API accepted it and the UI showed no chips. Pass `--chip field`,
  `--chip relation:related_field` or `--chip relation:in_groups` instead, plus
  `--facets` if you want them. To repair a quick filter made with an older
  version, run `quick-filters update` with `--chip`. Users it was applied to
  need `apply-to-roles`/`apply-to-users` again, because apply copied the broken
  config onto them.
- **New quick filters start private**, matching the UI: no access for all team
  members and the Admin role as admin. Previously the CLI made them visible to
  all team members. Use `quick-filters share --all view` for the old behavior.
- **New column templates start private** the same way. Use
  `columns share --all view` for the old behavior. A `columns create` with no
  `--column` now makes a template showing just the name column, instead of an
  empty one.
- **Dashboards no longer get CLI styling.** `dashboards create` used to send
  its own `style_settings` when the spec had none, which gave every dashlet a
  coloured title bar, and `dashlet-config` stamped a style block into each
  dashlet's `fe_extra_info`, which also recoloured bar, donut, line, trend
  and leaderboard charts. New dashboards now look like ones made in the Kizen
  UI. Put `style_settings` in the spec to style one. Existing dashboards keep
  their styling.
- **New dashboards and filter groups start private**, like the UI: only the
  owner and admins see them, and the Admin role keeps admin. They used to be
  visible to all team members. For a dashboard, put `"private": false` and
  `"all_team_members": 1` in the spec's `sharing_settings` for the old
  behaviour. Filter groups have no CLI sharing flag, so share them in the
  Kizen UI.
- **`dashboards update` changes only what the spec sets.** A spec without
  `published`, `hidden` or `type` no longer resets them on the live
  dashboard, and a dashlet with an `id` but no `name`, `layout`, `config` or
  `custom_object` keeps its live values instead of being renamed to
  `[default]`, emptied or unlinked. An explicit `"custom_object": null`
  still unlinks the dashlet.
- **`published` is no longer sent as true by default.** A new dashboard is
  unpublished unless the spec says `"published": true` (Kizen uses the flag
  for homepages). `dashlet-config --full` leaves `published` out too.
- **`dashlet-config --full` no longer adds a dashlet `layout`.** Add one
  before `create`; without it the dashlet is saved with an empty layout and
  shows as a small tile in the top-left corner. A new dashlet with no
  `config` is now refused when the plan is built, before anything is
  created, instead of being created empty.
- **Form and survey pages built by `set-ui` now look like pages built in the
  Kizen form builder.** Where the spec sets no style, each block gets what the
  builder gives a newly added one. Buttons are teal (`#4BC7B4`) with 12px
  text instead of dark blue with 16px. Dividers are light grey (`#A8B3BC`)
  and 1px instead of green and 3px. Sections have no white background of
  their own, so the page's light background shows through. Images keep
  their own size instead of being sized to 150px. A `url` button on the
  thank-you page now opens in the same tab. A spec can bring back the old
  button and divider colours (`color`), section background
  (`background_color`) and 150px image width (`width`); an empty string is
  now sent as given instead of being replaced. The old 16px button text and
  3px divider thickness have no spec setting, so they can't be restored.
- **Record-layout custom content blocks (`layouts.custom_content_block`)
  use the layout builder's defaults instead of a form's.** Sections and rows
  are capped at 1372px wide instead of 900px, and sections are transparent
  instead of white. Buttons, dividers and images change as for forms above,
  and a URL button opens in the same tab.
- **Email templates built from a spec (`messages templates create|update
  --spec-file`) now look like templates built in the Kizen email builder.**
  Where the spec sets no style, each block gets what the builder gives a
  newly added one, in both the saved design and the HTML that is sent.
  Buttons are teal (`#4BC7B4`) with 12px text instead of dark blue with
  16px. Dividers are light grey (`#A8B3BC`) and 1px instead of green and
  3px. Sections have no white background of their own, so the template's
  light background shows through. Images have no padding around them, and
  paragraphs without a `size` no longer carry a 14px font size (they still
  show at 14px). A spec can bring back the old button and divider colours
  (`color`), divider thickness (`size`) and section background
  (`background_color`); an empty string or `"0"` is now sent as given
  instead of being replaced. The old 16px button text and the 10px padding
  around images have no spec setting, so they can't be restored. Existing
  templates don't change until you run `update --spec-file` on them again,
  which rebuilds them with these defaults.
- **HTML dashlets (`dashlet-config --type html`) look like a new block
  made in the Kizen UI.** They are 335px tall instead of 450px, on
  a white background instead of a transparent one, and full width (6
  columns instead of 5). Buttons are teal (`#4BC7B4`), 12px Arial, radius 8
  with no border, instead of purple, 16px Helvetica Neue, radius 20 with a
  black border, and URL buttons open in the same tab. Text blocks lose their
  10px margins. `dashlet-config` has no flags for these; in Python, pass
  `background_color="transparent"` to `html_dashlet_config` for the old
  background, and the `html_button_url` and `html_button_log_activity`
  helpers now take a `color` argument.
- **Relationship fields default to many-to-many**, as in the UI and the
  API. A spec `relation` without `relation_type`, or `fields create
  --relation-target` without `--relation-cardinality`, used to create a
  many-to-one field. Set `"relation_type": "many_to_one"` or
  `--relation-cardinality many_to_one` for the old behaviour.
- **New MCP servers start with no access for all team members**, matching
  the UI's New MCP Server dialog, when the spec has no `sharing_settings`.
  They used to be viewable by every team member. For the old behaviour, put
  this whole block in the spec (the CLI's spec needs all four keys):
  `"sharing_settings": {"private": false, "all_team_members": 1, "roles":
  {"view": [], "edit": [], "admin": []}, "team_members": {"view": [],
  "edit": [], "admin": []}}`.
- **`objects stages create` puts a stage last when you don't pass `--order`.**
  The CLI used to send the stage count as its order, which put the stage
  ahead of some existing ones when their orders had gaps. It also no longer
  sends `status` when `--status` is left out; Kizen still makes the stage
  `open`.
- **Form and survey fields without an `order` follow the spec's list order
  after the fields Kizen adds to every new form.** The CLI used to number
  them itself, from 0 on create or from the field count on `forms fields
  create` and `surveys fields create`, and those numbers could tie with
  existing fields.

- **Specs reject the `timezone`, `choices` and `selector` field types.**
  None of them can be created in Kizen: `timezone` exists only as the built-in
  Contacts field, and `choices` and `selector` are legacy types. The API still
  accepted them, so a spec using one passed `--dry-run` and created a field the
  UI can't build. Object, form and activity field specs now fail validation
  instead. Existing fields of these types are still read, filtered and updated
  as before.

### Fixed

- **`messages templates update --spec-file` without a `subject` keeps the
  template's subject.** It used to blank it. `"subject": ""` still clears it.
- **An activity `yesnomaybe` field can be created without `options`.** It
  used to pass `--dry-run` and then fail with a 400. It now gets Yes/No/Maybe,
  the way object fields already did.

## [0.5.0] — 2026-11-03

### Added

- **Form and survey fields can be tied to the related record's fields.** A
  `fields` entry takes `custom_object_field` (an api_name or UUID on the
  form's `related_object`), and `forms fields create` takes
  `--custom-object-field`. The field's type and options come from the
  record's field, a mismatched `field_type` or an unknown name is refused at
  plan time, and `forms fields list --json` shows each field's link.
- **Filters can test how long a record has been in a stage.** `--filter`,
  condition and search steps, filter groups and quick filters take
  `time_in_stage`, `entered_stage` and `left_stage` on a pipeline's `stage`
  field, with stage names. An unknown stage name in any stage filter is now
  an error at plan time instead of a server error.
- **An automation spec takes `folder` (name or UUID).** `create` puts the
  automation there, and `update` moves it, or keeps the live folder when
  `folder` is left out.
- **Automations set option fields by label.** A `change_field_value` step
  on a dropdown, radio, status, checkboxes, choices or yes/no/maybe field
  takes option labels as well as UUIDs, whether the field is named or given
  by UUID. That includes a pipeline's `stage`, which is how an automation
  moves a record to a stage. An unknown label is refused before anything is
  written, in `steps edit` too.
- **Automations can start when a record changes stage.** The
  `stage_updated` trigger takes from/to stage names (or any stage), on
  pipeline automations and as a goal step's wait condition.
- **A bad Schedule Activity timing value now lists the valid values.** When
  Kizen rejects a `schedule` value, such as `delay_type: "days"`, the error
  names the choices (`minute`, `hour`, `day`). The same goes for a date
  trigger's `period` and `past_date_action`.
- **The automation and activity docs cover a first build.** Worked examples
  show a scheduled follow-up, a date trigger, linking a record a search
  found, setting a date to today, a prompt that reads a related record, the
  email build order, a nightly run over many records, and branching on what
  someone logged.
- **Activity visibility rules can be written with field and option names.**
  `activities update --visibility-rules-file` takes `{"show": [...], "when":
  {"field": ..., "is_any_of": [...]}}`, or `"is_checked": true` / `false` for
  a checkbox, and writes the rule the Kizen editor writes. Raw rules still pass
  through unchanged, unless a filter lacks its `view_model`: that empties the
  editor's rule list, so it is now a plan error. `--dry-run` and `activities
  get` describe rules of those shapes in words.
- **Dashlets can be filtered by field name, including to the viewer's own
  records.** `kizen dashboards dashlet-config --filter` (or `--filter-file`)
  takes a filter spec such as `{"all": [{"field": "owner", "op": "is_me"}]}`.
  A dashboard spec's `config.filters` may also be a filter spec; the plan
  compiles it against the dashlet's object. Filters read back from Kizen
  pass through unchanged.
- **The code-steps doc covers reading and writing records from a script.**
  It names all five `kizen.api` verbs, shows what a read, create, update,
  search and archive send and return, and works through an AI step whose
  JSON list a code step turns into records. It no longer says a record read
  leaves out relationship fields: a set one is there.
- **Condition and search steps can compare a text or email field to a
  string variable.** A filter spec takes `{"field": "email", "op": "=",
  "variable": "customer_email"}` with `=` or `contains`, so a search can
  find the Contact with a request's email. The automation doc works this
  through as "Find or create a Contact by email".
- **The docs show an AI step reading an emailed reply, and searching the
  knowledge catalog.** The code-steps doc has a script that reads the email
  behind an `email_received` run from the Contact's timeline, since the
  trigger passes only the Contact. The automation doc hands that text to an
  AI step, and shows an AI step searching the catalog through the `readonly`
  MCP server.

### Changed

- **A merge field in a condition or search filter value is refused at plan
  time.** Kizen stored `{{ … }}` as text and matched nothing; the error
  points to the string-variable form. Raw wire filters are unchanged.
- **`create_related_entity` on Contacts is refused at plan time.** Kizen
  rejected it at create ("contact creation not supported"); the error
  points to creating the Contact in a code step.
- **Automation rules on an integer field with `>=` or a decimal field with
  `<` now send the value as a string** (`"90"`), as the editor writes it.
  Other number rules, and number rules on other filter surfaces, still send
  the number.
- An `update_pipeline_status` step in a spec is refused with a pointer to
  the stage field update.
- **Automation specs name activity types by api_name.** The `activity_logged`
  and `scheduled_activity_overdue` triggers and the Schedule Activity step
  take an activity type's api_name or display name as well as its UUID. An
  unknown name is an error at plan time that names the trigger or step.
- **A Start Automation step whose target is inactive is refused at plan
  time.** Kizen rejects it with "Automation not found". `create`, `update`
  and `steps add|edit` now say the target is inactive and how to activate
  it. `show`, `diff`, `roundtrip`, `activate` and `deactivate` warn instead,
  since Kizen also refuses to save an automation whose target was turned off
  later. `roundtrip --execute --yes` now reads the automation once before
  the write, so the warning comes first.

### Removed

- **Automation specs and `steps add` no longer take an `exit_loop` step.**
  Kizen doesn't support it as a feature yet, so a step that names it is
  refused as an unknown step type. `loop` and `next_or_finish` are
  unchanged.
- `automations update --dry-run` no longer prints `detaches_mcp_server` or
  `clears_run_tools_as`; those steps now keep their tools and are listed
  under `keeps_live`.

### Fixed

- **A malformed API key or id can no longer end up printed in an error.** A
  profile whose `api_key`, `business_id` or `user_id` contains anything other
  than visible ASCII characters (a space, tab, line break or control
  character) now fails with an error naming the profile and the field,
  instead of a network error that could quote the key. `kizen init` refuses
  such a value as it is entered, before checking it live or storing it.

- **Condition and search rules written by the CLI now carry the layout the
  Kizen workflow editor uses to show them,** for text, dropdown, stage,
  date-time and blank-relationship rules. The editor uses these layouts only
  in a step where every rule has one. The dry run warns about rules it can't
  lay out yet, and about a step whose other layouts the editor will ignore
  because of them. To fix an existing automation, re-run `automations
  update` with its spec. `automations update` also keeps the rule text
  Kizen's editor stores on a rule the spec leaves as it is, instead of
  dropping it.
- **More rule kinds now carry the Kizen editor's layout,** among them
  number, checkbox, multi-option, team-member and relationship rules, and
  rules on Contacts automations.
  Contacts automations can compare a field to an array variable. `kizen
  docs show filters` lists the rule kinds that still have no layout, and
  the ones whose layout is inferred rather than captured.
- `kizen records move` no longer fails with HTTP 500.
- Saving an automation read back from Kizen with a checkboxes
  `change_field_value` step no longer fails with a 400.
- `kizen records update -f stage=` (or any option field set to an empty
  value) no longer moves the record to the first option when the options
  have no codes. Kizen now answers "This field may not be blank." and
  nothing changes. An option field set to an option UUID now matches it.
- **`automations update` no longer resets what a spec leaves out on an
  existing step or trigger.** Its description, note, skip flag, failure
  handling and error severity keep their live values when the step carries
  its `id`. Before, they reset to Kizen's defaults, so descriptions written
  in the builder were lost. `--dry-run` names the steps as `keeps_live`.
  The automation's `skip_non_working_days` is kept the same way; an update
  that left it out used to turn it off.
- **Automations with a Schedule Activity step work again with `show`,
  `steps`, `activate`, `deactivate`, `move`, `diff` and `roundtrip`.**
  Kizen's 2026-10-26 release added a setting the CLI refused to drop.
  Specs can now set `target_variable` and `variable_field_resolution` on the
  step, and `update` keeps them when a spec leaves them out.
- **`automations move` no longer rewrites the automation**, so it works on
  automations the CLI can't fully read back. Its success line no longer
  says PUT.
- **Steps that use a Kizen AI model now carry the business's Kizen AI app,
  as steps saved in the Kizen UI do.** Before, they were stored with no
  business plugin app, and the Kizen UI reported a missing business plugin
  app on them. `business_plugin_app_id` is now optional for every model.
  The plan refuses a value that belongs to a different provider and, when
  the id is left out, a model the business's catalog doesn't list.
- **`automations update` keeps an AI step's settings when the spec leaves
  them out.** Before, it detached a Call LLM step's MCP server and reset its
  turn limit to 25. It also reset the blank-merge-field handling and the
  advanced flag on Call LLM, extraction, transcription and AI-decision
  steps. Set `mcp_server` to `null` to detach a server.
- **The operating guide matches today's CLI.** It no longer says there are
  no spec files, drift detection or bulk writes, and it no longer names a
  command or source file that doesn't exist. It says how to reach `kizen`'s
  own help through `npx @kizenapps/cli admin`. Facts that several topics
  repeated now live in one place, and `kizen docs show reference` routes to
  every topic, including `team` and `examples`.
- **A `stop_execution` step written without an `action` now gets
  `stop_and_complete`.** Before, Kizen saved it with no action: the editor
  showed "Unknown", and a run that reached it never finished. An update or
  step edit that leaves `action` out keeps the step's live action.

## [0.4.0] — 2026-10-27

### Added

- **Automation specs can author loops.** A spec names the array variable,
  its item variable, a `loop` step with `step_loop: {array_variable,
  item_variable}`, the body, a `next_or_finish` closer and any `exit_loop`
  steps, and `create`, `update` and `diff` handle them like any other step.
  A loop is always sent as a branch group initiator. `diff` no longer
  reports the keys Kizen adds to a loop's item variable. The plan preview
  no longer warns about a fan-out on every loop. The plan refuses a loop
  nested more than three deep, or one over the same array as a loop around
  it, as Kizen's builder does. `kizen docs show automation` has a worked
  example.
- **`automations steps add` of a `loop` adds its `next_or_finish` and its
  item variable, as Kizen's builder does.** `steps remove` of a loop with an
  empty body removes its closer with it and keeps the steps after it.
- **Webhook trigger specs accept `auth_type`, `headers` and `secret`** (all
  four auth types), and **`automations get` shows each webhook's auth
  type**. See `kizen docs show automation`.
- **Automation specs can give a Call LLM step an MCP server's tools:**
  `mcp_server` (api_name or UUID), `run_tools_as` (a service account's name
  or UUID), `max_sequential_turns` and `tool_failure_policy`. Set the server
  and the account together; `--dry-run` refuses one without the other. A
  spec that leaves them out gets no server, so `update` detaches one attached
  in the UI. `update --dry-run` names those steps (`detaches_mcp_server=`),
  and `diff` shows the change.
- **`kizen mcp-servers`** lists, creates, updates and deletes MCP servers
  from a spec, checks tool names against the live catalogue, and shows a
  server's tools and change history.
- **`kizen service-accounts`** lists, creates, updates, deletes and shows
  the history of integration service accounts, with permission groups by
  name. API keys are never printed.

### Fixed

- **`automations diff` no longer reports Kizen's defaults as changes when a
  spec leaves them out.** An omitted `error_notification_email`,
  `deduplicate_array`, `array_separator` (on a static list source),
  `value_html` (on an `update_variable` source), or `description` on the
  steps and trigger Kizen gives a fixed one (`kizen docs show automation`
  lists them) is compared as the value Kizen stores for it. So is a null
  key in a top-level or `initialize_variable` variable definition. A spec
  that sets a different value still shows the change.
- **CLI writes no longer fail on automations with loops, and `show` renders
  loops.** `activate`, `deactivate`, `move`, `steps add|edit|remove` and
  `roundtrip --execute` failed with `HTTP 400: … step_loop must be provided
  for loop` on any automation with a loop, after a clean `--dry-run`. They
  now write it back unchanged. `--dry-run` catches a broken loop and names
  the step. `show` labels each loop with its array and item variables and
  puts its body under it. `steps add --parent <loop>` puts the new step at
  the head of the body, `steps add` builds an `exit_loop`, and
  `steps remove` refuses to leave a loop unclosed.
- **`automations update` no longer resets a webhook trigger's
  authentication to Kizen API auth when the spec leaves it out**, and
  `automations diff` no longer shows that reset. The trigger keeps its live
  auth, so its URL no longer changes under external callers. Set
  `auth_type` to change it.
- **Automations with an AI (Call LLM) step can be shown, diffed and edited
  again.** Since Kizen's 2026-10-26 release every such step carries two
  settings the CLI refused, so `show`, `diff`, `steps`, `activate`,
  `deactivate`, `move` and `roundtrip` stopped on any automation with one.
- **`automations update` from a spec no longer leaves an MCP-attached Call
  LLM step without its run-as account.** Kizen kept the server and dropped
  the account when a step's spec left both out, storing a step it then
  refuses to save.

## [0.3.0] — 2026-10-21

### Changed

- **Breaking: a step setting the CLI doesn't model now stops every verb that
  reads an automation back, instead of being dropped.** `activate`,
  `deactivate`, `move`, `steps add|edit|remove` and `roundtrip --execute`
  used to write the automation back without it; `show`, `steps get` and
  `diff` printed the automation without it. Each now fails with an
  `error:` naming the automation, the step or trigger and the setting, and
  nothing is written. Such an automation can't be edited through the CLI
  until the setting is supported.
- **Breaking: `objects create --api-name` is now optional, and a value Kizen
  won't produce exits 2.** Kizen derives an object's api_name from `--name`
  and refuses a supplied one, so the old flag was silently ignored and
  `--api-name invoice --name Invoices` built `invoices`. The error names the
  derived value and a `--name` that gives the one you wanted. The plan now
  shows `api_name (derived)`, refuses a display name a live object already
  has, and warns when Kizen will add a random suffix. The result line (and
  `--json`'s `message`) shows the api_name Kizen stored. An object spec's
  `api_name` is optional too.
- **Breaking: an automation variable's `data_type` must be one Kizen
  accepts.** `string`, `number`, `boolean`, `date`, `datetime`,
  `phone_number`, `email`, `uuid`, `employee` or `entity`. Anything else,
  such as `text`, `list` or `object`, is now a spec error at `--dry-run`.
  Before, the plan passed and Kizen answered the create with an HTTP 500.
  `steps add` and `steps edit` check it too. Unknown keys in a variable are
  rejected as well: `isArray` used to save a scalar variable.
- **Breaking: `automations start`, `roundtrip --execute`, `code test` and
  every `automations runs` verb except `pause` now y/N-confirm. Scripts must
  pass `--yes` or they exit 2.** Each of them runs live and can't be undone;
  `code test` runs in the same Lambda as a real `code_step` and its
  `kizen.api` calls can write. `roundtrip --execute` previews first and
  never prompts when validation fails. The run verbs show the run's
  automation and status before asking. `runs pause` still acts at once, so a
  run can be stopped fast. The run verbs gain `--json`.
- **Breaking: an automation spec key the planner doesn't read is now a plan
  error.** A step or trigger config block key that the CLI used to drop
  silently fails `automations create`/`update` and `steps add` before the
  plan renders, including under `--dry-run --json`, with a `plan error:`
  line naming the key and the keys that block does read. Before, the
  automation applied without it and reported success. For example,
  `create_related_entity`'s `fields_to_set` never reached Kizen. A spec that
  applied cleanly before can fail after upgrading: remove the key, or rename
  it to the one the error lists. Dead keys removed from the config models,
  so they now fail the same way: `owner`, `relationship_field_ref` and
  `relationship_field_id` on `create_related_entity`; `operands`, `operator`
  and `output` on `math_operator`; `update_mode` and `field_updates` on
  `modify_related_entities`; `field_ref` on `assign_team_member`;
  `entity_id_source` on `start_automation`; `email_template_name`,
  `email_template_id`, `relationship_field_ref` and `relationship_field_id`
  on `send_related_contact_email`; `activity_type_name` on the
  `activity_logged` trigger. `create_related_entity` now reads
  `target_object` as the target object, so `target_custom_object` no longer
  needs to repeat it.
- **Breaking: `create_related_entity`'s `field_values` is now a plan error
  on `automations create`/`update`, `steps add` and `steps edit`, and
  `target_object` is no longer required.** Kizen accepted `field_values`
  and stored nothing, so a spec that set it created the record without the
  values and reported success. To create a related record with values,
  create it empty and set them in a following `modify_related_entities`
  step. A block that names its object only with `target_custom_object`, as
  one copied from `steps get` does, now validates for `automations create`
  and `steps add`.
- **Breaking: an activity, form or survey field spec key the CLI doesn't
  read is now a spec error.** `activities create`, `activities fields
  create`, and `forms`/`surveys` `create` and `fields create` used to drop it
  silently, so a field written with the API's `"is_required": true` applied
  as optional. The error names the key. For the API's spellings
  (`is_required`, `is_read_only`, `is_hidden`, `display_name`,
  `phonenumber_options`) it also names the key to write instead.
  Custom-object field specs already rejected unknown keys, and now give the
  same hint. A type block that doesn't match `field_type`, such as
  `money_options` on a `text` field, is now rejected on these fields too. A
  spec that applied before can fail after upgrading: rename or remove the
  key.
- **Breaking: `records delete` is removed; `records archive` is the one way
  to remove records.** Kizen's delete was always an archive (same restorable
  state, same id), so the two commands did the same thing. `records archive`
  now takes one record UUID, or `--spec-file` / piped stdin with CSV or JSON
  rows that each have an `id`, the same shape as `records update`. Scripts
  that pass several positional ids need updating:

  | Before | After |
  |---|---|
  | `records delete <object> <uuid>` | `records archive <object> <uuid>` |
  | `records delete <object> <uuid> <uuid> …` | `records archive <object> --spec-file F` (or stdin) |
  | `records archive <object> <uuid> <uuid> …` | `records archive <object> --spec-file F` (or stdin) |

  `records delete` now exits 2 with a message naming `records archive`, and
  `records archive` with more than one positional id exits 2 pointing at
  `--spec-file`. `records list --output csv` output is a valid spec file; pass
  a `--limit` above the record count, since it defaults to 100.
- **Breaking: `smart-connectors start-flow --live` is now `--write-records`.**
  `--live` meant "write real records" here and "use the live script" on
  `pull` and `download-sample`. `start-flow --live` now stops with exit 2 and
  names the new flag. `pull` and `download-sample` take `--script live`
  instead. `--force` is split: `--overwrite` for local files (`pull`,
  `download-sample`, `executions download`), and `--ignore-blockers` for
  `send-webhook` and `start-flow`. The old spellings except
  `start-flow --live` still work, with a warning, and will be removed in a
  later release.
- **Each short flag and flag name now means one thing across the CLI.** `-o`
  is always `--output`, `-e` is always the profile, and `-g`/`--group` is
  always a permission group. The commands that used them for something else
  take a new spelling:

  | Before | After |
  |---|---|
  | `fields`/`activities fields`/`forms fields`/`surveys fields` `options add -o` | `--option` |
  | `smart-connectors create -o`, `seeds add -o`, `seeds remove -o` | `--object` |
  | `smart-connectors webhook-sample -e` | `--employee` |
  | `smart-connectors seeds add --group` / `-g` | `--filter-group` |
  | `code test --output name:type` | `--declare-output name:type` |
  | `smart-connectors run --dry-run` | `--skip-sql` |
  | `permissions group-create --from` | `--source-group` |
  | `permissions group --fields` | `--field-permissions` |
  | `smart-connectors activate --status inactive` | `smart-connectors deactivate` |

  `activate --status` no longer appears in `--help`; `activate` sets
  `operational`. The old spellings still work, with a warning on stderr, and
  will be removed in a later release.
- **`records archive` batches its requests and triggers no Kizen emails.** It
  used to send one request per id, and each one emailed you: archiving 3,000
  records meant 3,000 requests and 3,000 emails. It now sends up to 500 ids
  per request with Kizen's email notification turned off, so the same job is
  6 requests and no email. The result reports how many ids Kizen accepted,
  which counts ids sent, not records newly archived.
- **Breaking: `smart-connectors executions` is now a command group, like
  `automations runs`.** Scripts that call the old flat forms need updating:

  | Before | After |
  |---|---|
  | `smart-connectors executions <connector>` | `smart-connectors executions list <connector>` |
  | `smart-connectors execution-sql <connector> <eid>` | `smart-connectors executions sql <connector> <eid>` |

  The old forms are removed, not aliased. `executions <connector>` now exits
  2 with a message naming `executions list <connector>`. `executions list`
  takes the same options and prints the same columns, CSV, and JSON as the
  old command. `start-flow` and `send-webhook` hints point at the new
  commands.
- **The tool is now called Kizen Admin CLI.** `kizen --help`, the README,
  `CONTRIBUTING.md`, and the bundled reference docs all say "Kizen Admin CLI"
  where they said "Kizen Builder", and the repository URLs point at
  `kizen/kizen-admin-cli`. The command is still `kizen` and the installed
  package is still `kizen_builder`, so nothing about invoking or importing
  the tool changes.
- **`smart-connectors set-input` can replace a connector's reference file.**
  It used to refuse, calling the swap a Kizen platform bug. It wasn't: the
  CLI started sample generation without the connector's file id, so the
  script stayed pinned to the first file. `generate-sample` now sends it. A
  replace keeps your draft SQL, regenerates only the config (`--template-sql`
  takes the generated script instead), names any input table the new file
  renamed, and runs the output sample, exiting 1 if that fails.
  **If you passed `--force`, the result is different.** The flag is still
  accepted but has no effect, and a replace no longer does what `--force`
  used to: it keeps the draft SQL instead of writing the template SQL, waits
  for the output sample (up to 300 s), and exits 1 if the sample fails —
  which it will if the kept SQL still reads the old `input.<file>_csv`
  table. To get the old result, pass `--template-sql` instead, and expect
  exit 1 when the sample fails.
- **`smart-connectors push --publish` runs the output sample itself.** It
  writes the SQL, runs the sample on the connector's file, waits for it (up
  to 300 s), and publishes only if it succeeds. It used to check the draft's
  existing sample instead. That check refused every draft a previous publish
  had just forked, and let an edited draft through on a sample of its old SQL.
  If the sample fails or times out, `push --publish` exits 1 with nothing
  published; the draft keeps your SQL. After a publish, `push` moves the
  pull marker onto the new draft the server forks, so the next `push` from
  the same directory works without a re-pull. The success line now says
  "script published — live runs now use it" and shows the connector's status,
  instead of "connector is now live". Plain `push` is unchanged.
- **`smart-connectors activate` and `deactivate` set only `operational` and
  `inactive`**, the only two statuses an update can set. `setup` and
  `need_attention` used to reach the server and 400. The preview also warns
  when the connector has no execution variables, which the server requires.

- **`smart-connectors generate-sample` reports the tables its sample actually
  holds.** The `output tables` line now comes from the sample zip the run just
  produced, with row and column counts (`contacts (4 rows, 12 cols)`), rather
  than from the connector's recognized scopes, which can be stale and made a
  working SQL change look broken. When the two disagree, a yellow line names
  both and notes that `configure-flow` validates against the recognized scopes,
  which refresh on `push --publish`. `--json` gains `outputs`, `sample_file` and
  `warnings`; `scopes` is unchanged. A sample that can't be downloaded or read
  is a warning, not a failure.
- **`smart-connectors seeds add` no longer requires `--filter-group`, and
  leaving it out seeds every record of the object.** That's the safe default:
  a segment seed makes records outside the segment read as "not found" to the
  SQL, so a match-or-create connector re-creates them on every run. When you
  do pass `--filter-group`, the preview now warns (without blocking) if the
  segment covers fewer records than the object has, e.g. "covers 5 of 7
  records". `seeds list` shows such a seed's filter group as `all records`
  instead of `—`, and `pull` now exports its rows instead of warning you to
  hand-author the file. The preview's `fields` line now says `kizen_id only`
  when a new seed has no `--field`, which is what the server actually exposes;
  it used to claim "all seedable".
- **A condition step with no rules now fails at `--dry-run`, naming the
  step.** That covers an empty `filter_config` query, a rule group with no
  `filters`, `step_condition: {}`, and an `in_group`/`not_in_group` with no
  `group_ids`, in `automations create`/`update`/`diff` specs and in `steps add`
  and `steps edit`. Kizen accepts an empty filter and then shows an error on
  the step in the UI, and a group condition with no groups has nothing to
  test. Reading and editing a live automation that already carries one
  still works, so `steps edit` can fix it.
- **A `call_llm` step that sets `data_type` is now rejected at plan time.**
  Kizen accepted the key and discarded it, so the step was saved without it.
- **A step's plan error from an automation spec now starts with `step
  '<key>': `**, e.g. `step 'run_script': code_step input …`.
- **A spec with `custom_object_ids` is a plan error on `activities create`
  and `update`; use `selected_object_ids`.** The key was never sent to
  anything that honoured it. `activities get --json` shows the server's
  `associated_objects` (with each object's `is_required`) in place of a
  `selected_objects` key that was always empty.
- **`records set-field` takes `--field api_name=value`**, the same shape as
  `records create|update|upsert`. The old `--field <api_name> --value <value>`
  still works and prints a deprecation warning on stderr. Exactly one
  `--field` is accepted; use `records update --spec-file` for several.
- **Reads retry on a dropped connection and on HTTP 429, 502, 503 or 504.**
  Each GET gets up to two retries, 1 s and then 2 s apart, or the server's
  `Retry-After` up to 10 s. A request whose connection never opened is
  retried for every method. A write is never retried once it was sent. A
  write that hits a timeout, a dropped connection or a 502/503/504 now says
  the server may have applied it and to read live state before retrying,
  where before it read as a plain network error. File downloads get the same
  retry, and their errors now carry the server's message and the `kizen
  init` hint on a 401.
- **An `assign_team_member` step missing a key its `type` needs now fails at
  `--dry-run`, naming the key and the object it lives on.** That covers
  `automations create`/`update` specs and `steps add`/`steps edit`.
  `related_team_selector_field` needs both `related_field_id` (the hop on
  this object) and `field_id` (the selector on the far object). A hop that
  isn't a single-value relationship field on `target_object`, such as the
  far object's selector, is rejected too. Kizen 400s these at apply, and its
  message for a wrong hop names the field you passed rather than the one it
  wanted. A passing check doesn't
  mean a run assigns anyone: `kizen docs show automation` lists the types
  that report `completed` without changing `owner`.

### Added

- **`kizen` can run under app-builder with no profile.**
  When `KIZEN_AUTH_HELPER` is set, the environment comes from
  `KIZEN_BASE_URL`, `KIZEN_BUSINESS_ID` and `KIZEN_USER_ID`, and every request
  authenticates with a Bearer token printed by the helper command, refreshed
  once on a 401. `~/.config/kizen/credentials.toml` isn't read, and a pinned
  directory still refuses a different `business_id`. In this mode `kizen
  init`, `kizen envs list` and `kizen upgrade` refuse, and `kizen upgrade
  --check` says the installation is managed by app-builder and exits 0.
  Profile mode is unchanged. `kizen docs show operating` has the variable
  contract.

- **`activities duplicate <activity>`** copies an activity type, and
  **`dashboards duplicate <dashboard>`** copies a dashboard with its
  dashlets. `--name` names the copy, and `dashboards duplicate` also takes
  `--api-name`. Without them, Kizen names the copy `<name> (copy #N)`. A
  dashboard copy keeps the source's sharing, which Kizen would otherwise
  empty so only you could see it, and is unpublished; publish it with
  `dashboards update`.
- **Automation specs can set `record_source` and `record_source_variables`
  on `modify_related_entities`**, to modify the records held in entity
  variables rather than reached through a relationship hop, **and
  `html_note` on `schedule_activity`.**
- **Specs can author the `email_received` trigger and goal trigger.** Set
  `trigger_type: email_received` at the top level or in a goal's `triggers`,
  with an optional `trigger_email_received_from_contact: {receiving_inbox,
  selected_integrated_inboxes}`. `receiving_inbox` defaults to `any`;
  `selected_integrated_inboxes` takes inbox UUIDs. Contact automations only.
- **Automation specs can author `plugin_code_step` steps**, and automations
  that contain them update, diff and round-trip. Name the plugin by its
  installed api_name. There's no plugin app id. Inputs and outputs take the
  `code_step` shapes, and an input can also be `business_plugin_config`
  (the plugin's install config, per Kizen's 2026-10-13 release; run-time
  delivery not confirmed live). `show`, `roundtrip` and `steps`
  now print a live plugin step in the same shape a spec takes.
- **`team update`** assigns and removes team members' roles (`--role`
  replaces the set; `--add-role`/`--remove-role` change one at a time), with
  the usual dry-run and confirmation. It refuses to remove the last Admin.
- **Extraction and transcription steps can read their file from a related
  record or an automation variable.** `file_content_extraction` and
  `audio_transcription` take `input_value_source` as an alternative to
  `input_field_ref`: `{type: related_object_field, relationship_field,
  field}` or `{type: automation_variable, variable}`, with dotted
  `object.field` refs resolved. `steps get` prints it in the same shape. Set
  one or the other: a step with both, or neither, is a plan error. The hop
  must be a single-valued relationship. The Kizen UI can't open an
  automation that uses one of these sources yet.
- **Condition steps can compare a field to an array variable (`"variable":
  "<name>"` in a filter spec).** `{"field": "status", "op": "is_any_of",
  "variable": "allowed_statuses"}` compiles to the rule the Kizen UI writes
  for its "Variable" option, and the step opens in the UI editor. It is
  accepted on dropdown, checkboxes, team-member and relationship fields, with
  `is_any_of` or `not_any_of`. In a test run a dropdown rule matched with the
  array holding either option names or option UUIDs; the other field types
  were not run. The variable must be declared in the same automation, by
  `initialize_variable` or as a `search_records` destination, and be a kind
  the UI offers for that field; anything else is a plan error naming the
  step. Contacts automations and other filters (`search_records`,
  `records list --filter`, filter groups, dashlets) reject `"variable"`.
  `kizen docs show filters` lists the field types and variable kinds.
- **`update_variable` specs take `value_resolution`** (`add_only`,
  `overwrite`, `overwrite_except_null`), Kizen's 2026-10-13 option for how
  an update combines with an array variable's current value. Invalid values
  are a plan error. So are `array_aggregation_mode` values other than
  `add_all`/`add_first_non_blank`, which used to reach the server unchecked.
  `value_resolution` on an `initialize_variable` step is now a plan error
  too: Kizen accepted it there and silently dropped it. `kizen docs show
  automation` has what each value does. It works on array variables only,
  and setting it on a variable the automation defines as scalar is a plan
  error, in a spec and in `steps add`/`steps edit`.
  The builder UI doesn't show the option yet.
- **Automation specs can build branch groups, parallel branches and skipped
  conditions.** Two new step types, `branch` and `merge_branches`, and three
  step fields: `is_branch_group_initiator`, `continue_with_branch` and
  `error_notification_severity_level`. `create`, `update` and `diff
  --spec-file` now check the branch-group rules at `--dry-run`, so a merged
  condition with no merge step fails before anything is sent. A step that fans
  out to parallel children without a `branch` step gets a warning in the plan
  preview. Existing valid specs build exactly as before. One that the server
  would reject (a misplaced `initialize_variable`, a go_to to one, duplicate
  step ids) now fails at plan rather than with a 400.
- **`kizen records import <object>`** loads a CSV or JSON spec as one
  server-side job through Kizen's CSV uploader. A per-row `records upsert`
  handles about 2.6 rows/s. An import handles about 25 rows/s when it creates
  records and about 100 rows/s when it updates them. `--mode
  create|upsert|update` picks the behavior. Update matches on an `id` column
  when there is one. An existing `records upsert` spec imports unchanged. The
  server keeps a record even when a cell fails, and it reports the row as a
  success. The command reads the job's failure report, lists those rows, and
  exits 1. In upsert and update modes, a row that matches an archived record
  unarchives it, and the plan preview says so. `kizen docs show records`
  covers matching, blank-cell handling, and value formats.
- **`smart-connectors deactivate <connector>`** sets a connector `inactive`,
  with the same preview, `--dry-run`, `--yes`, and `--json` as `activate`.
  Edits and dry runs still work while inactive, and `activate` brings it back
  with nothing re-done. `kizen docs show smart-connectors` gains a Lifecycle
  section: which verbs need which status, and how to edit a live connector.
- **`kizen smart-connectors executions get <connector> <eid>`** shows one run:
  status, trigger, who started it, the **full** executor error, a step table
  with valid/invalid/total record counts per stage and scope, and which of
  its three files exist. `--json` emits the run as the API returns it, with
  `started_by` flattened to a name. Kizen has no single-execution endpoint,
  so this reads the executions list filtered to that id. `start-flow` now
  prints this command for the run it queued.
- **`kizen smart-connectors executions download <connector> <eid>`** saves a
  run's files without the web UI. `--file report` (the default) is the
  `.xlsx` results workbook, the only place the per-row errors and warnings
  behind a partial success appear. `--file output` is the zip of SQL-output
  CSVs, and `--file input` is the file the run consumed. It writes to `--out`
  or `./<server filename>`, refuses to overwrite without `--overwrite`, and
  exits 1 without writing when the run has no such file (a failed run has no
  report or output zip).
- **`kizen smart-connectors download-sample <connector>`** saves a script's
  output-sample zip (one `<scope>.csv` per output table) without the web UI.
  It takes the latest draft by default, `--script live` for the live script,
  or `--script <id>`, writes to `--out` or `./<server filename>`, and refuses
  to overwrite an existing file without `--overwrite`.

- **Email template `text` blocks are now authored as structured paragraphs,
  not raw HTML — and can carry inline merge fields.** `TextBlockDef.html` is
  removed (a lingering `html` key on a `text` block now fails spec
  validation, naming `paragraphs` as the expected field); each paragraph is
  `{text, size, bold, color, link, align}`. The emitter renders that list
  into the exact canonical markup Kizen's own rich-text editor normalises
  **to** on save (`<p data-line-height="default" style="line-height:
  1.25;">` + `<span style="font-size: Npx;">` + `<strong>` + `<a
  rel="noopener noreferrer nofollow">`), so a template built from a spec no
  longer loses its styling the first time a human opens and saves it in the
  builder — previously, 7 of 9 raw-HTML text blocks in a real template were
  silently rewritten by the builder's own save.

  A paragraph's `text` may also contain `{{ namespace.field }}` merge-field
  tokens — the same syntax automation notify steps already use — rendered
  inline into Kizen's `<span class="kzn-merge-field">` wrapper via the
  shared `tools/merge_fields.py`. `automation_variable.*` tokens are
  rejected at spec-validation time: that namespace only exists inside an
  automation-scoped message, not a portable library template. Under
  `messages templates craft-config`/`--dry-run` (no live calls), every
  namespace still gets a best-effort label, but `data-merge-field-objectname`
  is omitted for custom-object namespaces — there's no live object lookup to
  answer it offline, the same class of preview-vs-real divergence
  `craft-config` already documents for Image blocks.
- **`kizen init` shows the Kizen logo banner before the setup prompts**, when
  run in a real terminal wide and tall enough for it (a compact wordmark or
  a plain tagline show instead on a smaller one). Piped input, `--help`, and
  other non-interactive invocations print nothing new — the banner is gated
  on the same terminal-detection signal the rest of the CLI already relies
  on.
- **`kizen team get <id|name|email>` — the first link in `person -> role ->
  group -> control` is now discoverable from the CLI.** Previously the only
  team-member lookup, `team search`, went through `/api/team/typeahead`,
  which has no role field at all — answering "which role does this person
  have" meant reading it out of the Kizen UI by hand. `team get` resolves a
  team member (by UUID directly, or by a case-insensitive name/email match
  against `team search`, falling back to the single result if nothing
  matches exactly) and shows their role(s) by name, via `GET /api/team/{id}`
  cross-referenced against `GET /api/role` (the retrieve endpoint's `roles`
  field is bare UUIDs, not expanded objects — confirmed live). `team
  search`'s existing output is unchanged. Name/email resolution shares its
  matching logic with the webhook sample tool's team-member lookup
  (`tools/team.team_member_candidates`).

- **`kizen messages templates get/clone/update/delete` — the email-template
  surface can now be read and written, not just listed.** `list` only ever
  returned summary fields, so there was no way to see a template's body at
  all; `get` shows it (`--raw` dumps the full payload, the starting point for
  building a new one).

  The thing to know about this surface: a template stores the editable
  `craft_json` tree **and** the compiled `content` HTML that actually gets
  sent, and the server compiles neither from the other — confirmed live by
  PATCHing a modified `craft_json` alone and reading `content` back
  byte-identical. Writing one without the other leaves the builder showing one
  email while recipients receive another, silently. So `get` reports two drift
  checks — `structure coupled` (every `Section`/`Row` node has its matching
  `section-<nodeId>` class in the HTML) and `text in sync` (every `Text`
  node's copy actually appears there) — and `clone` always copies both fields
  together, which makes it the safe way to branch a design built in the
  builder UI.

  Generating a template from a spec file is still not wired; see `kizen docs
  show email-templates`.

- **`kizen messages templates create --spec-file <f>` builds a complete email
  template — `craft_json` and the compiled, Outlook-safe `content` HTML —
  from one declarative spec.** `update <tmpl> --spec-file <f>` rewrites an
  existing template the same way, as an alternative to its existing
  field-level `--craft-json-file`/`--content-file` PATCH path. Both fields
  come from one pass over one node tree, so a spec can never describe one
  without the other — no flag and no spec key accepts a raw `craft_json` or
  `content` value.

  A spec's rows pick one of 4 column layouts by name (`1 Column`, `2
  Columns`, `2 Columns (1/3 and 2/3)`, `2 Columns (2/3 and 1/3)`) and cells
  hold `text`/`image`/`button`/`divider` blocks — both closed sets, so an
  unsupported layout or block kind is a clear error, never a silent partial
  template. An `image` block names a local PNG/JPEG file; it's uploaded
  (`source="public_image"`, publicly readable so recipients can load it) and
  its real pixel dimensions are read from the file's own header bytes — no
  new dependency. `--dry-run` resolves images offline instead of uploading,
  so it never writes. `messages templates craft-config` previews the
  `{craft_json, content}` pair offline, with `--out-html` to drop the
  compiled body somewhere a browser (or Outlook) can open it.

  A real test send opened in Outlook is still the only way to confirm actual
  rendering — nothing offline can substitute for that.

- **Email template specs can now set the layout knobs a designed newsletter
  needs — `Section`/`Row` width and padding, `Divider` thickness, `Button`
  corner radius/padding/alignment — instead of every template landing at
  this emitter's fixed defaults.** `sections[].max_width`/`container_width`/
  `padding` and `sections[].rows[].width`/`container_width`/`padding` set
  `Section`/`Row` props directly; `padding` is four independent
  `{top, right, bottom, left}` strings, matching the wire format's four
  independent `containerPadding*` keys rather than a lossy CSS-style
  shorthand. `button` blocks gain `border_radius`/`padding_left`/
  `padding_right`/`alignment`; `divider` blocks gain `size`. Every new field
  defaults to this emitter's exact pre-existing hardcoded value, so a spec
  that sets none of them produces the same output as before this change.
  The compiled `content` HTML's row widths now track these same values too
  (previously frozen at a hardcoded 880px regardless of what the spec set —
  a real `craft_json`/`content` divergence, the exact failure this whole
  surface exists to prevent), `content` now carries `Section`/`Row`
  padding at all (previously absent entirely, on every template — text
  always rendered flush against the canvas edge regardless of what
  `craft_json` said), `content`'s `Button` markup now carries `align`
  (previously every button rendered left-aligned regardless of the spec's
  `alignment`), and a centered `Image` (`position: "center"`, the only
  value this surface sets) now actually renders centered in `content`
  instead of flush left.
- **`kizen permissions group-update <group> --settings-file <f>`** raises or
  lowers object/field/section controls on an *existing* permission group —
  the same op shapes `group-create --settings-file` already accepts, now a
  second consumer. Dry-run shows a `change` (current -> target) per op, read
  from the live group. Object/field ops that target an object the group has
  no entry for **add it at `none` and cannot raise it** (confirmed live: the
  server silently corrects the requested level and reports it in the
  response). Both `group-update` and `group-create --settings-file` catch
  this in two ways: an `object`-op `level` outside the control's own
  `allowed_access` (e.g. `associated_records: none`, which the server would
  silently clamp to `view`) is rejected up front with a `PlanError`; and a
  mismatch that survives that check because a *legal* value still got
  adjusted by a cross-field rule (e.g. `associated_records >= all_records`)
  is reported as an `adjusted` op with a plain-language message — not a
  failure, since the server applied a value the design already delegates to
  it — while a mismatch on a control that had **no entry at all** at plan
  time (the fresh-insert case above) still surfaces as `failed`. See
  `docs/specs/permission-group.md`.
- **`activities create --object`** associates the new type with objects by
  api_name or UUID (repeatable), as `activities update --object` already
  did.

### Fixed

- **`forms`/`surveys update` and `set-ui` no longer delete fields.** Kizen
  deletes every field that isn't placed on a page whenever a form is saved,
  so updating a form with no layout yet emptied it, and a partial `set-ui`
  dropped the fields it left out. Both now stop before writing and name the
  fields; place them with `set-ui` or remove them with `fields delete`.
- **`forms`/`surveys duplicate --name` was ignored by the server and the
  copy kept the `(copy #N)` name; the name is now applied.** The preview
  said the copy would get the name, and `--help` said the default was
  `Copy of <name>`; both now match what Kizen does. Kizen deletes every
  field not placed on a `form_ui` page whenever a form is updated, so
  `--name` now refuses a source with an unplaced field, or with no pages,
  and names the fields: duplicate without `--name`, place every field with
  `set-ui`, then rename the copy with `update`.
- **Automation field refs that were sent as literal strings or dropped now
  resolve to the field's UUID.** `create_related_entity`'s
  `context_entity_field` and `start_automation`'s `relationship_field_ids`
  sent an `"object.field"` ref to Kizen as-is, which it rejected. A bare
  field name in a `field_updated` or `on_or_around_date` trigger's
  `field_ref`, top-level or in a goal, was dropped without an error, so the
  trigger saved with no field. A bare name now resolves against the
  automation's `target_object`, and is a plan error when there is none.
- **`fields update` can no longer match a deleted field.** A deleted field
  that shared the api_name could be picked over the live one, and deleted
  fields were listed under `Available:`.
- **Updating a custom-object or activity field's description to its current
  value plans as `skip`, not `update`.** The CLI never read the live
  description, so any description counted as a change. Forms and surveys
  still always update it: their field reads carry no description.
- **Auth and server errors are no longer reported as "not found".** Forms,
  surveys, activities and object lookups turned any API error, such as a 401
  or a 500, into "not found"; only a 404 does that now, and anything else
  shows as itself. Role and permission-group updates and deletes now report
  a 404 as `role '<id>' not found` instead of a raw HTTP error.
- **`activate`, `deactivate`, `move`, `steps` and `roundtrip --execute` no
  longer clear a Schedule Activity step's HTML note, and no longer fail with
  HTTP 400 on a Modify Related Records step that reads its records from a
  variable.** Each of them re-saves the whole automation, and the re-save
  dropped both settings.
- **`automations steps edit` refuses a config-block key the step type doesn't
  read, as `steps add` already did.** It used to drop the key and report
  success.
- **`automations steps edit` and `steps add` no longer fail with HTTP 400 on a
  Schedule Activity step copied from `steps get`.** The re-save sent each
  associated object as `null`. An `association_configs` entry in a spec can
  now give `custom_object_id`, and an entry that names no object is a plan
  error.
- **`objects delete` works on an object that still has records.** It used to
  show a plan and then fail with a 400 from Kizen. It now archives the records
  first, 500 per request with Kizen's email off, then deletes the object.
  Built-in objects such as Contacts are refused before anything is planned.
- **`code test` no longer reports a network error for a script that runs
  longer than 30 seconds.** The script kept running and its `kizen.api`
  writes landed, so rerunning it wrote twice. The command now waits up to 2
  minutes. The server ends a run at about 55 seconds, so a long script now
  reports the server's own `Task timed out after 55.00 seconds`.
- **`automations runs view`, `runs logs` and `automations start --show-logs`
  now show every step of a long run.** Before, they read only the first page
  of its history, so a run with more than 100 history rows lost the rest.
- **`steps add` prints a bad step spec as `spec error:` lines** instead of
  `error: internal: ValidationError` and a debug hint. A spec key containing
  `[` no longer crashes the `spec error:` line either.
- **The README's setup instructions match the CLI.** Scripted `kizen init`
  needs `--base-url`; the `connectors` install line no longer assumes a clone;
  a stale warning that step ids rotate on every update is gone.
- **The variable-condition docs no longer call `client_tag_field_id` a
  constant.** It varies by business. The docs say where to get it.
- **`kizen init` no longer prints the stored API key when it re-prompts for an
  existing profile.** The prompt showed the key as its default, so it landed in
  scrollback, screen shares and recordings. It now reads `API_KEY (Enter keeps
  the stored key):`, and pressing Enter still keeps it.

- **`activate`, `deactivate`, `move`, `steps` and `roundtrip --execute` no
  longer fail with HTTP 400 on automations with an Email Received trigger or
  goal.** They sent the trigger's config under the wrong key, so the
  automation could only be edited in the UI.
- **`activate`, `deactivate`, `move`, `steps add|edit|remove` and `roundtrip
  --execute` no longer fail with HTTP 400** on an automation whose extraction
  or transcription step reads from a related record or a variable. Each of
  them re-saves the whole automation, and the re-save dropped the step's
  input.

- **`smart-connectors seeds add` and `seeds remove` keep a seed's fields when
  they re-save it.** Adding a seed for an object the connector already seeds,
  without `--field`, used to narrow it to `kizen_id`; it now keeps the columns
  the seed exposes (the preview says `kept from the current seed`). And
  changing one seed no longer narrows another seed that exposes every field of
  its object to `kizen_id`. When a re-save does drop columns, because
  `--field` leaves some out, a field was deleted, or the seed isn't in the
  script yet, the preview names them in a yellow `!` line.

- **Roles and permission groups are read past the first page.** Dashboards and
  saved views created without explicit sharing could miss the Admin role in a
  business with many roles and be rejected. `roles list`, `permissions groups`,
  `team get`, and the already-exists checks in role and group creation now see
  every role and group.

- **`credentials.toml` is never briefly readable by other users, and an
  interrupted `kizen init` no longer erases stored profiles.** The file is
  written to a private temp file and swapped into place.

- **`messages create` and `templates clone` refuse a template with no compiled
  content at plan time instead of failing with a bare 400 on apply.** A
  template whose `content` is blank is now refused with its name, id and the
  two ways to fix it.

- **User mistakes and API refusals end with one `error:` line, not a
  traceback.** This covers a missing or unreadable input file, malformed JSON,
  a missing profile and an API error. An unreadable input file exits 2, like
  malformed JSON. The line names the flag
  and the file (`error: --spec-file x.json: No such file or directory`), and
  malformed JSON reads `error: <flag> <path>: invalid JSON: …` in place of the
  old `error parsing … JSON:` wordings. A server message containing `[/…]` no
  longer crashes the smart-connector error output.

- **An unexpected failure prints one `error: internal: …` line and exits 1.**
  Set `KIZEN_DEBUG=1` to see its traceback instead.

- **`kizen apply` writes only to the business a plan was built for.** It used
  to refuse nothing: a plan saved in one folder and replayed from another was
  written to whatever environment the second folder resolved to, while the
  output named the first. A plan now records its `business_id`, and `apply`
  refuses (exit 2, before the confirm prompt) one built for another business.
  Plans saved before this change carry no `business_id` and are matched by
  profile name, with a warning. A plan piped on stdin now needs `--yes`
  instead of ending in a bare `Aborted.`. A plan saved by this version won't
  parse on an older CLI.

- **Specs accept every api_name Kizen itself produces.** An api_name that
  started with a digit or underscore (`1099_forms`), or that carried Kizen's
  mixed-case collision suffix (`employee_m7SZCzg3`), failed spec validation, so
  `apply` and any spec naming that object as a `target_object` were refused.
  The rule is now letters, digits and underscores only.

- **CLI writes no longer fail on automations with merged branches or skipped
  conditions, and no longer reset step severity.** `roundtrip`, `steps
  add/edit/remove`, `activate`, `deactivate` and `automations move` used to
  fail with HTTP 400 on any automation with a merged condition, goal or Branch
  card, or with a skipped condition or goal. They also silently reset each
  step's error-notification severity to `inherit`. `--dry-run` now flags a
  broken branch group before anything is written. When the server rejects a
  write with a bare list of messages, the CLI prints them instead of just
  `PUT … failed`.

- **Re-running `smart-connectors configure-flow` updates the connector in place.**
  It used to recreate every execution variable, which silently deleted every
  matching and mapping rule that referenced one, and then fail with `An
  execution variable with this name already exists` before it could rebuild
  them. It now sends live variables, load steps and exposed variables back by
  id, so a re-run changes only what the spec changed. A live load step the spec
  no longer lists is deleted, and the plan lists which load steps it will
  update, create and delete, in place of "replacing N existing load step(s)".
  Dropped variables are removed last, and a step's UI-picked automations are
  kept. An exposed-variable name another live step already holds, a variable
  named like a live exposed one, two load steps with one `order`, and a
  reference to a variable that won't exist after the save are now refused at
  plan time instead of failing partway through.
- **A `configure-flow` save that fails partway now says what state it left.**
  If a write fails after an earlier one succeeded, the command re-reads the
  connector and prints which write failed, each load step's state and rule
  counts before, now and in the spec as the re-read shows them, and whether the
  connector is live in that state (JSON with `--json`). Re-running the spec is
  safe.
- **The `permission-group` doc's `section` op example now works.** It showed
  `{"section_key": "automations", "value": true}`, which matches no section
  and crashed `group-update`. The example now uses a real wire key
  (`homepages_section`) with its complete section dict, and the op table
  says a `section` op replaces the whole section. The doc also notes that a
  disabled `automations_section` reads back as just `{"enabled": false}`.
- **A `section` op whose `value` is not a dict is now a `PlanError`**, on
  both `permissions group-create --settings-file` and `group-update`, naming
  the op's index and the expected shape. `group-update` used to fail with an
  `AttributeError` traceback, and `group-create` sent the bad value to the
  server.
- **`smart-connectors push` no longer crashes on bracketed SQL, and code,
  logs and errors print in full.** A changed SQL line containing something
  like `[/.-]` made `push` (with or without `--dry-run`/`--json`) exit 1 with
  a `MarkupError` before showing the diff. The same parsing silently deleted
  anything shaped like `[word]` from text the CLI prints but didn't write:
  `row[field]` in a code_step diff showed as `row`, the step status in
  `automations start --wait` (`[completed]`, `[failed]`) never appeared, and
  server or runner error messages could crash the error handler itself.
  Emoji shortcodes were swapped in too, so an IPv6 address like
  `2001:db8:ab:cd::1` lost its `:cd:`. SQL, code_step values in diffs, run
  logs and tracebacks, `code test` output and HTTP bodies, errors reported
  through the shared `error:` handler, and the `run failed:`, `SQL error:`
  and `plan error:` lines now print character for character, and long SQL,
  JSON and log lines are no longer hard-wrapped at 220 columns. Table cells
  are unchanged.

- **Compiled email `content` no longer diverges from what Kizen's own
  builder produces for the same layout.** Every recipient's email now
  carries a real `font-family` for body text (`Root.props.fontFamily`,
  via the same `kizen-text-styles` wrapper class/`<style>` rules Kizen's
  own compiler uses) — previously `content` carried no `font-family` at
  all, so any template without hand-inlined font styles rendered in the
  client's serif fallback on every send. Also fixed: the missing
  `.moz-text-html` rule (Gecko-based clients like Thunderbird key
  column-stacking behaviour off it), the missing MJML reset block, a
  hardcoded `480px` mobile breakpoint that now reads
  `Root.props.mobileBreak`, a dropped `<body>` background colour, and
  `Section.container_width` now reaching `content` via an outer
  background-table wrapper (previously `craft_json`-only, deferred from
  the layout-knobs change above). `Image` blocks gain a genuine
  full-bleed auto-sizing mode — omitting `width` in an `image` spec block
  now sizes the image to its parent Section's `containerWidth` (capped at
  its own natural width by a per-image CSS rule) instead of silently
  defaulting to a fixed 150px — and their compiled markup now matches
  Kizen's own attribute/style set exactly (`data-natural-width`/
  `data-natural-height`, confirmed unused anywhere in this repo, are
  gone). Finally, a float-formatting artifact that printed
  `880.0px`-style widths in the compiled CSS (or any other row whose
  computed width happened to land on a whole number) now prints `880px`.
  Every fix was checked against Kizen's real compiled `content` for the
  same layout, not inferred from `craft_json` alone — see `kizen docs
  show email-templates`.
- **`change_field_value.fields_to_clear` and `start_automation.
  automation_variable_overrides` now survive `activate`/`deactivate`,
  `steps add|edit|remove`, and `roundtrip --execute`.** Both are
  expand-on-read keys: GET returns full objects, but write dialect wants
  something narrower, and the translator was handing the read shape straight
  back to PUT. Previously any automation containing either key 400'd on
  every one of those verbs — including on steps nobody touched, since a PUT
  is a full replace — so `automations activate` (the flow `automation.md`
  explicitly recommends) could not complete on such an automation.
  `fields_to_clear` now collapses to bare field UUIDs.
  `automation_variable_overrides` now collapses into the write dialect's
  grouped-by-target-automation shape, narrowing each reference the write
  dialect expects: field references (`context_entity_field`,
  `relationship_field`, `related_record_field`,
  `automation_entity_variable_field`) collapse to bare UUIDs,
  variable references (`variable_to_override`, `automation_variable`,
  `automation_entity_variable`) to bare names, and `specific_value` passes
  through as-is. An earlier build of this fix carried through only two of
  those and silently dropped the override's value whenever `value_source`
  was `specific_value` — confirmed live against a real `boolean`-typed
  override, which collapsed to a payload missing its value entirely while
  `roundtrip` still reported clean.

  Every value key present on an override is carried across, whether or not
  this release has seen its `value_source` before, so an automation that
  uses one stays editable: `activate`, `deactivate` and `steps` all PUT the
  whole automation back, and a step nobody touched has to survive the trip.
  `automations roundtrip` (without `--execute`) now also says plainly that
  its validation is client-side only and does not prove the PUT will
  succeed, rather than reporting "translated + validated" unqualified.

- **Automation email/text merge-field markup now matches what Kizen's builder
  UI actually writes**, fixing three divergences in the `notify_member_via_email`/
  `_via_text`, `call_llm`, and `file_content_extraction` steps' derived HTML:
  - A `{{ ns.field.field }}`-shaped multi-segment relationship-hop token (a
    real one, `custom_objects.primary_document_record.id`, is captured in
    this repo's own fixtures) previously failed to match the merge-field
    regex at all and rendered as literal, unconverted `{{ ... }}` braces in
    the recipient's message. The token grammar now accepts one or more
    dot-separated segments.
  - A real custom-object namespace (e.g. a related record's own object
    api_name) now gets `data-merge-field-objectname` holding that object's
    display name, matching every custom-object merge field Kizen's UI has
    ever been observed to write. Previously this attribute was never emitted
    at all.
  - Fallback labels for `team_member`/`business` are now Kizen's real
    stored field display names. The email builder's Business and Team Member
    merge-field pickers were captured in full — all 17 entries, matching the
    picker counts exactly — so these are pinned, verified values rather than
    guesses (e.g. `business.postal_code` -> "Business Zip/Postal Code" and
    `business.reply_to_email` -> "Business Notification Email", neither
    reachable from the api_name by any transform). A token outside those
    picker lists now at least keeps its namespace prefix;
    `automation_variable.<name>` now keeps the variable name literal, since
    Kizen never title-cases those. (`automation_history` labels turned out
    to vary by containing automation rather than being fixed per field, so
    they still fall back to a title-cased guess rather than a pinned
    value.) The rules are consolidated in a new `tools/merge_fields.py`,
    shared with a future email-template emitter instead of being
    re-derived.

- **`kizen upgrade --check` can now find a release tag from a `uv tool
  install`/`pipx`/direct-VCS install, not just an editable checkout.**
  Previously any non-checkout install shape skipped straight to the
  unimplemented package-index seam and always reported "no distribution
  channel is configured for this install" — true or not, and regardless of
  whether a release existed upstream. `Install` now carries the bare git URL
  from `direct_url.json` (`repo_url`) when one is known for these shapes, and
  the check runs the same `git ls-remote --tags` comparison a checkout uses.
  There's still no local history to fall back to counting commits against for
  these installs, so before a `vX.Y.Z` tag exists the answer stays
  inconclusive — just honestly ("the remote has no release tags yet") instead
  of implying no channel is configured at all.
- **`kizen init`'s Environment prompt no longer rejects a correctly-typed
  answer just because of its case.** Rich's `choices` matching defaults to
  case-sensitive, so typing `Go` for a `go` business — the natural way to
  capitalize it — looped forever on "please select one of the available
  options" with no indication of why, indistinguishable from the prompt not
  accepting input at all. Matching is now case-insensitive.
- **`kizen init`'s Environment prompt now says what to do when your answer
  genuinely isn't one of the curated names.** Rich's generic rejection
  message never mentioned that `url` itself is the escape hatch to a
  free-text address. The message now says so directly: `Type "url" to enter
  a custom address instead.`

- **`kizen objects list` now includes built-in objects like Contacts
  (`client_client`), not just custom ones.** The server excludes built-ins by
  default; `list_objects()` called it without `custom_only=false` and then
  filtered any built-in back out client-side even if it had come back. Both
  filters are gone — one paginated call now returns everything, matching the
  `custom_only=false` pattern already used by `schema.py` and the
  smart-connector authoring helpers. This also fixes a real break, not just a
  missing display row: `kizen activities list --object client_client` and
  associating an activity type with Contacts via `activities update --object
  client_client` previously failed with `object 'client_client' not found`,
  since both resolve through the same `list_objects()` call.
- **Activity types associate with the objects their spec names.**
  `activities create` with `selected_object_ids` 400'd, and `activities
  update --spec-file` with `selected_object_ids` returned success and
  changed nothing. Both now send the ids as `associated_objects`, and set
  `association_mode: selected_objects_associated` when the spec doesn't; a
  hand-written `associated_objects` list gets the same default instead of
  being stored as `all_objects_associated`. `activities update --object`
  keeps the Required and Read-only flags of objects already associated.

- **`records set-field` JSON-decodes its value the way `records update`
  does, so a multi-select takes a list.** Before, `--value '["A","B"]'` was
  sent as one option named by its JSON text. A value starting with `[` or `{`
  is now decoded, so a text field set to JSON-looking text gets the decoded
  value, as it already did in `records update`.

### Added

- **`kizen records archive` / `kizen records unarchive`.** Archiving a record —
  the operation the UI's Archive button performs — is now something the CLI
  can do, through the same plan → preview → confirm → apply gate as every
  other record mutation. Previously the only way to archive from a script was
  `PATCH .../{id}` with `{"archived": true}`, which returns 200 and does
  nothing — see the `archived` Gotchas entry in `kizen docs show records`.
  `kizen records delete` also archives rather than erasing (its help text now
  says so); `archive`/`unarchive` name that operation directly.

- **`kizen automations runs view --wait` blocks until a run finishes**, instead
  of leaving you to hand-roll polling (a real timing bug: chains where the gap
  between steps ran 60s to 10+ minutes were previously misread as "stalled" by
  a short-timeout wait). Defaults to 900s (`--timeout 0` waits indefinitely);
  a timeout or a `paused*` status is reported as "not done yet" and exits 3,
  never as a failure — `completed` exits 0, `failed`/`cancelled` exit 1. A
  halted execution's `paused_on_step` (which step it stopped on, and whether
  it branches) is now shown whenever the API sends it.
- **`kizen automations runs logs <exec>`** prints each step's `detailed_log` —
  a `code_step`'s stdout/traceback and other per-step diagnostic detail that
  previously only surfaced via `runs view --json` → `steps[].detailed_log`.
- **`kizen automations start --wait --show-logs`** triggers an automation and
  follows it to completion in one command: it blocks until the run finishes
  (reusing `runs view --wait`'s wait and exit-code logic) and prints each new
  step's status as it appears, instead of a silent block until the very end.
  `--show-logs` also prints a step's `detailed_log` once that step finishes —
  a `code_step`'s log is released on completion, so this is a completed log
  rather than a running one being tailed. Replaces the old
  `start` + hand-rolled polling + a separate `runs logs` call with one command
  and one exit code. Builds directly on `runs view --wait` / `runs logs`
  above — no second poll loop, no second log renderer.
- **`kizen records list <object> --fields a,b,c`** fetches `id`, `name`, and
  those field api_names in the same search call already used today, and
  shows them all as table columns — previously the table only ever showed
  `id` and `name`, no matter what the object carried. `--output json`/
  `--output csv` show the same `id` + `name` + requested set. An
  unrecognized api_name (a typo, a display label, or a field
  UUID) is rejected up front, listing the object's real field api_names,
  instead of silently returning a result missing that field.

- **`kizen docs show examples`: a complete, worked, end-to-end example.**
  Every other topic covers one surface; this one walks a single object, an
  activity type logged against it, an automation with a branching graph, and
  a generated dashboard, wired together in the order you'd actually build
  them — object → fields → activity → automation → dashboard, with every
  cross-entity UUID reference named and every step confirmed against a real
  environment. Backed by committed fixtures under
  `tests/fixtures/examples/service_ticket/`, checked two ways: an offline
  test that fails if the doc and the fixtures ever diverge, and an opt-in
  drift test that applies the same fixtures live.
- **`kizen automations diff <api_name> --spec-file <path>`** (stdin also
  accepted) previews what `automations update` from that spec would actually
  change on the live automation — trigger/step additions, removals,
  reparenting, and config-field changes — without writing anything. Steps and
  triggers are matched by `id` first, position as a fallback for a spec with
  no `id`s at all; `key`/`parent_key`/`prefix` are excluded from the
  comparison since they're per-side synthetic naming, not automation content,
  so an unchanged spec produces an empty diff instead of showing every step's
  resynthesized `key` as "changed." Each diff line is labelled with the first
  octet of the step/trigger's `id` (matching what's visible in the UI), which
  is unique within a single automation; under `--json`, an addition or removal
  also carries the whole step/trigger including its full `id`.
  `kizen automations get`'s Steps table also
  gains an `id` column (first octet) and shortens `parent` to match, so the
  two can be read against each other without `--json`.
- **The package declares its license.** `kizen-builder` is MIT-licensed, and the
  built wheel and sdist now carry `License-Expression: MIT` along with a copy of
  `LICENSE`.
- **Some enum rejections on automation writes now name the CLI's known valid
  values.** A 400 shaped like `"<value>" is not a valid choice` for
  `create_related_entity.new_entity_owner_type`,
  `notify_member_via_text.team_member.type`, or `on_or_around_date.date_offset`
  now carries whatever this repo has already confirmed about that field,
  instead of leaving you to guess and retry against a live environment. See
  `tools/planners/automations.py::KNOWN_ENUM_CHOICES` for what's known and
  where it came from.
- **`kizen init` asks which Kizen environment you're on instead of asking for a
  URL.** Pick `go`, `fmo`, `staging`, or `integration` and the right API host
  is resolved for you; a mistyped or misaddressed host (e.g. the SPA host
  instead of the API host) is no longer reachable through the normal setup
  path. Free-text URL entry is still available (choose `url`) for
  self-hosted or one-off setups. `--base-url` now also accepts these short
  names (`--base-url staging`) in addition to a full URL, for scripted setup.

### Changed

- **`kizen docs show operating` now states the CLI-plus-browser workflow as a
  rule, not left implicit.** A new numbered rule says to build and re-apply
  through the CLI and confirm rendered output — dashboards, dashlets, email
  bodies, condition labels — in the browser, treating both as one workflow.
  A new "Verifying rendered output" section lists the concrete categories the
  CLI cannot render, calls out the automation builder UI's condition-label
  display bug as product-side rather than a CLI defect, and names the record
  Timeline as the best single artifact for confirming an automation's
  provenance.
- **`kizen init` no longer silently defaults `--base-url` to `go`.** A
  non-interactive invocation that used to omit `--base-url` and succeed
  against `https://app.go.kizen.com` by default now exits 2 unless
  `--base-url` is passed or an environment choice arrives on stdin. Scripted
  callers relying on the implicit default need to add `--base-url <name>`.

- **The docs are now one topic per Kizen surface.** `reference.md` was a
  2,164-line file covering every entity at once, so working on forms meant
  loading or grepping the whole thing to reach its 200 relevant lines. Each
  entity's wire formats, endpoints and quirks now live in that entity's own
  topic, below the spec template it already had: `kizen docs show form` covers
  the `FormDef` shape **and** `form_ui`, the required-on-create fields, and the
  builder-crash node-type rule, in one place. `kizen docs list` labels these
  "surface" rather than "spec shape".

  New topics carved out of the old file: **`objects`** (objects, categories,
  pipeline stages), **`automation-runtime`** (starting/watching/controlling
  runs), **`smart-connectors`** (the API and local dev loop, with the flow spec
  staying in `smart-connector-flow`), **`email-templates`**, **`files`**, and
  the cross-cutting **`filters`** — one DSL that six surfaces share, previously
  described in three places at once.

  `kizen docs show reference` is now a router table plus the conventions that
  hold across every surface. Roughly 200 lines of duplication went with the
  move, including a trailing "quirks worth remembering" digest whose 17 bullets
  restated facts stated in full elsewhere — two of them pointing the reader at
  the file they were already reading. The step- and trigger-type tables in it
  had already drifted two entries behind `automation.md`, which they duplicated.

### Fixed

- **`automations update` no longer deactivates a live automation just
  because the spec doesn't mention `active`.** `AutomationDef.active` is now
  tri-state (`bool | None`, default `None`): an update spec that omits
  `active` preserves whatever the live automation already is, resolved from
  the live state the planner already fetches — no extra API call. A create
  spec that omits `active` still defaults to `False`, unchanged. An explicit
  `true`/`false` in an update spec still wins either direction, but the
  `--dry-run` preview now shows it as a transition (`True → False
  (DEACTIVATES a live automation)`) instead of a bare value, so it's legible
  before you approve it. `automations activate`/`deactivate` and
  `set_active()` are unaffected — they were always the explicit path.

- **Editing an automation no longer orphans its execution history.** Every
  automation-writing path (`automations steps add/edit/remove`, `roundtrip`,
  and `plan-update-automation`/`apply`) previously rebuilt every step and
  trigger from scratch on each PUT without ever sending back its real
  server `id` — which the live API uses to track identity across writes,
  including a goal step's own nested wait-until triggers. The result: a step
  that hadn't changed at all would get a fresh id on every edit, and Kizen's
  execution-history view would show its prior runs as "Deleted." `kizen
  automations steps add/edit/remove`, `roundtrip`, and `show` now always echo
  back the `id` they read from GET for every step/trigger — including goal
  steps' nested triggers — matching what a normal save from the Kizen web UI
  already does. `AutomationStepDef`/`AutomationTriggerDef` also gained an
  optional `id` field so a hand-authored `plan-update-automation` spec —
  seeded from a live read — can opt into the same identity preservation.
  Because `steps get` output now carries `id`, two misuse guards were added
  so copying it around can't silently corrupt a different step's history:
  `steps edit` rejects a patch that tries to change `id` (matching how
  `key`/`type` are already frozen), `steps add` drops any `id` on a new-step
  spec (a new step never inherits one), and `validate_payload` flags
  duplicate step/trigger ids anywhere in a payload as a last-resort check on
  every write path.

- **Running a command against a profile name that was never configured now
  fails with a clear error instead of an unhandled `AttributeError`.**
  `load_env_config()` resolved the profile name but silently returned `None`
  when it wasn't in `~/.config/kizen/credentials.toml`; every caller assumed a
  real `EnvConfig` and crashed the moment it touched `.base_url` or
  `.auth_headers()`. It now raises `ConfigError` naming the missing profile and
  the `kizen init --profile <name>` command to fix it.

- **`smart-connectors seeds add`/`seeds remove` no longer drop another
  seeded object's field restriction.** Both commands rebuild the full seed
  list from a fresh read, but `fields_ids` is write-only and never comes back
  on a GET — so the "preserve the seeds I'm not touching" pass was silently
  wiring every other seed back with no field restriction at all, undoing any
  `--field` list a previous `seeds add` had set on it. A connector seeding
  2+ objects, each restricted to specific fields, would lose all but the one
  most recently touched. Fixed by reconstructing the restriction from the
  script's generated seed table (`config_metadata.seed_tables[].columns_mapping`)
  — the same source `seeds list` already uses to show it, since it's the one
  place the restriction survives a read.

- **`kizen objects get`'s table and CSV output now include field option
  UUIDs** (previously JSON only). A choice/status/yesnomaybe field's options
  render as `name (id)` — the full UUID, since it's pasted into a spec, not
  just read.

### Added

- **New docs topic: `kizen docs show code-steps`.** Writing the Python inside a
  `code_step` now has its own page instead of being a section three-quarters of
  the way down `reference.md`: the namespace (`inputs.` / `outputs.` /
  `outputs.log` / `secrets[…]` / `kizen.api`), the `kizen code test` loop and its
  type-code table, and how to wire the finished step into an automation. New
  material there: `secrets[…]` is documented for the first time, and inputs are
  now documented as arriving **typed** — an `entity` input is a single
  `uuid.UUID` (not a list), and a date field declared `string` arrives as a
  `datetime.date`. `reference.md` keeps a pointer at the old location.

- **`automations list` shows and filters by folder.** Each row now carries
  `folder_name`/`folder_id` (a new `folder` table column, present in `--json`/
  `--output csv` too), and a new `--folder <name-or-uuid>` option filters the
  listing to one folder — previously the only way to find an automation's
  folder was `automations get <api> --raw`, one call per automation.
- **`automations create/update --dry-run` validates trigger order.** Triggers
  left without an explicit `order` in the spec all default to `0`; a spec with
  two or more such triggers used to render a clean-looking plan and only fail
  on the live apply, with `HTTP 400: triggers: Trigger orders must be
  sequential from 0 to N-1`. The dry-run now raises the same rule statically,
  before anything is sent.

- **Smart connectors can be built from scratch, not just edited.** Previously
  `smart-connectors` covered reading a connector and iterating on its SQL; a
  connector still had to be created and wired up in the UI. The whole path is
  now wired, in the order you use it:
  - `create <name> --object <api_name> [--type ...]` — with the per-type
    requirements enforced up front (`--cadence` for `schedule`, `--activity-object`
    for `activity`, and the object/type the API demands but its schema doesn't
    mark required).
  - `set-input <file> --connector <c>` — uploads the reference file, attaches it,
    and generates the SQL template and config from its real columns, replacing a
    four-call manual sequence. It **refuses to replace** a connector's existing
    reference file: swapping one is broken server-side (the executor keeps
    reading the old file's bytes), so the CLI explains that and points at
    building a fresh connector instead.
  - `generate-sample <c>` — the server-side output sample that `push --publish`
    silently requires, polled to completion.
  - `suggest-variables <c> [--spec]` — Kizen's inferred execution variables
    (data types, date and yes/no formats), emitted as a spec block to start from.
  - `configure-flow [<c>] --spec-file <f>` — execution variables and load steps
    from a spec that names objects, fields, and variables instead of UUIDs. It
    resolves them against live state, catches what Kizen would only reject at
    write time (a column the reference file never had, a missing `name`-field
    mapping, a variable nothing provides), and saves load steps in rounds when
    one step's records feed another's relationship field. Shape:
    `kizen docs show smart-connector-flow`.
  - `activate <c>` — the `status: operational` flip. Its own command because a
    live run of a connector that isn't operational sits queued forever with no
    error.
  - `start-flow <c> [--write-records]` — queue a run, dry by default, refusing
    to start one that can't work (no published script, no load steps, not
    operational) without `--ignore-blockers`.
- **Smart connectors can read from other Kizen objects.** `smart-connectors
  seeds list|add|remove` configures data seeds, which expose another object's
  records to the SQL as a `kizen.<object>` view — so a connector can join
  incoming data against what's already in Kizen. `--filter-group` takes a
  saved filter group (segment) by name, which is what the API actually wants;
  passing a field category id, the intuitive mistake, gets you a misleading
  "object does not exist" from Kizen and a straight answer from the CLI.
  Adding a seed refreshes the script's config so the view actually exists — a
  saved seed is otherwise inert — while keeping the SQL you've been iterating
  on, and `seeds list` shows which state each seed is in.
- **`pull` exports seeded data, so `run` exercises the same joins locally.**
  Each seeded object's rows are written to `data/` from the same saved filter
  group the live run reads, following the seed table's own column list.
  Previously `pull` just warned that you'd have to hand-author those CSVs.
  `--seed-limit` caps rows per object (default 1000, `0` for all).
- **Webhook connectors are buildable end to end.** They needed two undocumented
  things that produced a bare 500 from sample generation, and both are now
  handled: `create --type webhook` pins `sql_version` to 4.1.x (every lower
  version fails, including the declared 3.1.x floor), and `set-input` drops the
  generated `create table output.webhooks` statement — a debug echo for an object
  that doesn't exist, which crashes generation if left in — while keeping both
  input tables. Two new commands cover the rest: `webhook-sample` writes the
  reference file whose required shape isn't discoverable from the API (columns
  `timestamp`, `employee_id`, `querystring`, `body`, with a real team member
  resolved by email or name), and `send-webhook` fires the real inbound receiver,
  which is how a webhook connector runs — `start-flow` doesn't apply to them and
  now says so instead of queueing something that will never execute.

### Changed

- **Corrected what a flow spec's `data_source` can name.** The docs claimed it
  had to be a column of the uploaded reference file, so SQL couldn't produce a new
  column to map from — meaning a re-upload (or a whole new connector) for
  something the SQL could do. It's actually validated against the *generated
  output sample*: the SQL can invent output columns freely, it just needs a
  `generate-sample` afterwards so the column list catches up. A webhook connector
  mapping fields pulled out of a JSON body proves it. The CLI's error now points
  at the stale sample instead of at the file.
- **`smart-connectors executions list` now shows why a run failed.** The
  executor's own error (the real ClickHouse or validation message) was already
  in the API response but dropped on the floor; it's now an `error` column,
  truncated in the table and complete under `--json` / `--output csv` and in
  `executions get`.

- **Spec-file docs (`kizen docs show <shape>`) no longer point back into this
  repo's source tree.** They previously hedged incomplete sections with
  "see `src/kizen_builder/models/spec.py`" — unreachable from an environment
  folder, where these docs are actually read. Removed those pointers, and
  closed the two gaps they were covering for automations: the shape of a
  variable-comparison `condition` step, and `code_step`'s `input_type`/
  `output_type` values, are now documented inline in `docs show automation`.
- **CLI `--help` text no longer shows literal double backticks.** Docstrings
  and `Option(help=...)` strings used RST-style ` `` ` markup that Typer's
  default renderer doesn't interpret, so it showed up verbatim; collapsed to
  single backticks throughout `cli.py`, matching the convention already used
  everywhere else in the file.

### Fixed

- **An `assign_team_member` step now accepts the `type` values the API
  actually takes.** The spec model's enum had been assembled from the *other*
  two team-member selectors, so it rejected three legal values
  (`team_member`, `round_robin_team_members`, `related_team_selector_field`)
  at validation time and waved through four illegal ones (`owner`,
  `last_active`, `last_active_role`, `employees`) that every live create
  rejects with `HTTP 400: type: "…" is not a valid choice`. It now matches
  the endpoint. `kizen docs show automation` gains a table of the six values
  and which id each one needs — `team_member` wants the singular
  `employee_id`, not `employee_ids`.
- **`permissions group --field-permissions` now names contacts custom fields
  instead of showing raw UUIDs.** Field labels were resolved only for the
  custom objects present on the group, but a contacts custom field lives under
  `contacts_section`, not `custom_objects` — so every one of those rows printed
  a bare field id, leaving the one part of the grid you'd want names for as the
  only part without them. They now resolve the same way object fields do. The
  extra lookup is skipped entirely for a group with no contacts custom fields.
- **`permissions group` now reports name-resolution failures instead of
  silently showing raw ids.** Resolution is deliberately best-effort — an
  unreachable object list shouldn't stop the permission grid from rendering —
  but it was wrapped in a bare `except: pass`, which made a failed lookup
  indistinguishable from a field that legitimately has no display name. Failures
  now print as `warning:` lines on stderr (naming the object involved, so they
  stay useful in every output format) and are carried in a `warnings` key in
  `--json`. The view still renders, and still never raises.
- **`seeds add`/`seeds remove` can now target contacts (`client_client`).**
  Object resolution only ever queried custom objects, so `client_client` —
  one of the two seed tables a contact-matching connector actually needs —
  could never be found, raising a plain "not found" `PlanError` regardless of
  `--filter-group`/`--field`. The same lookup backs load-step `custom_object`
  resolution in `configure-flow` and `create`'s `--object`, so contacts now
  resolve there too.
- **`smart-connectors pull` no longer crashes with a raw `NameError` when
  exporting a seeded object's rows hits a real API error.** The `except`
  clause around the record search named `KizenAPIError` to catch it as a
  per-table warning, but the module never imported that name — so the one
  case it existed to handle (the API rejecting the search) failed with an
  unrelated Python error instead of the intended warning-and-continue.
- **`push` now fails with a clear message if it can't work out which
  connector/script to push**, instead of calling the API with a missing
  value and surfacing whatever error that produces. Only reachable with a
  `.kizen-connector.json` marker missing its usual fields (hand-edited or
  from an older CLI version) plus no explicit `--connector`/`--script`.
- **`push` no longer silently no-ops against a script that's gone live.**
  If the local `.kizen-connector.json` marker's `script_id` had been promoted
  to live behind the CLI's back (e.g. by `publish` run from another session),
  `push` mislabeled the diff header "remote draft `<id>`", PATCHed the live
  script anyway (a 200 that changes nothing), and only then failed at
  `--publish` with a generic "already live" 400. `plan_push` now checks the
  script's actual status up front and fails fast with a clear message instead
  of PATCHing something that can't take the change. Separately, if the
  marker's script is still a draft but no longer the connector's *current*
  one — a stray draft left behind by e.g. `get-file-template` forking a new
  one — `push` now warns rather than silently targeting the wrong script.
- **`push --publish` fails fast when the output sample is missing or stale**,
  instead of writing the SQL and then hitting a raw "Output sample file is not
  generated yet" 400 with no pointer to the fix. It now checks the script's
  `state` right after the PATCH (a sample generated against the *previous*
  SQL doesn't count) and, if it isn't `success`, stops before calling publish
  with a message naming `generate-sample` as the next step.
- **`configure-flow` warns when a `date`/`datetime` execution variable has no
  `output_format`.** Kizen defaults the unset format to `%m/%d/%Y`, which a
  native ISO-only date field then rejects per row — a silent "Partial
  Success" that never appears in `executions list --json`, only in the run's
  `.xlsx` report (`executions download`). The plan now flags it up front so the
  format can be set explicitly before saving.
- **`automations folders update --parent` no longer 500s.** Two stacked bugs:
  the CLI sent the parent as `parent_id`, but the wire field is
  `parent_folder_id` — the wrong name was silently dropped, so `folders
  create --parent` (same field) always landed the new folder at root despite
  a clean-looking plan. Separately, the live PATCH endpoint 500s if
  `parent_folder_id` is sent without `name` in the same body, even though
  both are optional per its own schema — a parent-only change now echoes the
  folder's current name alongside it to route around that. `automations
  folders list`'s `parent_id` column had the same wrong key and always
  rendered blank; fixed to read `parent_folder_id`.

## [0.2.0] — 2026-07-29

First tagged release. `0.1.0` existed in `pyproject.toml` but was never cut;
everything before this point was distributed by cloning the repo. This release
is what makes the tool installable, updatable, and self-describing for someone
who isn't its author.

### Added

- **`kizen docs` command group.** The documentation now ships inside the
  package and is served by the CLI: `docs show <topic>` (`operating`,
  `commands`, `reference`, and one topic per spec-file shape), `docs list`,
  `docs path`. Nothing is copied or symlinked into an environment folder, so
  what you read always matches the version you have installed.
- **`kizen upgrade` and `kizen upgrade --check`.** `upgrade` detects how the
  CLI was installed — editable checkout, `uv tool`, `pipx`, or a direct VCS
  install — and runs the right commands for that shape, with `--dry-run` to
  see them first. For a checkout it pulls **and** re-syncs dependencies.
  `--check` is the session-start form: bounded, cached for a day, and always
  exit 0, so it is safe to put in a startup instruction.
- **`kizen --version`**, single-sourced from installed package metadata.
- **`kizen init --refresh-stubs`**, so an updated stub template can reach
  folders that already have one.
- Headless `kizen init`: `--api-key` / `--business-id` / `--user-id` with
  `KIZEN_*` environment fallbacks, prompting only for what's missing.
- `CHANGELOG.md` (this file) and CI (`test` on 3.12/3.13 plus a `build-smoke`
  job that installs the wheel into a clean environment with no repo on the
  path).

### Changed

- **`kizen init` is real one-command onboarding.** `--profile` is now optional,
  defaulting to a slug of the folder name; prompts fall back to their defaults
  on EOF instead of aborting. It writes a short `CLAUDE.md` / `AGENTS.md` stub
  pointing at `kizen docs show operating`, and clears the dangling symlinks
  left by the old layout.
- **`CLAUDE.md` was split by audience.** The operating model, command map, and
  API reference became `docs/operating.md`, `docs/commands.md`, and
  `docs/reference.md` inside the package; `CLAUDE.md` at the repo root is now
  contributor instructions for developing the CLI.
- Around 40 `--help` epilogs point at `kizen docs show <topic>` instead of a
  `.kizen/specs/<topic>.md` path that no longer exists.
- The session-start instruction is `kizen upgrade` rather than
  `git fetch && git merge`, which was already wrong in an environment folder
  (not a git repo) and nonsense under a wheel.
- `README.md` is rewritten around installing and using the tool — `--help` is 
  the source of truth and drifting copies of it were a standing tax.

### Removed

- **`kizen log`** and the `.kizen/decisions.md` decision log — record-keeping
  is the user's workflow to choose, not something the CLI imposes.
- The `ruamel.yaml` dependency (unimported) and the vestigial
  `EnvConfig.state_file_path`.

### Fixed

- **A wheel built before this release contained no documentation at all** —
  the `package-data` glob pointed at a directory that never existed — and
  `kizen init` silently no-op'd its documentation step outside a checkout,
  reporting success while leaving the folder unguided. Both paths now resolve
  through one chokepoint that raises an actionable error instead of skipping.
- Upgrading a checkout no longer leaves dependencies stale. A new upstream
  dependency previously surfaced later as a bare `ImportError` with nothing
  pointing at the cause.
- `kizen upgrade` no longer plans a command that can't run when the CLI was
  installed with `uv tool install --editable`. uv builds tool environments
  without `pip`, so the reinstall step failed with "No module named pip" —
  after `git pull` had already succeeded. It now uses `uv pip install --python`
  for those, and says so plainly when it has neither tool to work with.
- **`smart-connectors run` / `add-input` now print an install command that
  works.** Missing the optional `connectors` extra used to suggest
  `uv sync --extra connectors`, which only helps if you run the CLI from the
  checkout's own `.venv` — from a `uv tool` or `pipx` install it succeeds,
  installs into an environment your `kizen` never reads, and leaves the same
  error. The command is now resolved against the live install shape, with the
  requirements read from package metadata so it can't drift from
  `pyproject.toml`. `kizen docs show reference` documents the extra: what's in
  it, why it's optional, and which two verbs need it.

## 0.1.0 — unreleased

The tool's history before versioning is recorded in [ROADMAP.md](ROADMAP.md)
under "Shipped before 0.2.0".

[Unreleased]: https://github.com/kizen/kizen-admin-cli/compare/v0.10.0...HEAD
[0.10.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/kizen/kizen-admin-cli/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/kizen/kizen-admin-cli/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/kizen/kizen-admin-cli/releases/tag/v0.2.0
