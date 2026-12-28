# Automations on the wire

How the automation2 API behaves underneath `kizen automations`: the read and
write dialects, the transforms between them, the graph rules the server
enforces, and the wire keys that don't match the spec. This is for changing the
CLI. A spec author needs none of it: `kizen docs show automation` and `kizen
automations step-types show <type>` cover writing a spec, and `--dry-run`
enforces the rules below before anything is sent.

Every finding here was a live 400, 500 or silent data loss first. A spec-facing
rule the planner or dry-run now enforces is listed here with the function that
enforces it, so the doc and the check can be compared.

## GET and PUT are different dialects

Automation GET and PUT are **not the same wire format**. Every write path in
this CLI runs the raw GET response through a translator first. The fidelity
proof is `kizen automations roundtrip <name> --execute`: PUT the translated
payload unchanged, re-GET, semantic-diff — zero drift means the translator is
faithful for every type in that automation.

Why a translator is mandatory rather than nice-to-have:

- **GET discards step keys** (`key: null`), so a GET→PUT cycle needs fresh
  keys. The translator synthesizes deterministic ones (`s07_condition`,
  `t3_new_entity_created`) from order + type and rewrites id-based
  cross-references (`go_to` targets) onto those keys. **`id` is a separate,
  persistent identity** — the translator always echoes the `id` it read from
  GET back on PUT, which is what keeps a step's execution history attached
  across `kizen automations steps add/edit/remove`.
- **Read linkage is `parent_step_id` + `parent_condition`; write linkage is
  `parent_key` + `parent_yes_no`.** `yes_steps`/`no_steps`/`groups` on
  conditions are derived read-only mirrors — **never send them back**.
- **The server accepts corrupt graphs silently** (multi-root, dangling
  parents, a goal child with no branch), so validation has to happen
  client-side before the PUT.
- **Wrong-dialect keys are silently ignored**, which means data loss with no
  error. Three confirmed: `start_automation.automations` (write wants
  `automation_ids`), `archive_record.relationship_fields` (wants
  `relationship_field_ids`), and `field_updated.to_value` as a dict (stored as
  **null**).
- **A key the planner doesn't read is a plan-time error.** Any top-level key
  in a step or trigger config block that the type's builder doesn't read
  fails `create`/`update`/`steps add`/`steps edit` before the plan renders,
  even under `--dry-run --json`, naming the key and every key that block does
  read (`plan error:` from `create`/`update`, `error:` from `steps`). One
  limit: keys *inside* nested items (`change_field_value.actions[]`,
  `code_step.inputs`/`outputs`, `plugin_code_step.inputs`/`outputs`,
  `schedule_activity.schedule`) aren't checked.
  Types whose builder forwards the whole block to Kizen (`delay`, `goal`,
  `stop_execution`, `initialize_variable`, `update_variable`,
  `send_related_contact_text`, and every trigger except `manual`,
  `new_entity_created`, `activity_logged` and `email_received`) accept any
  key, and Kizen may still ignore one. `send_related_contact_text` is the
  exception within them: an extra key whose value is a dict or list is
  dropped, not forwarded.
- **So is a key a live read carries that the builder doesn't model.** Every
  verb that reads an automation back, whether to write it
  (`steps add|edit|remove`, `roundtrip --execute`) or to
  show or diff it (`show`, `steps get`, `diff`), stops with an error naming
  the automation, the step or trigger and the key, before any PUT.
  Only a non-empty value counts, and the same limits apply: keys inside
  nested items aren't checked, and neither are the forwarding types above.
  A code or plugin step input or output whose type the CLI doesn't know
  stops them too.
  Derived read-only keys are expected and never sent: `yes_steps`/`no_steps`
  on a condition, and the message fields (`subject`, `content`, `name`, …) a
  `notify_member_via_email`/`_text` read flattens into the block (confirmed
  live 2026-10-16). The AI steps' and `llm_decision`'s
  `is_model_deprecated` and a plugin step's `automation_action_config` (the
  install's manifest entry for that step) are read-only and never sent; a
  sent `is_model_deprecated` is ignored (confirmed live 2026-12-08). A whole
  non-empty `step_*`/`action_*` block the CLI doesn't read for that step's
  type stops the same verbs, forwarding types included.
- **An AI step's `output_format` is read and sent as is.** A left-out key
  keeps the live schema, `null` removes it, and `{}` is stored as `null`.
  Kizen may reorder a schema's keys. A read shows `null` on a step without
  one, which `live_to_payload` leaves out. Kizen 400s a schema it doesn't
  support (`Unsupported output format: …`), a destination other than a string
  variable or a long text field, and a transcription-only model (confirmed
  live 2026-12-22).
- **A fallback model is read and sent, on the AI steps and `llm_decision`.**
  Reads give `fallback_model_name` and an expanded
  `fallback_business_plugin_app` (with masked secrets); writes take the name
  and `fallback_business_plugin_app_id`. Both left out keeps the live one,
  both `null` removes it. A name without the id 400s, except a Kizen AI
  model's: that one saves with or without it, and its app always reads `null`,
  so the CLI leaves the id out. `null` on the id alone saves any name with no
  app. Kizen 400s a fallback that equals the primary, one the provider doesn't
  have, and one that can't run the step type, but only when the PUT sends it: a
  primary changed to the live fallback saves both as one model, so the CLI
  sends `null` there. An unchanged live
  fallback is left out of every PUT (`omit_unchanged_fallbacks`), so one Kizen
  no longer accepts can't fail an unrelated edit (confirmed live 2026-12-22;
  what a deprecated fallback does is unknown, as no model was deprecated).
- **Throttle and concurrency are top-level keys, read and written alike.**
  `trigger_throttle_seconds` is a float, 0–172800; `-1`, `172801` and `null`
  400. `concurrency_limit` is `no_limit` or `only_one_active_per_record`
  (`null` 400s); `concurrent_execution_behavior` is `cancel`, `queue` or null.
  A POST that leaves all three out stores `0.5`, `no_limit`, `null`. A PUT
  that leaves them out keeps the live values. `only_one_active_per_record`
  with the behaviour left out or `null` 400s *"This field is required when
  concurrency_limit is only_one_active_per_record."*, on POST and PUT; under
  `no_limit` a sent behaviour is stored `null`. A bad value 400s *"\"bogus\"
  is not a valid choice."* The UI saves them with a PATCH, which needs
  `last_revision` like any other. Confirmed live 2026-12-08.

Also: **automation updates need PUT, not PATCH.** PATCH refuses step/trigger
changes, and PUT requires the current `revision` as `last_revision`.
`activate` and `deactivate` send only `PATCH {active, last_revision}`, so they
never read the steps into a payload and no step can block them; without
`last_revision` the PATCH 400s "Agentic Workflow is not up to date"
(confirmed live 2026-12-08).

## Previewing an update before you send it

`kizen automations diff <api_name> --spec-file <path>` (stdin also accepted)
shows what `automations update` from that spec would actually change on the
live automation — trigger/step additions, removals, reparenting, and
config-field changes — without writing anything. It normalizes both sides
into the wire (PUT) dialect above and matches steps/triggers by `id` first,
falling back to position for a spec with no `id`s at all.

