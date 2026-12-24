# Business apps and plugins — installs, steps and assets

**Consumed by:** `kizen business-apps link|unlink` (a list of assets, from
`--spec-file` or stdin, or one asset as `TYPE ASSET`). `list`, `steps`,
`assets` and `for` only read. What `steps` prints feeds a `plugin_code_step`
(`kizen automations step-types show plugin_code_step`).

Every plugin and business app installed in the business, the automation steps
each ships, and the assets linked to a business app. A business app is a
plugin a business builds for itself; both run in a `plugin_code_step` the same
way. Only a business app has assets.

1. `kizen business-apps list --with-steps` — the installs that ship steps.
   `api_name` is what `plugin_app_api_name` takes.
2. `kizen business-apps steps <api_name>` — each step's `action_step_api_name`
   and its inputs and outputs (`*` marks required).
3. `kizen business-apps steps <api_name> <step>` — one step in full (labels,
   data types, options, the secrets it declares) and an
   `action_plugin_code_step` block that binds every required input and
   output. Replace the placeholders, then `--dry-run`.

`steps` also takes a business app's `base_api_name`, the name without the
business suffix. A `plugin_code_step` doesn't: Kizen 400s it, and `--dry-run`
names the full api_name instead (confirmed live 2026-12-03).

## Assets

A business app's assets are the parts of the business it ships with: objects,
automations, dashboards and the rest of the types below.

1. `kizen business-apps assets <app>`: the linked assets, with each link's
   `origin`. `<app>` is the app's api_name, its `base_api_name` or its install
   UUID.
2. `kizen business-apps link <app> <type> <asset> --dry-run`: link one asset;
   `unlink` removes one. Re-run without `--dry-run` to apply, after the user
   approves the plan.
3. `kizen business-apps for <type> <asset>`: the business apps an asset is
   linked to. For a business app, the `name` column holds its installed
   api_name, not its display name (confirmed live 2026-12-17).

To link or unlink several assets under one approval, pass a JSON list:

```json
[
  {"type": "object", "asset": "pets"},
  {"type": "automation", "asset": "welcome_new_pet"},
  {"type": "role", "asset": "Pet Admins"},
  {"type": "filter-group", "asset": "Adopted", "object": "pets"}
]
```

```bash
kizen business-apps link <app> --spec-file assets.json --dry-run
```

| Key | Meaning |
|---|---|
| `type` | The asset type, from the table below. |
| `asset` | The asset's api_name or UUID. For a type with no api_name, its name or UUID. |
| `object` | Only for a `filter-group` given by name: the api_name of the object it belongs to. On the command line, `--object`. |

An asset already linked plans as a `skip` on `link`, and one that isn't linked
plans as a `skip` on `unlink`. The same asset written the same way twice in one
list is planned once: an api_name or UUID in any case, or a name in the same
case. Written two ways, such as by api_name and by UUID, it is planned twice.

| CLI type | API `asset_type` | `asset` takes |
|---|---|---|
| `object` | `custom_object` | api_name or UUID |
| `activity` | `activity` | api_name or UUID |
| `automation` | `agentic_workflow` | api_name or UUID |
| `dashboard` | `dashboard` | api_name or UUID |
| `homepage` | `homepage` | api_name or UUID |
| `chart-group` | `chart_group` | api_name or UUID |
| `form` | `form` | api_name or UUID |
| `survey` | `survey` | api_name or UUID |
| `smart-connector` | `smart_connector` | api_name or UUID |
| `secret` | `integration_secret` | api_name or UUID |
| `business-variable` | `business_variable` | api_name or UUID |
| `team-member-field` | `team_member_field` | api_name or UUID |
| `role` | `role` | name or UUID |
| `permission-group` | `permission_group` | name or UUID |
| `filter-group` | `filter_group` | name (with `object`) or UUID |
| `toolbar-template` | `toolbar_template` | name or UUID |
| `email-template` | `email_template` | name or UUID |

The CLI resolves a name to a UUID while planning. A name that doesn't resolve is a plan error; an ambiguous role or
permission-group name lists every match with its UUID. `link` and `for` pass an api_name to Kizen as given. Kizen
matches it without regard to case on the reverse lookup: `for object PETS` finds `pets` (confirmed live 2026-12-17 on
the reverse lookup; not confirmed live on POST or DELETE). `link` doesn't check that an api_name exists while planning:
Kizen refuses an unknown one at apply with a 400, `asset: Custom Object '<x>' not found.`, and the other assets in the
plan still apply (confirmed live 2026-12-17).
## Secrets

A step's manifest lists the secrets it reads by bare name, such as
`api_token`. A `plugin_code_step` takes each by the name it has on the
business: on a marketplace plugin's install, `<install api_name>__<name>`. A
bare name is a 400, "Object does not exist." (confirmed live 2026-12-22). The
CLI expects the same name on a business app, which isn't confirmed.

