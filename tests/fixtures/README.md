# Test fixtures

Real Kizen API output captured via the CLI from internal test environments,
then sanitized (people, emails, env labels, and external product names
replaced; no credentials, business IDs, or signed URLs were ever present).
Internal UUIDs are kept intact so cross-references between files still
resolve (e.g. option UUIDs inside object fields, field UUIDs inside
automation steps).

## Shapes

- `objects/*.json` — `kizen objects get <name> --json` output (tool-level
  shape: `api_name`, `categories`, `fields` with inline `options`).
  `objects/list.json` is `kizen objects list --json`.
- `automations/*.raw.json` — `kizen automations get <name> --raw` output
  (the unmodified API response). `automations/list.json` is the tool-level
  list output. `automations/stage_time_filter_config.json` is one step's
  `filter_config` from a UI-built search_records step on a pipeline,
  2026-10-30: `entered_stage` and `time_in_stage` clauses, with the UI's
  `view_model` and `description`.
- `activities/site_visit_report.json` — `kizen activities get --json` output
  for a type built in the UI on cli-testing (2026-07-17), trimmed to its
  fields and its four visibility rules, which the editor wrote with its
  `view_model`: `is_not_blank` on a longtext, four OR'd filters on a
  dropdown (`=`, `!=`, `is_none_of`, `is_blank`), `>=` on a rating, and
  three date filters AND'd.
- `automations/loops.raw.json` — spec-built and read back 2026-10-27. One
  step on the merged condition's `no` branch was removed by hand afterwards:
  the condition's `no_steps` is emptied and the `order`s after it are
  renumbered. Re-capture from the drift tier's `drift_loops` spec.
- `automations/nested_loops.raw.json` — built in Kizen's builder 2026-11-11,
  read back unchanged; its exit loop targets the outer loop.
- `automations/find_single_record.raw.json` — four find_single_record steps
  built in Kizen's builder 2026-11-25, one per destination type and filter
  type. Trimmed to those steps and the `found_policy` variable they write: the
  steps between them were removed and `order` and `parent_step_id` renumbered
  into a chain, and the manual trigger, `revision`, timestamps and the
  remaining top-level keys come from `extraction_input_sources.raw.json`.
  Object and field names were renamed to `claims`/`policies`.
- `automations/condition_relative_dates.raw.json` — a condition step built in
  Kizen's builder 2026-12-08: Within Past 7 days on a date field, Within
  Future 12 hours on a date-time field, and a string variable compared to a
  Record Variable Field. Trimmed to that step and the two
  `initialize_variable` steps that declare its variables: the
  `call_automation` step before it and the step on its branch were removed,
  and the condition's `order` and `parent_step_id` renumbered. The automation
  was renamed. `test_filter_specs.py` compiles both the relative-date rules
  and the Record Variable Field rule (its layout included) to these rules.
- `automations/condition_record_variable_rules.raw.json` — a condition step
  built in Kizen's builder 2026-12-08 with six rules joined by OR: a record
  variable's Name Equals a static value, its integer Less Than another record
  variable's integer, its text Equals a string variable, its date Within Past
  7 days, a date variable Within Past 7 days and a date-time variable Not
  Within Future 12 hours. Read back unchanged, with the variables' object and
  fields renamed to `projects` (`summary`, `score`, `due`) and the automation
  renamed. `test_filter_specs.py` compiles each rule's spec form to these
  rules, with the layout where the CLI writes one.
- `automations/create_related_new_entity_fields.raw.json` — a
  create_related_entity step built in Kizen's builder 2026-12-08 on a
  pipeline object, with two `new_entity_fields` items (a longtext and an
  integer, the second `update_if_blank`) and `new_entity_owner_resolution:
  update_if_blank`. Trimmed to that step and the `rec_var` variable step it
  writes to: the steps between them were removed, the variable list cut to
  `rec_var`, and `order` and `parent_step_id` renumbered into a chain.
- `automations/return_values.raw.json` — an automation built in Kizen's
  builder 2026-12-08: two return variables (`out_msg`, `out_date`) and a
  third variable, then two Return Values steps (`continue`, then `stop`),
  with `repeated_return_behavior: fail` and `is_callable: true`. Read back
  unchanged; the automation and object names were renamed.
- `automations/call_automation.raw.json` — its caller, built in Kizen's
  builder 2026-12-08: a Call Agentic Workflow step on an entity variable's
  record, with a specific-value and a record-variable-field override and a
  variable and a field capture. Trimmed to that step and the two variables
  before it: the condition and create-record steps after it were removed.
  The automation and object names were renamed.
- `records/`, `executions/`, `team/` — tool-level `--json` output.
  Exceptions: `executions/detail_form_submission.json` and
  `executions/history_form_submission.json` are hand-authored to the OpenAPI
  schemas (`ReadAutomationExecution` / `LightAutomationHistoryWithDescription`)
  rather than captured live. They back `test_runs.py`'s endpoint-path and
  field-mapping regression tests.
- `business/variables.json` — the `business_variables` list from
  `GET /api/business/{id}`, captured 2026-11-12, values sanitized.
- `errors/html_404.html` — the HTML body the API returns on 404 (e.g. a wrong
  path such as the old trailing-slash execution-detail URL), used to test
  error extraction.