Because `key` is synthesized fresh from live order on one side and
hand-authored on the other, a literal field comparison would show every
step's `key`/`parent_key` as "changed" even when nothing actually changed.
`diff` excludes `key`, `parent_key`, and `prefix` from the comparison — they
are per-side synthetic naming, not automation content — but still catches a
genuine reparenting by comparing each step's parent by matched identity, not
by the raw key string. Each diff line is labelled with the first octet of
the step/trigger's `id` (e.g. `76af48bd`) so it can be matched against the
same value visible in the UI, and it is unique within one automation. A
changed field is identified by that octet alone; an added or removed
step/trigger carries the whole step/trigger, full `id` included, in its
`--json` leaf value.

A key the spec leaves out compares as the value Kizen stores when it's
omitted, so a spec that leaves out a default shows no change. A non-default
value on either side still shows. Confirmed live 2026-10-27:

| Key | Omitted reads back as |
|---|---|
| `error_notification_email` | `''` |
| `deduplicate_array` on `initialize_variable`/`update_variable` | `false` |
| `array_separator` on a static source whose `value` is a list | `'comma'` |
| `value_html` on an `initialize_variable` or `update_variable` source | `''` |
| `description` on a step or trigger | the live description, for a step or trigger whose `id` matches. For one the spec adds, a fixed text per type: `Initialize Variable`, `Update Variable`, `Action: Search Records`, `Action: Find Single Record`, `Action: Schedule Activity`, `Action: Call Automation`, `Action: Return Values`, `Loop`, `Next/Finish`, `Exit Loop`, `Condition`, `Branch`, `Merge Branches`, `Delay`, `Stop Execution`, and `Manual` for the manual trigger. Other types compare as sent |

## Read→write transforms

Each of these was discovered via a live 400, 500, or silent data loss:

| Read shape | Write shape |
|---|---|
| Expanded refs `{id, name, display_name, …}` | bare UUID string |
| `business_plugin_app` (contains obfuscated secrets — **never echo back**) | `business_plugin_app_id` |
| Variable definition dicts in step configs | bare variable `name` string |
| Variable `id`s (top-level and in `initialize_variable`) | **stripped** — the server recreates the variable set every PUT, and an id inside `action_initialize_variable` is an HTTP 500 |
| `{value, label}` choice dicts in sources | bare `value` |
| Team-member selectors (`role`, `employee`, `employees`, `field`) | `*_id` keys — `role_id`, `employee_id`, `employee_ids`, `field_id`, `related_field_id` |
| Tag values `{tags_to_add: [{id,name,deleted}], …}` | bare UUID lists in **both** keys — the `{id, name}` shape the OpenAPI spec documents is an HTTP 500 |
| Null keys everywhere (reads include every key as null) | dropped — writes reject them |
| `email`/`text` message resources (expanded) | `{"id": uuid}` — and note these are bound to their automation, so a POSTed copy can't reference them ("Invalid pk") |
| Step/trigger orders with gaps or nulls | sequential 0..N |
| `change_field_value.fields_to_clear` (expanded field objects) | bare field UUIDs |
| `start_automation.automation_variable_overrides` — flat list, every ref expanded (`target_automation`, `variable_to_override`, plus a `value_source`-specific ref) | grouped by target automation id: `[{automation_id, variable_overrides: [...]}]`, and the unwrapping is non-uniform — `context_entity_field` → bare UUID, `variable_to_override`/`automation_variable` → bare **name**, `specific_value` → passthrough (already a bare scalar on read), `blank` → no key at all |
| `is_branch_group_initiator` on every step | echoed as read, default `false`, and always `true` on a loop (`_build_step_payload` sends it). Dropped, every merge step 400s: "Merge step's parent (…) must be a branch group initiator step." Confirmed live 2026-09-28 |
| `continue_with_branch`, present only when set | echoed when non-null. A condition or goal with `should_skip_execution: true` 400s without it. Confirmed live 2026-09-28 |
| `error_notification_severity_level` on every step | echoed as read. Omitted, the step is silently reset to `inherit`. Confirmed live 2026-09-28 |
| `branch` and `merge_branches` steps, read with no config block | no `action_*` block written. Confirmed live 2026-09-28 |
| `step_loop` with `array_variable`/`item_variable` as variable definitions | bare variable **names**; their ids are a 400 ("The loop must iterate an array variable…"). `next_or_finish` is read with no config block, and none is written. Confirmed live 2026-10-27 |
| `action_exit_loop.step` read as the target loop's **id** | the loop's step **key**. A PUT that echoes the id 400s ("Exit Loop step references a loop that does not exist."). A null `step` is echoed as null, and it ends the innermost loop. Confirmed live 2026-11-11 |
| A loop's item variable read with `is_array_item_variable: true` and `source_array_variable: <array>` | echoed as read. The server sets both itself from the loop, so sending them is harmless and omitting them changes nothing. `diff` ignores both. Confirmed live 2026-10-27 |
| Extraction/transcription `input_field` plus its mirrored `context_entity_field` `input_value_source` | `input_field` only — see `kizen automations step-types show file_content_extraction` |
| `modify_related_entities.automation_variables` (expanded variable definitions) and the block's own `id` | not sent; `record_source_variables` (bare names) is the write key |

`automation_variable_overrides` items carry a fixed key set on read, most null
per entry — `value_source` says which one is live: `context_entity_field`,
`automation_variable`, `specific_value`, and `blank` are confirmed live
2026-09-01 (`sets_variable_overrides`/`Receives Variable Overrides`, five
overrides on one target automation, incl. one `specific_value` and one
`blank`). The schema's `ValueSourceEnum` adds two more:
`related_object_field`, which pairs `relationship_field` (the hop, a UUID)
with `related_record_field` (the field on the related record, a UUID), and
`automation_entity_variable_field`, which pairs `automation_entity_variable`
(a variable name) with `automation_entity_variable_field` (a field UUID).
The translator carries every non-null value key with the unwrap its schema
type calls for. Per the published schema, 2026-10-06; not yet seen live.

## Graph rules the server enforces

Validated client-side before every PUT, because the server's own enforcement is
inconsistent:

- Exactly one root step; no dangling `parent_key`; `parent_yes_no` only under a
  condition or goal; no parent cycles; `go_to` targets must exist.
- **`go_to` may not target an `initialize_variable` step** (400).
- **All `initialize_variable` steps must precede every other step** (400). In
  practice each one has to sit on the unbranched chain from the root: moving
  one to be the first step inside a condition's branch, with no other change,
  is a plain HTTP 400 with no field-level detail (found by bisection). Steps
  that only *read* a declared variable may sit inside a branch.
  `validate_payload` checks the orders.
