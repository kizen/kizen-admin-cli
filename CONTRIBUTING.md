# Contributing to Kizen Admin CLI

This is the source checkout of the `kizen` CLI. If you're here to *design a
Kizen solution* rather than change the tool, that work happens in an environment
folder pinned to a profile, and its instructions come from the CLI itself
(`kizen docs show operating`).

For the rules that govern changes here — doc ownership, changelog entries,
naming — see [CLAUDE.md](CLAUDE.md). This file covers how the project is built,
laid out, and tested.

## Setup

```bash
git clone https://github.com/kizen/kizen-admin-cli.git "Kizen Admin CLI"
cd "Kizen Admin CLI"
uv sync --extra dev  # creates .venv from the committed uv.lock
uv run pytest        # confirm green before changing anything
```

The `dev` extra carries pytest, respx, ruff, and mypy; a plain `uv sync` prunes
them and collection fails on the missing imports. CI syncs the same way, with
`--locked` added.

`uv sync` is the dev setup: it builds the checkout's own `.venv`. To use the
CLI rather than develop it, install it as the [README](README.md#install)
describes.

`uv.lock` is committed and `uv sync` respects it. CI syncs with `--locked`, so a
dependency change that arrives without a re-lock fails there.

To work on the smart-connector local loop, add the `connectors` extra:

```bash
uv sync --extra dev --extra connectors   # adds chdb (~100 MB native wheel) + spreadsheet readers
```

CI omits it, so `test_smart_connectors_tools.py`'s execution test `importorskip`s
and is skipped there. If you touch `vendor/connector_runtime/` or
`tools/smart_connectors/run.py`, run that test locally with the extra installed —
nothing automated will catch a regression.

`vendor/connector_runtime/script_runner.py` is Kizen product source vendored
verbatim so local runs match production. To fix a local-only concern,
parametrize from the `tools/` layer instead of editing it. Its `PROVENANCE.md`
has the re-vendoring procedure for when Kizen ships a new dev package.

To bring an existing checkout up to date:

```bash
git pull --ff-only && uv sync --extra dev   # add --extra connectors if you use it
```

Not `kizen upgrade`: in a checkout it runs a plain `uv sync`, which prunes the
extras.

## Tests

```bash
uv run pytest                  # the default suite: offline, no network, fast
uv run pytest -m wheel         # opt-in: builds a wheel, installs it, runs the CLI
```

CI's lint job runs:

```bash
uv run ruff check
uv run ruff format --check
uv run mypy src
```

Four tiers, in increasing cost:

| Tier | What it proves | Cost |
|---|---|---|
| Default suite | Unit + wire-format contracts. `conftest` fakes credentials and serves every live-state lookup from fixtures, so nothing reaches the network. | seconds |
| `test_docs_packaging.py` (always on) | Every `package-data` glob matches real files, and every shipped `.md` is matched by some glob. | milliseconds |
| Same file, `importorskip("build")` | Builds a wheel and inspects it with `zipfile` — the docs really are inside. | ~2s |
| `-m wheel` (deselected by default) | Installs the wheel into a clean venv and runs `kizen` from outside the checkout. | ~10s |

The `-m wheel` tier is deselected via `addopts` in `pyproject.toml` to keep the
default run fast and hermetic; it shells out to `build` and `pip`, the one place
a test reaches an index. CI runs both, plus a `build-smoke` job that installs the
wheel and invokes the CLI from a directory where nothing in `src/` is importable.
That job catches a wheel that installs cleanly and then can't find its own
documentation.

Tests marked `live` need a real environment; `conftest` skips them
unconditionally, so they record an expectation rather than running.

### Doc examples tied to fixtures

A JSON example in a shipped doc can be tied to a committed fixture, so the
default suite fails if the two disagree and a drift test can apply the fixture
knowing a reader saw that exact JSON.
`tests/test_examples_doc_matches_fixtures.py` checks every `*.md` under
`src/kizen_builder/docs/`. Unmarked blocks stay legal and unchecked.

1. Write the example as a strict-JSON ```` ```json ```` block: not `jsonc`, no
   comments, no `…`. Put the marker on its own line, directly above the fence.
2. To show a whole file, mark it `<!-- fixture: examples/<set>/<file>.json -->`
   and keep the block byte-identical to the file.
3. To show part of a file, mark it
   `<!-- fixture: examples/<set>/<file>.json#/steps/3 -->`. The part after `#`
   is an RFC 6901 JSON pointer, so write `~0` for `~` and `~1` for `/`. The
   block must parse to JSON equal to the value at that pointer; key order and
   whitespace are free.
4. Put each set in its own directory under `tests/fixtures/examples/`, and make
   every file in it a complete `--spec-file` input that applies as is. Every
   file there must be referenced by some marker.
5. Write a UUID that exists only after an earlier step as a quoted placeholder
   token, like `"<deals_object_uuid>"` or `"<deals.call_outcome_field_uuid>"`,
   and name the command that yields it in the prose around the example. Prefer
   by-name references (`field_ref`, `activity` by api_name) wherever the
   planner resolves them, so tokens stay rare.
6. If no marker shows a fixture whole, show every element of its top-level
   `steps`, `triggers`, `fields`, `visibility_rules` (an activity's) and
   `sections` (an email template's) arrays in a fragment, pointing at the
   element or at its array. Top-level scalars (`name`, `api_name`,
   `target_object`, `active`, `folder`) need no marker.

## Source tree

Regenerate this from `git ls-files 'src/kizen_builder/**/*.py'
'src/kizen_builder/*.py'` when it drifts — every non-`__init__.py` module should
have a line here.

```
src/kizen_builder/
  api/                           # Thin httpx wrappers around Kizen REST endpoints.
    client.py                    #   the shared httpx client + auth headers + GET retry; paginate() follows DRF next links
    activities.py                #   activity-type (loggable definition) CRUD
    automations.py               #   automation CRUD (automation2 namespace)
    business.py                  #   business record: its business_variables list (read + replace)
    coderunner.py                #   POST /api/coderunner/run — code_step sandbox runner
    custom_objects.py            #   custom-object / category / field CRUD
    dashboards.py                #   dashboard + dashlet CRUD, sharing settings
    external_refs.py             #   name→UUID lookups for by-name spec references
    files.py                     #   raw file bytes: the S3 upload/download legs (not JSON)
    forms.py                     #   form/survey CRUD (base_path-shared with surveys)
    integration_secrets.py       #   integration-secret listing (read-only; values never kept)
    layouts.py                   #   record-layout CRUD (field/block arrangement)
    mcp_servers.py               #   MCP server CRUD, tool catalogue, events history, upstream server reads
    messages.py                  #   automation-scoped message resources (notify_* step content)
    permissions.py               #   roles, permission groups, permissions catalog
    pipelines.py                 #   pipeline-stage CRUD + record stage-move
    plugins.py                   #   installed plugins (bootstrap) and business apps
    records.py                   #   record-level reads/writes (custom objects + built-ins)
    references.py                #   where-used lookups (/api/references/…, /api/activities/{id}/references)
    saved_views.py               #   filter groups / quick filters / column templates
    schema.py                    #   schema lookups backing the filtering DSL
    service_accounts.py          #   service-account CRUD + history (strips the key from create)
    smart_connectors.py          #   smart-connector CRUD, scripts, executions
    team.py                      #   team-member reads + role changes
    toolbar_templates.py         #   toolbar template CRUD
  tools/                         # Tool functions. What the CLI mostly calls.
    activities.py                #   list/get activity types + logged/scheduled reads
    automations.py               #   get/list/show/roundtrip/start, executions, step patching
    business_apps.py             #   installs, the steps they ship, a business app's asset links (read)
    business_variables.py        #   list business variables
    coderunner.py                #   run a code_step script standalone via /api/coderunner/run
    dashboards.py                #   list/detail, sharing helpers, config builders
    dashlet_templates.py         #   generate a ready-to-edit dashlet config by type
    envs.py                      #   list_envs()
    form_ui.py                   #   build a form/survey's visual, submittable page layout
    forms.py                     #   list/get forms and surveys (base_path-shared)
    layouts.py                   #   list/get, block helpers, inject_layout_ids
    mcp_servers.py               #   resolve/list/get MCP servers, tool catalogue, history, upstream server reads
    messages.py                  #   automation message content (notify_* step templates)
    objects.py                   #   list_objects(), get_object(api_name)
    permission_builder.py        #   enumerate/build/mutate the full permission-group structure
    permissions.py               #   list/get roles, permission groups, permissions catalog
    plans.py                     #   Plan / PlanOperation models, apply_plan()
    records.py                   #   get_record(), search_records()
    references.py                #   where-used: one normalizer, the delete preview's used_by line
    saved_views.py               #   list/get filter groups, quick filters, column templates
    service_accounts.py          #   resolve a service account; list/get/history
    smart_connectors/            #   inspection + authoring + local pull/run/push dev loop
      __init__.py                #     re-export facade — `from ... import smart_connectors as sct`
      _common.py                 #     MARKER_NAME, execution-metadata keys, shared helpers
      inspection.py              #     list/get connectors, executions, scripts, events
      pull.py                    #     pull_connector() — assemble a local workdir
      run.py                     #     run_connector(), add_input() — local chdb execution
      push.py                    #     plan_push/apply_push — send the local script back
      webhooks.py                #     webhook sample build + send
      seeds.py                   #     list/add/remove seed tables
      authoring/                 #     plan_*/apply_* authoring surface
        _helpers.py              #       connector/object/field lookups, scope resolution
        create.py                #       plan/apply create connector
        set_input.py             #       plan/apply set-input (file upload, regeneration)
        configure_flow.py        #       plan/apply configure-flow (variables, load steps)
        start_flow.py            #       plan/apply start-flow
        sample.py                #       generate_output_sample()
        status.py                #       plan/apply set-status
        variables.py             #       suggest_execution_variables()
    steps.py                     #   step-graph surgery (find/edit/insert/remove, validation)
    team.py                      #   search, get, resolve a member
    toolbar_templates.py         #   list/find toolbar templates, entry catalog, to_spec
    planners/                    #   plan_* tools — produce Plans, never mutate
      activities.py              #     plan_create/update/delete activity types + fields
      app_assets.py              #     plan_app_assets: link/unlink a business app's assets
      automations.py             #     plan_create_automation, plan_update_automation
      business_variables.py      #     plan_set/delete one business variable (whole-list PATCH)
      dashboards.py              #     plan_create_dashboard, plan_update_dashboard
      fields.py                  #     plan_create_field, plan_update_field
      forms.py                   #     plan_create/update/delete forms/surveys + fields
      layouts.py                 #     plan_update_layout
      mcp_servers.py             #     plan_create/update/delete MCP servers
      messages.py                #     plan_create automation message content
      objects.py                 #     plan_create/update_object, plan_create/update_category
      permissions.py             #     plan_create/update/delete roles + permission groups
      pipeline_stages.py         #     plan_create/update/remove stages, record stage-move
      records.py                 #     plan_create/update/delete records (data, not schema)
      saved_views.py             #     plan_create/update/delete the three saved-view kinds
      service_accounts.py        #     plan_create/update/delete integration service accounts
      team.py                    #     plan_update_team_member_roles
      toolbar_templates.py       #     plan_create/update/delete toolbar templates
  filtering.py                   # Filter DSL (Field, All/Any, search/filter-config rendering).
  translate.py                   # Automation GET → PUT wire translation.
  models/spec/                   # Pydantic shapes for desired state (spec inputs);
                                  #   package, one module per cluster — see __init__.py.
    business_apps.py             #   AppAssetRef: one asset to link or unlink
    mcp_servers.py               #   MCPServerDef + its sharing block and upstreams
    toolbar_templates.py         #   ToolbarTemplateDef + ToolbarEntryDef
  output.py                      # Shared table/json/csv output layer for read commands.
  cli/                           # Typer wrappers around tools/. The `kizen` command.
    __init__.py                  #   exports `app`; imports every module below, IN ORDER
    _shared.py                   #   the root app + callback + error group, consoles, shared
                                 #   output options, cli_errors, the user-file readers
    _mutations.py                #   plan → preview → confirm → apply (`_run_mutation`); `_confirm_or_abort`
    _where_used.py               #   render_where_used — the one renderer for every where-used command
    docs.py                      #   kizen docs
    envs.py                      #   kizen envs
    objects.py                   #   kizen objects — reads + create/update/delete
    stages.py                    #   kizen objects stages
    dashboards.py                #   kizen dashboards
    layouts.py                   #   kizen layouts
    records.py                   #   kizen records — reads
    records_write.py             #   kizen records — mutations + --field/spec parsing
    filters.py                   #   kizen filters (the operator reference)
    team.py                      #   kizen team
    permissions.py               #   kizen roles + kizen permissions
    service_accounts.py          #   kizen service-accounts
    business_variables.py        #   kizen business-variables
    automations.py               #   kizen automations — reads, start, diagnostics
    steps.py                     #   kizen automations steps
    messages.py                  #   kizen messages
    runs.py                      #   kizen automations runs
    fields.py                    #   kizen fields (+ options)
    categories.py                #   kizen categories
    filter_groups.py             #   kizen filter-groups
    quick_filters.py             #   kizen quick-filters
    columns.py                   #   kizen columns
    toolbar_templates.py         #   kizen toolbar-templates
    business_apps.py             #   kizen business-apps
    activities.py                #   kizen activities — types + shared object resolution
    activities_fields.py         #   kizen activities fields (+ options)
    activities_instances.py      #   kizen activities logged / scheduled
    forms.py                     #   kizen forms + kizen surveys (one factory builds both)
    forms_fields.py              #   …and its `fields` / `fields options` sub-apps
    automations_write.py         #   kizen automations — create/update/lifecycle
    folders.py                   #   kizen automations folders
    mcp_servers.py               #   kizen mcp-servers
    apply.py                     #   kizen apply
    smart_connectors.py          #   kizen smart-connectors — app, shared helpers, build/configure
    smart_connectors_seeds.py    #   kizen smart-connectors seeds
    smart_connectors_run.py      #   webhook samples, activate/deactivate, start-flow
    smart_connectors_reads.py    #   connectors, scripts, output samples, events
    smart_connectors_executions.py #   kizen smart-connectors executions
    smart_connectors_dev.py      #   the local dev loop: pull, run, add-input, push
    upgrade.py                   #   kizen upgrade
    init.py                      #   kizen init
    code.py                      #   kizen code test
  config.py                      # Resolves the active env's credentials (chokepoint).
  auth_helper.py                 # Running under app-builder: runs $KIZEN_AUTH_HELPER, caches the Bearer header, refreshes on 401.
  docs.py                        # Resolves the packaged docs tree (chokepoint) + env stubs.
  profiles.py                    # Central credentials.toml store + .kizen/profile pin.
  upgrade.py                     # Install-shape detection and update planning.
  utils.py                       # Tiny helpers (slugify).

  vendor/                        # Vendored Kizen product source. See its PROVENANCE.md.
    connector_runtime/
      process_new_input_file.py  #     input normalization (CSV/Excel/zip → CSV), parametrized
      script_runner.py           #     verbatim upstream SQL execution engine; do not edit

  docs/                          # Ships in the wheel. Served by `kizen docs show`.
    operating.md                 #   how to operate an env (the manual)
    environments.md              #   profiles, credential store, app-builder variables
    verifying.md                 #   what to check in the browser after a write
    commands.md                  #   the command map
    reference.md                 #   thin router + cross-surface conventions
    filters.md                   #   filter DSL, wire format, per-type ops (cross-cutting)
    code-steps.md                #   code_step Python: namespace, input typing, test loop
    specs/                       #   one doc per surface, + README index

docs/                            # Repo-only. Never ships. Maintainer procedures.
  ARCHITECTURE.md
  RELEASING.md
  automations-wire.md            #   automation2 read/write dialects, transforms, wire keys

.kizen/profile                    # non-secret pin: profile name + business_id
~/.config/kizen/credentials.toml  # central secret store (0600), never committed
```

Two directories are named `docs`: `src/kizen_builder/docs/` ships and is
user-facing; `docs/` at the repo root is for maintainers. A new user-facing doc
belongs in the first one and needs a matching `package-data` glob in
`pyproject.toml`, which `tests/test_docs_packaging.py` enforces.

An *environment* folder is much smaller: a `.kizen/profile` pin plus the
`CLAUDE.md` / `AGENTS.md` stubs that `kizen init` writes.

## Extending the CLI

**A new command on an existing surface.** Document the entity in its existing
`docs/specs/<surface>.md` — spec shape above the divider, wire behavior below.
Automations are the exception: their wire behavior is in
[`docs/automations-wire.md`](docs/automations-wire.md).
Give the command a Typer `epilog` pointing at `kizen docs show <surface>` (grep
`epilog=` under `cli/` for the pattern). `tests/test_docs_specs_links.py` fails
if an epilog names a topic that doesn't resolve.

**A new surface** — a kind of Kizen entity nothing covers yet. It touches every
layer; [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) § "Where a new surface's
code goes" has the layer-by-layer list. On the docs side, add
`docs/specs/<surface>.md` and list it in `specs/README.md` and in
`reference.md`'s router table; `kizen docs list` picks it up from disk.

**The import order in `cli/__init__.py` controls `--help`.** Each `cli/` module
registers its commands and sub-apps at import time, and Typer renders `--help`
in registration order — so that list sets the order groups appear in
`kizen --help` and the order commands appear under each group. It's curated
rather than alphabetical, which is why the block is fenced with `# isort: off`.
`scripts/dump_cli_tree.py` captures the whole tree plus every command's
`--help`; diff it after any change to the wiring, and refresh the baseline in
the same commit when the change is intentional:

```bash
uv run python scripts/dump_cli_tree.py | diff scripts/cli-tree-baseline.txt -
```

**Flag names.** `-o`/`--output` is the output format, `-y`/`--yes` skips the
confirm, `-f`/`--field` names a field, `-p`/`-e` is the profile, and
`-g`/`--group` is a permission group. A short flag never gets a second
meaning; `tests/test_cli_flags.py` walks the command tree and enforces it. To
rename a flag, keep the old spelling as a hidden option and call
`warn_renamed_flag` (`cli/_shared.py`) when it's used.

**A new cross-cutting topic** — one that spans surfaces, like `filters` or
`code-steps` — goes at the root of `src/kizen_builder/docs/` rather than under
`specs/`, and must be added to `GUIDE_TOPICS` in `docs.py`.

**Doc size.** `tests/test_docs.py::test_every_topic_fits_its_size_cap` caps
`docs show automation` at 12 KB, `operating` at 8 KB and every other topic at
34 KB. The in-app agent cuts `docs show` at 64,000 characters (every other
command at 20,000), so the rules go first. A topic that outgrows its cap moves per-type facts onto the
step-type cards or splits off a topic; it doesn't drop them.

**Printing text the CLI didn't write.** `console.print` parses its string as
rich markup and emoji shortcodes, so SQL, code, logs and server messages can
crash it (`[/.-]`) or lose text (`row[field]`, the `:cd:` in an IPv6
address). When the whole string is remote, pass
`markup=False, emoji=False, soft_wrap=True` (the last stops the 220-column
console from hard-wrapping long lines). When a remote value sits inside our
own styling, escape only the value and pass `emoji=False`:
`err_console.print(f"[red]error:[/red] {escape(str(e))}", emoji=False)`, with
`escape` from `rich.markup`. A table cell takes `rich.text.Text(value)`.
The 220 columns hold in a terminal only: piped, `console` and `err_console`
print a table as plain `| a | b |` rows, so a cell has to carry its meaning in
plain text, not in a style or a nested renderable.

**Reading a file the user named.** Read it through `read_text_file(path,
"--flag")`, or `read_json_file` when it holds JSON, and parse JSON from a flag
or stdin with `parse_json(text, source)`, all from `cli/_shared.py`. A missing,
unreadable or malformed file then ends on one `error: --flag <path>: …` line
with exit 2. A spec that comes from `--spec-file` or stdin goes through
`_read_spec` in `_mutations.py`. `ConfigError` and `KizenAPIError` need no
wrapping: the root group (`_RootGroup`) turns them into an `error:` line and
exit 1 from any command, and anything else into `error: internal: …`.
`KIZEN_DEBUG=1` shows that traceback instead.

**A new automation trigger or step type**, in order:

1. Create `Action*Config(BaseModel, extra="allow")` in
   `models/spec/automations_actions_*.py`.
2. Add it as an optional field on `AutomationStepDef`
   (`action_*: Action*Config | None = None`, in `models/spec/automations.py`).
3. Add an entry to `_STEP_TYPE_TO_CONFIG_FIELD` in `models/spec/automations.py`.
4. Write a `_step_<type>(block, auto, ctx) -> dict` builder in
   `tools/planners/automations.py` and register it in `_STEP_BUILDERS` — or in
   `_TRIGGER_BUILDERS` for a trigger. These registries are the authoritative
   gate for what's wired.
5. Declare the block keys the builder reads with `@honours("key", ...)` on the
   builder, or `@honours_all` if it forwards the whole block. A spec key
   outside the declared set is a plan error, and
   `test_declared_keys_match_what_the_builder_reads` fails if the declaration
   and the builder's `block.get(...)` calls disagree. Read-dialect aliases the
   builder accepts count as read. A key a live read carries that must never be
   sent back (derived linkage, an expanded mirror, or an API-only setting
   Kizen keeps when a PUT leaves it out) goes in
   `@honours(..., unsent_on_read=("key",))`; any other unread key in a live
   read makes `translate` refuse the automation, and
   `test_every_captured_read_key_is_classified` fails on a fixture that has
   one.
6. Give the type a one-line purpose in `STEP_PURPOSES` or
   `TRIGGER_PURPOSES`, next to the registry; `kizen automations step-types`
   lists it from there, and `tests/test_step_catalog.py` fails without one.
   If the block has a key whose value decides which other keys it carries,
   add a `Guide` for it in `tools/step_catalog.py`: an entry per shape, and
   what each option needs.
7. If the type has an enum-typed field whose valid values you've confirmed
   (live, in a fixture, or via the drift snapshot once it captures enum
   values), add them to `KNOWN_ENUM_CHOICES` / `KNOWN_ENUM_CHOICES_TRIGGERS`
   in `tools/planners/automations.py` rather than only writing them into
   doc prose — that's what turns a future rejection of the same
   value into a message naming the alternatives instead of a guessing game.

A wire fact the type taught you (a read shape the write refuses, a key that
differs from the spec) goes in
[`docs/automations-wire.md`](docs/automations-wire.md). What a spec author
needs while writing one step goes in the type's model descriptions or in
`Guide.notes` in `tools/step_catalog.py`, which `step-types show <type>`
prints. A rule for the whole graph goes in `kizen docs show automation`, and a
worked multi-step automation in `kizen docs show automation-patterns`.

Wiring a new type also widens the drift suite's scope, which will fail until
someone covers it.

## Schema-drift and round-trip checks

Every tier above is offline, which keeps them fast and also limits what they can
prove. This CLI's job is producing correct request bodies for *undocumented*
Kizen endpoints, and the payload tests compare against fixtures — a contract
this repo doesn't control. Kizen can change an endpoint while the whole suite
stays green, and the first person to find out is a solutions engineer mid-build
in a customer environment.

`tests/drift/` covers that. Run it yourself; it stays out of CI, which has no
environment to reach, and the `drift` marker is deselected by `addopts`, so a
plain `pytest` never reaches it.

```bash
KIZEN_DRIFT_PROFILE=<profile> uv run pytest -m drift
```

Run it before cutting a release, alongside `-m wheel`. With no
`KIZEN_DRIFT_PROFILE` set, every drift test skips with setup instructions, so
it's harmless to leave in a normal invocation.

`KIZEN_DRIFT_BUSINESS_APP` names a business app on the drift business, by
api_name, for `test_roundtrip_business_app_assets.py`. Use an app created fresh
and never published. Before it writes, the test checks that the app's status
is `preview`, it has no live version and `has_releases` is false; that check
can't detect a release that was later deleted. Without the variable the asset
test skips and the rest of the tier runs.

### Configuring a target

The profile resolves through the CLI's normal machinery
(`kizen_builder.config`), so any name from `kizen envs list` works. Point it at
a **disposable production business**:

* The round-trip half **writes**. It creates several custom objects, a pipeline
  object, a dozen-plus fields, records (including upserts and bulk field
  changes), filter groups, an activity type, a form, a survey, a permission
  group, and eight automations — one of them *active*, carrying nothing but the
  auto-prepended manual trigger, since a `start_automation` step's target has to
  be — then deletes all of it. Never aim it at a customer environment.
* Target production rather than staging. Matching the CLI to a staging-only
  behavior and then shipping a payload production rejects is the failure this
  suite exists to catch.

The target comes from your shell, so it stays out of the repo.

### What it covers

| Half | File | Catches |
|---|---|---|
| Schema diff | `test_schema_drift.py` | Endpoints and request fields **appearing or disappearing**, going newly required, or changing type. |
| Live round-trip | `test_roundtrip_drift.py` | **Behavior** — payloads that still parse but no longer work, and read-shape changes the planners depend on. Objects, fields, permissions. |
| …automations | `test_roundtrip_automations.py` | The same, for **every** wired step and trigger type rather than one representative payload. Two meta-tests reconcile the covered set against `_STEP_BUILDERS`/`_TRIGGER_BUILDERS`. |
| …records | `test_roundtrip_records.py` | Create/update/upsert (both branches)/bulk-field-value/delete against a real object, including the bare-scalar `bulk-change-field-value` wire quirk and a delete-then-refetch 404. |
| …filtering | `test_roundtrip_filtering.py` | The DSL resolved to a real search query against real records — that the *right records* come back, not just the shape — plus a filter-group round trip proving a read-back `config` is wire-shaped passthrough. |
| …business-app assets | `test_roundtrip_business_app_assets.py` | Link a throwaway object, toolbar template and filter group to a never-published business app in one plan, then unlink them in another, checked by state: each link appears with origin `manual`, then is gone. Needs `KIZEN_DRIFT_BUSINESS_APP`. |
| …business variables | `test_roundtrip_business_variables.py` | Create, update and delete through the whole-list PATCH leave every other variable unchanged by id, and apply refuses a plan another write made stale. |
| Fixture fidelity | `test_fixture_fidelity.py` | Whether the committed `tests/fixtures/*.json` files still match live shape, as a structural key-shape diff: fixture keys must exist live, extra live keys are fine. |

Fixtures shared by more than one round-trip module (`drift_object`,
`drift_related_object`, `drift_automation`) live in `conftest.py`, since a
fixture defined in a test module is invisible to every other module.

You need both halves. `GET /api/docs/schema` returns a real OpenAPI 3.0
document (~633 paths, ~1,562 component schemas), but it doesn't match the live
API: it declares `PermissionGroupRequest` as having exactly one field
while the live endpoint takes a ~35 KB body, documents the automation step
envelope in the read dialect rather than the write one, and leaves `pipeline`
optional on an endpoint that rejects a pipeline object without it. Those
divergences are recorded with evidence and a `confirmed live` date in
`KNOWN_SCHEMA_OMISSIONS` and `KNOWN_UNDOCUMENTED_BLOCKS` in
`tests/drift/contracts.py`, and asserted in **both** directions: a divergence
that goes away fails the same as a new one, so the list stays accurate.

Scope is narrow on purpose — the mutation surfaces where a silent wire change
becomes a customer-environment incident (automations, objects, fields, records,
filtering, permissions). The automation step and trigger sub-schemas derive from
the CLI's own `_STEP_BUILDERS` / `_TRIGGER_BUILDERS` registries, so wiring a new
step type widens coverage automatically.

### When it fails

The diff prints as prose: it names the contract, then the field, then what
moved. Decide which side is wrong. If the change is legitimate:

```bash
KIZEN_DRIFT_PROFILE=<profile> KIZEN_DRIFT_UPDATE_SNAPSHOT=1 uv run pytest -m drift
```

Then **read `git diff tests/drift/schema_snapshot.json`** before committing — a
committed snapshot is only worth something if a human looked at the change.

### Cleanup

Everything the round-trip creates is named `zz-drift-check <what> <UTC stamp>`,
so anything carrying that prefix in the target environment is debris from an
aborted run and safe to delete by hand.

Deletion is registered with a session-scoped ledger (`Scratch` in
`tests/drift/conftest.py`) the moment each POST returns, before any assertion
runs, and swept in reverse creation order at session teardown regardless of
outcome — an assertion failure, an exception inside a fixture, and `pytest -x`
all still tear down. A deletion that itself fails is reported by name. The one
case the ledger can't cover is the process being killed outright, which is what
the name prefix is for.

## Releasing

See [docs/RELEASING.md](docs/RELEASING.md).