- `permissions/permission_group_detail.json` and `permissions_meta_data.json`
  — trimmed live captures (`kizen permissions group --raw` / `meta`),
  2026-09-25. The group carries one section control in each wire dialect
  (`homepages_section.customize_homepages` as a bare bool,
  `dashboards_section.customize_dashboards` as `{view, edit, remove}`) plus
  the contacts block and one custom object, each with `all_records`,
  `associated_records` and its field entries. The captured group is a
  `plan_create_permission_group()` default build, read back as-is, except
  for two values set before the create: `customize_homepages: true` and
  `dashboards_section = {enabled: true, customize_dashboards: {view: true,
  edit: true, remove: false}}`. A plain default build zeroes both, which
  breaks the `describe_group`, section-diff and reset tests that rely on
  them, so recapture with the same two values. `summary` is recounted to
  match the trimmed controls rather than the tenant's. The meta file is the
  matching catalog: those two sections, those two control descriptors, and
  `order` trimmed to match. `permission_group_list.json`, `role_list.json`, and
  `role_detail.json` are still hand-authored and round out the read/resolve
  surface. UUIDs and the group name are replaced with `conftest.py`'s
  `00000000-0000-4000-8000-…` convention and `Sample Group`.
- `mcp_servers/` — live captures from 2026-10-27, sanitized (server,
  person and service-account names, emails, host and business id replaced).
  `list.json` is a `GET /api/mcp-servers` page: the system `readonly` server
  plus `support_tools`, whose `detail.json` is shared with one service account
  as a team member. Both were re-captured 2026-11-11 (after Kizen's
  2026-11-10 release), when `support_tools` also took one `deep_wiki` upstream
  tool. `detail_readonly.json`, `tools.json`, `step_options.json` and
  `events_history.json` (newest first; three updates and the create) are the
  2026-10-27 raw responses. `upstream_servers.json` (a
  `GET /api/mcp-upstream-servers` page: `deep_wiki`, connected with no auth,
  and `slack`, needing OAuth with no tools) and `upstream_tools.json`
  (`deep_wiki`'s `/tools`) are 2026-11-11 captures with upstream server, tool
  and owner ids replaced.
- `references/` — raw `GET /api/references/custom-objects/{o}/fields/{f}`
  bodies from cli-testing, 2026-11-11. `field_used.json` is a team-selector
  field named by one merge-field message, two automations' conditions and one
  filter group (the automation and message names replaced);
  `field_unused.json` is a field nothing uses; `field_403.json` is the body
  Kizen returns for the built-in `created`, `updated` and `display_name`
  fields. `role_used.json` is `GET /api/references/roles/{id}` for the Sales
  role (one automation step, one homepage dashlet, one team member) with one
  of Admin's `sharing_settings` entries added, since Sales has none;
  `role_unused.json` is a role nothing names. `group_used.json` is
  `GET /api/references/permission-groups/{id}` for the Admin group (two
  service accounts, renamed, and the Admin role, whose `name` key became
  `display_name` in Kizen's 2026-12-21 release). `automation_used.json` is
  `GET /api/references/automations/{id}` for an automation another one starts
  from two `start_automation` steps, with one null-name
  `conditional_content` message taken from another automation's body;
  `automation_unused.json` is one nothing uses. `activity_used.json` is
  `GET /api/activities/{id}/references` for an activity type with one logged
  activity, one `schedule_activity` step and one `activity_logged` trigger,
  with one homepage dashlet taken from another type's body.
  `object_used.json` is `GET /api/references/custom-objects/{id}/` for
  Contacts, `form_used.json` is `GET /api/references/forms/{id}` and
  `survey_used.json` is `GET /api/references/surveys/{id}`, each of the last
  two with one automation trigger. All three are 2026-12-22 captures with form,
  survey and automation names replaced; the object one is trimmed to at most
  two entries a section.
- `automations/llm_metadata.json` — the `llm` key of
  `GET /api/automation2/automations/metadata`, captured 2026-10-30 and
  trimmed to the `kizen` row and four `open_ai` models, with `secrets`
  emptied. Each row's `plugin_app.id` is that provider's install in the
  business, so the kizen one is a per-business id, not a catalog id.
  `patch_live_lookups` serves it.

## Coverage

Field types covered across the object fixtures: text, longtext, email,
phonenumber, checkbox, checkboxes, dropdown, status, yesnomaybe, radio,
date, datetime, integer, decimal, money, files, rating, relationship,
team_selector, dynamictags, timezone. (`radio`/`rating` specimens: `patients`
`preferred_contact_method`/`pain_level`, captured live 2026-07-20 — a `rating`
field with no `--option`s given auto-generates a 5-point scale with codes
`"1"`-`"5"`, confirmed live.)

Trigger types covered: manual, new_entity_created, activity_logged,
on_or_around_date, webhook, schedule (unsupported-type error path),
form_submitted, survey_submitted. The last two are
`automations/form_and_survey_triggers.raw.json`, a CLI-built automation on a
custom object captured 2026-11-02; no UI-built one with either trigger exists
on the test environment.
Step types covered: condition, code_step, stop_execution, archive_record,
go_to_automation_step, start_automation, change_field_value,
modify_related_entities, create_related_entity, initialize_variable,
update_variable, call_llm, file_content_extraction, schedule_activity,
plugin_code_step, delete_scheduled_activity (unsupported-type error path).

## Refreshing

Re-capture with the read-only CLI commands above and re-run the sanitizer
(replacements listed at the top of the script) before committing. Never
commit raw captures directly.