- Condition steps need `action_on_failure: notify_pause`; the default
  `notify_continue` is a 400. A `return_values` step takes only
  `notify_pause` ("action on failure silent_continue not supported for
  return_values", confirmed live 2026-12-08). `_action_on_failure` swaps both.
- **A branch group initiator (`is_branch_group_initiator: true`) has exactly
  one `merge_branches` child, and every `merge_branches` step's parent is an
  initiator** (400). A skipped condition or goal needs `continue_with_branch`
  `yes` or `no` (400). Confirmed live 2026-09-28.
- **Loops** (each a 400, confirmed live 2026-10-27):
  - a `loop` has exactly one `next_or_finish` child;
  - a `loop` has no `merge_branches` child;
  - a `next_or_finish` hangs directly off a `loop`;
  - a loop iterates an array variable of records, strings or UUIDs, declared
    by an `initialize_variable` step;
  - its item variable is declared by an `initialize_variable` step as a single
    variable of the array's type (and, for records, the same object), and no
    two loops share one;
  - an `exit_loop` sits inside a loop body, its `action_exit_loop.step` names
    a loop around it or is null, and it carries an `action_exit_loop` block,
    `{}` at least (confirmed live 2026-11-11).

  The server has no nesting limit (6 deep saves) and no limit on body lanes.
  The CLI adds two rules of its own, from Kizen's builder: at most three
  levels, and no loop over the same array as a loop around it (`translate._builder_loop_problems`).

## Unlisted step types

A step type with no dedicated builder falls through a generic pass-through that
strips volatile keys. Some survive it — `http_request` round-trips clean. A
400 or 500 on PUT means the type needs a real builder.

## Wire keys that differ from the obvious guess

| where | the key |
|---|---|
| `field_updated` trigger | `field_id` (UUID). This spec's `field_ref` resolves to it: `"object.field"`, or a bare field name resolved against `target_object`. `from_value`/`to_value` write as bare UUIDs; the builder sends an option name, or a read's `{id, …}`, as its UUID. A value without its match mode is planned as `specific_value`, or `date_between` for a `{"date_start", "date_end", "type": "date_range"}` value (the UI's choice; Kizen also accepts `specific_value` for one, probed 2026-11-17): Kizen stores `any_including_blank` for a mode left out, and the trigger then fires on every change (confirmed live 2026-11-16). Keys and modes: `kizen automations step-types show field_updated` |
| `on_or_around_date` trigger | `field_id` (UUID). This spec's `field_ref` resolves to it. The other keys: `kizen automations step-types show on_or_around_date` |
| `scheduled_activity_overdue` trigger | `activity` writes as `{"id": uuid}`; the spec takes an api_name or UUID |
| `schedule` trigger | `trigger_schedule: {rrule, is_advanced}` — matches a live read exactly, nothing to unwrap |
| `stage_updated` trigger | `from_stage`/`to_stage` (bare stage UUIDs, both required, null = any); the spec's stage name resolves; `stage_field` is ignored by Kizen and never sent |
| `file_content_extraction` | input key is `input_field` (UUID); `input_field_ref` resolves; or `input_value_source` (`field`/`relationship_field` bare UUIDs, `variable` the name); never both — see `kizen automations step-types show file_content_extraction`. `data_type` is always `image` (`audio_transcription`: `audio`); the CLI sends it |
| `find_single_record` | `sort_field` a bare UUID (a spec api_name on `custom_object` or `"object.field"` resolves); `destination` a value source, written as extraction's `input_value_source` — see [find_single_record](#find_single_record) |
| `business_plugin_app_id` | a bare UUID string — **do not** wrap in `{id: …}` |
| `change_field_value` (choice/status) | `specific_field_value` is the bare option UUID string, or a list of them for checkboxes; a spec label resolves to it |
| `start_automation` | `automation_ids`, `relationship_field_ids`. Each `relationship_field_ids` entry accepts an `"object.field"` ref (or a bare name on `target_object`), as with `archive_record`. Every target must be active, or Kizen 400s "Automation not found" for any record source; the CLI refuses it at plan time (`inactive_start_targets`) |
| `call_automation` | `target_automation_id`, a bare UUID (an api_name or a read's `target_automation` dict 400s); the spec's `target_automation` resolves to it. `target_record_source`, each override's `source`/`destination` and each capture's `source`/`destination` are value sources — see [call_automation](#call_automation) |
| `return_values` | `assignments[]`, each `{source, destination, is_required}` with value sources; `after_return` — see [return_values](#return_values) |
| `archive_record` | `relationship_field_ids` (the spec's `relationship_fields`, `"object.field"` refs, resolve to it), `automation_variable_name`. `record_source` is `this_record`, `related_object_field` or `automation_variable`; `this_record` stores relationship fields sent beside it (confirmed live 2026-11-17) |
| `send_related_contact_email` / `_text` | `send_to_contact_field` (bare UUID; a ref resolves, and a missing one is a plan-time error naming the Contacts relationship fields), `email` / `text` as `{"id": uuid}` |
| variable sources (`initialize_variable`, `update_variable`, extraction `input_value_source`) | `field` (bare UUID); the CLI sends a `field_ref` or `field_id` as `field`. A source with `field_id` and no `field` is a 400, "field is required" (confirmed live 2026-11-17). A `record_variable_field` source takes `variable` (the name) and `field` on that variable's object (confirmed live 2026-11-25) |
| `assign_team_member` | the `*_id` dialect: `role_id`, `employee_id`, `employee_ids`, `field_id`, `related_field_id`. Its `type` is its own six-value enum (`kizen automations step-types show assign_team_member`) |
| `go_to_automation_step` | `step_key`, pointing at a synthesized key |

The `manual` trigger is prepended to every spec automatically if absent.

## Per-type wire behaviour

What each type does on the wire that a spec author never sees. The author-facing
half of each is on its card, `kizen automations step-types show <type>`.

- **`email_received`.** Reads expand each selected inbox to `{id, email}`; the
  write takes bare UUIDs (`_trigger_email_received`). Confirmed live
  2026-10-14.
- **`form_submitted` / `survey_submitted`.** The write sends `{form_id}` /
  `{survey_id}`, and reads return `{form: {id, name, deleted}}` / `{survey:
  …}` (`_trigger_form_submitted`). Confirmed live 2026-11-02.
- **Webhook triggers on `update`.** The live trigger is matched by trigger
  `id`, else by webhook `name`; a renamed trigger without its `id` is a new
  trigger and gets `kizen_api` (`diff` shows it).
- **`code_step` input `entity_variable_field`.** The write takes `{variable:
  {name}, field: {id}}`; the read expands both. A `plugin_code_step` input
  of this type is a 400, `"entity_variable_field" is not a valid choice.`
  Confirmed live 2026-12-22.
- **`secrets` on `code_step` and `plugin_code_step`** go out as `[{name}]`
  (`_secret_names`). A PUT without them clears them. A secret deleted from
  the business still reads on the step as `{name, deleted: true}`, and naming
  it is a 400, "Object does not exist.", so every write drops it
  (`dropped_secret_warnings`). Recreated under the same name, it still reads
  `deleted: true`, but a write naming it grants the new one, so it's kept
  (`mark_recreated_secrets`). A plugin step names a declared secret
  `<install api_name>__<name>`, seen on a marketplace install only; a bare
  name is the same 400 (`declared_secrets`). Confirmed live 2026-12-22.
- **`plugin_code_step`.** A `business_plugin_config` input is `{name,
  input_type, data_type?, is_list?}` on the wire, with no source key. A
  UI-built step reads back in that shape (seen 2026-10-14), bound to a
  parameter the manifest declares `static_value`. Kizen's 2026-10-13 release
  notes say the step receives the install config as a JSON string and that the
  manifest declares the parameter with `input_source: business_plugin_config`.
  Neither is **confirmed live**, and neither is writing one from the CLI.
- **Extraction input.** Both keys, even agreeing, or neither, is a 400: `Only
  one of input_field or input_value_source should be set`. Every read mirrors
  `input_field` into a `context_entity_field` source as well, and nulls
  `input_field` for the other source types; the planner collapses the mirror
  back to `input_field`, so `steps get` output re-applies as it is. The type
  enum also lists `specific_value`, `automation_entity_variable_field` and
  `blank`; those are unprobed as file inputs and pass through with the same
  unwrapping. Confirmed live 2026-10-14.
- **Related-object LLM destinations.** Confirmed live 2026-07-27: the wire
  repurposes `field` as the **relationship hop**, not a second destination.
  `related_object_field` alone 400s (`"Either field or variable should be
  provided"`), and `field` pointed at the destination itself 400s against the
  wrong object (`"field should belong to agentic workflow custom object"`).
  `field_ref`/`field` are accepted as the hop too, the shape the builder UI
  produces.
- **`business_plugin_app_id` on LLM steps.** The write doesn't need it for
  `kizen/*`, but then stores the step with `business_plugin_app: null`,
  unlike a UI-saved step; for any other provider, `model_name` alone 400s with
  `{'business_plugin_app_id': ['Business plugin app not found']}`. The write
  accepts `kizen/pro` with the OpenAI install's id and stores that pairing
  (confirmed live 2026-10-30). Two endpoints return an id that looks right
  and 400s the same way as a missing one:
  - `GET /api/external-integrations/bootstrap` returns each plugin's
    **catalog** id, identical across businesses.
  - `GET /api/external-integrations/business-plugin-apps` returns the correct
    per-business **installed instance** id (each entry's own `id`, not the
    nested `plugin_app.id`), keyed by `plugin_app.api_name` (`gemini`,
    `anthropic`, `open_ai`, `mistral`), but needs a join against the models.
  - `GET /api/automation2/automations/metadata`'s
    `llm.provider_model_details[].plugin_app.id` is the installed id already
    joined to each provider's models. `automations llm-models` reads it.
- **MCP tools on `call_llm`.** `mcp_server` / `run_tools_as` write as
  `mcp_server_id` / `run_tools_as_id`, resolved against the step's pickers:
  `GET /api/mcp-servers/step-options` and `GET
  /api/automation2/automations/run-tools-as-options`. The second leaves out a
  plugin's own service account, and a write naming that account is a 400.
  Reads expand both (`mcp_server {id, name, api_name, …}`, `run_tools_as {id,
  name}`), and every `call_llm` step reads `max_sequential_turns` and
  `tool_failure_policy`, server or not. Kizen, given a PUT that omits both
  ids, keeps the server and clears the account, which leaves a step its own
  validator rejects; so a live step with a server but no account gets neither
  from `update`. Confirmed live 2026-10-27.
- **`update_variable.value_resolution`.** A PUT that omits it keeps the stored
  value on a step whose `id` is carried; only an explicit `null` resets it,
  and the planner drops nulls. Confirmed live 2026-10-14. A POST without it
  stores `null`, which replaces like `overwrite` (re-confirmed 2026-11-11).
  `update` sends a matched step's live value itself, so `diff` shows no
  change.
- **`schedule_activity.target_variable`.** A read expands it to `{id, name,
  data_type, …}`, and `steps get` prints the name again. A step that binds no
  variable reads `target_variable: null` with `overwrite`. A PUT that leaves
  either key out resets it to `null`/`overwrite`; `steps edit` and the
  other read-back verbs send both from the live read. Confirmed live
  2026-10-30. The `schedule` values are those in `GET /api/docs/schema` on
  2026-10-30.
- **A goal's `trigger_activity_logged.scheduled_activity_variable`.** The
  write takes the variable's name; its id is a 400, `variable '<id>' does not
  exist.`, as is an unknown name. A single `string` or `uuid` variable is
  accepted. A read expands it to `{id, name, data_type, data_subtype,
  deleted, is_array, is_return_variable}`. On an automation's own
  `activity_logged` trigger it's a 400, `scheduled_activity_variable is only
  supported on goals.`, and every such trigger reads `null`. A PUT that
  leaves it out clears it. Confirmed live 2026-11-25.
- **A goal's trigger ids change on every PUT; the goal step's id doesn't.**
  Even a PUT that sends the trigger's id back gets a new one (confirmed live
  2026-11-25). So `update` pairs a goal's triggers by `id`, and a trigger
  whose `id` matches none pairs with the unmatched live trigger of its type
  (for `activity_logged`, its `activity_type`) when that kind is unique in
  the goal on both sides. Never by position. An unpaired trigger keeps
  nothing (`scheduled_activity_variable`, a `field_updated` trigger's match
  modes), and `update --dry-run` and `diff` warn about it when live has
  something to keep.
- **Kept settings.** A Kizen PUT without the settings `update` keeps resets
  each to its default, except `stop_execution`'s, which Kizen keeps when the
  block is empty, and `value_resolution` (confirmed live 2026-10-30 and
  2026-11-11).

## Fields that break the bare-scalar convention

This codebase's usual "reads expand, writes take a bare scalar" rule is **a good
prior, not a universal law**. The ones below were confirmed against
`GET /api/docs/schema` — the *full* schema, which covers automation2 in depth,
unlike `/api/docs/public/schema` — and/or a live create. **When wiring a new
step type, check the schema before assuming.**

### `search_records`

`custom_object`, `filter_groups[]`, and `destination_variable` are each an
`{"id": uuid}` / `{"name": str}` **object** on write — not the bare UUID/name
string most other steps use (contrast `modify_related_entities`'s
`object_to_modify`, `archive_record`'s `automation_variable_name`). **Sending
bare strings 500s.**

### `find_single_record`

Confirmed live 2026-11-25. **Write:** `custom_object` and `filter_groups[]` as
`search_records` takes them (`{"id"}` or `{"name"}`); `sort_field` a **bare
UUID** (a `{"id"}` dict 400s "Must be a valid UUID."); `destination` a value
source: `{type, variable | field | relationship_field}` with bare field UUIDs
and the variable by name (a dict 400s "Not a valid string."); `filter_config`
as `search_records` sends it. **Read:** `custom_object`, `sort_field`,
`filter_groups[]` and the destination's `field`/`relationship_field`/`variable`
come back expanded, and `destination` carries `value_custom_object`,
`value_datatype` and `value` as nulls; the CLI collapses them. Unused,
`filter_groups` reads `[]` and `filter_config` null.

Required: `sort_field`, `sort_direction`, `destination`, and `filter_groups`
for `in_group`/`not_in_group`. `custom_filter` with no `filter_config` is
accepted; the CLI refuses it. A PUT that leaves out `when_no_records_found`,
`when_multiple_records_found` or `conflict_resolution` resets it to `error`,
`use_first` or `overwrite`, so `update` keeps the live value. Kizen refuses a
sort field on another object, a variable of another object, and on a global
automation a `context_entity_field` destination.

### `create_related_entity.new_entity_fields`

Confirmed live 2026-12-08. **Write:** each item is `{field_to_modify,
field_resolution, value_source, field_value_mappings}`, with
`field_to_modify` a **bare UUID** (a dict 400s "Must be a valid UUID.") and
`value_source` the value source `find_single_record`'s `destination` takes,
plus `value` for `specific_value`. An item with `specific_field_value` and no
`value_source` 400s "value_source: This field is required."; with both,
`value_source` wins. Kizen sets `value_datatype` from the target field's
type; the CLI never sends it. An option field takes the option's UUID in
`value`: a label is accepted, and then the automation's GET 500s, so the CLI
resolves labels. **Read:** each item carries an `id`, `field_to_modify`
expanded, `value_source` with every key (nulls, `field`/`variable` expanded),
and a `specific_field_value` mirror; the CLI sends none of the three back.
**Every PUT that sends the list gives each item a new `id`**, even one that
sends the read `id` back, so `diff` compares items by position.

The value-source types are `specific_value`, `context_entity_field`,
`related_object_field`, `automation_variable` and
`automation_entity_variable_field`. `blank` 400s ("is not supported"): to
clear a field, send `value: ""` with `overwrite`. `context_entity` 500s, and
on a global automation `context_entity_field` 400s. Source and target fields
must be the same type ("field types should match": text into longtext and
dropdown into radio fail, mappings or not), though a string variable into an
integer is accepted. `name`, `owner` and `stage` 400 (the CLI refuses them
first), a repeated `field_to_modify` 400s, and `add_only`/`remove_only` work
only on multi-value fields.

`new_entity_owner_resolution` and `new_entity_stage_resolution` take
`overwrite` or `update_if_blank`, read `overwrite` when never set, and 400 on
an explicit null. They matter only on a record the step unarchives: left at
`overwrite`, it gets the step's owner and stage. A PUT that leaves them out
keeps them; one that leaves out `new_entity_fields` keeps the list, and `[]`
clears it. The CLI always sends the list, so a spec without it clears it.

### `call_automation`

Confirmed live 2026-12-08. **Write:** `{target_automation_id, target_record_source?,
variable_overrides: [{source, destination}], return_value_assignments:
[{source, destination, is_required, value_resolution}]}`. Every source and
destination is a value source in `find_single_record`'s `destination` shape:
bare field UUIDs, the variable by name. `target_record_source` is
`context_entity`, `automation_variable` or `context_entity_field` (a
relationship field) and must resolve to one record of the target's object.
It's required for a record-based target ("Is required when calling a
record-based agentic workflow.") and must be absent for a global one ("Must
be empty when calling a global agentic workflow."). An override source is
any of the six `return_values` source types; its destination must be a
variable of the callee ("'nope' is not a variable of the called agentic
workflow."), and `value_resolution` on an override is a 400. A capture's
source must be a callee return variable; its destination is any of the four
value-source destination types; `value_resolution` is required, and
`add_only` needs an array or a multi-value field. An undeclared capture
variable 400s ("Variable with name 'nope' does not exist."). Kizen saves a
step whose target is inactive, and each run then pauses ("Called agentic
workflow is deleted or inactive"), so the CLI warns
(`inactive_start_targets`). **Read:** `target_automation {id, name, active,
deleted}`, sources and destinations expanded as `find_single_record`'s.

### `return_values`

Confirmed live 2026-12-08. **Write:** `{after_return?: continue|stop,
assignments: [{source, destination: {type: automation_variable, variable:
<name>}, is_required}]}`. Sources: `automation_variable`,
`context_entity_field`, `related_object_field`,
`automation_entity_variable_field`, `specific_value`, `blank`. Each step must
assign every return variable exactly once ("Must define exactly one value for
every return variable."); the CLI names the missing and extra ones at plan
time. A non-return destination is a 400 ("Must be a return variable of this
agentic workflow."), a field destination too ("is not supported"), and so is
`value_resolution` ("Is not supported for this step."). A PUT that leaves out
`after_return` resets it to `continue`. **Read:** expanded as
`find_single_record`'s, with `value_resolution: null`.

Once any Return Values step exists, the automation's `repeated_return_behavior`
(`skip`|`fail`) is required on POST and PUT ("This field is required when the
workflow has a Return Values step."). `is_callable` is derived: true while a
Return Values step exists, and a sent value is ignored.

### `schedule_activity.association_configs`

Per-object record linkage, for activity types associated with more than one
custom object. Write keys are **flat** —
`custom_object_id`/`relationship_field_id`/`automation_variable_name`, bare
UUIDs and strings — **not** the nested `custom_object: {id}` shape a live read
returns, which the server silently ignores.

`association_source` is `none`/`context_record`/`related_field`/
`record_variable`/`variable_related_field` — **not** `relationship_field`/
`automation_variable`, which 400 with *"… is not a valid choice"*. The
rules for which source fits which object are on `kizen automations step-types
show schedule_activity`.

### `schedule_activity.assigned_to`

Backs all 11 "Assign To" options in the UI (round_robin_all/_role/_team_members,
owner, team_member, team_selector_field, last_active(_role), specific_role,
team_member_from_variable, role_from_variable). Wire keys are
`role_id`/`employee_id`/`employee_ids`/`field_id` — the same `*_id` dialect
`assign_team_member` uses, and a live 400 caught the builder emitting bare
`role`/`employee`/`field` here. `team_selector_field` takes the field as
`field_ref` (`<object>.<field>`), which the CLI resolves to `field_id`, as
it does in every team-member selector.

But **`variable` must be an `{"id"|"name": …}` object** — not the bare name
string this codebase's other variable references use. `assign_team_member` has a
smaller enum with no variable-based options, so it doesn't share this quirk.

## Folders

- **A spec's `folder` goes on the wire as a bare `folder_id`.** A POST with it
  creates the automation in that folder (confirmed live 2026-10-30). A read
  returns `folder: {id, name}`, and that shape is **silently ignored** on write:
  it PUTs fine (200, revision bumps) and the folder doesn't change (confirmed
  live 2026-07-22). `update` and every verb that writes a read-back automation
  send the live folder's `folder_id`, unless the spec names another.
- **Root is a real folder**, `<business_root>`, always present in `kizen
  automations folders list`, not an absent value. `folder_id: null` 400s with
  *"This field may not be null."* (confirmed live 2026-07-22).
- **`automations move` doesn't PUT.** It sends `POST
  /api/automation2/folders/move` with `{"automation_ids": [<id>], "folder_ids":
  [], "new_parent_folder_id": <folder id>}`, which answers 200 with an empty
  body and leaves the revision unchanged (confirmed live 2026-10-30). So it
  works on automations the CLI can't fully read back. With no `--folder` it
  targets `<business_root>`.

## Run endpoints

What `kizen automations start`, `runs` and the diagnostics verbs send. The CLI
behaviour is in `kizen docs show automation-runtime`.

**Starting.** `POST /api/automation2/automations/<automation-identifier>/start`
with `{"record_id" | "client_id": "<uuid>", "variable_overrides":
[{"variable_name": "org_match", "value": "true"}]}`. `record_id` and
`client_id` are mutually exclusive: Contacts (`client_client`) use
`client_id`. `variable_overrides` is a list, not a dict
(`StartAutomationRequest` → `VariableOverrideRequest`), keyed by the
variable's `name`, and `value` is always a nullable string that the server
coerces by the variable's `data_type` (public schema plus a live start). The
response is `{"execution": {ReadAutomationExecution}}`, or `{"execution":
null}` when a UUID was passed as the identifier instead of the api_name.

**Watching.**

```
GET /api/automation2/automation-execution?automation_id=<uuid>&record_id=<uuid>&size=25
GET /api/automation2/automation-execution/<execution-id>
GET /api/automation2/automation-execution/<execution-id>/history
GET /api/automation2/automation-execution/<execution-id>/return-values
```

- `/return-values` gives `{status, error, return_values: {<name>: {data_type,
  data_subtype, is_array, raw_value, display_value}} | null}` for any run. A
  run of an automation with no return variables reads `null` (confirmed live
  2026-12-08). `start --wait` reads it once the run ends.

- The list is cursor-paginated: the response is `{count, links: {previous,
  next}, prev_cursor, next_cursor, results}`, and `cursor=<next_cursor>`
  (with the same filters and `size`) fetches the next page; `next_cursor` is
  null on the last one. There is no DRF `next` key. `size` is capped at 100;
  a missing or invalid `size` gives 25, and `page_size` is ignored. `count`
  is the length of the current page, not a total. Results come newest first
  (confirmed live 2026-11-18).
- On a halted execution the detail carries `paused_on_step` (`{id, type,
  branching_step, label}`).
- **No trailing slash**: `…/<execution-id>/` 404s with an HTML page.
- In `/history`, type and description live in a nested `step` / `trigger`
  object (`{type, description}`), not at the row top level. Timing is
  `execution_time_ms` (null for async steps like `code_step` / `call_llm`)
  plus `created` / `updated`.
- `/history` is a paginated DRF envelope of 100 rows a page; a 211-row run
  came back as three pages (confirmed live 2026-10-16). The CLI follows every
  `next` link.

**Controlling.**

```
POST /api/automation2/automation-execution/<id>/pause
POST /api/automation2/automation-execution/<id>/play             # resume
POST /api/automation2/automation-execution/<id>/cancel           # irreversible
POST /api/automation2/automation-execution/<id>/skip-and-resume
POST /api/automation2/automation-execution/<id>/debug-sendit
POST /api/automation2/automation-execution/<id>/debug-rerun
POST /api/automation2/automation-execution/<id>/debug-restart
POST /api/automation2/automation-execution/<id>/debug-step
```

- pause / play / cancel / debug-sendit take a
  `LightReadAutomationExecutionRequest`: `id`, `automation_id`, `client_id`,
  `record_id`, `status`, `trigger_history_id`, `debug_mode`, all marked
  required though the endpoint implies the action. The CLI echoes the
  execution's own current GET, `status` included; sending the
  pre-transition status worked in every direction tested.
- `skip-and-resume` takes `InlineFormRequest`: `{skip_step_id,
  continue_with_branch?}`. `debug-rerun` / `debug-restart` take
  `DebugRerunRequest`: `{step_id}`. `debug-step` takes `DebugStepRequest`:
  `{action: "execute"|"skip"|"debug", history_id, continue_with_branch?}`.
- Only `debug-sendit` returns an empty/`null` body. `debug-step` returns a full
  `LightAutomationHistory` (the step's new history row, not the execution),
  and the schema `$ref`s the same shape for `debug-rerun`/`debug-restart`
  (confirmed live 2026-08-13). The CLI re-GETs the execution afterwards.

**Diagnostics.**

```
GET /api/automation2/automations/<identifier>/modification-history
  ?date_from=<iso>&date_to=<iso>&event_type=<type>&search=<text>
GET /api/automation2/automations/<identifier>/histories/failures?page=<n>&page_size=<n>
```

`modification-history` accepts more filters than the CLI exposes
(`custom_object_ids`, `has_comment`, `role_ids`, `team_member`,
`include_related`, `ordering`).

## Rules the CLI enforces or defaults

Each rule here was a quirk in the author guide. It now lives in code, so the
guide no longer states it. The function is where to look before changing the
rule.

| Rule | Where | Confirmed live |
|---|---|---|
| Branching is `parent_key` + `parent_branch`; `yes_step_ids`/`no_step_ids` 500 | `AutomationStepDef` (`extra="forbid"`), `_step_condition` | — |
| A condition's `action_on_failure` is `notify_pause`; `notify_continue` 400s. A `return_values` step's is always `notify_pause` | `_action_on_failure` | 2026-12-08 |
| A new variable's `initialize_variable` sits on the unbranched root chain; nested under a branch is a bare 400, found by bisection | `validate_payload` | — |
| `variable.data_type` is one of ten; an unknown one is a bare 500 | `AutomationVariableConfig` | 2026-10-14 |
| Only `string`, `uuid` and `entity` variables can be arrays | `AutomationVariableConfig` | 2026-10-27 |
| An `entity` variable needs `data_subtype`; the server 400s on a missing one or an api_name, so the CLI sends the UUID | `_entity_subtype_errors`, `_step_initialize_variable` | 2026-11-16 |
| Unknown keys in `variable` are dropped silently by the server (`isArray` saved a scalar) | `AutomationVariableConfig` (`extra="forbid"`) | 2026-10-14 |
| A `static` source needs `source_subtype`; without it the server 400s "source_subtype should be one of [...]" | `VariableSourceConfig._static_has_subtype` | 2026-11-17 |
| A `static`, `logged_activity_trigger` or `activity_past_due_trigger` source's `source_subtype` is one of that type's list; the write schema has it as a free string, and the server 400s with the list | `SOURCE_SUBTYPES`, `VariableSourceConfig._known_subtype` | 2026-11-17 |
| `value_resolution` on a scalar variable 400s ("Value resolution is supported for array variables only."); on `initialize_variable` it's dropped; any other value is refused | `_scalar_value_resolution_problem`, `_step_initialize_variable` | 2026-10-14 |
| A new array `update_variable` without `value_resolution` gets `add_only`, the builder's default for a new step since 2026-11-10; a matched step keeps its live value | `_build_step_payload` (`_ARRAY_UPDATE_DEFAULT_RESOLUTION`), `_KEPT_BLOCK_KEYS` | 2026-11-11 |
| A `stop_execution` without `action` gets `stop_and_complete`; on update a matched step keeps its live `action`/`notify`, and a live `null` becomes `stop_and_complete` | `_build_step_payload` (`_STOP_EXECUTION_DEFAULT_ACTION`), `_carry_omitted_step_keys` | 2026-10-30 |
| An option field's label resolves to its UUID; an unknown label is refused. Kizen answers a label with a 500, or saves an automation it can't read | `_option_labels_to_ids` | 2026-10-30 |
| A condition needs at least one rule (empty `query`, a group with no `filters`, `in_group` with no `group_ids`); the UI shows an error on an empty one | `_condition_rules_problem` | reported 2026-09-29 |
| A filter value can't hold a `{{ … }}` merge field; Kizen stores it as text and matches nothing | `_refuse_merge_fields` | 2026-11-02 |
| A `{{ … }}` token naming the trigger record in another step's form is refused (a warning when the live step already carries it), in each item of a static string source's list `value` too | `merge_fields.TEXT_SITES`, `check_step`, `merge_fields_against_live` | 2026-11-25; the Contacts forms and list items are read from Kizen's source, 2026-12-24 |
| Kizen writes a filter rule's `view_model` when none is sent, so the CLI sends none, except where Kizen's is missing or wrong: a variable compared to a record variable's field (left bare), a relative date on a variable or a record variable's field, and a record variable's field compared to another's (the CLI writes the editor's; a raw rule compared to a record variable's field without one warns); `update` keeps an unchanged rule's live one | `_keep_rule_descriptions_and_layouts`, `filtering.VariableValue`, `filtering.FilterCondition.as_dict`, `_unlaid_rule_warnings` | 2026-12-08 |
| Webhook `headers` only with `http_header`, `secret` only with `basic_auth` (Kizen drops them silently); retired `auth_header_name`/`auth_header_value` refused | `TriggerWebhookConfig._validate_auth` | 2026-10-27 |
| Webhook header names are 2-100 characters | `WebhookAuthHeader` | 2026-10-27 |
| Each webhook header's `html_value` is filled the way the UI does, and re-rendered on create/update when stale | `_webhook_auth` | 2026-10-27 |
| On update, a webhook trigger that leaves out `auth_type` keeps its live auth | `_carry_webhook_auth` | 2026-10-27 |
| A date trigger's `time` and `period` are required unless `on_day_and_time`; either missing is a 400 ("This field is required.") | `TriggerOnOrAroundDateConfig._time_unless_from_field` | 2026-11-16 |
| A schedule's `time` is required with a left-out or `specific_time` `time_offset` | `ScheduleOnOrAroundDateConfig._time_when_specific` | 2026-11-16 |
| `on_day_and_time` needs a datetime field, on a date trigger, a goal's trigger and a schedule; a date field 400s "Field must be datetime when date_offset is on_day_and_time" | `_date_field_finding` | 2026-11-17 |
| `days_before`/`days_after` need `date_offset_days` 1 or more (a schedule's static count only); 0 or a left-out count is a 400 | `TriggerOnOrAroundDateConfig._days_with_days_offset`, `ScheduleOnOrAroundDateConfig._days_with_days_offset` | 2026-11-17 |
| `schedule.type` needs its block; other values are refused | `ActivityScheduleConfig._block_matches_type`, `KnownChoices` | 2026-10-30 |
| `past_date_action` and the other choice lists come from the 2026-10-30 schema | `KnownChoices` | 2026-10-30 |
| Two unordered triggers both send `order` 0 | `trigger_order_problem` | — |
| `stage_updated` stage names resolve to UUIDs; an unknown stage, or a non-pipeline target, is a plan error; the description defaults to the UI's text | `_resolve_trigger_stages`, `_resolve_goal_trigger_stages` | 2026-10-30 |
| `update_pipeline_status` and other unwired types are refused | `_unwired_types`, `_build_step_payload` | — |
| `business_plugin_app_id` in a `plugin_code_step` block is refused | `_unread_block_keys` | — |
| Extraction input takes exactly one of `input_field_ref` and `input_value_source` | `_llm_file_step` | 2026-10-14 |
| Extraction `data_type` other than `image` (transcription: `audio`) is refused | `ActionFileContentExtractionConfig`, `ActionAudioTranscriptionConfig` | 2026-11-25 |
| A `find_single_record` with `custom_filter` and no `filter_config`, a group filter type and no `filter_groups`, a destination on the record or a related record in a global automation, or a destination variable that isn't an entity variable of the searched object is refused | `_find_single_record_problem` | 2026-11-25 |
| An LLM destination's relationship hop is auto-detected when exactly one exists, else refused; a choice destination's `options` fill from the field | `_resolve_llm_destinations` | 2026-07-27 |
| LLM `business_plugin_app_id` fills from the catalog; a model the catalog doesn't list is refused without an explicit id; an id of another provider is refused | `_resolve_llm_plugin_app`, `ActionLlmCallConfig` | 2026-10-30 |
| More than one destination on `call_llm`, `file_content_extraction` or `audio_transcription` needs `is_advanced: true` | `_check_destinations` | 2026-11-17 |
| A fallback model is in the catalog, supports the step type, isn't deprecated (`diff` warns) and isn't the primary; its app id fills from the catalog. `steps edit` skips the checks for one that is already live | `_resolve_llm_plugin_app` | 2026-12-22 |
| An AI step's `output_format` is a non-empty object, with exactly one destination; checked again once an update has kept a live schema | `_output_format_problem` | 2026-12-22 |
| Each step text's HTML side (`html_prompt`, `value_html`, `html_content`, `new_entity_name_html`, a `schedule_activity` `note`) is rendered from the plain text when left out or stale | `merge_fields.render_html`, `_text_html`, `_render_text_html` | 2026-11-25 |
| `mcp_server` and `run_tools_as` are set together or not at all | `_llm_tools_pairing_problem` | 2026-10-27 |
| A `start_automation` target must be active | `inactive_start_targets`, `_built_block_problem` | 2026-10-30 |
| A `call_automation` target that is inactive is a warning on `create`, `update`, `steps add\|edit`, `activate`, `diff` and `show`, not a refusal: Kizen saves the step, and each run pauses | `inactive_start_targets` | 2026-12-08 |
| A `return_values` step from a spec or `steps add\|edit` assigns each declared return variable exactly once, and nothing else; the message names the missing and extra variables | `_return_values_problem`, `_built_block_problem` | 2026-12-08 |
| `create` sends `repeated_return_behavior: skip`, the UI's default, for a spec with a `return_values` step that leaves it out; `is_callable` is never sent | `plan_create_automation` | 2026-12-08 |
| A `call_automation` capture with no `value_resolution` gets `overwrite` | `_step_call_automation` | 2026-12-08 |
| A `create_related_entity` can't create a Contact | `_contact_creation_problem` | 2026-10-30 |
| A `create_related_entity`'s `new_entity_fields` can't set `name`, `owner` or `stage` | `_new_entity_fields_problem` | 2026-12-08 |
| An `association_configs` entry with no object is refused (a null `custom_object_id` 400s "This field may not be null.") | `_normalize_association_config` | 2026-10-14 |
| `assign_team_member` keys per `type`; a `related_team_selector_field` hop must be a single-value relationship on `target_object` (skipped on a global automation or an unreadable target). The server 400s *"This field is required for "<type>" type."* and *"Custom object has no single value relationship field with id "<uuid>""* (naming the field passed) | `_assign_team_member_problem`, `_is_single_value_relationship` | 2026-10-16 |
| `create_related_entity` resolution defaults to `add_only` on a to-many field | `_context_field_resolution` | 2026-11-16 |
| One root, no dangling `parent_key`, no cycles, `go_to_automation_step.step_key` names a real key | `validate_payload` | — |
| Every child of a condition or goal but its `merge_branches` has a `parent_branch`; `steps add` of a condition or goal that would adopt steps needs `--adopt-branch`, and `--parent <condition>` needs `--branch`. The server stores a branchless goal child without complaint | `validate_payload`, `insert_step` | 2026-12-16 |
| Step and trigger `order` run `0..N` without gaps or duplicates (a warning) | `_order_warnings` | — |
| A branch group initiator has exactly one `merge_branches` child with no `parent_branch`; a skipped condition or goal needs `continue_with_branch` | `_branch_group_problems` | 2026-09-28 |
| A plain step with two or more children warns (a group's closer isn't a lane; a two-lane loop body counts) | `_fan_out`, `_fan_out_warnings` | 2026-09-28, 2026-10-27 |
| A matched step keeps its live `error_notification_severity_level` | `_KEPT_STEP_KEYS` | 2026-09-28 |
| `step_loop` takes variable names (their ids are a 400); a loop always goes out as `is_branch_group_initiator: true`, because the server stores true even when false is sent; an item variable needs no sources, though the server accepts one | `_step_loop`, `_loop_problems`, `_loop_variable_problems` | 2026-10-27 |
| Loops nest at most three levels, over a different array from every loop around them (Kizen's builder rule; the API accepts six levels and a repeated array) | `_builder_loop_problems` | 2026-10-27 |
| An `exit_loop` sits in a loop body and targets a loop around it; `loop_to_exit` goes out as the loop's key, a matched step's read-back id is turned back into the key, and an update whose target loop has no spec step by `id` is refused; steps hung under one warn | `exit_loop_problems`, `resolve_exit_loop_targets`, `exit_loop_dead_end_warnings` | 2026-11-11 |
| `diff` ignores `is_array_item_variable` and `source_array_variable`, which the server adds to an item variable, and reads a null key in a variable definition as absent | `_DERIVED_VARIABLE_KEYS` | 2026-10-27 |
| `show`, `diff` and `roundtrip` warn, not refuse, about an inactive `start_automation` target, because Kizen also refuses a PUT of an automation whose target was deactivated later. `activate` warns too: its PATCH is accepted, so the automation goes live with the target still off | `inactive_start_targets`, `_inactive_start_targets_in_raw` | 2026-10-30, 2026-12-08 |
| What an update keeps: `active`, `folder`, `skip_non_working_days` (a PUT without it turns a live `true` off), `repeated_return_behavior`, `trigger_throttle_seconds`, `concurrency_limit` and `concurrent_execution_behavior` (non-null live values, through `_merge_server_state`, which also feeds `diff`'s live side; a spec's `no_limit` drops the carried behaviour), webhook auth; on a step whose `id` matches, `description`, `user_description`, `should_skip_execution`, `continue_with_branch` (with a kept skip), `action_on_failure`, `error_notification_severity_level`; on a trigger, `description`, `user_description`, `should_skip_execution`; per type, `schedule_activity` `target_variable`/`variable_field_resolution`, LLM `merge_field_validation`/`is_advanced`/`output_format` (a condition's `llm_decision.merge_field_validation`), the fallback model of an AI step or `llm_decision` (`_settle_live_fallback`), `call_llm`'s MCP pair, `max_sequential_turns`, `tool_failure_policy`, a stop's `action`/`notify`, `update_variable`'s `value_resolution`, an `exit_loop`'s target, `create_related_entity`'s resolutions (context field, variable, owner, stage) and its existing/archived-record actions, a `return_values` step's `after_return`, a code step's `secrets`, a plugin step's `preview_user_id`, and its `secrets` while it runs the same step of the same app and doesn't move from a preview to the published version, and a `field_updated` trigger's match modes, a goal's `activity_logged` `scheduled_activity_variable` (goal triggers pair by `id`, else by a kind unique in the goal) | `_KEPT_STEP_KEYS`, `_KEPT_TRIGGER_KEYS`, `_KEPT_BLOCK_KEYS`, `_carry_omitted_step_keys`, `_kept_trigger_settings`, `_carry_webhook_auth`, `_merge_server_state`, `_update_payload` | 2026-10-30, 2026-12-08, 2026-12-22 |
| A step or trigger without `id` gets a fresh one, orphaning its run history | `_carry_omitted_step_keys` (kept only by `id`) | 2026-08-10 |

## Facts the author guide no longer states

Confirmed-live findings cut from `kizen docs show automation` because
`step-types` now prints the author-facing half, or because only a contributor
needs them. Each keeps its date here.

- **Goal `wait_type`.** `wait_forever` is a 400; `step-types show goal` lists
  `never`, `delay` and `specific_datetime`. Confirmed live 2026-10-14.
- **Branch lanes.** A lane of a `branch` step can be a `branch` step itself,
  merged or not, and a `branch` can follow a merge.
- **`plugin_code_step` round-trips.** `steps` edits to other steps and
  `roundtrip --execute` keep a plugin step's inputs, outputs and secrets
  intact. Confirmed live 2026-10-14.
- **LLM destination defaults.** `is_required` defaults to `false` and
  `confidence_threshold` (extraction only) to `0.7`.
- **`merge_field_validation` UI labels**, confirmed live against the builder
  dropdown: `error_if_required` "Error if any merge field is blank",
  `default_to_unknown` "Default to 'Unknown'", `blank` "Leave Blank".
- **MCP keys on `call_llm`.** `max_sequential_turns` takes 1–32767 (default
  25), and `tool_failure_policy` takes only `never_fail`. Confirmed live
  2026-10-27.
- **Array variables in the builder.** `array_aggregation_mode` is "Choose
  Source Handling" (*Add All Sources* / *First Non-Blank Source Only*) and
  `deduplicate_array` is "Unique Values Only". Confirmed live 2026-10-14.
- **`schedule_activity.note` and `html_note`.** The builder stores the note
  as HTML in `note` and leaves `html_note` null. `html_note` doesn't reach
  the scheduled activity: a step's `html_note` comes back null on the
  activity, `note` filled, and merge fields render from a plain `note` and a
  spanned one alike. Confirmed live 2026-11-25.
- **`schedule_activity` times.** A `specific_time` takes `time` on a 24-hour
  clock: `"21:00"` saves, unlike the date trigger's 12-hour `time`.
  Confirmed live 2026-10-30.
- **`schedule_activity.target_variable`** takes a String or UUID variable;
  `variable_field_resolution` defaults to `overwrite`. Confirmed live
  2026-10-30.
- **Date trigger defaults.** A left-out `skip_non_working_days` reads back
  `null`; `past_date_action`'s other values are `proceed_down_not_met_path`
  and `wait_for_not_met_path_delay`. Confirmed live 2026-10-30.
- **`assign_team_member` sources.** Whether `field_id` may name a
  team-selector field other than the far object's `owner` is unconfirmed (as
  of 2026-08-13).
- **Merge-field spans.** The planner, like Kizen's builder, wraps each token
  in a `kzn-merge-field` span; a bare token is inert text. A token the spec
  already wrapped is sent as written. The span's attributes are in `kizen
  docs show email-templates` (confirmed live 2026-08-26).
- **Where-used endpoint.** `automations where-used` reads `GET
  /api/references/automations/{id}`, whose path takes the UUID or the
  api_name; an unknown one gets a JSON 404, *"No Automation matches the given
  query."* (confirmed live 2026-11-11).
