# Filters — one DSL, six surfaces

Kizen filters show up in six unrelated-looking places, and they are all the
same structure underneath. Learn it once here; each surface doc only records
which key holds it.

There are **two layers**, and knowing which one you're writing prevents most
filter bugs:

| layer | what it is | where you write it |
|---|---|---|
| **The DSL** | `{"all"\|"any": [{field, op, value}]}` (or `variable` in place of `value`, below; `record_variable` for a record variable's field) — friendly, field api_names, option *labels* | `--filter` / `--filter-file`, and `filter_config` in a spec file |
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
| Automation `condition` step | `step_condition.filter_config` | fields resolve against the automation's `target_object`; on a `global` automation only `variable_value` and `record_variable` clauses work — `kizen automations step-types show condition` |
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
- `field` is the **bare field api_name** on the filtered object, or on a
  record variable's object with `record_variable` (automations only, below).
  Option labels are resolved to UUIDs against that object for you.
- **Ops are per field type.** Dropdown/status use `is_any_of`/`not_any_of`,
  numbers use `>=`/`between`, text uses `contains`/`starts_with`. There is
  **no `in` and no `gte`**. Run `kizen filters ops [<field_type>]` for the
  authoritative list per type — that command is generated from the same table
  the resolver uses, so it can't drift.
- **A single condition must still be wrapped** in `{"all": [...]}`. A bare
  `{"field": ...}` is not accepted anywhere — not in `--filter`, not in a
  condition step.
- A variable is tested with a `variable_value` clause, and a field or
  variable can compare to a record variable's field with
  `record_variable_field`, in automation steps only (below). A **field
  compared to a variable** gives `"variable"` instead of `"value"`, in a
  condition, `search_records` or `find_single_record` step only (below).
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
  live 2026-12-08). It keeps a layout a client sends. The CLI sends none,
  except on a variable compared to a record variable's field, which Kizen
  doesn't lay out ([below](#variable-comparison-clauses-automations-only)).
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

A blank check on a **variable** sends the same `is_blank` + boolean; the
editor writes `is_not_blank` there only as the layout's token (Boolean and
blank variables, below; confirmed live 2026-12-16).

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

The editor's "Variable Value" rule tests an automation variable. In the DSL,
name the variable and give a `value` or a `record_variable_field` (a field of
the record in a record variable, as `"<variable>.<field>"`):

```json
{ "all": [
    { "variable_value": "score", "op": ">=", "value": 5.5 },
    { "variable_value": "got_msg", "op": "=", "record_variable_field": "account.name" }
] }
```

- In a condition, `search_records` or `find_single_record` step only. This
  includes a condition step on a global automation. The variable must be
  declared (as for `variable`, below), and the record variable must hold one
  record: a single entity variable.
- The variable is a string, number, date, date-time or boolean. Ops, with
  the `view_model` token Kizen's layout writer gives each (confirmed live
  2026-12-08; boolean and blank 2026-12-16):

| kind | ops (token) |
|---|---|
| string, number, date, date-time | `=` (`equals`), `!=` (`does_not_equal`) |
| string | `contains`, `not_contains` (wire `!contains`, `does_not_contain`), `starts_with`, `ends_with` |
| number | `<` (`less_than`), `<=` (`less_than_or_equal_to`), `>` (`more_than`), `>=` (`more_than_or_equal_to`) |
| date, date-time | `<` (`earlier_than`), `<=` (`earlier_than_or_on`), `>` (`later_than`), `>=` (`later_than_or_on`) |
| boolean | `=` with `true` or `false` (`is_yes` / `is_no`) |
| any | `is_blank`, `not_blank` (`is_blank` / `is_not_blank`) |

A date or date-time variable also takes the relative date ops, with `days`
or `hours` as on a field (Relative dates, above). `hours` needs a date-time
variable: on a date variable it matches nothing, with no error, so the CLI
refuses it (confirmed live 2026-12-08).

```json
{ "all": [{ "variable_value": "due_date", "op": "within_past", "days": 7 }] }
```

