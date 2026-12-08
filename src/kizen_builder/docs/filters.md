# Filters — one DSL, six surfaces

Kizen filters show up in six unrelated-looking places, and they are all the
same structure underneath. Learn it once here; each surface doc only records
which key holds it.

There are **two layers**, and knowing which one you're writing prevents most
filter bugs:

| layer | what it is | where you write it |
|---|---|---|
| **The DSL** | `{"all"\|"any": [{field, op, value}]}` (or `variable` in place of `value`, below) — friendly, field api_names, option *labels* | `--filter` / `--filter-file`, and `filter_config` in a spec file |
| **The wire** | `{"and", "query": [...], "invalid"}` — query groups, `"custom"::<uuid>` field refs, option UUIDs | what Kizen stores; what you get back from a read |

The CLI resolves the DSL to the wire form against live schema at plan time.
Read a filter back and you get the wire form — so a filter copied out of a live
read is *already* wire-shaped and should be passed through as a raw dict, not
re-run through the DSL.

## Where filters appear

| surface | the key | notes |
|---|---|---|
| `records list --filter` | search body `query` | `kizen docs show records` |
| Filter groups (segments) | `config` | `kizen docs show saved-views` |
| Automation `condition` step | `step_condition.filter_config` | `kizen automations step-types show condition` |
| Automation `search_records` step | `filter_config` | resolved against the step's **own** `custom_object`, not the automation's `target_object` |
| Automation `find_single_record` step | `filter_config` | resolved against the step's own `custom_object`, as `search_records` |
| Dashlets (`dashboards dashlet-config --filter`, or a dashboard spec) | `config.filters.custom_filters` | a spec in `config.filters` compiles against the dashlet's object; an empty filter is a specific literal, not `{}` — `kizen docs show dashboard` |

## The DSL

```json
{ "all": [
    { "field": "account_region", "op": "is_any_of", "value": ["North", "West"] },
    { "field": "account_seats",  "op": ">=",        "value": 10 }
] }
```

- Top level is `{"all": [...]}` (AND) or `{"any": [...]}` (OR).
- `field` is the **bare field api_name**. Option labels are resolved to UUIDs
  against the target object for you.
- **Ops are per field type.** Dropdown/status use `is_any_of`/`not_any_of`,
  numbers use `>=`/`between`, text uses `contains`/`starts_with`. There is
  **no `in` and no `gte`**. Run `kizen filters ops [<field_type>]` for the
  authoritative list per type — that command is generated from the same table
  the resolver uses, so it can't drift.
- **A single condition must still be wrapped** in `{"all": [...]}`. A bare
  `{"field": ...}` is not accepted anywhere — not in `--filter`, not in a
  condition step.
- A variable compared to a static value is a clause type the DSL doesn't
  cover (below): pass a raw wire dict. A **field compared to a variable** is
  in the DSL: give `"variable"` instead of `"value"`, in a condition,
  `search_records` or `find_single_record` step only (below).
- **A value can't be a merge field.** A condition or `search_records` step
  stores `{{ … }}` in a filter value as text and matches nothing (confirmed
  live 2026-10-30 and 2026-11-02), so the CLI refuses one in a filter spec,
  and in a `find_single_record` step's too. Copy the value into a string
  variable and compare to that.