A step saved without them runs with an empty `secrets` dict, so when a new
step's spec leaves `secrets` out the CLI fills them in, and `--dry-run` lists
them. A declared secret that isn't on the business under that name is left
out, with a warning.

**A step from a preview isn't filled, and nothing warns.** That is a step with
a `preview_user_id`, or one from a business app whose `version` is `preview`
in `business-apps list`. List its `secrets` in the spec. Clearing
`preview_user_id` moves the step to the published version, and it's filled
then like a new one; the dry run names any secret it loses.

## Array inputs and outputs

`is_list: true` in the manifest marks an input or output that takes an array
(Kizen's 2026-12-21 release). The printed block sets `is_list: true` on each
one. Left out, Kizen saves the binding with `is_list: false`, and a step bound
to array variables runs the same: the script gets the whole list, and the
output variable holds the whole list (confirmed live 2026-12-22). Fields and
static values weren't tried.

---

## `list` columns

| Column | Meaning |
|---|---|
| `api_name` | The install's api_name. A business app's carries a suffix for the business (`<base_api_name>_<suffix>`). |
| `kind` | `plugin`, `plugin preview` (an install named `<api_name>_preview_<branch>`) or `business app`. |
| `version` | The installed version. `preview` for a business app whose steps shown are your own unpublished preview. |
| `steps` | How many automation steps the install ships. Unknown counts are `null` in JSON and blank in CSV and tables. |
| `base_api_name` | A business app's api_name without the business suffix. Empty for a plugin. |
| `status` | A business app's status in the apps list: `live`, `preview` or `disabled`. Empty for a plugin. |

`--own` keeps only the business's own apps. The list includes every business
app from the apps list, including those bootstrap leaves out; `steps` on one
of those says why its steps aren't available.

Every JSON row includes `steps`, even when piped or redirected. Known counts are integers, including `0`; check for an
integer before doing arithmetic. JSON keeps keys with explicitly empty values, such as a `version` of `""`, but does not
add keys that were never set on a row.

## What `--dry-run` checks on a `plugin_code_step`

Kizen refuses each of these at apply with a 400; `--dry-run` refuses them
first, with a did-you-mean (confirmed live 2026-12-03):

- a `plugin_app_api_name` that isn't installed;
- an `action_step_api_name` the install doesn't ship;
- a required input or output the step doesn't bind.

An input or output name the step doesn't have is saved without complaint and
never reaches the step, so `--dry-run` warns about it.

The checks are skipped for a step with a `preview_user_id`, and for a business
app whose steps bootstrap shows from your own preview (`version` is `preview`),
since either can ship other steps than the published version. They're also
skipped when the install list can't be read. `automations diff` reports these
problems as warnings instead of refusing.

## Link origins

Every link carries an `origin`:

| Origin | Where it comes from |
|---|---|
| `automatic` | Kizen links an asset the app uses. |
| `import` | Installing the app linked it. |
| `manual` | Someone linked it, with `kizen business-apps link` or in Kizen. |

A POST creates a `manual` link, and attaching an app's JS action to an object
links that object as `automatic` (both confirmed live 2026-12-17). Where
`import` links come from is not confirmed live (2026-12-17).

They rank `automatic`, then `import`, then `manual`, and a POST on an asset
whose link is `automatic` or `import` turns the link `manual` (not confirmed
live (2026-12-17)). `link` plans an asset that is already linked as a `skip`
and sends nothing, so it never changes an existing link's origin.

Kizen re-creates the link as `automatic` when an unlinked asset is one the app
still uses: unlinking an object the app's JS action is attached to left it
linked as `automatic` (confirmed live 2026-12-17). The app uses an asset when
(not confirmed live (2026-12-17) beyond the JS action case):

- a JS action or route script of the app is attached to the object;
- an automation has one of the app's steps (plugin code, LLM call, file
  extraction, transcription, LLM decision);
- the app owns the secret;
- a dashboard, homepage or chart group has one of the app's dashlets.

So a link can show `manual` and come back as `automatic` after `unlink`.
`unlink` warns on a link whose origin is `automatic`, and on any object,
automation, secret, dashboard, homepage or chart group, since those are the
types Kizen links on its own. Run `assets` after an unlink to see what stayed.

`unlink` matches an api_name against the app's links without asking Kizen whether the asset exists. An asset that isn't
linked (including a mistyped api_name) plans as a `skip` with status `not linked`. When a link matches, the plan uses
the matched link's asset UUID, not the original api_name. A missing or malformed UUID on the matched link is a plan
error that names the asset.

## Wire