The wire is `"rhs_value": {unit, anchor: "now", offset, direction}`,
`"rhs_value_type": "static"` and `condition` `between` or `!between`. Kizen's
layout for it is wrong (none at all on `!between`), so the CLI writes the one
the editor saves, ending `["interval_value", "7"], ["interval", "days"]`. A
date variable 3 days back was within the past 7 days and one 10 days back
wasn't; a date-time variable 5 hours ahead was within the next 12 hours, and
not within the next 2 (confirmed live 2026-12-08).

A read shows the static rule like this:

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

A global automation's rule has no `custom_object_id` or `object_type` in its
`filter_type` vars (confirmed live 2026-12-16).

`rhs_value` is always a string, except a boolean's. Compared to a record variable's field,
`rhs_value` is the record variable's name, `rhs_value_type` and `value_type`
are `entity_variable_field`, and `entity_variable_field` is the field's
UUID.

Kizen writes the `view_model` for a static rule, but none for one compared
to a record variable's field, so the CLI writes that one, as the editor
saves it (2026-12-08). The editor uses a step's layouts only when every rule
in the step has one, so a raw rule of that kind sent without a `view_model`
blanks its whole step (2026-12-08); the planner warns. It still runs. Leave
`view_model` out of any other raw rule; Kizen writes it.

A string variable `=` a record variable's name ran true, and false with
another value; a number variable `>=` 5.5 ran true. A number variable `>=` a
record variable's integer and a date variable `>` its date ran true, and
the first went false with the number below the integer. In
`search_records`, a number variable `>=` 5 matched every record when true
and none when false, and a date variable `<` a record variable's date
matched none when false; in `find_single_record`, a string variable `=` a
record variable's name found a record (confirmed live 2026-12-08).

### Boolean and blank variables

```json
{ "all": [
    { "variable_value": "is_vip", "op": "=", "value": true },
    { "variable_value": "source", "op": "not_blank" }
] }
```

- A boolean variable takes `=` with a JSON `true` or `false`, nothing else.
  The wire is `"condition": "="`, `"rhs_value": true` (a JSON bool) and
  `"rhs_value_type": "static"`. Kizen also saves and runs `!=` and a string
  `"true"`, but writes no layout for them and the editor never saves them,
  so the CLI refuses them.
- `is_blank` and `not_blank` work on a variable of any kind, arrays and
  record variables included, and take no `value`. The wire is
  `"condition": "is_blank"` with `"value": true` (blank) or `false` (has a
  value), and no `rhs_value`. The editor writes `is_not_blank` only as the
  layout's token. As a `condition` with no `value` the write is refused
  with `'value': ['This field is required.']`; with a bool `value` it
  saves, and what it then matches is unchecked (2026-12-16).
- Kizen writes the editor's layout for both, ending at its `condition`
  entry (`is_yes`, `is_no`, `is_blank`, `is_not_blank`), so the CLI sends
  none. A boolean variable `= true` ran true when set true and false when
  set false; an unset variable is blank, and one set to `"x"` or `3` isn't
  (confirmed live 2026-12-16).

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
- Every other filter surface rejects `"variable"`, `"variable_value"`,
  `"record_variable"` and `"record_variable_field"`: records search, filter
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

### Or a record variable's field

`record_variable_field` in place of `value` compares the field to a field of
the record in a record variable (a single entity variable), as
`"<variable>.<field>"`; the field is an api_name or UUID on the variable's
object:

```json
{ "all": [{ "field": "email", "op": "=", "record_variable_field": "account.email" }] }
```

- Text and email fields take `=`, `!=`, `contains`, `not_contains`,
  `starts_with` and `ends_with`. Integer, decimal, money, date and date-time
  fields take `=`, `!=`, `<`, `<=`, `>` and `>=`.
- The wire clause is the field's usual clause with the record variable's
  name as `value`, `"value_type": "entity_variable_field"` and the field's
  UUID as `entity_variable_field`. Kizen writes the rule's layout.