- A pipeline's `stage` field also takes `time_in_stage`, `entered_stage` and
  `left_stage`, which test how long a record has been in a stage and when it
  entered or left one. See [Pipeline stage conditions](#pipeline-stage-conditions).
- Date and date-time fields take `within_past`, `within_future`,
  `not_within_past` and `not_within_future` with `days` or `hours` (date
  fields: `days` only). See [Relative dates](#relative-dates).

## The wire format

```json
{
  "and": true,
  "query": [
    { "id": "query-0", "and": true, "filters": [
        { "type": "fields_v2", "field": "\"custom\"::<field-uuid>",
          "subtype": "custom", "condition": "is_blank", "value": false },
        { "type": "fields_v2", "field": "\"custom\"::<another-uuid>",
          "subtype": "custom", "condition": "is_any_of",
          "value": ["<option-uuid-1>", "<option-uuid-2>"] } ] },
    { "id": "query-1", "and": false, "filters": [
        { "type": "fields", "field": "display_name",
          "subtype": "non_custom", "condition": "=", "value": "some text" } ] }
  ],
  "invalid": false
}
```

Rules:

- Top level is exactly `{and, query, invalid}`.
- Each query group is `{id, and, filters[]}`. **`id` is required** and
  conventionally `"query-0"`, `"query-1"`, … `and: true` means AND *within* the
  group, `and: false` means OR within it.
- Multiple query groups are ANDed together when the top-level `"and": true`.
- **Custom fields:** `type: "fields_v2"`, `field: '"custom"::<uuid>'`,
  `subtype: "custom"`.
- **Non-custom / system fields:** `type: "fields"`, `field: "<api_name>"`,
  `subtype: "non_custom"`.
- **`value` may never be null** — use `false` for a blank check, `""` for an
  empty-text check.
- **Kizen writes the editor's layout.** Kizen writes the layout
  (`view_model`) its workflow editor reads on every field rule saved without
  one: in condition, `search_records` and `find_single_record` steps, on
  create and update, and on filter-group and dashlet rules too (confirmed
  live 2026-12-08). It keeps a layout a client sends. The CLI sends none.
  `update` keeps the card text (`description`) and the layout on a rule the
  spec leaves as it is. The editor showed Kizen's layout right for `stage`
  and `owner` rules, the stage-time ops ("more than 3 days" included), the
  four relative-date ops and a sample of rules on every other field type
  (checked 2026-12-08).

- **A relationship field has two operators in the editor: Contains and
  Does Not Contain.** There is no "Is Any Of" on a relationship. Contains is
  spec op `is_any_of`, wire `is_any_of`. Does Not Contain is spec op
  `not_any_of`, wire `is_none_of`; that wire value is read from the editor's
  code, not from a saved rule. The spec's `contains`/`not_contains` write
  the `contains` token, which the editor never writes.

### Record-field operators

| operator | value | meaning |
|---|---|---|
| `is_blank` | `true` | field is empty |
| `is_blank` | `false` | field has a value |
| `=` | `"<string>"` | equals |
| `>` | `"<ISO date>"` | later than (dates) |
| `is_any_of` | `["<uuid>", …]` | option is one of (choice fields) |

**There is only one blank-check token for record fields — `is_blank`,
distinguished by its boolean value.** There is no separate `is_not_blank` here.
This matches what the records-search UI itself sends and what the CLI's own DSL
emits.

A legacy dashlet-filter helper once emitted a distinct `is_not_blank` token for
"has a value", and that was confirmed working against dashlets at the time — so
Kizen may accept both spellings for `fields_v2`. It is not what the modern UI
or this CLI produce; treat `is_not_blank` on a *record field* as
legacy/unconfirmed and use `is_blank` + `false`.

Do not confuse that with the genuinely distinct `is_not_blank` token used by
**variable** conditions, below — a different clause type with a different
token set.

#### Pipeline stage conditions

A pipeline's `stage` field takes `=`, `!=`, `is_any_of` and `not_any_of`, plus
three ops of its own. Each of the three takes one stage in `value`, by name
(case-insensitive) or UUID, and exactly one comparison key:

```json
{ "all": [
    { "field": "stage", "op": "time_in_stage", "value": "Negotiation",
      "more_than": 14, "units": "days" },
    { "field": "stage", "op": "entered_stage", "value": "Qualified",
      "later_than_or_on": "2026-10-01" }
] }
```

| op | comparison key | its value |
|---|---|---|
| `time_in_stage` | `more_than` or `less_than` | a whole number, with `units` of `days` (the default), `hours` or `weeks` |
| `entered_stage`, `left_stage` | `on`, `not_on`, `earlier_than`, `earlier_than_or_on`, `later_than` or `later_than_or_on` | a fixed date, `YYYY-MM-DD` |

- `entered_stage`/`left_stage` take fixed dates. For a date field in the last
  or next N days, use the [relative date ops](#relative-dates).
- **`time_in_stage X` also matches records that have since left X.** "Stuck in
  X for more than N days" needs the current stage as well (confirmed live
  2026-10-30):
  `{"all": [{"field": "stage", "op": "=", "value": "X"}, {"field": "stage", "op": "time_in_stage", "value": "X", "more_than": N}]}`.
- A stage name that isn't on the object is a plan error, for every stage op,
  rather than a 400 or a 500 from the server.

Some default fields take fewer ops than their field type, and `kizen filters
ops` lists only the per-type ones (from the code, not live-probed):

| default field | ops |
|---|---|
| `created`, `updated` | the date ops except `is_blank` |
| `owner` | `=` `!=` `is_any_of` `is_none_of` `is_me` |
| `email_status` | the single-select ops except `is_blank` |
| `stage` | `=` `!=` `is_any_of` `is_none_of` |

#### Relative dates

A date or date-time field in the last or next N days, or outside them. Each
op takes exactly one of `days` or `hours`, a whole number of 1 or more, and
no `value`:

```json
{ "all": [
    { "field": "close_date", "op": "within_past", "days": 7 },
    { "field": "follow_up_at", "op": "not_within_future", "hours": 12 }
] }
```

| op | the editor's label | wire `condition` | wire `direction` |
|---|---|---|---|
| `within_past` | Within Past | `between` | `past` |
| `within_future` | Within Future | `between` | `future` |
| `not_within_past` | Not Within Past | `!between` | `past` |
| `not_within_future` | Not Within Future | `!between` | `future` |

The wire `value` is `{"unit": "days"|"hours", "anchor": "now", "offset":
"<N>", "direction": "past"|"future"}`, with `offset` a string. Confirmed live
2026-12-08 on records search, filter groups and condition steps (a dashlet
saves and reads the rule back; its data was not checked):

- Bounds are inclusive: past 7 days is today−7 through today.
- `days` on a date-time field counts whole calendar days, with all of today
  included: "past 2 days" matched a value 5 hours ahead.
- `hours` on a date field matches nothing, with no error, so the CLI refuses
  it.
- Not Within excludes records whose date is blank.
- The units are `days` and `hours` only. Kizen refuses `weeks`, `months`,
  `minutes` and `years`.

## Variable-comparison clauses (automations only)

Comparing an automation variable to a static value is a different `type`, and
the DSL doesn't cover it — write the raw dict. A read shows it like this; send
it without `description` and `view_model`:

```json
{
  "type": "variable",
  "subtype": "automation_variable",
  "lhs_variable_name": "<variable_name>",
  "condition": ">=",
  "rhs_value": "5.5",
  "rhs_value_type": "static",
  "description": "Variable Value '<variable_name>' More Than Or Equal To Static Value 5.5",
  "view_model": [
    ["filter_type", { "vars": [
        ["fields_settings_search", true],
        ["custom_object_id", "<object-uuid>"],
        ["object_type", "standard"],
        ["client_tag_field_id", "<client-tag-field-uuid>"]
      ], "filter_type": "variable" }],
    ["lhs_variable", { "name": "<variable_name>", "data_type": "number" }],
    ["condition", "more_than_or_equal_to"],
    ["value_type", "static"],
    ["value", "5.5"]
  ]
}
```

Leave `view_model` out of a raw rule; Kizen writes it (confirmed live
2026-12-08). The exception is a variable compared to a Record Variable
Field, which gets none. The editor uses a step's layouts only when every
rule in the step has one, so it showed nothing of a step holding such a
rule (2026-12-08). The rule still runs.

Operator mapping (the `condition` key vs its `view_model` string):

| API `condition` | `view_model` string | label |
|---|---|---|
| `>=` | `more_than_or_equal_to` | More Than Or Equal To |
| `=` | `equals` | Equals |
| `=` on a boolean | `is_yes` (`rhs_value: true`) / `is_no` (`false`) | Is Yes / Is No |
| `<=` | `less_than_or_equal_to` (not confirmed) | Less Than Or Equal To |
| `<` | `less_than` (not confirmed) | Less Than |
| `>` | `greater_than` (not confirmed) | Greater Than |

`>=`, `=` and the boolean pair are from UI-built clauses. A boolean rule's
`view_model` stops after its `condition` entry, with no `value_type` or
`value`. The other three rows have not been seen in a UI-built clause.

For a blank check **on a variable**, `condition` is `is_blank` or
`is_not_blank` — a distinct pair of tokens from the record-field
`is_blank`+boolean form above, confirmed from real captured GET responses. Here
`view_model`'s `["condition", …]` entry uses that same string rather than the
`less_than`-style mapping.

`rhs_value` is always a string.

## Comparing a field to a variable (condition, search_records and find_single_record steps)

The UI's "Variable" option on a rule compares a record field to an
automation variable instead of a literal. In the DSL, name the variable:

```json
{ "all": [
    { "field": "status", "op": "is_any_of", "variable": "allowed_statuses" },
    { "field": "email", "op": "=", "variable": "customer_email" }
] }
```

- `variable` replaces `value`; give one or the other.
- Ops: a text or email field takes `=` or `contains` and a single string
  variable. The other field types take `is_any_of` or `not_any_of` and an
  array. Labels vary by field type: checkboxes and relationship fields say
  "Contains Any Of" / "Contains None Of".
- The variable must be declared in the same automation, by an
  `initialize_variable` step or as a `search_records` destination (an entity
  array of the searched object). A `find_single_record` destination isn't a
  declaration: Kizen refuses an undeclared one. The planner checks its kind against the
  field. Kizen writes the rule's layout when it's saved.
- For a dropdown, the array can hold option names or option UUIDs: a test
  run on 2026-10-14 matched with each. The other field types were not run.
- Every other filter surface rejects `"variable"`: records search, filter
  groups and dashlets.

Which variables the UI offers for each field type (confirmed live
2026-10-14; email 2026-10-30):

| field type | variable kinds | ops |
|---|---|---|
| `dropdown` | string array, UUID array | `is_any_of`, `not_any_of` |
| `checkboxes` | string array, UUID array | `is_any_of`, `not_any_of` |
| `team_selector` | string array, UUID array, a single `employee` variable | `is_any_of`, `not_any_of` |
| `relationship` | string array, UUID array, entity array of the related object | `is_any_of`, `not_any_of` |
| `text`, `email` | a single string variable | `=`, `contains` |

The wire clause is the field's usual clause with the variable's name as
`value` and `"value_type": "variable"`. The `condition` token is the same one
a literal would get (checkboxes `not_any_of` is `!has_any`).

A `search_records` email `=` rule compared to a string variable ran and
matched (confirmed live 2026-11-02), and so did one in a
`find_single_record` step (confirmed live 2026-11-25).

## Writing a condition step's filter, start to finish

1. `kizen objects get <object>` — field UUIDs are shown inline for every field,
   and every choice/status/yesnomaybe field's `options` array carries
   `{id, name, code}`. **No separate API call is needed for option UUIDs.**
2. Build the filter. Prefer the DSL and let the CLI resolve it; drop to the
   wire form only to compare a variable to a static value.
3. The planner sets `action_on_failure: notify_pause` for you — a condition
   step is rejected with 400 without it.
4. Wire the branches: each child step sets `parent_key` to the condition's key
   plus `parent_branch: "yes"` or `"no"`.

## See also

- `kizen filters ops [<field_type>]` — the authoritative per-type operator list.
- Each surface's own doc for the key its filter lives under (table above).