- `GET /api/external-integrations/bootstrap` — every install the caller sees,
  keyed by api_name: `name`, `version`, `installed_version`, `upgradeable`,
  `automation_action_configs[]`, and the plugin's pages, blocks and toolbar
  items. Each step carries `name`, `action_step_api_name`,
  `action_description`, `overall_description`, `script`, `script_runtime`,
  `secrets`, `is_preview`, `preview_user_id`, `inputs[]` and `outputs[]`. An
  input carries `name`, `label`, `data_type`, `required`, `is_list`, `options`,
  `order` and `input_source`; an output also `conflict_resolution` (confirmed
  live 2026-12-03). The CLI never prints `script`.
- Bootstrap leaves out a preview-only business app for a user who doesn't
  have that preview in use (confirmed live 2026-12-16). `list` still shows the
  app from the apps list, with `steps: null` in JSON and a blank count in CSV and tables. `steps` on it says its
  preview isn't in use for this user (confirmed live 2026-12-17).
  live 2026-12-03). `secrets` is a list of bare names. The CLI never prints
  `script`.
- `GET /api/external-integrations/plugin-apps/{business_id}/apps` — the
  business's own apps: `api_name` (the bootstrap key), `base_api_name`,
  `status` (`live` or `preview`, confirmed live 2026-12-03; `disabled`, not
  confirmed live (2026-12-17)), `live_version` (`null` until published) and
  `current_version.is_current_for_viewer` (confirmed live 2026-12-03). A row's
  keys are `api_name`, `base_api_name`, `current_version`, `has_releases`,
  `live_version`, `name`, `published_by`, `status`, `updated` and `versions`;
  it doesn't name the app's steps (confirmed live 2026-12-17).
- One app's details:
  `GET /api/external-integrations/plugin-apps/{business_id}/{api_name}?preview_owner=<user id>`.
  `what_this_app_adds` holds the names of what the app adds, among them
  `automation_steps` and `record_actions` (confirmed live 2026-12-17).
- A business app's preview owner sees the preview in bootstrap under the live
  api_name (confirmed live 2026-11-13), which is why `version` says `preview`.

### Asset endpoints

- `GET /api/external-integrations/business-plugin-apps`: every install,
  marketplace and business alike, as a plain JSON list (not paginated). Each
  carries `id` (the install UUID), `source` (`business` or `marketplace`) and
  `plugin_app` with its `api_name` (confirmed live 2026-12-17). The CLI
  resolves `<app>` against this list and the apps list.
- `GET /api/external-integrations/business-plugin-apps/{id}/assets`:
  `{"assets": [<RelatedAsset>, ...]}`. `{id}` takes the install UUID or the
  installed api_name (confirmed live 2026-12-16). `?asset_type=` narrows it to
  one type (confirmed live 2026-12-17).
- `POST /api/external-integrations/business-plugin-apps/{id}/assets` with
  `{"asset_type": "<API type>", "asset": "<api_name or UUID>"}` links one
  asset and returns its `RelatedAsset`, `origin` `manual`.
- `DELETE /api/external-integrations/business-plugin-apps/{id}/assets` unlinks one asset and returns no body. Its
  request body has the same shape as the POST, but an `unlink` plan sets `asset` to the canonical UUID from the matched
  `RelatedAsset.id`, regardless of how the asset was specified.
- The reverse lookup:
  `GET /api/external-integrations/assets?asset_type=<API type>&asset=<api_name or UUID>&related_type=business_plugin_app`
  returns `{"related": [<RelatedAsset>, ...]}`. For a business app,
  `asset_type` is `business_plugin_app`, `id` is the install UUID, and both
  `api_name` and `name` are the installed api_name; `context` is `{}`
  (confirmed live 2026-12-17).

Link, list and unlink work on a never-published, preview-only business app:
the POST returns the `RelatedAsset` with `origin` `manual`, and the DELETE
returns no body (confirmed live 2026-12-17).

A `RelatedAsset` carries `asset_type`, `id`, `api_name`, `name`, `context` and
`origin`. `api_name` is `null` for a type with no api_name, and a
`chart_group` or `filter_group` also carries `custom_object_id`, the UUID of
its object (not confirmed live (2026-12-17)).

Errors:

| Response | When | Confirmed |
|---|---|---|
| 400 `{"detail": "Assets are only supported for business apps."}` | the assets route on a marketplace install | live 2026-12-16 |
| 404 `{"detail": "No BusinessPluginApp matches the given query."}` | an unknown app | live 2026-12-16 |
| 400 `{"asset": "Custom Object '<x>' not found."}` | an unknown asset on the reverse lookup | live 2026-12-17 |

The CLI catches a marketplace install and an unknown app while resolving
`<app>`, before either request is sent.