- A condition with a date field `<` a record variable's date ran true on an
  earlier record and false on the same day. `search_records` by name and
  `find_single_record` by date each found the one matching record
  (confirmed live 2026-12-08).

## Filtering on a record variable's field (condition, search_records and find_single_record steps)

The editor's "Record Variable Fields" rule tests a field of the record held
in a record variable (a single entity variable), not the filtered record.
In the DSL, add `record_variable` to a field condition:

```json
{ "any": [
    { "record_variable": "account", "field": "status", "op": "=", "value": "Active" },
    { "record_variable": "account", "field": "renewal_date", "op": "within_past", "days": 7 },
    { "record_variable": "account", "field": "owner_email", "op": "=", "variable": "wanted" },
    { "record_variable": "account", "field": "seats", "op": "<", "record_variable_field": "parent.seats" }
] }
```

- `field` is an api_name or UUID on the record variable's object, and every
  op that field type takes works, with option names resolved as usual. The
  value is a `value`, a `variable` or a `record_variable_field`, with the
  same rules as on a field (above). The stage field and its ops are refused.
- It works in a global automation's condition step.
- The record variable must be declared in the automation and hold one
  record. If it's empty when the rule runs, the step fails with "Entity
  variable '<name>' has no value." and the run pauses (confirmed live
  2026-12-08).
- In `search_records` and `find_single_record` the rule doesn't depend on
  the searched record, so it matches every record or none.

The wire rule (confirmed live 2026-12-08):

```json
{
  "type": "variable",
  "subtype": "entity_variable_field",
  "entity_variable_name": "account",
  "field": "status",
  "condition": "=",
  "value": "<option-uuid>"
}
```

- `field` is the api_name, as the editor saves it. A default field's UUID
  is refused ("is not a valid choice"); a custom field's bare UUID is taken,
  and `"custom"::<uuid>` is refused.
- A `variable` adds `"value_type": "variable"`, with the variable's name as
  `value`. Another record variable's field adds `"value_type":
  "entity_variable_field"`, with that variable's name as `value` and the
  field's UUID as `entity_variable_field`.
- Kizen writes its own layout for the rule: the filtered object in
  `filter_type`, then `entity_variable` and a `field_id` lookup on the
  record variable's object, then the field rules' tail. For a text field
  `=` a static value or a variable, it equals the editor's (confirmed live
  2026-12-08); other kinds haven't been compared with an editor save.
- Kizen's layout is wrong in two cases, and the CLI writes the editor's
  instead. On a relative date it writes the op and the raw `value` dict,
  without the editor's `value_type`, `interval_value` and `interval`.
  Against another record variable's field it writes the variable's name as
  a static value; a raw rule of this kind sent without a layout gets a
  planner warning.
- In a `search_records` or `find_single_record` step, the CLI's layout names
  the searched object in `filter_type`. That's only been run where the
  searched object was the automation's own.

Text, number, dropdown, checkbox, blank and date rules ran with the expected
result, and so did relative dates in days and hours, a string variable, and
another record variable's integer (`<` true, `>` false). A `search_records`
rule found 2 records when true and 0 when false, and a `find_single_record`
rule found the record (confirmed live 2026-12-08).

## Writing a condition step's filter, start to finish

1. `kizen objects get <object>` — field UUIDs are shown inline for every field,
   and every choice/status/yesnomaybe field's `options` array carries
   `{id, name, code}`. **No separate API call is needed for option UUIDs.**
2. Build the filter. Prefer the DSL and let the CLI resolve it; drop to the
   wire form only for a clause the DSL lacks.
3. The planner sets `action_on_failure: notify_pause` for you — a condition
   step is rejected with 400 without it.
4. Wire the branches: each child step sets `parent_key` to the condition's key
   plus `parent_branch: "yes"` or `"no"`.

## See also

- `kizen filters ops [<field_type>]` — the authoritative per-type operator list.
- Each surface's own doc for the key its filter lives under (table above).
