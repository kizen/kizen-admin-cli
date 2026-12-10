# Business apps and plugins — installs and the steps they ship

**Consumed by:** nothing; `kizen business-apps` is read-only. What it prints
feeds a `plugin_code_step` (`kizen automations step-types show
plugin_code_step`).

Every plugin and business app installed in the business, and the automation
steps each ships. A business app is a plugin a business builds for itself;
both run in a `plugin_code_step` the same way.

1. `kizen business-apps list --with-steps` — the installs that ship steps.
   `api_name` is what `plugin_app_api_name` takes.
2. `kizen business-apps steps <api_name>` — each step's `action_step_api_name`
   and its inputs and outputs (`*` marks required).
3. `kizen business-apps steps <api_name> <step>` — one step in full (labels,
   data types, options) and an `action_plugin_code_step` block that binds
   every required input and output. Replace the placeholders, then
   `--dry-run`.

`steps` also takes a business app's `base_api_name`, the name without the
business suffix. A `plugin_code_step` doesn't: Kizen 400s it, and `--dry-run`
names the full api_name instead (confirmed live 2026-12-03).

---

## `list` columns

| Column | Meaning |
|---|---|
| `api_name` | The install's api_name. A business app's carries a suffix for the business (`<base_api_name>_<suffix>`). |
| `kind` | `plugin`, `plugin preview` (an install named `<api_name>_preview_<branch>`) or `business app`. |
| `version` | The installed version. `preview` for a business app whose steps shown are your own unpublished preview. |
| `steps` | How many automation steps the install ships. |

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
- `GET /api/external-integrations/plugin-apps/{business_id}/apps` — the
  business's own apps: `api_name` (the bootstrap key), `base_api_name`,
  `status` (`live` or `preview`), `live_version` (`null` until published) and
  `current_version.is_current_for_viewer` (confirmed live 2026-12-03). Its
  `contents.automation_steps` names steps only.
- A business app's preview owner sees the preview in bootstrap under the live
  api_name (confirmed live 2026-11-13), which is why `version` says `preview`.
